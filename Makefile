.PHONY: help install smoke inspect wms-report compare

ENV     ?= .env
ENV_B   ?= .env.prod
PYTHON  := .venv/bin/python

help:
	@echo ""
	@echo "  Jukai ERP — WMS Smoke Test"
	@echo ""
	@echo "  make install                   Create .venv and install dependencies"
	@echo "  make smoke      ENV=.env       Run P0 smoke test"
	@echo "  make inspect    ENV=.env       Dump 1 product + 1 movement to out/"
	@echo "  make wms-report ENV=.env.prod  Full evidence download (17 JSON files)"
	@echo "  make compare    ENV=.env ENV_B=.env.prod  Diff two environments"
	@echo ""

install:
	python3 -m venv .venv
	.venv/bin/pip install --upgrade pip -q
	.venv/bin/pip install -r requirements.txt -q
	@echo "Done. Activate with: source .venv/bin/activate"

smoke:
	$(PYTHON) smoke.py --env-file $(ENV)

inspect:
	$(PYTHON) smoke.py --env-file $(ENV) --inspect

wms-report:
	$(PYTHON) smoke.py --env-file $(ENV) --wms-report

compare:
	$(PYTHON) smoke.py --env-file $(ENV) --compare $(ENV_B)
