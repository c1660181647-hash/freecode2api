# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in `freecode2api`, **please do not open a public issue** containing live credentials, exploit payloads against third-party services, or user data.

Instead, report it privately via **GitHub Security Advisories** (Repository → Security → Report a vulnerability) or by contacting the maintainer directly. Please include:

- A brief description of the issue and affected version/commit
- Minimal reproduction steps (with all Cookies, tokens, emails, and API keys redacted)
- Suggested fix if available

## Never Post Publicly

Never paste any of the following in Issues, Pull Requests, or screenshots:

- `__Secure-freecode.session_token` or any `Cookie` / `Authorization` header
- `data/accounts.json`, `data/api_keys.json`, `data/admin_auth.json`, `data/.session_secret`
- `.env` or raw `.har` network captures
- Live `sk-freecode-...` API keys or admin passwords

## Hardening Recommendations

- Bind to `127.0.0.1` by default (already the default in `docker-compose.yml`).
- When exposing publicly, place the service behind an HTTPS reverse proxy (Nginx/Caddy), set a strong `ADMIN_PASSWORD`, configure `API_KEY` / `ADMIN_KEY`, and enable `ADMIN_COOKIE_SECURE=true`.
- Keep `data/` out of public backups, cloud sync folders, and Git commits.
