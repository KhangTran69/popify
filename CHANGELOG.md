# Changelog

All notable changes to this project are documented here. The project has no published releases yet; versions track the repository.

## [0.2.0] - 2026-12-03

### Changed
- `app/main.py` is now an application assembly (~220 lines): lifespan, middleware, exception handlers and router registration. Operator routes moved to `app/routes/` (`accounts`, `console`, `demo`, `health`, `integrations` with shared `deps`), and the Jinja2 environment moved to `app/templating.py`.
- `tests/test_workflows.py` (3,000 lines) was split into `tests/test_workflow_intake.py`, `test_workflow_support.py`, `test_workflow_approvals.py`, `test_workflow_recovery.py` and `test_workflow_console.py` with shared setup in `tests/workflows_common.py`.
- The workflow contract validator now reads FastAPI's registered route table instead of scraping `app/main.py` source text.
- `db.bind` access in `app/services.py` became `db.get_bind()` for session-engine correctness under bound sessions.

### Added
- Gated quality checks in CI: `ruff check .`, `mypy` (config in `pyproject.toml`), and `pytest --cov` with an 84% coverage floor.
- `requirements-lint.lock` pins the lint/type-check toolchain; `requirements-test.lock` pins `pytest-cov`.
- New `dependency-audit` CI job running `pip-audit` against the locked dependencies.
- Prometheus `/metrics` endpoint (`app/metrics.py`) exposing per-route request counters, request duration totals and process uptime without identifiers.
- Structured one-line JSON log formatting for every application log record when `POPIFY_ENV=production` (`JsonLogFormatter`).
- Documented the single-replica constraint for the in-process login limiter, mutation caps and per-process metrics in `docs/OPERATIONS.md`.

## [0.1.0] - initial repository

- FastAPI operator console, PostgreSQL durable intake, mock approval-gated actions and three bundled n8n workflows with migration, recovery and verification scripts.
