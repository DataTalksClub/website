from dataclasses import dataclass

from django.db.models import Count
from django.http import JsonResponse
from django.utils import timezone
from django.utils.text import slugify

from api.crud import bulk_create_response
from api.safety import require_staff_token
from api.utils import (
    instructions_url_error,
    parse_date,
    parse_json_object_list,
)
from api.views.homework_serializers import homework_to_dict
from api.views.question_mutations import supported_question_answer_type
from courses.models.homework import Homework, HomeworkState, Question


@dataclass(frozen=True)
class HomeworkCreateInput:
    name: str
    due_date_str: str


def homework_create_instructions_url(homework_data):
    instructions_url = homework_data.get("instructions_url")
    if not instructions_url:
        return instructions_url, None

    error = instructions_url_error(instructions_url)
    if error:
        return None, error

    return instructions_url, None


def homework_create_due_date(input_data):
    due_date = parse_date(input_data.due_date_str)
    if due_date is None:
        error = f"Invalid date format: {input_data.due_date_str}"
        return None, error

    return due_date, None


def homework_create_slug(course, homework_data, input_data):
    slug = homework_data.get("slug") or slugify(input_data.name)
    matching_homework = Homework.objects.filter(course=course, slug=slug)
    slug_exists = matching_homework.exists()
    if slug_exists:
        error = f"Homework with slug '{slug}' already exists"
        return None, error

    return slug, None


def homework_create_input(homework_data):
    name = homework_data.get("name")
    due_date_str = homework_data.get("due_date")
    if not name or not due_date_str:
        return None, "name and due_date are required"

    input_data = HomeworkCreateInput(
        name=name,
        due_date_str=due_date_str,
    )
    return input_data, None


def homework_create_attrs(course, homework_data):
    input_data, error = homework_create_input(homework_data)
    if error:
        return None, error

    instructions_url, error = homework_create_instructions_url(homework_data)
    if error:
        return None, error

    due_date, error = homework_create_due_date(input_data)
    if error:
        return None, error
    opens_at = None
    if "opens_at" in homework_data:
        opens_at = parse_date(homework_data["opens_at"])
        deadline = timezone.make_aware(due_date) if timezone.is_naive(due_date) else due_date
        if opens_at is None or timezone.is_naive(opens_at) or opens_at >= deadline:
            return None, "opens_at must be a date and time before due_date"

    slug, error = homework_create_slug(course, homework_data, input_data)
    if error:
        return None, error

    description = homework_data.get("description", "")
    attrs = {
        "title": input_data.name,
        "description": description,
        "instructions_url": instructions_url,
        "due_date": due_date,
        "opens_at": opens_at,
        "state": HomeworkState.CLOSED.value,
        "slug": slug,
    }
    return attrs, None


def create_homework(course, homework_data):
    attrs, error = homework_create_attrs(course, homework_data)
    if error:
        return None, error

    questions = homework_data.get("questions", [])
    if any(not supported_question_answer_type(item.get("answer_type")) for item in questions):
        return None, "Select a valid answer type."

    homework = Homework.objects.create(
        course=course,
        **attrs,
    )

    for question_data in questions:
        create_question(homework, question_data)

    homework_record = homework_to_dict(homework)
    return homework_record, None


def create_question(homework, question_data):
    text = question_data.get("text", "")
    question_type = question_data.get("question_type", "FF")
    answer_type = question_data.get("answer_type")
    possible_answers_data = question_data.get("possible_answers", [])
    possible_answers = "\n".join(possible_answers_data)
    correct_answer = question_data.get("correct_answer", "")
    score = question_data.get("scores_for_correct_answer", 1)

    Question.objects.create(
        homework=homework,
        text=text,
        question_type=question_type,
        answer_type=answer_type,
        possible_answers=possible_answers,
        correct_answer=correct_answer,
        scores_for_correct_answer=score,
    )


def homeworks_list_response(course):
    homeworks = (
        Homework.objects.filter(course=course)
        .annotate(
            submission_count=Count("submission", distinct=True),
            question_count=Count("question", distinct=True),
        )
        .order_by("id")
    )
    homework_records = []
    for homework in homeworks:
        homework_record = homework_to_dict(homework)
        homework_records.append(homework_record)

    payload = {
        "homeworks": homework_records,
    }
    response = JsonResponse(payload)
    return response


def homeworks_create_response(request, course):
    staff_error = require_staff_token(request)
    if staff_error:
        return staff_error

    items, err = parse_json_object_list(request)
    if err:
        return err

    response = bulk_create_response(
        items,
        create_homework,
        course,
    )
    return response
