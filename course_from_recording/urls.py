"""
URL routes for the "From a teaching recording" tool (CMS).

Mounted at the site root (REGEX "^") via the plugin config in apps.py, so the
absolute paths are e.g. ``/api/course-from-recording/v1/jobs/`` on the Studio host.
"""

from django.urls import path

from .views import (
    JobBuildCourseView,
    JobCombineLessonsView,
    JobMoveLineView,
    JobRewriteSeenView,
    JobSplitLessonView,
    JobCourseDraftView,
    JobDetailView,
    JobRetryView,
    JobReuseRecordingView,
    JobSpeakersView,
    JobStartOverView,
    JobStartView,
    JobsView,
    JobSuggestCourseView,
    JobTranscriptEditView,
)
from .views_service import ServiceCourseView, ServiceJobView, ServicePrayersView, ServiceRewrittenLessonsView

app_name = "course_from_recording"

urlpatterns = [
    path("api/course-from-recording/v1/jobs/", JobsView.as_view(), name="jobs"),
    path("api/course-from-recording/v1/jobs/<uuid:job_id>/", JobDetailView.as_view(), name="job"),
    path("api/course-from-recording/v1/jobs/<uuid:job_id>/start/", JobStartView.as_view(), name="job-start"),
    path("api/course-from-recording/v1/jobs/<uuid:job_id>/speakers/", JobSpeakersView.as_view(), name="job-speakers"),
    path("api/course-from-recording/v1/jobs/<uuid:job_id>/retry/", JobRetryView.as_view(), name="job-retry"),
    path(
        "api/course-from-recording/v1/jobs/<uuid:job_id>/transcript-edits/",
        JobTranscriptEditView.as_view(),
        name="job-transcript-edits",
    ),
    path(
        "api/course-from-recording/v1/jobs/<uuid:job_id>/start-over/", JobStartOverView.as_view(), name="job-start-over"
    ),
    path(
        "api/course-from-recording/v1/jobs/<uuid:job_id>/reuse-recording/",
        JobReuseRecordingView.as_view(),
        name="job-reuse-recording",
    ),
    path(
        "api/course-from-recording/v1/jobs/<uuid:job_id>/suggest/", JobSuggestCourseView.as_view(), name="job-suggest"
    ),
    path(
        "api/course-from-recording/v1/jobs/<uuid:job_id>/course-draft/",
        JobCourseDraftView.as_view(),
        name="job-course-draft",
    ),
    path(
        "api/course-from-recording/v1/jobs/<uuid:job_id>/combine/", JobCombineLessonsView.as_view(), name="job-combine"
    ),
    path("api/course-from-recording/v1/jobs/<uuid:job_id>/split/", JobSplitLessonView.as_view(), name="job-split"),
    path(
        "api/course-from-recording/v1/jobs/<uuid:job_id>/move-line/", JobMoveLineView.as_view(), name="job-move-line"
    ),
    path(
        "api/course-from-recording/v1/jobs/<uuid:job_id>/rewrite-seen/",
        JobRewriteSeenView.as_view(),
        name="job-rewrite-seen",
    ),
    path("api/course-from-recording/v1/jobs/<uuid:job_id>/build/", JobBuildCourseView.as_view(), name="job-build"),
    path("api/course-from-recording/v1/service/jobs/<uuid:job_id>/", ServiceJobView.as_view(), name="service-job"),
    path(
        "api/course-from-recording/v1/service/jobs/<uuid:job_id>/course/",
        ServiceCourseView.as_view(),
        name="service-job-course",
    ),
    path(
        "api/course-from-recording/v1/service/jobs/<uuid:job_id>/rewritten/",
        ServiceRewrittenLessonsView.as_view(),
        name="service-job-rewritten",
    ),
    path(
        "api/course-from-recording/v1/service/jobs/<uuid:job_id>/prayers/",
        ServicePrayersView.as_view(),
        name="service-job-prayers",
    ),
]
