import csv
import json
import math
import re
from datetime import UTC
from functools import wraps

from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Max, Min, Q
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from .models import Result

# Roles come from the token's "role" claim (set on the request by UserContextMiddleware).
STAFF = {"ADMIN", "INSTRUCTOR"}
READERS = STAFF | {"STUDENT"}
WRITERS = {
    "SERVICE",
    "ADMIN",
}  # the Grading Service (SERVICE); ADMIN is allowed for testing


@require_GET
def health_check(request):
    return JsonResponse({"status": "healthy", "service": "results-service"})


# ------------------------------------------------------------------ helpers
class BadRequest(Exception):
    pass


def endpoint(roles):
    """roles = {"GET": {...allowed roles...}, "PATCH": {...}}: checks the method and the role."""

    def decorator(view):
        @csrf_exempt  # safe: callers authenticate with a Bearer token, not cookies
        @require_http_methods(list(roles))
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if getattr(request, "user_role", "").upper() not in roles[request.method]:
                return JsonResponse({"error": "Forbidden"}, status=403)
            try:
                return view(request, *args, **kwargs)
            except BadRequest as exc:
                return JsonResponse({"error": str(exc)}, status=400)

        return wrapper

    return decorator


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def json_body(request):
    try:
        data = json.loads(request.body)
    except ValueError:
        raise BadRequest("Body must be valid JSON.") from None
    if not isinstance(data, dict):
        raise BadRequest("Body must be a JSON object.")
    return data


def text(data, key):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 64:
        raise BadRequest(f"{key} is required (text, at most 64 characters).")
    return value.strip()


def number(data, key):
    value = data.get(key)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise BadRequest(f"{key} must be a number, 0 or more.")
    return float(value)


def percentage_and_status(data, score, total, passing):
    """Calculate percentage and PASSED/FAILED. If the caller also sent them, they must match."""
    percentage = round(score / total * 100, 2)
    status = Result.Status.PASSED if score >= passing else Result.Status.FAILED
    if "percentage" in data and abs(number(data, "percentage") - percentage) > 0.01:
        raise BadRequest(f"percentage does not match the score: expected {percentage}.")
    if "status" in data and data["status"] != status:
        raise BadRequest(
            f"status does not match the score and passing_score: expected {status}."
        )
    return percentage, status


def my_ids(request):
    """Every id the logged-in user can be stored under: uid, user code, student number."""
    claims = getattr(request, "auth_claims", None) or {}
    ids = {request.user_id, request.user_code}
    if claims.get("studentId"):
        ids.add(str(claims["studentId"]))
    return ids


def can_view(request, student_id):
    """Students may only see their own results."""
    return request.user_role.upper() != "STUDENT" or student_id in my_ids(request)


def exam_rows(request, exam_id):
    """All results of an exam; instructors only see exams they own."""
    rows = Result.objects.filter(exam_id=exam_id)
    if request.user_role.upper() == "INSTRUCTOR":
        rows = rows.filter(instructor_id__in=my_ids(request))
    return rows


def checked_breakdown(raw):
    if not isinstance(raw, list) or len(raw) > 500:
        raise BadRequest("question_breakdown must be a list of at most 500 items.")
    seen, items = set(), []
    for q in raw:
        if not isinstance(q, dict):
            raise BadRequest("Each question_breakdown item must be an object.")
        question_id = text(q, "question_id")
        if question_id in seen:
            raise BadRequest(f"Duplicate question_id: {question_id}.")
        seen.add(question_id)
        earned, possible = number(q, "points_earned"), number(q, "points_possible")
        if earned > possible:
            raise BadRequest(
                f"{question_id}: points_earned cannot be more than points_possible."
            )
        feedback = q.get("feedback")
        if feedback is not None and (
            not isinstance(feedback, str) or len(feedback) > 2000
        ):
            raise BadRequest(
                f"{question_id}: feedback must be text (at most 2000 characters) or null."
            )
        if not isinstance(q.get("is_correct"), bool):
            raise BadRequest(f"{question_id}: is_correct must be true or false.")
        items.append(
            {
                "question_id": question_id,
                "question_type": text(q, "question_type"),
                "points_earned": earned,
                "points_possible": possible,
                "is_correct": q["is_correct"],
                "feedback": feedback,
            }
        )
    return items


# ------------------------------------------------------------------ 1. POST /api/v1/results/
@endpoint({"POST": WRITERS})
def create_result(request):
    data = json_body(request)
    fields = {
        key: text(data, key)
        for key in ("attempt_id", "exam_id", "student_id", "instructor_id")
    }
    score, total, passing = (
        number(data, "score"),
        number(data, "total_points_possible"),
        number(data, "passing_score"),
    )
    if total <= 0:
        raise BadRequest("total_points_possible must be more than 0.")
    if score > total or passing > total:
        raise BadRequest(
            "score and passing_score cannot be more than total_points_possible."
        )
    seconds = data.get("time_accumulated_seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 0:
        raise BadRequest("time_accumulated_seconds must be a whole number, 0 or more.")
    submitted_at = (
        parse_datetime(data["submitted_at"])
        if isinstance(data.get("submitted_at"), str)
        else None
    )
    if submitted_at is None:
        raise BadRequest(
            "submitted_at is required (ISO 8601, e.g. 2026-11-25T09:58:12Z)."
        )
    if timezone.is_naive(submitted_at):
        submitted_at = timezone.make_aware(submitted_at)
    percentage, status = percentage_and_status(data, score, total, passing)

    breakdown = checked_breakdown(data.get("question_breakdown"))
    try:
        with transaction.atomic():
            result = Result.objects.create(
                **fields,
                score=score,
                total_points_possible=total,
                percentage=percentage,
                passing_score=passing,
                status=status,
                time_accumulated_seconds=seconds,
                submitted_at=submitted_at,
                question_breakdown=breakdown,
            )
    except IntegrityError:
        return JsonResponse(
            {"error": "A result for this attempt already exists."}, status=409
        )
    return JsonResponse(
        {
            "result_id": result.result_id,
            "attempt_id": result.attempt_id,
            "status": result.status,
            "published_at": iso(result.published_at),
        },
        status=201,
    )


def result_json(result):
    return {
        "result_id": result.result_id,
        "attempt_id": result.attempt_id,
        "exam_id": result.exam_id,
        "exam_title": None,  # needs the Exam Service
        "student_id": result.student_id,
        "score": result.score,
        "total_points_possible": result.total_points_possible,
        "percentage": result.percentage,
        "passing_score": result.passing_score,
        "status": result.status,
        "time_accumulated_seconds": result.time_accumulated_seconds,
        "submitted_at": iso(result.submitted_at),
        "breakdown": [
            {
                "question_id": q["question_id"],
                "order_number": n,
                **{
                    k: q[k]
                    for k in ("points_earned", "points_possible", "is_correct", "feedback")
                },
            }
            for n, q in enumerate(result.question_breakdown, start=1)
        ],
    }


@endpoint({"GET": READERS, "PATCH": WRITERS})
def attempt_result(request, attempt_id):
    if request.method == "PATCH":
        return update_result(request, attempt_id)

    result = Result.objects.filter(attempt_id=attempt_id).first()
    if result is None:
        return JsonResponse({"error": "Result not found."}, status=404)
    if not can_view(request, result.student_id):
        return JsonResponse({"error": "Forbidden"}, status=403)
    return JsonResponse(result_json(result))


# NEW: student views their own result of one exam
@endpoint({"GET": {"STUDENT"}})
def my_exam_result(request, exam_id):
    result = (
        Result.objects.filter(exam_id=exam_id, student_id__in=my_ids(request))
        .order_by("-submitted_at")
        .first()
    )
    if result is None:
        # Not graded yet (for example an essay still waiting for the instructor).
        return JsonResponse({"error": "Result not available yet."}, status=404)
    return JsonResponse(result_json(result))

def update_result(request, attempt_id):
    data = json_body(request)
    score = number(data, "score")
    update = data.get("updated_question")
    if update is not None and not isinstance(update, dict):
        raise BadRequest("updated_question must be an object.")

    with (
        transaction.atomic()
    ):  # lock the row so two updates cannot overwrite each other
        result = (
            Result.objects.select_for_update().filter(attempt_id=attempt_id).first()
        )
        if result is None:
            return JsonResponse({"error": "Result not found."}, status=404)
        if score > result.total_points_possible:
            raise BadRequest("score cannot be more than total_points_possible.")
        percentage, status = percentage_and_status(
            data, score, result.total_points_possible, result.passing_score
        )

        if update is not None:
            question_id, points = (
                text(update, "question_id"),
                number(update, "points_earned"),
            )
            question = next(
                (
                    q
                    for q in result.question_breakdown
                    if q["question_id"] == question_id
                ),
                None,
            )
            if question is None:
                raise BadRequest(f"Question {question_id} is not part of this result.")
            if points > question["points_possible"]:
                raise BadRequest(
                    "points_earned cannot be more than the question's points_possible."
                )
            feedback = update.get("feedback", question["feedback"])
            if feedback is not None and (
                not isinstance(feedback, str) or len(feedback) > 2000
            ):
                raise BadRequest(
                    "feedback must be text (at most 2000 characters) or null."
                )
            question.update(
                points_earned=points,
                feedback=feedback,
                is_correct=points >= question["points_possible"],
            )

        result.score, result.percentage, result.status = score, percentage, status
        if "question_breakdown" in data:
            result.question_breakdown = checked_breakdown(data["question_breakdown"])
        result.save()

    return JsonResponse(
        {
            "result_id": result.result_id,
            "attempt_id": result.attempt_id,
            "score": result.score,
            "percentage": result.percentage,
            "status": result.status,
            "updated_at": iso(result.updated_at),
        }
    )


# ------------------------------------------------------------------ 3. /students/{student_id}/
@endpoint({"GET": READERS})
def student_history(request, student_id):
    if not can_view(request, student_id):
        return JsonResponse({"error": "Forbidden"}, status=403)
    results = [
        {
            "result_id": r.result_id,
            "attempt_id": r.attempt_id, 
            "exam_id": r.exam_id,
            "exam_title": None,  # needs the Exam Service
            "term": None,  # needs the Exam Service
            "score": r.score,
            "percentage": r.percentage,
            "status": r.status,
            "time_accumulated_seconds": r.time_accumulated_seconds,
            "submitted_at": iso(r.submitted_at),
        }
        for r in Result.objects.filter(student_id=student_id).order_by("-submitted_at")
    ]
    return JsonResponse(
        {"student_id": student_id, "count": len(results), "results": results}
    )


# ------------------------------------------------------------------ 4. /exams/{exam_id}/
@endpoint({"GET": STAFF})
def exam_results(request, exam_id):
    if "block" in request.GET:
        raise BadRequest(
            "The block filter is not supported yet (it needs student data from another service)."
        )
    rows = exam_rows(request, exam_id) 
    stats = rows.aggregate(
        total=Count("pk"),
        passed=Count("pk", filter=Q(status="PASSED")),
        failed=Count("pk", filter=Q(status="FAILED")),
        average=Avg("score"),
        highest=Max("score"),
        lowest=Min("score"),
        average_time=Avg("time_accumulated_seconds"),
    )
    status = request.GET.get("status")
    if status:
        if status.upper() not in ("PASSED", "FAILED"):
            raise BadRequest("status must be PASSED or FAILED.")
        rows = rows.filter(status=status.upper())  # filters the list, not the analytics
    return JsonResponse(
        {
            "exam_id": exam_id,
            "exam_title": None,  # needs the Exam Service
            "analytics": {
                "total_submissions": stats["total"],
                "passed_count": stats["passed"],
                "failed_count": stats["failed"],
                "average_score": None
                if stats["average"] is None
                else round(stats["average"], 2),
                "highest_score": stats["highest"],
                "lowest_score": stats["lowest"],
                "average_time_seconds": None
                if stats["average_time"] is None
                else round(stats["average_time"]),
            },
            "results": [
                {
                    "result_id": r.result_id,
                    "attempt_id": r.attempt_id,
                    "student_id": r.student_id,
                    "student_name": None,
                    "program": None,
                    "year_level": None,  # need other services
                    "score": r.score,
                    "percentage": r.percentage,
                    "status": r.status,
                    "time_accumulated_seconds": r.time_accumulated_seconds,
                    "submitted_at": iso(r.submitted_at),
                }
                for r in rows.order_by("student_id", "attempt_id")
            ],
        }
    )


# ------------------------------------------------------------------ 5. /exams/{exam_id}/export/
@endpoint({"GET": STAFF})
def export_exam_results(request, exam_id):
    if request.GET.get("format", "csv").lower() != "csv":
        raise BadRequest("Only format=csv is supported.")
    safe_name = re.sub(r"[^\w.-]", "_", exam_id)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{safe_name}_results.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "student_id",
            "lastname",
            "firstname",
            "program",
            "year_level",
            "score",
            "percentage",
            "status",
            "time_accumulated_sec",
            "submitted_at",
        ]
    )
    for r in exam_rows(request, exam_id).order_by( 
        "student_id", "attempt_id"
    ):
        # lastname, firstname, program and year_level need other services, so they stay empty
        writer.writerow(
            [
                r.student_id,
                "",
                "",
                "",
                "",
                r.score,
                r.percentage,
                r.status,
                r.time_accumulated_seconds,
                iso(r.submitted_at),
            ]
        )
    return response
