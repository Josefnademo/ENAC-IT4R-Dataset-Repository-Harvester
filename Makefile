# ENAC-IT4R Dataset & Repository Harvester - developer shortcuts.
# Every target also runs without make: python tasks.py <target>

PYTHON ?= python

.PHONY: run test check harvest audit orgunits clean build

run:
	$(PYTHON) run.py

test:
	$(PYTHON) -m unittest discover -s tests -v

check:
	$(PYTHON) -m compileall -q backend run.py tests tasks.py
	node --check frontend/glossary.js && node --check frontend/preview.js && node --check frontend/app.js
	$(PYTHON) -m unittest discover -s tests -v

harvest:
	$(PYTHON) run.py --harvest --days 7 --type dataset

audit:
	$(PYTHON) run.py --audit

orgunits:
	$(PYTHON) run.py --orgunits

build:
	$(PYTHON) tasks.py build

clean:
	$(PYTHON) tasks.py clean
