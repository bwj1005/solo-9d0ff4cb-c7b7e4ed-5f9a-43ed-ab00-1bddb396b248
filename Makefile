.PHONY: samples test run seed reset gunicorn clean-data

PYTHON ?= python3

samples:
	$(PYTHON) samples/make_samples.py

test:
	$(PYTHON) scripts/selftest.py

seed:
	$(PYTHON) -m app.cli seed --target data/demo_target

reset:
	$(PYTHON) -m app.cli reset --target data/demo_target

run:
	$(PYTHON) -m app.wsgi

gunicorn:
	gunicorn -w 2 -b 0.0.0.0:8000 app.wsgi:application

compose-up:
	docker compose up --build

compose-test:
	docker compose run --rm selftest
