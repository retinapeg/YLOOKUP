PYTHON ?= python3

.PHONY: setup run
setup:
	"$(PYTHON)" scripts/setup.py

run:
	"$(PYTHON)" scripts/run.py
