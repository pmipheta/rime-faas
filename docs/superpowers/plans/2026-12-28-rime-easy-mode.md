# Rime easy mode (DX) implementation plan

**Spec:** `docs/superpowers/specs/2026-12-28-rime-easy-mode-design.md`

## Tasks

1. **Local bootstrap tests** (`tests/test_local.py`): dotenv parser, root discovery, env generation/repair, up ordering/health/timeout/errors, down. Run and watch fail.
2. **Implement `src/rime_faas/local.py`** to satisfy the tests.
3. **CLI config + errors tests** (`tests/test_cli_easy.py`): default URL, `.env` lookup, precedence, connection error message, default handler, deploy hints.
4. **CLI management command tests**: functions, delete, schedules, schedule, unschedule, doctor, version.
5. **Implement CLI changes** in `src/rime_faas/cli.py` (keep `_make_client` as the test seam).
6. **Compose + env + docs**: `docker-compose.yml`, `.env.example`, README quickstart/CLI section, `docs/architecture.md` mention if stale.
7. **Verify**: `ruff check`, `ruff format --check`, `pytest -m 'not integration' --cov=rime_faas --cov-fail-under=80`, manual `doctor`/`functions`/`deploy`/`schedule` smoke against a local uvicorn controller.
8. **Ship**: commit on `feat/easy-onboarding`, push, open PR if credentials allow.