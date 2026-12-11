.PHONY: run migrate data ui-deslop

run: migrate
	uv run python manage.py runserver 0.0.0.0:8000

migrate:
	uv run python manage.py migrate

data: migrate
	uv run python scripts/seed_local_data.py

ui-deslop:
	uv run python scripts/ui_deslop_check.py --summary
