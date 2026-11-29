.PHONY: install check lint type test format run

# ── Setup ─────────────────────────────────────────────────────────────────────
install:
	uv pip install -e ".[dev]"

# ── CI gate (run all checks) ──────────────────────────────────────────────────
check: lint type test

# ── Lint and optional formatting ─────────────────────────────────────────────
lint:
	ruff check src/ tests/ scripts/

format:
	ruff format src/ tests/ scripts/

# ── Type check (strict on services/) ─────────────────────────────────────────
type:
	mypy --python-version 3.12 src/maneki/services/

# ── Tests ─────────────────────────────────────────────────────────────────────
test:
	pytest -v

# ── Local dev server ──────────────────────────────────────────────────────────
run:
	uvicorn maneki.main:app --host 0.0.0.0 --port 8000 --reload
