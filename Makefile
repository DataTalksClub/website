.PHONY: run migrate data hooks

run: migrate
	uv run python manage.py runserver 0.0.0.0:8000

migrate:
	uv run python manage.py migrate

data: migrate
	uv run python scripts/seed_local_data.py

# Install the versioned pre-push gate (.githooks/pre-push). One run covers every
# worktree of this repository; `uv run python scripts/ci.py setup` does it too.
hooks:
	uv run python scripts/install_git_hooks.py
