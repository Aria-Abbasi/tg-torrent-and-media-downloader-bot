PYTHON ?= python3
VENV ?= .venv
BIN := $(VENV)/bin

.PHONY: install test lint format run check

install:
	$(PYTHON) -m venv $(VENV)
	$(BIN)/python -m pip install --upgrade pip
	$(BIN)/python -m pip install -e ".[dev]"

test:
	$(BIN)/python -m pytest -q

lint:
	$(BIN)/python -m ruff check .

format:
	$(BIN)/python -m ruff format .

run:
	$(BIN)/python main.py

check:
	$(BIN)/python main.py --check
