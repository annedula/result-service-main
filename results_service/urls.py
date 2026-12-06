from django.urls import path  # noqa: EXE002

from . import views

# Mounted at /api/v1/results/ in config/urls.py
urlpatterns = [
    path("", views.create_result),
    path("attempts/<str:attempt_id>/", views.attempt_result),
    path("students/<str:student_id>/", views.student_history),
    path("exams/<str:exam_id>/", views.exam_results),
    path("exams/<str:exam_id>/export/", views.export_exam_results),
    path("exams/<str:exam_id>/me/", views.my_exam_result),
]
