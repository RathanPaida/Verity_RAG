.PHONY: install lint type test cov integration gate check lock run demo docker services bench

PY ?= python
OFFLINE = MONGODB_URI=mongomock:// LLM_PROVIDER=fake EMBEDDING_PROVIDER=hash EMBEDDING_DIM=256 CHECKPOINTER=memory

install:            ## dev install (editable) + git hooks
	$(PY) -m pip install -r requirements-dev.txt && $(PY) -m pip install -e . --no-deps && pre-commit install

lint:               ## ruff
	$(PY) -m ruff check .

type:               ## mypy
	$(PY) -m mypy

test:               ## unit + e2e + API tests (offline)
	$(PY) -m pytest

cov:                ## tests with coverage gate
	$(PY) -m pytest --cov --cov-report=term-missing --cov-report=xml

integration:        ## production data path; needs `docker compose up -d mongo`
	VERITY_IT_MONGODB_URI="mongodb://localhost:27017/?directConnection=true" $(PY) -m pytest -m integration tests/integration

gate:               ## offline retrieval + agent eval, fails on regression vs eval/baseline.json
	$(OFFLINE) $(PY) -m eval.run_eval --ingest data/sample --agent --judge --gate

check: lint type cov gate   ## everything CI runs

lock:               ## pin requirements.txt for the Linux container (needs uv: https://docs.astral.sh/uv)
	uv pip compile requirements.txt --generate-hashes --python-version 3.12 \
	  --python-platform x86_64-manylinux_2_28 --custom-compile-command "make lock" -o requirements.lock

bench:              ## index benchmark and agent latency (docs/INDEXING.md, docs/PERFORMANCE.md)
	$(PY) -m scripts.bench_index --sizes 10000,100000
	$(PY) -m scripts.bench_agent

run:                ## API against .env settings
	$(PY) -m uvicorn verity.api.main:app --reload

demo:               ## fully offline demo with the sample corpus
	$(PY) -m scripts.serve_demo

docker:             ## build the container image and test it end to end
	docker build -t verity:local . && PYTHON=$(PY) bash scripts/test_container.sh verity:local

services:           ## API, Pub/Sub emulator and worker in separate containers, including a killed worker (after `make docker`)
	$(PY) scripts/test_services.py verity:local
