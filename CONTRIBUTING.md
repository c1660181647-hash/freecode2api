# Contributing Guide

Thank you for helping improve `freecode2api`!

## Ground Rules

- **No secrets or personal data**: Never commit `.env`, `data/`, `*.har`, real emails, session cookies, API keys, or screenshots containing unmasked token values.
- **Keep scope clean**: Changes should stay minimal, readable, and consistent with the existing FastAPI + vanilla JS structure.
- **Respect upstream boundaries**: Do not submit code that spoofs ad/monetization telemetry, bypasses CAPTCHAs/Turnstile, or attempts unauthorized access to third-party accounts.
- **Document behavior changes**: Update `README.md` / `.env.example` if you add or modify configuration options or endpoints.

## Local Development & Checks

```bash
pip install -r requirements.txt
python -m py_compile app/config.py app/store.py app/auth.py app/accounts.py app/freecode_client.py app/prompt_bridge.py app/main.py app/routers/openai.py app/routers/responses.py app/routers/admin.py probe_live.py tests/test_local.py
python tests/test_local.py
```

If you modify `extension/popup.js`:

```bash
node --check extension/popup.js
```

## Pull Request Checklist

- [ ] All tests pass (`python tests/test_local.py`)
- [ ] `git status` / `git diff` checked — no `.env`, `data/`, `*.har`, or real credentials
- [ ] Changes explained clearly (problem, fix, how tested)
- [ ] Any new env vars added to `.env.example` and `README.md`

## License

By contributing, you agree that your contributions will be licensed under the [MIT License](./LICENSE).
