PYTHON ?= python3
VENV := .venv
BIN := $(VENV)/bin

.PHONY: setup seed up pms payments test lint race clean

setup: ## Create the virtualenv and install everything
	@$(PYTHON) -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11+ is required (try: make setup PYTHON=python3.12)"'
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install -q --upgrade pip
	$(BIN)/pip install -q -e ".[dev]"

seed: ## Fresh demo data: 30 nights of rates and inventory, demo reservations, empty payments ledger
	rm -f var/payments.db var/payments.db-wal var/payments.db-shm
	$(BIN)/python -m pms.seed

up: ## Run the PMS (:8001) and the payment gateway (:8002) together
	$(BIN)/python scripts/serve.py

pms: ## Run only the PMS API on :8001 (interactive docs at /docs)
	PMS_DB_PATH=var/pms.db $(BIN)/uvicorn pms.app:app --port 8001

payments: ## Run only the payment gateway on :8002 (interactive docs at /docs)
	PAYMENTS_DB_PATH=var/payments.db $(BIN)/uvicorn payments.app:app --port 8002

test: ## Run the test suite (no API keys needed)
	$(BIN)/pytest -q

lint: ## Lint and format check
	$(BIN)/ruff check pms payments tests scripts
	$(BIN)/ruff format --check pms payments tests scripts

race: ## Many callers, one room, over HTTP against a 4-process PMS
	$(BIN)/python scripts/race_demo.py

clean:
	rm -rf var .pytest_cache .ruff_cache
