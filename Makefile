PYTHON ?= python3
VENV := .venv
BIN := $(VENV)/bin
PMS_PORT ?= 8001

.PHONY: setup seed pms test lint race clean

setup: ## Create the virtualenv and install everything
	@$(PYTHON) -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11+ is required (try: make setup PYTHON=python3.12)"'
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install -q --upgrade pip
	$(BIN)/pip install -q -e ".[dev]"

seed: ## (Re)create var/pms.db: 30 nights of rates and inventory plus the demo reservations
	$(BIN)/python -m pms.seed

pms: ## Run the PMS API on :8001 (interactive docs at /docs)
	PMS_DB_PATH=var/pms.db $(BIN)/uvicorn pms.app:app --port $(PMS_PORT)

test: ## Run the test suite (no API keys needed)
	$(BIN)/pytest -q

lint: ## Lint and format check
	$(BIN)/ruff check pms tests scripts
	$(BIN)/ruff format --check pms tests scripts

race: ## Many callers, one room, over HTTP against a 4-process PMS
	$(BIN)/python scripts/race_demo.py

clean:
	rm -rf var .pytest_cache
