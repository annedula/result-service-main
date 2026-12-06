#!/usr/bin/env python3
import uuid

from django.db import models


def new_result_id():
    return f"res_{uuid.uuid4().hex[:8]}"


class Result(models.Model):
    """The official, finalized result of one exam attempt (one row per attempt)."""

    class Status(models.TextChoices):
        PASSED = "PASSED"
        FAILED = "FAILED"

    result_id = models.CharField(
        max_length=20, primary_key=True, default=new_result_id, editable=False
    )
    attempt_id = models.CharField(
        max_length=64, unique=True
    )  # unique: no duplicate results
    exam_id = models.CharField(max_length=64, db_index=True)
    student_id = models.CharField(max_length=64, db_index=True)
    instructor_id = models.CharField(max_length=64)
    score = models.FloatField()
    total_points_possible = models.FloatField()
    percentage = models.FloatField()
    passing_score = models.FloatField()
    status = models.CharField(max_length=10, choices=Status)
    time_accumulated_seconds = models.PositiveIntegerField()
    submitted_at = models.DateTimeField()
    question_breakdown = models.JSONField(default=list)
    published_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.result_id} {self.attempt_id} {self.status}"
