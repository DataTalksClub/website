def date_to_iso(value):
    if value is None:
        return None
    return value.isoformat()


def course_to_dict(course):
    start_date = date_to_iso(course.start_date)
    end_date = date_to_iso(course.end_date)
    # ``identifier`` is the stable public cohort route key.  Keep the
    # fallback while older rows/models still only have the historical year
    # field; this lets the API contract roll out independently of the schema.
    identifier = getattr(course, "identifier", None) or str(course.year)
    return {
        "slug": course.slug,
        "identifier": identifier,
        "title": course.title,
        "description": course.description,
        "start_date": start_date,
        "end_date": end_date,
        "registration_url": course.registration_url,
        "github_repo_url": course.github_repo_url,
        "finished": course.finished,
        "delivery_mode": course.delivery_mode,
        "visible": course.visible,
        # ``shared`` cohorts use the cohort-free module/lesson pages and,
        # once finished, the legacy workspace; ``legacy``/``modules`` keep
        # their own page format.
        "curriculum_format": course.curriculum_format,
        "social_media_hashtag": course.social_media_hashtag,
        "min_projects_to_pass": course.min_projects_to_pass,
        "year": course.year,
        "certificate_date": (
            course.certificate_date.isoformat() if course.certificate_date else None
        ),
        "certificate_course_name": course.certificate_course_name,
        "homework_problems_comments_field": (
            course.homework_problems_comments_field
        ),
        "project_passing_score": course.project_passing_score,
    }


def course_summary_to_dict(course):
    result = course_to_dict(course)
    for field in (
        "year",
        "social_media_hashtag",
        "min_projects_to_pass",
        "certificate_date",
        "certificate_course_name",
        "homework_problems_comments_field",
        "project_passing_score",
    ):
        result.pop(field)
    return result


def course_detail_to_dict(course):
    result = course_to_dict(course)
    homework_records = course_homework_records(course)
    project_records = course_project_records(course)
    result.update(
        {
            "homeworks": homework_records,
            "projects": project_records,
        }
    )
    return result


def course_homework_records(course):
    homeworks = course.homework_set.all().order_by("id")
    records = []
    for homework in homeworks:
        record = course_homework_to_dict(homework)
        records.append(record)
    return records


def course_project_records(course):
    projects = course.project_set.all().order_by("id")
    records = []
    for project in projects:
        record = course_project_to_dict(project)
        records.append(record)
    return records


def course_homework_to_dict(homework):
    due_date = homework.due_date.isoformat()
    return {
        "id": homework.id,
        "slug": homework.slug,
        "title": homework.title,
        "instructions_url": homework.instructions_url,
        "due_date": due_date,
        "opens_at": date_to_iso(homework.opens_at),
        "state": homework.state,
    }


def course_project_to_dict(project):
    submission_due_date = project.submission_due_date.isoformat()
    peer_review_due_date = project.peer_review_due_date.isoformat()
    return {
        "id": project.id,
        "slug": project.slug,
        "title": project.title,
        "instructions_url": project.instructions_url,
        "submission_due_date": submission_due_date,
        "opens_at": date_to_iso(project.opens_at),
        "peer_review_due_date": peer_review_due_date,
        "state": project.state,
    }
