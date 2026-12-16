PYTHON ?= python
STORAGE ?= hdfs
PROFILE ?= smoke
.PHONY: pull up down pipeline reconcile check-metrics test eval verify serve ui m20-test m20-preflight m20-live
pull:
	$(PYTHON) -m scripts.infra pull
up:
	$(PYTHON) -m scripts.infra up
down:
	$(PYTHON) -m scripts.infra down
pipeline:
	$(PYTHON) -m warehouse.runner pipeline --profile $(PROFILE) --storage $(STORAGE)
reconcile:
	$(PYTHON) -m warehouse.runner reconcile --storage $(STORAGE)
check-metrics:
	$(PYTHON) -m metrics.check
test:
	$(PYTHON) -m pytest -q
eval:
	$(PYTHON) -m eval.run_eval --mode mock --split all --storage local
verify:
	$(PYTHON) -m scripts.verify
serve:
	$(PYTHON) -m uvicorn agent.api:create_app --factory --host 127.0.0.1 --port 8018
ui:
	$(PYTHON) -m streamlit run app/main.py

M20_OUTPUT ?= data/m20/live_dev_20261115
m20-test:
	$(PYTHON) -m pytest tests/test_m20.py tests/test_llm_metadata_m20.py -q
m20-preflight:
	$(PYTHON) -m eval.m20 --dry-run --output $(M20_OUTPUT) --storage $(STORAGE)
# Explicit paid experiment. LLM_API_KEY must be supplied locally, not in this file.
m20-live:
	$(PYTHON) -m eval.m20 --output $(M20_OUTPUT) --storage $(STORAGE)
