.PHONY: run migrate data course-platform-css course-platform-css-check

run: migrate
	uv run python manage.py runserver 0.0.0.0:8000

migrate:
	uv run python manage.py migrate

data: migrate
	uv run python scripts/seed_local_data.py

# Pre-built course-platform Tailwind sheet (intake a99f3dca): compiles the
# adopted shell's utilities ahead of time so no page loads the runtime Play
# CDN compiler. The output is committed; collectstatic hashes it for prod.
course-platform-css:
	uv run python scripts/build_course_platform_tailwind.py

course-platform-css-check:
	uv run python scripts/build_course_platform_tailwind.py --check
