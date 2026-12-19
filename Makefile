PYTHON ?= python3
TARGET ?= 2026-03-08T02:12:00Z

.PHONY: demo test
demo:
	$(PYTHON) restore_path.py examples/ledger.json --at $(TARGET)

test:
	$(PYTHON) -m unittest discover -s tests -v
