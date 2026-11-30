PYTHON ?= python3
VENV   ?= venv
BIN     = $(VENV)/bin
USER   ?= octocat

.PHONY: install audit test clean

install:            ## create the virtualenv and install dependencies
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install -r requirements-dev.txt

audit:              ## audit a profile: make audit USER=your-github-login
	$(BIN)/python src/auditor.py $(USER) --output audit_$(USER).md

test:               ## run the test suite
	$(BIN)/python -m pytest -v

clean:              ## remove generated files
	rm -f report.md audit_*.md
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
