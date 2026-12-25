from __future__ import annotations

import os
import secrets
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _parse_bool(val: str | None, default: bool) -> bool:
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _load_or_create_session_secret(data_dir: str, env_secret: str) -> str:
    if env_secret:
        return env_secret
    os.makedirs(data_dir, exist_ok=True)
    secret_path = os.path.join(data_dir, ".session_secret")
    if os.path.exists(secret_path):
        try:
            existing = open(secret_path, "r", encoding="utf-8").read().strip()
            if len(existing) >= 32:
                return existing
        except OSError:
            pass
    generated = secrets.token_hex(32)
    try:
        tmp = f"{secret_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(generated)
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, secret_path)
    except OSError:
        pass
    return generated


@dataclass(frozen=True)
class Settings:
    admin_username: str
    admin_password: str
    admin_cookie_secure: bool
    session_secret: str
    api_key: str
    admin_key: str
    cors_origins: tuple[str, ...]
    data_dir: str
    freecode_origin: str
    freecode_auth_base: str
    freecode_api_base: str
    desktop_client_id: str
    desktop_client_version: str
    desktop_platform: str
    desktop_arch: str
    desktop_timezone: str
    plugins_mode: str
    use_scratch_project: bool
    reset_chat_per_request: bool
    keepalive_interval_seconds: int
    generation_timeout_seconds: int
    max_account_retries: int
    default_proxy: str
    session_warn_hours: int
    auto_clean_storage_percent: int
    max_prompt_chars: int
    long_prompt_mode: str
    max_prompt_chunks: int
    serialize_per_account: bool
    queue_wait_seconds: int
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/147.0.0.0 Safari/537.36"
    )

    @property
    def ws_auth_base(self) -> str:
        if self.freecode_auth_base.startswith("https://"):
            return "wss://" + self.freecode_auth_base[len("https://") :]
        if self.freecode_auth_base.startswith("http://"):
            return "ws://" + self.freecode_auth_base[len("http://") :]
        return self.freecode_auth_base

    @classmethod
    def from_env(cls) -> "Settings":
        admin_username = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
        admin_password = os.getenv("ADMIN_PASSWORD", "admin123").strip() or "admin123"
        api_key = os.getenv("API_KEY", "").strip()
        admin_key = os.getenv("ADMIN_KEY", "").strip() or api_key
        data_dir = os.getenv("DATA_DIR", "./data").strip() or "./data"
        raw_secret = os.getenv("SESSION_SECRET", "").strip()
        session_secret = _load_or_create_session_secret(data_dir, raw_secret)
        raw_cors = os.getenv("CORS_ORIGINS", "").strip()
        cors_origins = tuple(o.strip() for o in raw_cors.split(",") if o.strip())
        plugins_mode = os.getenv("PLUGINS_MODE", "empty").strip().lower()
        if plugins_mode not in ("empty", "default"):
            plugins_mode = "empty"
        long_prompt_mode = os.getenv("LONG_PROMPT_MODE", "chunk").strip().lower()
        if long_prompt_mode not in ("chunk", "truncate", "reject"):
            long_prompt_mode = "chunk"
        return cls(
            admin_username=admin_username,
            admin_password=admin_password,
            admin_cookie_secure=_parse_bool(os.getenv("ADMIN_COOKIE_SECURE"), False),
            session_secret=session_secret,
            api_key=api_key,
            admin_key=admin_key,
            cors_origins=cors_origins,
            data_dir=data_dir,
            freecode_origin=os.getenv("FREECODE_ORIGIN", "https://freecode.sh").strip().rstrip("/"),
            freecode_auth_base=os.getenv("FREECODE_AUTH_BASE", "https://auth.freecode.sh").strip().rstrip("/"),
            freecode_api_base=os.getenv("FREECODE_API_BASE", "https://api.freecode.sh").strip().rstrip("/"),
            desktop_client_id=os.getenv("DESKTOP_CLIENT_ID", "freecode-cli").strip() or "freecode-cli",
            desktop_client_version=os.getenv("DESKTOP_CLIENT_VERSION", "0.1.0-rc.2035").strip() or "0.1.0-rc.2035",
            desktop_platform=os.getenv("DESKTOP_PLATFORM", "win32").strip() or "win32",
            desktop_arch=os.getenv("DESKTOP_ARCH", "x64").strip() or "x64",
            desktop_timezone=os.getenv("DESKTOP_TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai",
            plugins_mode=plugins_mode,
            use_scratch_project=_parse_bool(os.getenv("USE_SCRATCH_PROJECT"), True),
            reset_chat_per_request=_parse_bool(os.getenv("RESET_CHAT_PER_REQUEST"), True),
            keepalive_interval_seconds=max(300, int(os.getenv("KEEPALIVE_INTERVAL_SECONDS", "21600"))),
            generation_timeout_seconds=max(15, int(os.getenv("GENERATION_TIMEOUT_SECONDS", "420"))),
            max_account_retries=max(0, int(os.getenv("MAX_ACCOUNT_RETRIES", "2"))),
            default_proxy=os.getenv("DEFAULT_PROXY", "").strip(),
            session_warn_hours=max(1, int(os.getenv("SESSION_WARN_HOURS", "72"))),
            auto_clean_storage_percent=max(0, min(100, int(os.getenv("AUTO_CLEAN_STORAGE_PERCENT", "90")))),
            max_prompt_chars=max(1000, min(15900, int(os.getenv("MAX_PROMPT_CHARS", "15500")))),
            long_prompt_mode=long_prompt_mode,
            max_prompt_chunks=max(1, min(48, int(os.getenv("MAX_PROMPT_CHUNKS", "24")))),
            serialize_per_account=_parse_bool(os.getenv("SERIALIZE_PER_ACCOUNT"), True),
            queue_wait_seconds=max(0, min(600, int(os.getenv("QUEUE_WAIT_SECONDS", "120")))),
        )


settings = Settings.from_env()
