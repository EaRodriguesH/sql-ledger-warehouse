.PHONY: up down migrate seed benchmark test lint typecheck

up:
	docker compose up -d --wait

down:
	docker compose down -v

migrate:
	uv run --python 3.12 slw migrate

seed:
	uv run --python 3.12 slw seed --entries 550000

benchmark:
	uv run --python 3.12 slw benchmark

test:
	uv run --python 3.12 pytest

lint:
	uv run --python 3.12 ruff check .
	uv run --python 3.12 ruff format --check .

typecheck:
	uv run --python 3.12 mypy src tests
