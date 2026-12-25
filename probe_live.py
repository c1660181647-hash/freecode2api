"""Interactive live smoke probe for freecode.sh REST + WebSocket protocol.

Usage (PowerShell):
  $env:FREECODE_COOKIE="__Secure-better-auth.session_token=..."
  python probe_live.py --model free --proxy ""
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from app.accounts import Account, parse_cookie_input
from app.config import settings
from app.freecode_client import FreecodeError, freecode_client


async def main() -> int:
    parser = argparse.ArgumentParser(description="Live probe for freecode2api upstream protocol")
    parser.add_argument("--model", default="free", help="fundedModel id (e.g. free, muse-ember)")
    parser.add_argument("--prompt", default="只回复 OK", help="Test prompt text")
    parser.add_argument("--proxy", default="", help="Optional HTTP/SOCKS5 proxy")
    parser.add_argument("--plugins", default=settings.plugins_mode, choices=["empty", "default"])
    parser.add_argument("--skip-chat", action="store_true", help="Only verify session/models/usage")
    args = parser.parse_args()

    raw_cookie = os.getenv("FREECODE_COOKIE", "").strip()
    if not raw_cookie:
        print("Set FREECODE_COOKIE env var first (Cookie header, cURL, or JSON array).", file=sys.stderr)
        return 2

    cookies = parse_cookie_input(raw_cookie)
    if not cookies:
        print("Failed to parse any cookies from FREECODE_COOKIE.", file=sys.stderr)
        return 2

    acc = Account(id="probe", cookies=cookies, proxy=(args.proxy.strip() or None))
    print(f"[1/4] Parsed cookie keys: {acc.masked_cookies_summary()}")

    try:
        sess = await freecode_client.get_session(acc)
        print(
            "[2/4] Session OK:",
            json.dumps(
                {
                    "user_id": (sess.get("user") or {}).get("id"),
                    "expiresAt": (sess.get("session") or {}).get("expiresAt"),
                    "updatedAt": (sess.get("session") or {}).get("updatedAt"),
                    "lastSeenAt": (sess.get("session") or {}).get("lastSeenAt"),
                },
                ensure_ascii=False,
            ),
        )
        models = await freecode_client.get_funded_models(acc, force=True)
        print("[3/4] Models:", json.dumps(models, ensure_ascii=False))
        usage = await freecode_client.sync_usage(acc)
        print("[4/4] Usage:", json.dumps((usage.get("usage") or {}).get("today"), ensure_ascii=False))

        if args.skip_chat:
            return 0

        print(f"\n--- Live WS Turn (model={args.model}, plugins={args.plugins}) ---")
        reply_parts: list[str] = []
        reason_parts: list[str] = []
        async for ev in freecode_client.stream_turn(
            acc,
            text=args.prompt,
            funded_model=args.model,
            timeout_seconds=90,
            plugins_mode=args.plugins,
        ):
            if ev.kind == "reasoning":
                reason_parts.append(ev.text)
            elif ev.kind == "text":
                reply_parts.append(ev.text)
                print(ev.text, end="", flush=True)
            elif ev.kind == "usage":
                print(f"\n[USAGE] {ev.usage}")
            elif ev.kind == "fallback":
                print(f"\n[FALLBACK] requested={ev.fallback_from}")
            elif ev.kind == "done":
                print(f"\n[DONE] finish_reason={ev.finish_reason} warm_project={acc.warm_project_id} warm_chat={acc.warm_chat_id}")
        if reason_parts:
            print(f"[REASONING LEN] {len(''.join(reason_parts))}")
        return 0
    except FreecodeError as exc:
        print(f"\n[FREECODE ERROR] code={exc.code} status={exc.status} msg={exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
