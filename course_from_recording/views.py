"""
Studio API for the "From a teaching recording" tool, used by the studio-extension MFE.

    POST api/course-from-recording/v1/jobs/                 -> create a job, returns an S3 upload link (409 while
                                                               another recording of the course is in progress).
                                                               With prayer files: multipart, the JSON in "data"
    GET  api/course-from-recording/v1/jobs/?course_id=...   -> the course's latest job (or null), and the upload limit
    GET  api/course-from-recording/v1/jobs/<id>/            -> one job, with links to its outputs
    POST api/course-from-recording/v1/jobs/<id>/start/      -> check the upload is in S3, then queue it
    POST api/course-from-recording/v1/jobs/<id>/speakers/   -> tag the voices the service found, then queue it
    POST api/course-from-recording/v1/jobs/<id>/retry/      -> queue a failed job again
    POST api/course-from-recording/v1/jobs/<id>/transcript-edits/ -> save the author's correction of one line
    POST api/course-from-recording/v1/jobs/<id>/start-over/ -> stop the job and delete its files (the recording too,
                                                               unless keep_recording)
    POST api/course-from-recording/v1/jobs/<id>/reuse-recording/ -> a new job with the recording a started-over job
                                                                    kept, queued straight away (prayer files as
                                                                    for a new job)
    POST api/course-from-recording/v1/jobs/<id>/suggest/      -> queue a transcribed job to suggest a course
    PUT  api/course-from-recording/v1/jobs/<id>/course-draft/ -> save the author's changes to the draft course
    POST api/course-from-recording/v1/jobs/<id>/combine/      -> ask the AI to write two neighbouring lessons as one
    POST api/course-from-recording/v1/jobs/<id>/split/        -> ask the AI to write a lesson as two, split at a line
    POST api/course-from-recording/v1/jobs/<id>/move-line/    -> ask the AI to write two lessons again, the line
                                                                 between them moved
    POST api/course-from-recording/v1/jobs/<id>/rewrite-seen/ -> the author's page has put the lessons written in
    POST api/course-from-recording/v1/jobs/<id>/build/        -> the teacher has reviewed it: cut the audio and
                                                                 write the course

Course authors only. The studio tool service's own endpoints are in views_service.py.
"""

import json
import logging

import redis
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from edx_rest_framework_extensions.auth.jwt.authentication import JwtAuthentication
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from common.djangoapps.student.auth import has_course_author_access
from course_partnerships.helpers import get_course_key_or_error
from xmodule.modulestore.django import modulestore

from . import outline, prayers, rewrite, services
from .models import BUSY_STATUSES, PrayerText, RecordingJob
from .serializers import (
    MAX_SECTION_LESSONS,
    BuildCourseSerializer,
    CombineLessonsSerializer,
    CourseDraftSerializer,
    JobCreateSerializer,
    MoveLineSerializer,
    ReuseRecordingSerializer,
    SpeakerLabelsSerializer,
    SplitLessonSerializer,
    StartOverSerializer,
    TranscriptEditSerializer,
    included_lessons,
)

log = logging.getLogger(__name__)

# More corrections than a 4-hour recording has lines; only there to keep the row a sensible size.
MAX_TRANSCRIPT_EDITS = 5000


def not_configured_response():
    return Response(
        {"error": _("The recording tool is not set up on this server.")}, status=status.HTTP_503_SERVICE_UNAVAILABLE
    )


def forbidden_response():
    return Response({"error": _("You do not have permission to edit this course.")}, status=status.HTTP_403_FORBIDDEN)


def busy_response(course_key, job=None):
    """
    A 409 if another recording of the course (not ``job``) is still on its way into it (running, or waiting for
    the author), else None. One at a time, so two recordings never write into the course at once. Checked when a
    job is created and again when it starts: two uploads can be under way at once (two tabs, two authors), and
    only one of them may go on.
    """
    others = RecordingJob.objects.filter(course_id=course_key, status__in=BUSY_STATUSES)
    if job is not None:
        others = others.exclude(id=job.id)
    if others.exists():
        return Response(
            {"error": _("A recording is already in progress for this course. Finish it or start it over first.")},
            status=status.HTTP_409_CONFLICT,
        )
    return None


def body_and_prayer_files(request):
    """
    The request's JSON body and the prayer files sent with it. With prayer files the request is multipart, and the
    body is the JSON in its "data" field; without, it is plain JSON.
    """
    if not (request.content_type or "").startswith("multipart/"):
        return request.data, []
    try:
        data = json.loads(request.data.get("data") or "{}")
    except ValueError as error:
        raise ValidationError({"data": [_("Send the recording's details as JSON.")]}) from error
    if not isinstance(data, dict):
        raise ValidationError({"data": [_("Send the recording's details as JSON.")]})
    return data, request.FILES.getlist("prayer_files")


def prayers_for_new_job(course_key, keep_ids, files):
    """
    The prayer texts a new job of the course starts with: those of an earlier job the author keeps (``keep_ids``,
    after a start over), then the uploaded files, read and checked. Returns (kept, read, None), or a 400 Response
    for the author as the last item. Nothing is saved yet: the job is created only if every file can be used.
    """
    ids = list(dict.fromkeys(keep_ids))
    kept = sorted(PrayerText.objects.filter(id__in=ids, job__course_id=course_key), key=lambda p: ids.index(p.id))
    if len(kept) != len(ids):
        return None, None, Response(
            {"error": _("A prayer file from last time is no longer there. Remove it, then try again."),
             "field": "prayer_files"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        read = prayers.read_prayer_files(files, kept=len(kept))
    except prayers.PrayerFileError as error:
        return None, None, Response({"error": str(error), "field": "prayer_files"}, status=status.HTTP_400_BAD_REQUEST)
    return kept, read, None


def save_prayers(job, kept, read):
    """The new job's prayer texts: copies of the kept ones, then the uploaded ones, in that order."""
    rows = [(p.name, p.filename, p.text, p.syllables) for p in kept] + list(read)
    PrayerText.objects.bulk_create(
        PrayerText(job=job, name=name, filename=filename, text=text, syllables=syllables, position=position)
        for position, (name, filename, text, syllables) in enumerate(rows)
    )


def stale_draft_response(request, job):
    """
    A 409 if the page's draft isn't the latest saved one (it says which save it follows, ``revision``): another
    tab or author saved since, and this save would undo that. Else None. A request without one isn't checked.
    """
    revision = request.data.get("revision")
    if revision is None or str(revision) == str(job.draft_revision):
        return None
    return Response(
        {"error": _("This course was changed in another tab or by someone else. Reload the page to see the latest."),
         "stale": True},
        status=status.HTTP_409_CONFLICT,
    )


def serialize_job(job):
    return {
        "id": str(job.id),
        "course_id": str(job.course_id),
        "status": job.status,
        "status_label": job.get_status_display(),
        "progress": job.progress,
        "error": job.error,
        "details": job.metadata,
        "original_filename": job.original_filename,
        "file_size": job.file_size,
        "duration_seconds": job.duration_seconds,
        "downloads": services.download_urls(job),
        "speaker_groups": services.speaker_groups_with_urls(job),
        "speaker_labels": job.speaker_labels,
        "transcribed_minutes": job.transcribed_minutes,
        "recording_kept": job.recording_kept,
        "transcript_edits": job.transcript_edits,
        "course_draft": job.course_draft,
        "course_approved": job.course_approved_at is not None,
        "course_sections": job.course_sections,
        # Only once written: the author may have moved or deleted these sections in Studio since.
        "section_numbers": (
            outline.section_numbers(job.course_id, job.course_sections)
            if job.status == RecordingJob.Status.COURSE_READY and job.course_sections
            else None
        ),
        "course_context": job.course_context,
        # Lessons being written again by the AI (combined or split), or just written (course_from_recording.rewrite).
        "lesson_rewrite": rewrite.for_author(job),
        # Which save of the draft this is: the page sends it back with its next change (stale_draft_response).
        "draft_revision": job.draft_revision,
        # What SherabAI wrote for the lessons it wrote again, to reset one to (the rest are in course_suggestion).
        "rewritten_texts": rewrite.suggested_texts(job),
        # The prayers recited in the recording, from the author's files (names only: the texts can be long).
        "prayer_texts": [
            {"id": str(prayer["id"]), "name": prayer["name"]} for prayer in job.prayer_texts.values("id", "name")
        ],
        "created": job.created.isoformat(),
        "modified": job.modified.isoformat(),
    }


# Open edX runs each request in one database transaction (ATOMIC_REQUESTS). Not these: a job must be saved
# before it goes onto the queue, or the service could read it before the change is visible and run the wrong
# step. Views that read and write a job together lock it in their own transaction.atomic() block.
@method_decorator(transaction.non_atomic_requests, name="dispatch")
class AuthorAPIView(APIView):
    authentication_classes = (JwtAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Once the user is known: nothing works without the service's settings.
        services.tool_settings()

    def handle_exception(self, exc):
        if isinstance(exc, services.NotConfigured):
            return not_configured_response()
        return super().handle_exception(exc)

    def get_job(self, request, job_id):
        """Return ``(job, None)``, or ``(None, Response)`` if it doesn't exist or isn't the user's course."""
        job = RecordingJob.objects.filter(id=job_id).first()
        if job is None:
            return None, Response({"error": _("Job not found.")}, status=status.HTTP_404_NOT_FOUND)
        if not has_course_author_access(request.user, job.course_id):
            return None, forbidden_response()
        return job, None

    def queue(self, job, from_status, fail_if_redis_is_down=False, also_set=None, refuse=None):
        """
        Move the job from ``from_status`` to "queued" and onto the service's queue. The move is one
        conditional update, so two requests at once (a double click) queue the job only once.
        ``also_set``: other fields that change with the move (e.g. the author's approval).
        ``refuse``: a check of the job, locked until the move (so nothing changes it in between), that returns a
        Response to stop the move, or None.

        If Redis is down the move is undone (``also_set`` too), or with ``fail_if_redis_is_down`` the job is
        marked failed instead, so the author gets the Retry button (for a job that never was "uploading" for
        them).
        """
        also_set = also_set or {}
        before = {field: getattr(job, field) for field in also_set}
        with transaction.atomic():
            if refuse:
                refused = refuse(RecordingJob.objects.select_for_update().get(id=job.id))
                if refused:
                    return refused
            moved = RecordingJob.objects.filter(id=job.id, status=from_status).update(
                status=RecordingJob.Status.QUEUED, progress=0, error="", modified=timezone.now(), **also_set
            )
        if not moved:
            return Response({"error": _("This job has already been started.")}, status=status.HTTP_409_CONFLICT)
        try:
            services.enqueue(job)
        except redis.RedisError:
            log.exception("Could not queue recording job %s", job.id)
            message = _("The recording could not be queued. Try again in a few minutes.")
            undo = {"status": RecordingJob.Status.FAILED, "error": message} if fail_if_redis_is_down else {
                "status": from_status, **before
            }
            RecordingJob.objects.filter(id=job.id, status=RecordingJob.Status.QUEUED).update(
                **undo, modified=timezone.now()
            )
            if not fail_if_redis_is_down:
                return Response({"error": message}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        job.refresh_from_db()
        return Response({"job": serialize_job(job)})


class JobsView(AuthorAPIView):
    """Create a job, or read a course's latest one."""

    parser_classes = (JSONParser, MultiPartParser)

    def get(self, request):
        course_key, error = get_course_key_or_error(request.query_params.get("course_id"))
        if error:
            return error
        if not has_course_author_access(request.user, course_key):
            return forbidden_response()
        job = RecordingJob.objects.filter(course_id=course_key).first()
        # The course's name, for the tool page's heading, and the upload limit, so the page checks a file against
        # the same limit Studio does.
        course = modulestore().get_course(course_key)
        return Response({
            "job": serialize_job(job) if job else None,
            "course_name": course.display_name_with_default if course else None,
            "max_upload_mb": settings.COURSE_FROM_RECORDING_MAX_UPLOAD_MB,
        })

    def post(self, request):
        body, prayer_files = body_and_prayer_files(request)
        serializer = JobCreateSerializer(data=body)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        course_key, error = get_course_key_or_error(data["course_id"])
        if error:
            return error
        if not has_course_author_access(request.user, course_key):
            return forbidden_response()
        if modulestore().get_course(course_key) is None:
            return Response({"error": _("Course not found.")}, status=status.HTTP_404_NOT_FOUND)
        busy = busy_response(course_key)
        if busy:
            return busy
        kept, read, error = prayers_for_new_job(course_key, data["keep_prayers"], prayer_files)
        if error:
            return error

        with transaction.atomic():
            job = RecordingJob.objects.create(
                course_id=course_key,
                user=request.user,
                metadata=data["details"],
                original_filename=data["filename"],
                content_type=data["content_type"],
                file_size=data["size"],
            )
            save_prayers(job, kept, read)
        return Response(
            {
                "job": serialize_job(job),
                "upload": {
                    "method": "PUT",
                    "url": services.upload_url(job),
                    "headers": {"Content-Type": job.content_type},
                },
            },
            status=status.HTTP_201_CREATED,
        )


class JobDetailView(AuthorAPIView):
    def get(self, request, job_id):
        job, error = self.get_job(request, job_id)
        return error or Response({"job": serialize_job(job)})


class JobStartView(AuthorAPIView):
    """Called by the tool page once the browser has finished uploading."""

    def post(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        if job.status != RecordingJob.Status.UPLOADING:
            return Response({"error": _("This job has already started.")}, status=status.HTTP_409_CONFLICT)
        size = services.uploaded_size(job)
        if size is None:
            return Response({"error": _("The upload is not finished yet.")}, status=status.HTTP_409_CONFLICT)
        if size != job.file_size:
            return Response(
                {"error": _("The uploaded file is not the one this job was created for.")},
                status=status.HTTP_409_CONFLICT,
            )
        busy = busy_response(job.course_id, job)
        if busy:
            return busy
        return self.queue(job, from_status=RecordingJob.Status.UPLOADING)


class JobSpeakersView(AuthorAPIView):
    """The author's tags for the voices the service found; the job then continues with transcription."""

    def post(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        if job.status != RecordingJob.Status.NEEDS_SPEAKER_LABELS:
            return Response(
                {"error": _("This job is not waiting for the voices to be tagged.")}, status=status.HTTP_409_CONFLICT
            )
        serializer = SpeakerLabelsSerializer(data=request.data, context={"speaker_groups": job.speaker_groups})
        serializer.is_valid(raise_exception=True)
        job.speaker_labels = serializer.validated_data["labels"]
        job.save(update_fields=["speaker_labels", "modified"])
        return self.queue(job, from_status=RecordingJob.Status.NEEDS_SPEAKER_LABELS)


class JobRetryView(AuthorAPIView):
    """Queue a failed job again; the service continues from the step that failed."""

    def post(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        if job.status != RecordingJob.Status.FAILED:
            return Response({"error": _("Only a failed job can be retried.")}, status=status.HTTP_409_CONFLICT)
        return self.queue(job, from_status=RecordingJob.Status.FAILED)


class JobTranscriptEditView(AuthorAPIView):
    """The author's correction of one transcript line, saved as they go; the transcript file stays as it was."""

    def post(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        serializer = TranscriptEditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        line, text = str(serializer.validated_data["line"]), serializer.validated_data["text"]
        # Locked while it is read and written back, so two saves at once (two tabs) both keep their line.
        with transaction.atomic():
            job = RecordingJob.objects.select_for_update().get(id=job.id)
            if job.status != RecordingJob.Status.TRANSCRIPT_READY:
                return Response({"error": _("The transcript is not ready yet.")}, status=status.HTTP_409_CONFLICT)
            edits = dict(job.transcript_edits)
            if text is None:
                edits.pop(line, None)
            else:
                edits[line] = text
            if len(edits) > MAX_TRANSCRIPT_EDITS:
                return Response(
                    {"error": _("This transcript has too many corrections to save more.")},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            job.transcript_edits = edits
            job.save(update_fields=["transcript_edits", "modified"])
        return Response({"transcript_edits": job.transcript_edits})


class JobStartOverView(AuthorAPIView):
    """
    Stop the job and delete its files, so the author can start again: with the same recording
    (kept in S3, to reuse without uploading it again) or with a different one (then it is deleted too).
    """

    def post(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        serializer = StartOverSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        keep = serializer.validated_data["keep_recording"]

        # Locked, so a progress report the service is saving at the same moment can't undo the stop
        # (views_service locks the row too).
        with transaction.atomic():
            job = RecordingJob.objects.select_for_update().get(id=job.id)
            if job.status == RecordingJob.Status.UPLOADING:
                # The browser may still be sending the file, which would land after the files were deleted.
                return Response(
                    {"error": _("The recording is still uploading. Start over once it has finished.")},
                    status=status.HTTP_409_CONFLICT,
                )
            # The recording is deleted once the course is written (views_service.ServiceCourseView).
            if keep and job.status == RecordingJob.Status.COURSE_READY:
                return Response(
                    {"error": _("The recording was deleted once the course was made. Upload it again.")},
                    status=status.HTTP_409_CONFLICT,
                )
            # A deleted recording can't come back.
            if keep and job.status == RecordingJob.Status.CANCELLED and not job.recording_kept:
                return Response(
                    {"error": _("The recording is no longer there to keep. Upload it again.")},
                    status=status.HTTP_409_CONFLICT,
                )
            # Stop the job first: the service's next progress report is refused, and it stops and writes nothing
            # more.
            job.status = RecordingJob.Status.CANCELLED
            job.progress = 0
            job.error = ""
            job.results = {}
            job.speaker_groups = []
            job.speaker_labels = {}
            job.transcript_edits = {}
            # A course already written stays in the course outline, with its audio; only the draft goes.
            job.course_draft = {}
            job.course_approved_at = None
            job.lesson_rewrite = {}
            job.rewritten_lessons = {}
            job.recording_kept = keep
            job.save()
        try:
            deleted = services.delete_files(job, keep_recording=keep)
        except (BotoCoreError, ClientError, services.FilesNotDeleted):
            log.exception("Could not delete the files of recording job %s", job.id)
            return Response(
                {
                    "error": _(
                        "The job was stopped, but its files could not all be deleted. Try again in a few minutes."
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        log.info("Recording job %s started over: %s files deleted, recording kept: %s", job.id, deleted, keep)
        return Response({"job": serialize_job(job)})


class JobReuseRecordingView(AuthorAPIView):
    """A new job for the recording a started-over job kept, with the author's details; queued straight away."""

    parser_classes = (JSONParser, MultiPartParser)

    def post(self, request, job_id):
        old, error = self.get_job(request, job_id)
        if error:
            return error
        body, prayer_files = body_and_prayer_files(request)
        serializer = ReuseRecordingSerializer(data=body)
        serializer.is_valid(raise_exception=True)
        kept, read, error = prayers_for_new_job(old.course_id, serializer.validated_data["keep_prayers"], prayer_files)
        if error:
            return error

        # Claim the recording (locked), so two requests at once can't both start a job with it.
        with transaction.atomic():
            old = RecordingJob.objects.select_for_update().get(id=old.id)
            if old.status != RecordingJob.Status.CANCELLED or not old.recording_kept:
                return Response(
                    {"error": _("This recording is no longer kept. Upload it again.")},
                    status=status.HTTP_409_CONFLICT,
                )
            busy = busy_response(old.course_id)
            if busy:
                return busy
            old.recording_kept = False
            old.save(update_fields=["recording_kept", "modified"])
            job = RecordingJob.objects.create(
                course_id=old.course_id,
                user=request.user,
                metadata=serializer.validated_data["details"],
                original_filename=old.original_filename,
                content_type=old.content_type,
                file_size=old.file_size,
            )
            save_prayers(job, kept, read)
        try:
            services.move_recording(old, job)
        except (BotoCoreError, ClientError):
            log.exception("Could not move the recording of job %s to job %s", old.id, job.id)
            job.delete()
            old.recording_kept = True
            old.save(update_fields=["recording_kept", "modified"])
            return Response(
                {"error": _("The recording could not be reused. Try again in a few minutes.")},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        # The recording is in the new job now, so if Redis is down that job fails (with Retry) rather than
        # going back to waiting for an upload that already happened.
        return self.queue(job, from_status=RecordingJob.Status.UPLOADING, fail_if_redis_is_down=True)


class JobSuggestCourseView(AuthorAPIView):
    """Once the transcript is checked: the service suggests a course from it (outline, lessons, questions)."""

    def post(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        if job.status != RecordingJob.Status.TRANSCRIPT_READY:
            return Response({"error": _("The transcript is not ready yet.")}, status=status.HTTP_409_CONFLICT)
        # What the course has now, so the suggestion continues it (empty for a new course).
        return self.queue(
            job,
            from_status=RecordingJob.Status.TRANSCRIPT_READY,
            also_set={"course_context": outline.course_so_far(job.course_id)},
        )


class JobCourseDraftView(AuthorAPIView):
    """
    The author's changes to the suggested course, saved as they go: titles, lessons switched off, summaries,
    key points and questions, and which section each lesson is in (sections split, merged or regrouped, in the
    order of the teaching). The lessons themselves, their order and where each starts and ends can't change,
    except for lessons the AI wrote again, combined or split (course_from_recording.rewrite).
    """

    def put(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        serializer = CourseDraftSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        draft = serializer.validated_data
        with transaction.atomic():
            job = RecordingJob.objects.select_for_update().get(id=job.id)
            if job.status != RecordingJob.Status.COURSE_DRAFT_READY:
                return Response(
                    {"error": _("The course can only be changed here before it is created.")},
                    status=status.HTTP_409_CONFLICT,
                )
            if not rewrite.lessons_fit(draft, job):
                return Response(
                    {"error": _(
                        "Lessons can't be added, removed, reordered or made longer or shorter here; only switched "
                        "off, moved into another section, combined or split."
                    )},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if rewrite.is_writing(job) and not rewrite.still_together(draft, job.lesson_rewrite):
                return Response(
                    {"error": _("SherabAI is writing some lessons again; they stay as they are until it is done.")},
                    status=status.HTTP_409_CONFLICT,
                )
            stale = stale_draft_response(request, job)
            if stale:
                return stale
            job.course_draft = draft
            job.draft_revision += 1
            rewrite.note_saved(job, draft)
            job.save(update_fields=["course_draft", "draft_revision", "lesson_rewrite", "modified"])
        return Response({"course_draft": job.course_draft, "draft_revision": job.draft_revision})


def transcript_of(job):
    """The job's transcript (3-transcript/transcript.json), or a 503 Response if it can't be read just now."""
    try:
        return services.read_json(job, job.results["transcript_json"])
    except (KeyError, ValueError, BotoCoreError, ClientError):
        log.exception("Could not read the transcript of recording job %s", job.id)
        return Response({"error": _("The transcript could not be read. Try again in a few minutes.")},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)


class LessonRewriteView(AuthorAPIView):
    """
    Lessons written again by the AI from the teacher's words in them: two combined into one, one split in two, or
    two with the line between them moved.
    Saves the author's latest draft with the request, then queues the job; the job stays waiting for the author
    meanwhile, and the result comes back on the job (``lesson_rewrite``). One request at a time.
    """

    serializer_class = None
    # Whether ``what`` needs the transcript's lines (to cut a lesson at one of them).
    needs_transcript = False

    def post(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        draft = data["course_draft"]
        # Read before the job is locked, so a slow read never holds up the author's saves or the service's reports.
        # The transcript file doesn't change once the course is being shaped.
        lines = None
        if self.needs_transcript:
            lines = transcript_of(job)
            if isinstance(lines, Response):
                return lines
        with transaction.atomic():
            job = RecordingJob.objects.select_for_update().get(id=job.id)
            if job.status != RecordingJob.Status.COURSE_DRAFT_READY:
                return Response(
                    {"error": _("The course can only be changed here before it is created.")},
                    status=status.HTTP_409_CONFLICT,
                )
            stale = stale_draft_response(request, job)
            if stale:
                return stale
            if rewrite.is_writing(job):
                return Response(
                    {"error": _("SherabAI is already writing some lessons again. Wait for it to finish.")},
                    status=status.HTTP_409_CONFLICT,
                )
            if not rewrite.lessons_fit(draft, job):
                return Response(
                    {"error": _("This draft doesn't match the saved one. Reload the page and try again.")},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            asked = self.what(job, draft, data, lines)
            if isinstance(asked, Response):
                return asked
            rewrite.start(job, draft, **asked)
            job.draft_revision += 1
            job.save(update_fields=[
                "course_draft", "draft_revision", "lesson_rewrite", "rewritten_lessons", "modified",
            ])
        try:
            services.enqueue(job, quick=True)
        except redis.RedisError:
            log.exception("Could not queue recording job %s to write lessons again", job.id)
            message = _("SherabAI couldn't be asked just now. Try again in a few minutes.")
            with transaction.atomic():
                job = RecordingJob.objects.select_for_update().get(id=job.id)
                rewrite.fail(job, message)
                job.save(update_fields=["lesson_rewrite", "modified"])
            return Response({"error": message}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({"job": serialize_job(job)})

    def what(self, job, draft, data, lines):
        """
        The request's kind, the lessons it replaces and the new ones' places; or a Response refusing it. ``lines``:
        the transcript, if ``needs_transcript``.
        """
        raise NotImplementedError


class JobCombineLessonsView(LessonRewriteView):
    """Two neighbouring lessons of a section, both kept, written again as one."""

    serializer_class = CombineLessonsSerializer

    def what(self, job, draft, data, lines):
        pair = rewrite.neighbours(draft, *data["lessons"])
        if pair is None or not all(lesson["include"] for lesson in pair):
            return Response(
                {"error": _("Only two lessons side by side in one section, both kept, can be combined.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return {"kind": rewrite.COMBINE, "originals": list(pair), "parts": [rewrite.combined_part(*pair)]}


class JobSplitLessonView(LessonRewriteView):
    """A kept lesson written again as two, the second starting at a line of its transcript the teacher says."""

    serializer_class = SplitLessonSerializer
    needs_transcript = True

    def what(self, job, draft, data, lines):
        lesson = rewrite.find(draft, data["lesson"])
        if lesson is None or not lesson["include"]:
            return Response({"error": _("Only a lesson that is kept can be split.")},
                            status=status.HTTP_400_BAD_REQUEST)
        # One lesson more: still within its section's limit (switched-off lessons count, as in the draft check),
        # and, when the kept lessons are written as one section, within that one's too.
        full = len(rewrite.section_of(draft, lesson["id"])["lessons"]) >= MAX_SECTION_LESSONS or (
            draft["single_section"] and len(included_lessons(draft)) >= MAX_SECTION_LESSONS
        )
        if full:
            return Response(
                {"error": _("A section can hold at most {count} lessons, so this one can't be split.").format(
                    count=MAX_SECTION_LESSONS)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        parts = rewrite.split_parts(lesson, data["line"], lines, job.transcript_edits or {})
        if parts is None:
            return Response(
                {"error": _("Split a lesson at a line the teacher says, after its first line.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return {"kind": rewrite.SPLIT, "originals": [lesson], "parts": parts, "line": data["line"]}


class JobMoveLineView(LessonRewriteView):
    """
    The line between a kept lesson and the next one in its section, both kept, moved to another line the teacher
    says, in either of them; both are written again from their new lines.
    """

    serializer_class = MoveLineSerializer
    needs_transcript = True

    def what(self, job, draft, data, lines):
        lesson = rewrite.find(draft, data["lesson"])
        section = rewrite.section_of(draft, data["lesson"]) if lesson else None
        ids = [item["id"] for item in section["lessons"]] if section else []
        at = ids.index(lesson["id"]) if lesson else -1
        pair = (lesson, section["lessons"][at + 1]) if section and at + 1 < len(ids) else None
        if pair is None or not all(item["include"] for item in pair):
            return Response(
                {"error": _("The line can only be moved between two lessons side by side in one section, both kept.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        parts = rewrite.moved_parts(*pair, data["line"], lines, job.transcript_edits or {})
        if parts is None:
            return Response(
                {"error": _("Move the line to another line the teacher says, leaving each lesson some of its words.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return {"kind": rewrite.MOVE, "originals": list(pair), "parts": parts, "line": data["line"]}


class JobRewriteSeenView(AuthorAPIView):
    """The author's page has put the lessons written again (request ``id``) in its draft; see rewrite.note_seen."""

    def post(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        with transaction.atomic():
            job = RecordingJob.objects.select_for_update().get(id=job.id)
            rewrite.note_seen(job, str(request.data.get("id") or ""))
            job.save(update_fields=["lesson_rewrite", "modified"])
        return Response({"state": (job.lesson_rewrite or {}).get("state")})


class JobBuildCourseView(AuthorAPIView):
    """The author confirms the teacher has reviewed the outline: cut the lesson audio and write the course."""

    def post(self, request, job_id):
        job, error = self.get_job(request, job_id)
        if error:
            return error
        serializer = BuildCourseSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if job.status != RecordingJob.Status.COURSE_DRAFT_READY:
            return Response({"error": _("This course has already been created.")}, status=status.HTTP_409_CONFLICT)
        if not included_lessons(job.course_draft):
            return Response({"error": _("Keep at least one lesson.")}, status=status.HTTP_400_BAD_REQUEST)
        # The approval is saved with the move to "queued" and undone with it if the job can't be queued, so a
        # draft the author can still change is never marked as reviewed.
        return self.queue(
            job,
            from_status=RecordingJob.Status.COURSE_DRAFT_READY,
            also_set={"course_approved_at": timezone.now()},
            refuse=self.rewrite_pending,
        )

    @staticmethod
    def rewrite_pending(job):
        """
        A 409 while lessons are being written again, or are written but not yet in the saved draft while the ones
        they replace still are (the author's page puts them in within a few seconds): created now, the course would
        leave them out. Else None.
        """
        request = rewrite.current(job)
        if request.get("state") == rewrite.WRITING or (
            request.get("state") == rewrite.DONE and rewrite.still_together(job.course_draft, request)
        ):
            return Response(
                {"error": _("SherabAI is still writing some lessons again. Create the course once it is done.")},
                status=status.HTTP_409_CONFLICT,
            )
        return None
