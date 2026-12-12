PYTHON ?= python3

.PHONY: demo setup run
demo:
	"$(PYTHON)" scripts/demo.py

setup:
	"$(PYTHON)" scripts/setup.py

run:
	"$(PYTHON)" scripts/run.py
