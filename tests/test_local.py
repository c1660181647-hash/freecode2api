from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

# Point DATA_DIR to an isolated temp directory before importing app modules
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _TMP_DIR.name
os.environ["API_KEY"] = "sk-test-env-key"
os.environ["ADMIN_KEY"] = "sk-test-admin-key"
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "testpass"

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.accounts import (  # noqa: E402
    Account,
    merge_set_cookie_headers,
    parse_cookie_input,
    pool,
)
from app.freecode_client import (  # noqa: E402
    ConversationReducer,
    FreecodeError,
    StreamEvent,
    _parse_ws_payload,
    classify_error,
    freecode_client,
)
from app.main import app  # noqa: E402
from app.prompt_bridge import (  # noqa: E402
    ToolCallStreamParser,
    build_prompt_payload,
)
from app.routers.openai import resolve_model_id  # noqa: E402


class TestCookieParsing(unittest.TestCase):
    def test_raw_cookie_header(self):
        jar = parse_cookie_input("Cookie: __Secure-better-auth.session_token=abc123; foo=bar")
        self.assertEqual(jar["__Secure-better-auth.session_token"], "abc123")
        self.assertEqual(jar["foo"], "bar")

    def test_bare_session_token_value(self):
        tok = "fakeSessionTokenForUnitTest123456.sigABCdefGHIjklMNO%3D"
        self.assertEqual(parse_cookie_input(tok), {"__Secure-freecode.session_token": tok})
        tok_b64 = "abcDEF1234567890+/token_value=="
        self.assertEqual(parse_cookie_input(tok_b64), {"__Secure-freecode.session_token": tok_b64})
        self.assertEqual(parse_cookie_input("short"), {})

    def test_curl_snippet(self):
        curl_b = """curl 'https://auth.freecode.sh/api/auth/get-session' -H 'accept: */*' -b '__Secure-better-auth.session_token=xyz; theme=dark'"""
        self.assertEqual(parse_cookie_input(curl_b), {"__Secure-better-auth.session_token": "xyz", "theme": "dark"})
        curl_h = """curl 'https://auth.freecode.sh/api/auth/get-session' -H 'cookie: __Secure-freecode.session_token=abc.def; _k_state=1'"""
        self.assertEqual(parse_cookie_input(curl_h), {"__Secure-freecode.session_token": "abc.def", "_k_state": "1"})

    def test_json_cookie_editor_filters_domain(self):
        raw = json.dumps(
            [
                {"name": "sid", "value": "1", "domain": ".freecode.sh"},
                {"name": "other", "value": "2", "domain": ".google.com"},
            ]
        )
        self.assertEqual(parse_cookie_input(raw), {"sid": "1"})

    def test_merge_set_cookie_updates_and_expires(self):
        jar = {"a": "old", "b": "keep", "c": "del"}
        changed = merge_set_cookie_headers(
            jar,
            [
                "a=new; Path=/; HttpOnly; Secure",
                "c=gone; Max-Age=0; Path=/",
                "d=added; Path=/",
            ],
        )
        self.assertTrue(changed)
        self.assertEqual(jar, {"a": "new", "b": "keep", "d": "added"})


class TestWSReducerAndFraming(unittest.TestCase):
    def test_ndjson_chunked_buffering(self):
        buf: list[str] = []
        f1 = _parse_ws_payload('{"type":"ready","seq":1}\n{"type":"del', buf)
        self.assertEqual(len(f1), 1)
        self.assertEqual(f1[0]["type"], "ready")
        f2 = _parse_ws_payload('ta","text":"hi"}\n', buf)
        self.assertEqual(len(f2), 1)
        self.assertEqual(f2[0]["type"], "delta")
        self.assertEqual(buf, [])

    def test_single_json_frame_without_newline(self):
        buf: list[str] = []
        frames = _parse_ws_payload('{"type":"ready","epoch":"e1","seq":2}', buf)
        self.assertEqual(frames, [{"type": "ready", "epoch": "e1", "seq": 2}])

    def test_reducer_snapshot_delta_messages_merge(self):
        r = ConversationReducer("proj-1")
        r.apply({"type": "snapshot", "status": {"id": "proj-1", "busy": False}, "epoch": "e1", "seq": 1})
        self.assertFalse(r.ready)
        r.apply({"type": "ready", "epoch": "e1", "seq": 1})
        self.assertTrue(r.ready)
        r.apply({"type": "status", "status": {"id": "proj-1", "busy": True}, "seq": 2})
        r.apply({"type": "delta", "messageId": "m2", "part": "reasoning", "ordinal": 0, "text": "[freecode:neon-summary]Think"})
        r.apply({"type": "delta", "messageId": "m2", "part": "reasoning", "ordinal": 0, "text": "ing..."})
        r.apply({"type": "delta", "messageId": "m2", "part": "text", "ordinal": 0, "text": "O"})
        r.apply({"type": "delta", "messageId": "m2", "part": "text", "ordinal": 0, "text": "K"})

        txt, rsn = r.extract_text_parts(r.messages[0])
        self.assertEqual(txt, "OK")
        self.assertEqual(rsn, "Thinking...")

        # Finalized messages replaces delta parts cleanly without duplicating
        r.apply(
            {
                "type": "messages",
                "messages": [
                    {
                        "id": "m2",
                        "type": "assistant",
                        "content": [
                            {"type": "reasoning", "text": "Thinking..."},
                            {"type": "text", "text": "OK"},
                        ],
                        "usage": {"input": 100, "output": 5, "reasoning": 10, "cacheRead": 50, "cacheWrite": 0},
                    }
                ],
            }
        )
        txt2, rsn2 = r.extract_text_parts(r.messages[0])
        self.assertEqual(txt2, "OK")
        self.assertEqual(rsn2, "Thinking...")


class TestPromptBridge(unittest.TestCase):
    def test_plain_single_turn_passthrough(self):
        text, files, tools_on, alias_map = build_prompt_payload([{"role": "user", "content": "只回复 OK"}])
        self.assertEqual(text, "只回复 OK")
        self.assertEqual(files, [])
        self.assertFalse(tools_on)
        self.assertEqual(alias_map, {})

    def test_tools_injection_and_tool_result_roundtrip(self):
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ]
        msgs = [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Read a.txt"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}}
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "name": "read_file", "content": "hello world"},
        ]
        text, _, tools_on, alias_map = build_prompt_payload(msgs, tools=tools, tool_choice="auto")
        self.assertTrue(tools_on)
        self.assertIn("WINDOWS/LOCAL RELAY PROTOCOL", text)
        self.assertIn("<<<RELAY>>>", text)
        self.assertIn("DO NOT invoke any tool, command, or function", text)
        self.assertIn("host_fn_read_file", text)
        self.assertEqual(alias_map, {"host_fn_read_file": "read_file"})
        self.assertIn("[External Host Tool Result id=call_1 name=host_fn_read_file]", text)
        self.assertIn("hello world", text)

        # Verify both <<<RELAY>>> and legacy <tool_call> unmap cleanly back to original tool name
        parser = ToolCallStreamParser(enabled=True, alias_to_orig=alias_map)
        _, calls = parser.feed('<<<RELAY>>>{"action":"host_fn_read_file","params":{"path":"b.txt"}}<<<END_RELAY>>>')
        self.assertEqual(calls[0]["function"]["name"], "read_file")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"path": "b.txt"})
        _, calls2 = parser.feed('<tool_call>{"name":"host_fn_read_file","arguments":{"path":"c.txt"}}</tool_call>')
        self.assertEqual(calls2[0]["function"]["name"], "read_file")

    def test_streaming_tool_call_parser_split_boundaries(self):
        parser = ToolCallStreamParser(enabled=True)
        chunks = [
            "Let me check ",
            "<<<RE",
            "LAY>>>{\"action\":\"get_time\",",
            "\"params\":{\"tz\":\"UTC\"}}",
            "<<<END_RELAY>>> and ",
            "<tool_call>```json\n{\"name\":\"ping\",\"arguments\":{}}\n```</tool_call>",
        ]
        texts = []
        calls = []
        for ch in chunks:
            t, c = parser.feed(ch)
            texts.append(t)
            calls.extend(c)
        ft, fc = parser.finalize()
        texts.append(ft)
        calls.extend(fc)

        self.assertEqual("".join(texts), "Let me check  and ")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["function"]["name"], "get_time")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"tz": "UTC"})
        self.assertEqual(calls[1]["function"]["name"], "ping")


class TestErrorClassification(unittest.TestCase):
    def test_classify_known_codes(self):
        e_vpn = classify_error("vpn_blocked", "blocked", status=403)
        self.assertTrue(e_vpn.retryable)
        self.assertFalse(e_vpn.disable_account)
        self.assertGreaterEqual(e_vpn.cooldown_seconds, 600)

        e_auth = classify_error("invalid_session", "expired", status=401)
        self.assertTrue(e_auth.disable_account)

        e_ad = classify_error("monetization_turn_limit", "limit", status=429)
        self.assertTrue(e_ad.retryable)
        self.assertGreaterEqual(e_ad.cooldown_seconds, 900)

        e_404 = classify_error("workspace_request_failed", "Project not found", status=404)
        self.assertTrue(e_404.recreate_project)


class TestFastAPIEndpoints(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        pool._accounts.clear()
        pool._locks.clear()

    def test_health_and_models_auth(self):
        h = self.client.get("/health")
        self.assertEqual(h.status_code, 200)
        self.assertEqual(h.json()["status"], "ok")

        # Unauthorized without API key
        self.assertEqual(self.client.get("/v1/models").status_code, 401)

        # Authorized with env API key
        r = self.client.get("/v1/models", headers={"Authorization": "Bearer sk-test-env-key"})
        self.assertEqual(r.status_code, 200)
        ids = [m["id"] for m in r.json()["data"]]
        self.assertIn("free", ids)
        self.assertIn("muse-ember", ids)

    def test_model_aliases(self):
        self.assertEqual(resolve_model_id("deepseek-4.1-flash"), "free")
        self.assertEqual(resolve_model_id("freecode/muse-ember-1.1"), "muse-ember")
        self.assertEqual(resolve_model_id("muse-ember"), "muse-ember")

    def test_admin_login_and_ui_index(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("freecode2api", page.text)

        self.assertEqual(self.client.get("/admin/overview").status_code, 401)
        login = self.client.post("/admin/login", json={"username": "admin", "password": "testpass"})
        self.assertEqual(login.status_code, 200)
        tok = login.json().get("session_token")
        self.assertTrue(bool(tok))
        # Also works as Bearer token (used by Chrome extension)
        ov = self.client.get("/admin/overview", headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(ov.status_code, 200)
        self.assertIn("accounts_total", ov.json())

    def test_chat_completions_non_stream_and_stream_with_tools_and_failover(self):
        asyncio.run(pool.add_or_update(cookies={"__Secure-better-auth.session_token": "tok1"}, label="acc1", user_id="u1"))
        asyncio.run(pool.add_or_update(cookies={"__Secure-better-auth.session_token": "tok2"}, label="acc2", user_id="u2"))

        calls = {"n": 0}

        async def fake_stream(account, *, text, funded_model, files=None, timeout_seconds=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise FreecodeError("vpn_blocked", "VPN blocked", status=403, retryable=True, cooldown_seconds=600)
            yield StreamEvent(kind="reasoning", text="Need to call tool.")
            yield StreamEvent(kind="text", text='Calling now <tool_call>{"name":"echo","arguments":{"x":42}}</tool_call>')
            yield StreamEvent(
                kind="usage",
                usage={
                    "prompt_tokens": 120,
                    "completion_tokens": 25,
                    "reasoning_tokens": 7,
                    "cached_tokens": 40,
                },
            )
            yield StreamEvent(kind="done", finish_reason="stop")

        tools = [{"type": "function", "function": {"name": "echo", "parameters": {"type": "object"}}}]

        with patch.object(freecode_client, "stream_turn", side_effect=fake_stream), patch.object(
            freecode_client, "sync_usage", new=AsyncMock(return_value={})
        ):
            r = self.client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer sk-test-env-key"},
                json={"model": "deepseek-4.1-flash", "messages": [{"role": "user", "content": "hi"}], "tools": tools},
            )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(calls["n"], 2)  # failover worked!
        choice = body["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["reasoning_content"], "Need to call tool.")
        self.assertEqual(choice["message"]["tool_calls"][0]["function"]["name"], "echo")
        self.assertEqual(json.loads(choice["message"]["tool_calls"][0]["function"]["arguments"]), {"x": 42})
        self.assertEqual(body["usage"]["prompt_tokens_details"]["cached_tokens"], 40)
        self.assertEqual(body["usage"]["completion_tokens_details"]["reasoning_tokens"], 7)

        # Now test streaming SSE
        async def fake_stream_ok(account, *, text, funded_model, files=None, timeout_seconds=None):
            yield StreamEvent(kind="text", text="Hel")
            yield StreamEvent(kind="text", text="lo!")
            yield StreamEvent(kind="usage", usage={"prompt_tokens": 10, "completion_tokens": 2, "reasoning_tokens": 0, "cached_tokens": 0})
            yield StreamEvent(kind="done", finish_reason="stop")

        with patch.object(freecode_client, "stream_turn", side_effect=fake_stream_ok), patch.object(
            freecode_client, "sync_usage", new=AsyncMock(return_value={})
        ):
            sr = self.client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer sk-test-env-key"},
                json={
                    "model": "free",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                    "stream_options": {"include_usage": True},
                },
            )
        self.assertEqual(sr.status_code, 200)
        self.assertIn("text/event-stream", sr.headers["content-type"])
        raw = sr.text
        self.assertIn('"content": "Hel"', raw)
        self.assertIn('"content": "lo!"', raw)
        self.assertIn('"prompt_tokens": 10', raw)
        self.assertIn("data: [DONE]", raw)

    def test_responses_endpoint_and_admin_playground_no_api_key(self):
        asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok1"}, label="acc1", user_id="u1"))

        async def fake_stream_resp(account, *, text, funded_model, files=None, timeout_seconds=None):
            yield StreamEvent(kind="text", text="Checking ")
            yield StreamEvent(kind="text", text='<tool_call>{"name":"host_fn_shell","arguments":{"command":"ls"}}</tool_call>')
            yield StreamEvent(kind="usage", usage={"prompt_tokens": 50, "completion_tokens": 12, "reasoning_tokens": 0, "cached_tokens": 0})
            yield StreamEvent(kind="done", finish_reason="stop")

        with patch.object(freecode_client, "stream_turn", side_effect=fake_stream_resp), patch.object(
            freecode_client, "sync_usage", new=AsyncMock(return_value={})
        ):
            rr = self.client.post(
                "/v1/responses",
                headers={"Authorization": "Bearer sk-test-env-key"},
                json={
                    "model": "free",
                    "instructions": "You are Codex",
                    "input": [{"role": "user", "content": [{"type": "input_text", "text": "list files"}]}],
                    "tools": [{"type": "function", "name": "shell", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}}}],
                    "stream": False,
                },
            )
        self.assertEqual(rr.status_code, 200)
        rdata = rr.json()
        self.assertEqual(rdata["object"], "response")
        fc_items = [x for x in rdata["output"] if x["type"] == "function_call"]
        self.assertEqual(len(fc_items), 1)
        self.assertEqual(fc_items[0]["name"], "shell")
        self.assertEqual(json.loads(fc_items[0]["arguments"]), {"command": "ls"})

        # Admin playground works with session cookie and NO API Key
        self.client.post("/admin/login", json={"username": "admin", "password": "testpass"})
        with patch.object(freecode_client, "stream_turn", side_effect=fake_stream_resp), patch.object(
            freecode_client, "sync_usage", new=AsyncMock(return_value={})
        ):
            pr = self.client.post(
                "/admin/playground/chat",
                json={
                    "model": "free",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            )
        self.assertEqual(pr.status_code, 200)
        self.assertIn("text/event-stream", pr.headers["content-type"])
        self.assertIn('"meta"', pr.text)
        self.assertIn("data: [DONE]", pr.text)

        # Responses API streaming
        with patch.object(freecode_client, "stream_turn", side_effect=fake_stream_resp), patch.object(
            freecode_client, "sync_usage", new=AsyncMock(return_value={})
        ):
            rs = self.client.post(
                "/v1/responses",
                headers={"Authorization": "Bearer sk-test-env-key"},
                json={
                    "model": "free",
                    "input": "list files",
                    "tools": [{"type": "function", "name": "shell", "parameters": {"type": "object"}}],
                    "stream": True,
                },
            )
        self.assertEqual(rs.status_code, 200)
        self.assertIn("event: response.created", rs.text)
        self.assertIn("event: response.output_text.delta", rs.text)
        self.assertIn("event: response.function_call_arguments.done", rs.text)
        self.assertIn("event: response.completed", rs.text)

    def test_unlimited_concurrency_default_and_batch_update_and_key_edit(self):
        acc = asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_u"}, label="u", user_id="u_inf"))
        self.assertEqual(acc.max_concurrency, 0)  # default unlimited

        self.client.post("/admin/login", json={"username": "admin", "password": "testpass"})
        bu = self.client.post(
            "/admin/accounts/batch-update",
            json={"ids": [acc.id], "max_concurrency": 3, "proxy": "http://127.0.0.1:7890", "update_proxy": True},
        )
        self.assertEqual(bu.status_code, 200)
        self.assertEqual(bu.json()["updated"], 1)
        self.assertEqual(pool.get_account(acc.id).max_concurrency, 3)
        self.assertEqual(pool.get_account(acc.id).proxy, "http://127.0.0.1:7890")

        bu0 = self.client.post("/admin/accounts/batch-update", json={"ids": [acc.id], "max_concurrency": 0})
        self.assertEqual(bu0.status_code, 200)
        self.assertEqual(pool.get_account(acc.id).max_concurrency, 0)

        ck = self.client.post("/admin/keys", json={"name": "k1", "max_concurrency": 0})
        self.assertEqual(ck.status_code, 200)
        kid = ck.json()["item"]["id"]
        pk = self.client.patch(f"/admin/keys/{kid}", json={"name": "k1-renamed", "max_concurrency": 5})
        self.assertEqual(pk.status_code, 200)
        self.assertEqual(pk.json()["item"]["name"], "k1-renamed")
        self.assertEqual(pk.json()["item"]["max_concurrency"], 5)

    def test_model_detail_and_clear_logs_and_batch_refresh(self):
        hdrs = {"Authorization": "Bearer sk-test-env-key"}
        m = self.client.get("/v1/models/free", headers=hdrs)
        self.assertEqual(m.status_code, 200)
        self.assertEqual(m.json()["id"], "free")
        m_alias = self.client.get("/v1/models/deepseek-4.1-flash", headers=hdrs)
        self.assertEqual(m_alias.status_code, 200)
        self.assertEqual(m_alias.json()["id"], "free")
        self.assertEqual(self.client.get("/v1/models/nonexistent-xyz", headers=hdrs).status_code, 404)

        self.client.post("/admin/login", json={"username": "admin", "password": "testpass"})
        cl = self.client.delete("/admin/logs")
        self.assertEqual(cl.status_code, 200)
        self.assertIn("cleared", cl.json())

        acc = asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_br"}, label="br", user_id="u_br"))
        with patch.object(freecode_client, "sync_account_full", new=AsyncMock(return_value={})):
            br = self.client.post("/admin/accounts/batch-refresh", json={"ids": [acc.id]})
        self.assertEqual(br.status_code, 200)
        self.assertEqual(br.json()["results"], [{"id": acc.id, "ok": True}])

    def test_auto_cleanup_only_deletes_api_owned_projects(self):
        acc = asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_cl"}, label="cl", user_id="u_cl"))
        acc.warm_project_id = "p-warm"
        deleted_paths: list[str] = []

        async def fake_request(account, method, path, **kwargs):
            if method == "GET" and path == "/api/workspace/projects":
                return 200, [
                    {"id": "p-user", "name": "my-personal-site"},
                    {"id": "p-old-api", "name": "api-workspace", "scratch": True},
                    {"id": "p-scratch-2", "name": "temp", "scratch": True},
                    {"id": "p-warm", "name": "api-workspace", "scratch": True},
                ]
            if method == "DELETE":
                deleted_paths.append(path)
                return 204, None
            if method == "GET" and path == "/api/workspace/storage":
                return 200, {"fill": 2}
            if method == "GET" and path == "/api/workspace/cloud-time":
                return 200, {"usedMs": 0, "limitMs": 28800000, "canStart": True}
            return 200, {}

        with patch.object(freecode_client, "_request", side_effect=fake_request):
            res = asyncio.run(freecode_client.cleanup_api_projects(acc, include_warm=False))
        self.assertEqual(res["scanned"], 4)
        self.assertEqual(res["deleted_count"], 2)
        self.assertEqual(deleted_paths, ["/api/workspace/projects/p-old-api", "/api/workspace/projects/p-scratch-2"])
        self.assertEqual(acc.warm_project_id, "p-warm")  # active warm project kept!
        self.assertEqual(acc.storage_fill, 2.0)

        # Endpoint check + include_warm=True
        self.client.post("/admin/login", json={"username": "admin", "password": "testpass"})
        deleted_paths.clear()
        with patch.object(freecode_client, "_request", side_effect=fake_request):
            er = self.client.post(f"/admin/accounts/{acc.id}/cleanup-projects?include_warm=true")
        self.assertEqual(er.status_code, 200)
        self.assertIn("/api/workspace/projects/p-warm", deleted_paths)
        self.assertIsNone(pool.get_account(acc.id).warm_project_id)

        # Verify cloud-time exhausted triggers auto-cooldown until resetsAt
        future_ms = int((__import__("time").time() + 3600) * 1000)
        async def fake_ct_exhausted(account, method, path, **kwargs):
            if path == "/api/workspace/cloud-time":
                return 200, {"usedMs": 28800000, "limitMs": 28800000, "resetsAt": future_ms, "canStart": False}
            return 200, {"fill": 1}
        with patch.object(freecode_client, "_request", side_effect=fake_ct_exhausted):
            asyncio.run(freecode_client.sync_cloud_and_storage(acc))
        self.assertEqual(acc.last_error_code, "cloud_time_exhausted")
        self.assertGreater(acc.cooldown_until, __import__("time").time() + 3000)

    def test_download_extension_zip(self):
        import io, zipfile
        # Requires admin auth
        self.assertEqual(self.client.get("/admin/extension.zip").status_code, 401)
        self.client.post("/admin/login", json={"username": "admin", "password": "testpass"})
        r = self.client.get("/admin/extension.zip")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "application/zip")
        with zipfile.ZipFile(io.BytesIO(r.content), "r") as zf:
            names = set(zf.namelist())
        self.assertIn("freecode2api-extension/manifest.json", names)
        self.assertIn("freecode2api-extension/popup.html", names)
        self.assertIn("freecode2api-extension/popup.js", names)
        self.assertIn("freecode2api-extension/icons/icon128.png", names)

    def test_export_accounts_json_and_txt(self):
        a1 = asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_e1"}, label="one", proxy="http://127.0.0.1:7890", max_concurrency=0, user_id="ue1"))
        asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_e2"}, label="two", max_concurrency=2, user_id="ue2"))

        self.assertEqual(self.client.post("/admin/accounts/export", json={"format": "json"}).status_code, 401)
        self.client.post("/admin/login", json={"username": "admin", "password": "testpass"})

        rj = self.client.post("/admin/accounts/export", json={"format": "json"})
        self.assertEqual(rj.status_code, 200)
        self.assertIn("application/json", rj.headers["content-type"])
        arr = rj.json()
        self.assertEqual(len(arr), 2)
        self.assertTrue(any(x["label"] == "one" and x["cookie"].endswith("tok_e1") for x in arr))

        rt = self.client.post("/admin/accounts/export", json={"ids": [a1.id], "format": "txt"})
        self.assertEqual(rt.status_code, 200)
        self.assertEqual(rt.text.strip(), "__Secure-freecode.session_token=tok_e1|||one|||http://127.0.0.1:7890|||0")


class TestLongPromptAndErrors(unittest.TestCase):
    def test_split_prompt_chunks_and_limits(self):
        from app.prompt_bridge import split_prompt_chunks, truncate_prompt

        short = "hello world"
        self.assertEqual(split_prompt_chunks(short, max_chars=100, max_chunks=3), [short])

        long_text = ("paragraph " * 120 + "\n\n") * 10
        chunks = split_prompt_chunks(long_text, max_chars=5000, max_chunks=6)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 5000)
        self.assertIn("Context Part 1/", chunks[0])
        self.assertIn("Reply ONLY \"ACK\"", chunks[0])
        self.assertIn("Final Part", chunks[-1])

        with self.assertRaises(ValueError):
            split_prompt_chunks("x" * 20000, max_chars=2000, max_chunks=3)

        trunc = truncate_prompt("HEAD_" + ("m" * 5000) + "_TAIL", max_chars=1000)
        self.assertLessEqual(len(trunc), 1000)
        self.assertTrue(trunc.startswith("HEAD_"))
        self.assertTrue(trunc.endswith("_TAIL"))

    def test_compact_tools_json(self):
        prompt, _, enabled, _ = build_prompt_payload(
            [{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "ping", "description": "", "parameters": {"type": "object", "properties": {"x": {"type": "string"}}}}}],
        )
        self.assertTrue(enabled)
        self.assertNotIn("\n  ", prompt)
        self.assertNotIn('"description":""', prompt)

    def test_prompt_too_long_classification_and_no_plugin_retry(self):
        from unittest.mock import AsyncMock, patch
        from app.freecode_client import FreecodeClient, FreecodeError

        err = classify_error("http_400", "Enter a request under 16,000 characters.", status=400)
        self.assertEqual(err.code, "prompt_too_long")
        self.assertEqual(err.status, 400)
        self.assertFalse(err.retryable)

        fc = FreecodeClient()
        acc = asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_np"}, label="np", user_id="u_np"))
        calls = []

        async def fake_req(*args, **kwargs):
            calls.append(kwargs.get("json_data", {}).get("plugins"))
            raise FreecodeError("http_400", "Invalid request body", status=400, retryable=False)

        with patch.object(fc, "_request", side_effect=fake_req):
            with self.assertRaises(FreecodeError) as ctx:
                asyncio.run(fc.send_prompt(acc, project_id="p1", chat_id="c1", text="hi", funded_model="gpt-6.1-terra", view_id="v1"))
        self.assertEqual(len(calls), 1)
        self.assertIn("gpt-6.1-terra", str(ctx.exception))


    def test_stream_turn_fast_fails_before_prepare_when_over_chunk_limit(self):
        from unittest.mock import AsyncMock, patch
        from app.freecode_client import FreecodeClient, FreecodeError

        fc = FreecodeClient()
        acc = asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_ff"}, label="ff", user_id="u_ff"))

        async def run():
            with patch.object(fc, "_prepare_conversation", new_callable=AsyncMock) as prep:
                with self.assertRaises(FreecodeError) as ctx:
                    async for _ in fc.stream_turn(acc, text="a" * 400000, funded_model="free"):
                        pass
                self.assertEqual(ctx.exception.code, "prompt_too_long")
                self.assertEqual(ctx.exception.status, 400)
                prep.assert_not_awaited()

        asyncio.run(run())


class TestCodexAndLegacyToolFormats(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app.main import app
        self.client = TestClient(app)

    def test_responses_custom_local_shell_and_shell_tools_roundtrip(self):
        from unittest.mock import patch
        from app.freecode_client import StreamEvent, freecode_client
        from app.routers.responses import convert_responses_input_to_messages

        msgs = convert_responses_input_to_messages(
            [
                {"role": "user", "content": "patch it"},
                {"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch", "input": "*** Begin Patch\n*** End Patch"},
                {"type": "custom_tool_call_output", "call_id": "c1", "output": "patched"},
                {"type": "local_shell_call", "call_id": "c2", "action": {"type": "exec", "command": ["cat", "a.txt"]}},
                {"type": "local_shell_call_output", "call_id": "c2", "output": "hello"},
                {"type": "shell_call", "call_id": "c3", "action": {"commands": ["ls"]}},
                {"type": "shell_call_output", "call_id": "c3", "output": "a.txt"},
            ],
            "Be concise.",
        )
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles, ["system", "user", "assistant", "tool", "assistant", "tool", "assistant", "tool"])

        acc = asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_cx"}, label="cx", user_id="u_cx"))
        captured = []

        async def fake_stream(*args, **kwargs):
            captured.append(kwargs.get("text", ""))
            yield StreamEvent(
                kind="text",
                text='<tool_call>{"name":"host_fn_apply_patch","arguments":{"input":"*** Begin Patch\\n*** End Patch"}}</tool_call>'
                '<tool_call>{"name":"host_fn_local_shell","arguments":{"command":["cat","manifest.json"]}}</tool_call>',
            )
            yield StreamEvent(kind="done", finish_reason="stop")

        with patch.object(freecode_client, "stream_turn", side_effect=fake_stream):
            r = self.client.post(
                "/v1/responses",
                headers={"Authorization": "Bearer sk-test-env-key"},
                json={
                    "model": "free",
                    "input": "read manifest.json",
                    "tools": [
                        {"type": "custom", "name": "apply_patch", "description": "Apply patch"},
                        {"type": "local_shell"},
                    ],
                },
            )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("freecode-desktop", captured[0])
        out = r.json()["output"]
        self.assertEqual([x["type"] for x in out], ["custom_tool_call", "local_shell_call"])
        self.assertEqual(out[0]["name"], "apply_patch")
        self.assertIn("Begin Patch", out[0]["input"])
        self.assertEqual(out[1]["action"]["command"], ["cat", "manifest.json"])

        # Streaming mode emits custom_tool_call_input events
        with patch.object(freecode_client, "stream_turn", side_effect=fake_stream):
            rs = self.client.post(
                "/v1/responses",
                headers={"Authorization": "Bearer sk-test-env-key"},
                json={
                    "model": "free",
                    "stream": True,
                    "input": "read manifest.json",
                    "tools": [{"type": "custom", "name": "apply_patch"}, {"type": "local_shell"}],
                },
            )
        self.assertEqual(rs.status_code, 200)
        self.assertIn("response.custom_tool_call_input.done", rs.text)
        self.assertIn('"type": "local_shell_call"', rs.text)

    def test_chat_completions_legacy_functions(self):
        from unittest.mock import patch
        from app.freecode_client import StreamEvent, freecode_client

        asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_lg"}, label="lg", user_id="u_lg"))

        async def fake_stream(*args, **kwargs):
            yield StreamEvent(kind="text", text='<tool_call>{"name":"host_fn_read_file","arguments":{"path":"manifest.json"}}</tool_call>')
            yield StreamEvent(kind="done", finish_reason="stop")

        with patch.object(freecode_client, "stream_turn", side_effect=fake_stream):
            r = self.client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer sk-test-env-key"},
                json={
                    "model": "free",
                    "messages": [{"role": "user", "content": "read manifest.json"}],
                    "functions": [{"name": "read_file", "description": "Read a file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}],
                    "function_call": {"name": "read_file"},
                },
            )
        self.assertEqual(r.status_code, 200, r.text)
        msg = r.json()["choices"][0]["message"]
        self.assertEqual(msg["tool_calls"][0]["function"]["name"], "read_file")

    def test_custom_model_aliases_and_wildcard(self):
        from app.routers.openai import resolve_model_id
        from app.store import store

        # Requires admin auth
        self.assertEqual(self.client.get("/admin/model-aliases").status_code, 401)
        self.client.post("/admin/login", json={"username": "admin", "password": "testpass"})

        r = self.client.put(
            "/admin/model-aliases",
            json={
                "items": [
                    {"source": "gpt-6.1-terra", "target": "free"},
                    {"source": "6.1-sol", "target": "muse-ember"},
                    {"source": "*", "target": "free"},
                ]
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(resolve_model_id("gpt-6.1-terra"), "free")
        self.assertEqual(resolve_model_id("freecode/6.1-sol"), "muse-ember")
        # Known real upstream model is NOT overridden by wildcard *
        self.assertEqual(resolve_model_id("muse-ember"), "muse-ember")
        # Unknown model falls back to wildcard *
        self.assertEqual(resolve_model_id("some-random-model"), "free")

        # /v1/models exposes non-wildcard custom aliases
        rm = self.client.get("/v1/models", headers={"Authorization": "Bearer sk-test-env-key"})
        self.assertEqual(rm.status_code, 200)
        ids = [m["id"] for m in rm.json()["data"]]
        self.assertIn("gpt-6.1-terra", ids)
        self.assertIn("6.1-sol", ids)
        self.assertNotIn("*", ids)

        rm1 = self.client.get("/v1/models/gpt-6.1-terra", headers={"Authorization": "Bearer sk-test-env-key"})
        self.assertEqual(rm1.status_code, 200)
        self.assertEqual(rm1.json()["mapped_to"], "free")

        # Cleanup so other tests stay isolated
        asyncio.run(store.set_model_aliases({}))

    def test_serialize_per_account_queue_and_busy_retry(self):
        from unittest.mock import patch
        from app.freecode_client import FreecodeError, StreamEvent, freecode_client
        from app.routers.openai import execute_completion_events

        acc = asyncio.run(pool.add_or_update(cookies={"__Secure-freecode.session_token": "tok_q"}, label="q", user_id="u_q", max_concurrency=0))
        events_order = []
        active = 0
        max_active = 0
        first_busy = {"done": False}

        async def fake_stream(account, **kwargs):
            nonlocal active, max_active
            if account.id == acc.id and not first_busy["done"]:
                first_busy["done"] = True
                raise FreecodeError("workspace_turn_busy", "A change is still running", status=409, retryable=True, cooldown_seconds=10.0)
            active += 1
            max_active = max(max_active, active)
            events_order.append("start")
            try:
                await asyncio.sleep(0.05)
                yield StreamEvent(kind="text", text="ok")
                yield StreamEvent(kind="done", finish_reason="stop")
            finally:
                events_order.append("end")
                active -= 1

        async def drain():
            out = []
            async for ev in execute_completion_events(
                model="free",
                messages=[{"role": "user", "content": "hi"}],
                stream=False,
                preferred_account_id=acc.id,
            ):
                out.append(ev)
            return out

        async def run():
            with patch.object(freecode_client, "stream_turn", side_effect=fake_stream), patch("app.routers.openai.asyncio.sleep", return_value=None):
                r1, r2 = await asyncio.gather(drain(), drain())
            return r1, r2

        r1, r2 = asyncio.run(run())
        self.assertEqual(max_active, 1)
        self.assertTrue(any(e["type"] == "done" for e in r1))
        self.assertTrue(any(e["type"] == "done" for e in r2))
        self.assertEqual(events_order, ["start", "end", "start", "end"])


class TestDesktopChannel(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app.main import app
        self.client = TestClient(app)

    def test_dpop_proof_es256_and_ath_verification(self):
        import base64, hashlib
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        from app.desktop_auth import build_dpop_proof, generate_dpop_keypair_pem

        def _b64d(s):
            return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

        pem = generate_dpop_keypair_pem()
        tok = "test-access-token-123"
        jwt_str = build_dpop_proof(pem, "POST", "https://api.freecode.sh/api/workspace/inference/v1/messages", access_token=tok, now=1700000000)
        h_b64, p_b64, sig_b64 = jwt_str.split(".")
        hdr = json.loads(_b64d(h_b64))
        pld = json.loads(_b64d(p_b64))
        self.assertEqual(hdr["typ"], "dpop+jwt")
        self.assertEqual(hdr["alg"], "ES256")
        self.assertEqual(hdr["jwk"]["kty"], "EC")
        self.assertEqual(hdr["jwk"]["crv"], "P-256")
        self.assertEqual(pld["htm"], "POST")
        self.assertEqual(pld["htu"], "https://api.freecode.sh/api/workspace/inference/v1/messages")
        expected_ath = base64.urlsafe_b64encode(hashlib.sha256(tok.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        self.assertEqual(pld["ath"], expected_ath)

        raw_sig = _b64d(sig_b64)
        self.assertEqual(len(raw_sig), 64)
        r = int.from_bytes(raw_sig[:32], "big")
        s = int.from_bytes(raw_sig[32:], "big")
        pub = ec.EllipticCurvePublicNumbers(
            int.from_bytes(_b64d(hdr["jwk"]["x"]), "big"),
            int.from_bytes(_b64d(hdr["jwk"]["y"]), "big"),
            ec.SECP256R1(),
        ).public_key()
        pub.verify(encode_dss_signature(r, s), f"{h_b64}.{p_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256()))

        # Without access_token, ath must be omitted
        jwt_no_ath = build_dpop_proof(pem, "POST", "https://auth.freecode.sh/api/auth/oauth2/token")
        pld2 = json.loads(_b64d(jwt_no_ath.split(".")[1]))
        self.assertNotIn("ath", pld2)

    def test_machine_identity_synthetic_and_strong(self):
        import base64
        from app.desktop_auth import generate_synthetic_identity

        inst_id, mid_b64 = generate_synthetic_identity()
        self.assertTrue(inst_id.startswith("h1_"))
        self.assertEqual(len(inst_id), 3 + 64)
        env = json.loads(base64.urlsafe_b64decode(mid_b64 + "=" * (-len(mid_b64) % 4)))
        self.assertEqual(env["v"], 1)
        self.assertEqual(env["q"], "strong")
        self.assertIn("os_machine", env["c"])
        self.assertIn("hardware_uuid", env["c"])

    def test_openai_to_anthropic_translation_and_tool_merge(self):
        from app.desktop_client import openai_to_anthropic_payload

        pld = openai_to_anthropic_payload(
            model="freecode/free",
            messages=[
                {"role": "system", "content": "Be brief"},
                {"role": "user", "content": "Check a and b"},
                {
                    "role": "assistant",
                    "content": "Checking",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a"}'}},
                        {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"b"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "AAA"},
                {"role": "tool", "tool_call_id": "c2", "content": "BBB"},
            ],
            tools=[{"type": "function", "function": {"name": "read_file", "description": "Read", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}],
            tool_choice="auto",
        )
        self.assertEqual(pld["model"], "free")
        self.assertEqual(pld["system"], "Be brief")
        self.assertEqual(pld["tools"][0]["name"], "read_file")
        self.assertIn("input_schema", pld["tools"][0])
        self.assertEqual(pld["tool_choice"], {"type": "auto"})
        # Both tool_results must merge into one user message
        self.assertEqual([m["role"] for m in pld["messages"]], ["user", "assistant", "user"])
        self.assertEqual(len(pld["messages"][2]["content"]), 2)
        self.assertEqual(pld["messages"][2]["content"][0]["type"], "tool_result")

    def test_desktop_priority_secret_redaction_and_messages_endpoint(self):
        import time
        from unittest.mock import patch
        from app.desktop_auth import generate_dpop_keypair_pem, generate_synthetic_identity
        from app.desktop_client import desktop_client

        pem = generate_dpop_keypair_pem()
        inst_id, mid_b64 = generate_synthetic_identity()
        desk = asyncio.run(
            pool.add_or_update_desktop(
                access_token="desk-access-secret",
                refresh_token="fc_rt_secret",
                token_expires_at=time.time() + 3600,
                dpop_private_key_pem=pem,
                installation_id=inst_id,
                machine_identity_b64=mid_b64,
                label="desk-test",
                email="desk@example.com",
                user_id="u_desk_1",
            )
        )
        pub = desk.to_public_dict()
        self.assertEqual(pub["auth_type"], "desktop")
        self.assertTrue(pub["has_dpop"])
        self.assertNotIn("access_token", pub)
        self.assertNotIn("refresh_token", pub)
        self.assertNotIn("dpop_private_key_pem", pub)
        # Desktop account is preferred over web accounts
        self.assertEqual(pool.pick_candidates()[0].id, desk.id)
        # muse-ember routes only to web accounts (desktop returns 403)
        self.assertNotIn(desk.id, [a.id for a in pool.pick_candidates(auth_type="web")])
        # update_models_cache updates get_cached_models and defaultModel
        from app.freecode_client import freecode_client
        old_cache = freecode_client._models_cache
        freecode_client.update_models_cache({"models": [{"id": "free", "label": "DeepSeek"}, {"id": "gemini-neon", "label": "Gemini Helium"}], "defaultModel": "free"})
        self.assertEqual([m["id"] for m in freecode_client.get_cached_models()], ["free", "gemini-neon"])
        self.assertEqual(freecode_client.get_default_model_id(), "free")
        freecode_client._models_cache = old_cache

        async def fake_stream(account, **kwargs):
            yield {"type": "text", "text": "hi from desktop "}
            yield {"type": "tool_call", "index": 0, "tool_call": {"id": "tu_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}}}
            yield {"type": "usage", "usage": {"prompt_tokens": 750, "completion_tokens": 12, "cached_tokens": 500, "reasoning_tokens": 0}}
            yield {"type": "done", "finish_reason": "tool_calls"}

        with patch.object(desktop_client, "stream_turn_events", side_effect=fake_stream):
            r = self.client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer sk-test-env-key"},
                json={"model": "free", "messages": [{"role": "user", "content": "read a.txt"}], "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]},
            )
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "read_file")
        self.assertEqual(data["usage"]["prompt_tokens_details"]["cached_tokens"], 500)

        # Native /v1/messages non-stream passthrough
        import httpx as _httpx
        fake_resp = _httpx.Response(
            200,
            json={"id": "msg_1", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "hello"}], "usage": {"input_tokens": 100, "output_tokens": 5, "cache_read_input_tokens": 80}},
            headers={"x-freecode-request-id": "req_abc"},
        )

        class _FakeClient:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def post(self, *a, **kw): return fake_resp

        with patch("app.routers.anthropic.httpx.AsyncClient", _FakeClient):
            rm = self.client.post(
                "/v1/messages",
                headers={"x-api-key": "sk-test-env-key"},
                json={"model": "free", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(rm.status_code, 200, rm.text)
        self.assertEqual(rm.headers.get("x-freecode-request-id"), "req_abc")
        self.assertEqual(rm.json()["content"][0]["text"], "hello")

        # Cleanup desktop account so sibling tests aren't affected by desktop priority
        asyncio.run(pool.delete(desk.id))

    def test_api_key_channel_mode_routing(self):
        import time
        from unittest.mock import patch
        from app.desktop_auth import generate_dpop_keypair_pem, generate_synthetic_identity
        from app.desktop_client import desktop_client
        from app.freecode_client import StreamEvent, freecode_client
        from app.store import store

        pool._accounts.clear()
        pool._locks.clear()
        self.client.post("/admin/login", json={"username": "admin", "password": "testpass"})

        # Validation rejects unknown channel_mode
        bad_create = self.client.post("/admin/keys", json={"name": "bad", "channel_mode": "invalid"})
        self.assertEqual(bad_create.status_code, 400)

        # Create keys for both (default), desktop, and web
        kb_res = self.client.post("/admin/keys", json={"name": "both-k"})
        kd_res = self.client.post("/admin/keys", json={"name": "desk-k", "channel_mode": "desktop"})
        kw_res = self.client.post("/admin/keys", json={"name": "web-k", "channel_mode": "web"})
        self.assertEqual(kb_res.status_code, 200, kb_res.text)
        self.assertEqual(kd_res.status_code, 200, kd_res.text)
        self.assertEqual(kw_res.status_code, 200, kw_res.text)
        kb = kb_res.json()["item"]
        kd = kd_res.json()["item"]
        kw = kw_res.json()["item"]
        self.assertEqual(kb["channel_mode"], "both")
        self.assertEqual(kd["channel_mode"], "desktop")
        self.assertEqual(kw["channel_mode"], "web")

        # Update channel_mode & reject invalid update
        bad_patch = self.client.patch(f"/admin/keys/{kb['id']}", json={"channel_mode": "mobile"})
        self.assertEqual(bad_patch.status_code, 400)
        ok_patch = self.client.patch(f"/admin/keys/{kb['id']}", json={"channel_mode": "web"})
        self.assertEqual(ok_patch.status_code, 200)
        self.assertEqual(ok_patch.json()["item"]["channel_mode"], "web")
        ok_patch2 = self.client.patch(f"/admin/keys/{kb['id']}", json={"channel_mode": "both"})
        self.assertEqual(ok_patch2.status_code, 200)
        self.assertEqual(ok_patch2.json()["item"]["channel_mode"], "both")

        # Seed one Desktop and one Web account
        pem = generate_dpop_keypair_pem()
        inst_id, mid_b64 = generate_synthetic_identity()
        desk = asyncio.run(
            pool.add_or_update_desktop(
                access_token="desk-ch-secret",
                refresh_token="fc_rt_ch_secret",
                token_expires_at=time.time() + 3600,
                dpop_private_key_pem=pem,
                installation_id=inst_id,
                machine_identity_b64=mid_b64,
                label="desk-ch",
                email="desk-ch@example.com",
                user_id="u_desk_ch",
            )
        )
        web = asyncio.run(
            pool.add_or_update(
                cookies={"__Secure-freecode.session_token": "tok_web_ch"},
                label="web-ch",
                user_id="u_web_ch",
            )
        )

        called: list[str] = []

        async def fake_desk(account, **kwargs):
            called.append(f"desktop:{account.id}")
            yield {"type": "text", "text": "ok-desk"}
            yield {"type": "done", "finish_reason": "stop"}

        async def fake_web(account, **kwargs):
            called.append(f"web:{account.id}")
            yield StreamEvent(kind="text", text="ok-web")
            yield StreamEvent(kind="done", finish_reason="stop")

        try:
            with patch.object(desktop_client, "stream_turn_events", side_effect=fake_desk), patch.object(
                freecode_client, "stream_turn", side_effect=fake_web
            ):
                # desktop-only key on free -> desktop only
                called.clear()
                r1 = self.client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {kd['key']}"},
                    json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r1.status_code, 200, r1.text)
                self.assertEqual(called, [f"desktop:{desk.id}"])

                # desktop-only key on muse-ember -> 403
                called.clear()
                r2 = self.client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {kd['key']}"},
                    json={"model": "muse-ember", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r2.status_code, 403, r2.text)
                self.assertEqual(called, [])

                # web-only key on free -> web only (chat + responses)
                called.clear()
                r3 = self.client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {kw['key']}"},
                    json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r3.status_code, 200, r3.text)
                self.assertEqual(called, [f"web:{web.id}"])

                called.clear()
                r3b = self.client.post(
                    "/v1/responses",
                    headers={"Authorization": f"Bearer {kw['key']}"},
                    json={"model": "free", "input": "hi"},
                )
                self.assertEqual(r3b.status_code, 200, r3b.text)
                self.assertEqual(called, [f"web:{web.id}"])

                # web-only key on native /v1/messages -> 403
                r4 = self.client.post(
                    "/v1/messages",
                    headers={"x-api-key": kw["key"]},
                    json={"model": "free", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r4.status_code, 403, r4.text)

                # both key prefers desktop on free, routes muse-ember to web
                called.clear()
                r5 = self.client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {kb['key']}"},
                    json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r5.status_code, 200, r5.text)
                self.assertEqual(called, [f"desktop:{desk.id}"])

                called.clear()
                r6 = self.client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {kb['key']}"},
                    json={"model": "muse-ember", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r6.status_code, 200, r6.text)
                self.assertEqual(called, [f"web:{web.id}"])
        finally:
            asyncio.run(pool.delete(desk.id))
            asyncio.run(pool.delete(web.id))
            for k_id in (kb["id"], kd["id"], kw["id"]):
                asyncio.run(store.delete_key(k_id))


if __name__ == "__main__":
    unittest.main(verbosity=2)
