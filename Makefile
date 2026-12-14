PYTHON ?= python3
VENV := .venv
BIN := $(VENV)/bin

.PHONY: setup seed up call eval pms payments test lint race voices help clean

setup: ## Create the virtualenv and install everything
	@$(PYTHON) -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11+ is required (try: make setup PYTHON=python3.12)"'
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install -q --upgrade pip
	$(BIN)/pip install -q -e ".[dev]"

seed: ## Fresh demo data: 30 nights of rates and inventory, demo reservations, empty payments ledger
	rm -f var/payments.db var/payments.db-wal var/payments.db-shm
	$(BIN)/python -m pms.seed

up: ## Run the PMS (:8001), the gateway (:8002) and the phone console (http://localhost:8000)
	$(BIN)/python scripts/serve.py

call: ## Phone the agent, as text (needs `make up` running and Claude credentials)
	$(BIN)/python -m agent.cli

eval: ## Run the scenario evals with simulated callers against the real model (a few cents)
	$(BIN)/python -m evals.run

pms: ## Run only the PMS API on :8001 (interactive docs at /docs)
	PMS_DB_PATH=var/pms.db $(BIN)/uvicorn pms.app:app --port 8001

payments: ## Run only the payment gateway on :8002 (interactive docs at /docs)
	PAYMENTS_DB_PATH=var/payments.db $(BIN)/uvicorn payments.app:app --port 8002

test: ## Run the test suite (no API keys needed)
	$(BIN)/pytest -q

lint: ## Lint and format check
	$(BIN)/ruff check pms payments agent evals tests scripts
	$(BIN)/ruff format --check pms payments agent evals tests scripts

race: ## Many callers, one room, over HTTP against a 4-process PMS
	$(BIN)/python scripts/race_demo.py

voices: ## List Cartesia voices for June (needs CARTESIA_API_KEY); hear one with scripts/voices.py --hear ID
	$(BIN)/python scripts/voices.py

help: ## List the targets
	@grep -E '^[a-z]+:.*## ' Makefile | sed 's/:.*## /\t/'

clean:
	rm -rf var .pytest_cache .ruff_cache
