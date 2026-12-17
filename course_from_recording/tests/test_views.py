"""
Tests for the Studio API (views.py). Run under CMS test settings.
"""

import json
from unittest import mock

import redis
from botocore.exceptions import ClientError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from opaque_keys.edx.keys import CourseKey
from rest_framework.test import APIClient

from common.djangoapps.student.tests.factories import UserFactory
from course_from_recording import services, views
from course_from_recording.models import PrayerText, RecordingJob
from course_from_recording.tests import views_outside_transactions
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

CONFIG = {
    "REDIS_URL": "redis://redis:6379/3",
    "QUEUE": "studio_tool_service:jobs",
    "BUCKET": "test-bucket",
    "PREFIX": "studio-tools",
    "TOKEN": "secret-token",
    "MAX_RECORDING_MINUTES": 240,
}


@override_settings(STUDIO_TOOL_SERVICE=CONFIG, COURSE_FROM_RECORDING_MAX_UPLOAD_MB=100)
class StudioJobsAPITest(ModuleStoreTestCase):
    """api/course-from-recording/v1/jobs/..."""

    def setUp(self):
        super().setUp()
        self.course = CourseFactory.create()
        self.client = APIClient()
        self.client.force_authenticate(self.user)  # ModuleStoreTestCase's user is global staff
        views_outside_transactions(self)

        self.s3 = mock.MagicMock()
        self.s3.generate_presigned_url.return_value = "https://s3.example/signed"
        self.redis = mock.MagicMock()
        for name, fake in (("s3_client", self.s3), ("redis_client", self.redis)):
            patcher = mock.patch(f"course_from_recording.services.{name}", return_value=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def create_payload(self, **changes):
        payload = {
            "course_id": str(self.course.id),
            "filename": "Day 1 Morning.MP3",
            "content_type": "audio/mpeg",
            "size": 50 * 1024 * 1024,
            "consent": True,
            "details": {
                "teacher": "Geshe Tenzin",
                "multiple_speakers": True,
                "teacher_language": "bo",
                "translator_language": "Ladakhi",
                "text": "Bodhicaryavatara",
            },
        }
        payload.update(changes)
        return payload

    def create(self, **changes):
        return self.client.post(reverse("course_from_recording:jobs"), self.create_payload(**changes), format="json")

    def make_job(self, **fields):
        values = {
            "course_id": self.course.id,
            "user": self.user,
            "original_filename": "teaching.mp3",
            "content_type": "audio/mpeg",
            "file_size": 1000,
        }
        values.update(fields)
        return RecordingJob.objects.create(**values)

    def post_action(self, name, job):
        return self.client.post(reverse(f"course_from_recording:{name}", kwargs={"job_id": job.id}))

    # Create

    def test_create_returns_a_signed_upload_link_for_the_jobs_folder(self):
        response = self.create()

        assert response.status_code == 201
        job = RecordingJob.objects.get()
        assert response.data["job"]["id"] == str(job.id)
        assert response.data["job"]["status"] == "uploading"
        assert response.data["upload"] == {
            "method": "PUT",
            "url": "https://s3.example/signed",
            "headers": {"Content-Type": "audio/mpeg"},
        }
        self.s3.generate_presigned_url.assert_called_once()
        params = self.s3.generate_presigned_url.call_args.kwargs["Params"]
        assert params == {
            "Bucket": "test-bucket",
            "Key": f"{job.folder}/0-original/day-1-morning.mp3",
            "ContentType": "audio/mpeg",
            "ContentLength": 50 * 1024 * 1024,
        }
        # One folder per course, then one per recording: date, file name and short id.
        course = str(self.course.id).split(":", 1)[1].replace("+", "-")
        assert job.folder == (
            f"studio-tools/course-from-recording/{course}/{job.created:%Y-%m-%d}_day-1-morning_{job.id.hex[:8]}"
        )
        assert job.metadata["teacher"] == "Geshe Tenzin"
        assert job.user == self.user

    def test_create_rejects_files_that_are_not_audio(self):
        assert self.create(filename="slides.pdf").status_code == 400
        assert self.create(content_type="application/pdf").status_code == 400
        assert not RecordingJob.objects.exists()

    def test_create_needs_consent_and_a_teacher(self):
        details = self.create_payload()["details"]
        assert self.create(consent=False).status_code == 400
        assert self.create(details={**details, "teacher": ""}).status_code == 400

    def test_create_needs_the_speakers_and_the_teachers_language(self):
        details = self.create_payload()["details"]
        for missing in ("multiple_speakers", "teacher_language"):
            without = {key: value for key, value in details.items() if key != missing}
            assert self.create(details=without).status_code == 400, missing

    def test_only_tibetan_and_english_teachers_are_supported(self):
        details = self.create_payload()["details"]
        response = self.create(details={**details, "teacher_language": "hi"})

        assert response.status_code == 400
        assert response.data["details"]["teacher_language"] == [
            "Only Tibetan and English recordings are supported for now."
        ]
        assert self.create(details={**details, "teacher_language": "en"}).status_code == 201

    def test_one_speaker_has_no_translator(self):
        details = self.create_payload()["details"]
        self.create(details={**details, "multiple_speakers": False})

        assert RecordingJob.objects.get().metadata == {
            "teacher": "Geshe Tenzin",
            "multiple_speakers": False,
            "teacher_language": "bo",
            "text": "Bodhicaryavatara",
        }

    def test_create_rejects_files_over_the_size_limit(self):
        response = self.create(size=101 * 1024 * 1024)
        assert response.status_code == 400
        assert "size" in response.data

    def test_create_for_a_missing_course_is_not_found(self):
        assert self.create(course_id="course-v1:Nope+Nope+2026").status_code == 404

    def test_one_recording_at_a_time_per_course(self):
        for busy in ("queued", "transcribing", "needs_speaker_labels", "transcript_ready", "course_draft_ready",
                     "writing_course"):
            job = self.make_job(status=busy)
            response = self.create()
            assert response.status_code == 409, busy
            assert "already in progress" in response.data["error"]
            job.delete()
        assert not RecordingJob.objects.exists()
        self.s3.generate_presigned_url.assert_not_called()

    def test_another_recording_once_the_last_is_done(self):
        # A finished course, a failure, a start-over or an upload that never finished don't block the next one.
        for done in ("course_ready", "failed", "cancelled", "uploading"):
            self.make_job(status=done)
        assert self.create().status_code == 201

    def test_a_recording_in_progress_in_another_course_doesnt_block(self):
        self.make_job(status="transcribing", course_id=CourseFactory.create().id)
        assert self.create().status_code == 201

    def test_non_author_is_forbidden(self):
        job = self.make_job()
        self.client.force_authenticate(UserFactory())
        assert self.create().status_code == 403
        assert self.client.get(reverse("course_from_recording:job", kwargs={"job_id": job.id})).status_code == 403
        assert self.post_action("job-start", job).status_code == 403

    def test_anonymous_is_rejected(self):
        self.client.force_authenticate(None)
        assert self.create().status_code == 401

    @override_settings(STUDIO_TOOL_SERVICE={})
    def test_tool_not_set_up_on_the_server(self):
        assert self.create().status_code == 503

    # Read

    def test_latest_job_of_the_course(self):
        url = reverse("course_from_recording:jobs")
        assert self.client.get(url, {"course_id": str(self.course.id)}).data == {
            "job": None, "course_name": self.course.display_name_with_default, "max_upload_mb": 100,
        }

        self.make_job(original_filename="old.mp3")
        newer = self.make_job(original_filename="new.mp3")
        self.make_job(course_id=CourseKey.from_string("course-v1:Other+Course+2026"))

        response = self.client.get(url, {"course_id": str(self.course.id)})
        assert response.data["job"]["id"] == str(newer.id)

    def test_a_finished_job_says_where_its_sections_are_today(self):
        kept = BlockFactory.create(parent=self.course, category="chapter", display_name="Kept")
        deleted = BlockFactory.create(parent=self.course, category="chapter", display_name="Deleted")
        job = self.make_job(status="course_ready", course_sections=[str(deleted.location), str(kept.location)])
        modulestore().delete_item(deleted.location, self.user.id)

        response = self.client.get(reverse("course_from_recording:job", kwargs={"job_id": job.id}))

        assert response.data["job"]["section_numbers"] == [None, 1]

    def test_only_a_finished_job_looks_at_the_outline(self):
        job = self.make_job(status="writing_course")
        with mock.patch("course_from_recording.views.outline.section_numbers") as numbers:
            response = self.client.get(reverse("course_from_recording:job", kwargs={"job_id": job.id}))
        assert response.data["job"]["section_numbers"] is None
        numbers.assert_not_called()

    def test_job_lists_download_links_for_its_outputs(self):
        job = self.make_job(status="transcript_ready", results={"transcript": "3-transcript/transcript.txt"})

        response = self.client.get(reverse("course_from_recording:job", kwargs={"job_id": job.id}))

        assert response.data["job"]["downloads"] == {"transcript": "https://s3.example/signed"}
        params = self.s3.generate_presigned_url.call_args.kwargs["Params"]
        assert params["Key"] == f"{services.job_folder(job)}/3-transcript/transcript.txt"

    # Start and retry

    def test_start_queues_the_job_once_the_upload_is_in_s3(self):
        job = self.make_job()
        self.s3.head_object.return_value = {"ContentLength": 1000}

        response = self.post_action("job-start", job)

        assert response.status_code == 200
        assert response.data["job"]["status"] == "queued"
        self.redis.lpush.assert_called_once_with("studio_tool_service:jobs", f"course_from_recording:{job.id}")

    def test_only_one_of_two_uploads_under_way_at_once_can_start(self):
        # Two tabs (or two authors) each uploaded a recording: whichever starts first goes on, the other waits.
        first, second = self.make_job(), self.make_job()
        self.s3.head_object.return_value = {"ContentLength": 1000}

        assert self.post_action("job-start", first).status_code == 200
        response = self.post_action("job-start", second)

        assert response.status_code == 409
        assert "already in progress" in response.data["error"]
        second.refresh_from_db()
        assert second.status == "uploading"  # can still start once the first is done
        self.redis.lpush.assert_called_once_with("studio_tool_service:jobs", f"course_from_recording:{first.id}")

        first.status = "course_ready"
        first.save()
        assert self.post_action("job-start", second).status_code == 200

    def test_start_before_the_upload_finished(self):
        job = self.make_job()
        self.s3.head_object.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadObject")

        assert self.post_action("job-start", job).status_code == 409
        job.refresh_from_db()
        assert job.status == "uploading"
        self.redis.lpush.assert_not_called()

    def test_start_with_a_different_file_than_declared(self):
        job = self.make_job()
        self.s3.head_object.return_value = {"ContentLength": 999}

        assert self.post_action("job-start", job).status_code == 409
        self.redis.lpush.assert_not_called()

    def test_start_twice(self):
        job = self.make_job(status="queued")
        assert self.post_action("job-start", job).status_code == 409

    def test_a_job_another_request_already_queued_is_queued_once(self):
        # The status check passed (a double click), but the other request queued the job first.
        job = self.make_job()
        RecordingJob.objects.filter(id=job.id).update(status="queued")
        view = views.JobStartView()
        assert view.queue(job, from_status="uploading").status_code == 409
        self.redis.lpush.assert_not_called()

    def test_start_when_redis_is_down_leaves_the_job_waiting(self):
        job = self.make_job()
        self.s3.head_object.return_value = {"ContentLength": 1000}
        self.redis.lpush.side_effect = redis.ConnectionError("down")

        assert self.post_action("job-start", job).status_code == 503
        job.refresh_from_db()
        assert job.status == "uploading"

    def test_retry_queues_a_failed_job_again(self):
        job = self.make_job(status="failed", error="Monlam timed out", progress=40)

        response = self.post_action("job-retry", job)

        assert response.status_code == 200
        job.refresh_from_db()
        assert (job.status, job.error, job.progress) == ("queued", "", 0)
        self.redis.lpush.assert_called_once()

    def test_only_failed_jobs_can_be_retried(self):
        job = self.make_job(status="transcribing")
        assert self.post_action("job-retry", job).status_code == 409

    # Tagging the voices

    def waiting_job(self):
        return self.make_job(
            status="needs_speaker_labels",
            metadata={"teacher": "Geshe Tenzin", "multiple_speakers": True, "teacher_language": "bo"},
            speaker_groups=[
                {"group": "1", "minutes": 95.5, "samples": ["1-voices/samples/voice-1_sample-1.mp3"]},
                {
                    "group": "2",
                    "minutes": 80.0,
                    "samples": ["1-voices/samples/voice-2_sample-1.mp3", "1-voices/samples/voice-2_sample-2.mp3"],
                },
                {"group": "3", "minutes": 4.0, "samples": ["1-voices/samples/voice-3_sample-1.mp3"]},
            ],
        )

    def tag(self, job, labels):
        url = reverse("course_from_recording:job-speakers", kwargs={"job_id": job.id})
        return self.client.post(url, {"labels": labels}, format="json")

    def test_job_lists_the_voices_with_links_to_their_samples(self):
        job = self.waiting_job()

        groups = self.client.get(reverse("course_from_recording:job", kwargs={"job_id": job.id})).data["job"][
            "speaker_groups"
        ]

        assert [(group["group"], group["minutes"]) for group in groups] == [("1", 95.5), ("2", 80.0), ("3", 4.0)]
        assert groups[1]["samples"] == ["https://s3.example/signed", "https://s3.example/signed"]
        keys = [call.kwargs["Params"]["Key"] for call in self.s3.generate_presigned_url.call_args_list]
        assert f"{services.job_folder(job)}/1-voices/samples/voice-2_sample-2.mp3" in keys

    def test_tagging_the_voices_queues_the_job_again(self):
        job = self.waiting_job()

        response = self.tag(job, {"1": "teacher", "2": "translator", "3": "chanting"})

        assert response.status_code == 200
        job.refresh_from_db()
        assert job.status == "queued"
        assert job.speaker_labels == {"1": "teacher", "2": "translator", "3": "chanting"}
        self.redis.lpush.assert_called_once_with("studio_tool_service:jobs", f"course_from_recording:{job.id}")

    def test_the_same_voice_split_in_two_can_both_be_the_teacher(self):
        job = self.waiting_job()
        assert self.tag(job, {"1": "teacher", "2": "teacher", "3": "other"}).status_code == 200

    def test_every_voice_needs_a_tag(self):
        job = self.waiting_job()
        assert self.tag(job, {"1": "teacher", "2": "translator"}).status_code == 400
        assert self.tag(job, {"1": "teacher", "2": "translator", "3": "other", "9": "other"}).status_code == 400

    def test_at_least_one_voice_is_the_teacher(self):
        job = self.waiting_job()
        response = self.tag(job, {"1": "translator", "2": "translator", "3": "chanting"})
        assert response.status_code == 400
        assert response.data["labels"] == ["Tag at least one voice as the teacher."]

    def test_only_known_tags(self):
        job = self.waiting_job()
        assert self.tag(job, {"1": "teacher", "2": "audience", "3": "other"}).status_code == 400

    def test_tagging_only_when_the_job_is_waiting_for_it(self):
        job = self.make_job(status="transcribing")
        assert self.tag(job, {"1": "teacher"}).status_code == 409

    # Starting over

    def start_over(self, job, **body):
        url = reverse("course_from_recording:job-start-over", kwargs={"job_id": job.id})
        return self.client.post(url, body, format="json")

    def files_in_folder(self, job, *paths):
        """S3 lists these files (inside the job's folder) for the job."""
        self.s3.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": f"{services.job_folder(job)}/{path}"} for path in paths]}
        ]

    def deleted_keys(self):
        return [
            item["Key"]
            for call in self.s3.delete_objects.call_args_list
            for item in call.kwargs["Delete"]["Objects"]
        ]

    def test_start_over_stops_the_job_and_deletes_its_files_but_keeps_the_recording(self):
        job = self.make_job(
            status="transcribing",
            progress=40,
            results={"timeline": "1-voices/timeline.json"},
            speaker_groups=[{"group": "1", "minutes": 3.0, "samples": ["1-voices/samples/voice-1_sample-1.mp3"]}],
            speaker_labels={"1": "teacher"},
            transcribed_minutes=12.5,
        )
        job.folder = services.new_job_folder(job)
        job.save()
        self.files_in_folder(job, "0-original/teaching.mp3", "job.json", "1-voices/timeline.json", "2-clean/clean.flac")

        response = self.start_over(job)

        assert response.status_code == 200
        data = response.data["job"]
        assert (data["status"], data["recording_kept"], data["transcribed_minutes"]) == ("cancelled", True, 12.5)
        job.refresh_from_db()
        assert (job.results, job.speaker_groups, job.speaker_labels, job.progress) == ({}, [], {}, 0)
        folder = services.job_folder(job)
        assert sorted(self.deleted_keys()) == [
            f"{folder}/1-voices/timeline.json", f"{folder}/2-clean/clean.flac", f"{folder}/job.json"
        ]
        self.s3.get_paginator.return_value.paginate.assert_called_once_with(Bucket="test-bucket", Prefix=f"{folder}/")

    def test_start_over_with_a_different_recording_deletes_the_recording_too(self):
        job = self.make_job(status="failed")
        self.files_in_folder(job, "0-original/teaching.mp3", "job.json")

        response = self.start_over(job, keep_recording=False)

        assert response.status_code == 200
        assert response.data["job"]["recording_kept"] is False
        assert f"{services.job_folder(job)}/0-original/teaching.mp3" in self.deleted_keys()

    def test_after_keeping_the_recording_the_author_can_still_choose_a_different_one(self):
        job = self.make_job(status="cancelled", recording_kept=True)
        self.files_in_folder(job, "0-original/teaching.mp3")

        assert self.start_over(job, keep_recording=False).status_code == 200
        job.refresh_from_db()
        assert not job.recording_kept
        assert self.deleted_keys() == [f"{services.job_folder(job)}/0-original/teaching.mp3"]

    def test_a_deleted_recording_cant_be_kept(self):
        job = self.make_job(status="cancelled", recording_kept=False)
        assert self.start_over(job).status_code == 409
        self.s3.delete_objects.assert_not_called()

    def test_a_finished_course_has_no_recording_left_to_keep(self):
        # Its files were deleted when the course was written.
        job = self.make_job(status="course_ready")
        assert self.start_over(job).status_code == 409
        self.s3.delete_objects.assert_not_called()
        job.refresh_from_db()
        assert job.status == "course_ready"

        assert self.start_over(job, keep_recording=False).status_code == 200

    def test_no_start_over_while_the_recording_is_uploading(self):
        # The upload could land after the files were deleted, and stay in S3 for good.
        job = self.make_job(status="uploading")
        for keep in (True, False):
            assert self.start_over(job, keep_recording=keep).status_code == 409
        self.s3.delete_objects.assert_not_called()
        job.refresh_from_db()
        assert job.status == "uploading"

    def test_start_over_when_s3_keeps_some_files_says_so(self):
        # S3 answers 200 and lists the files it could not delete.
        job = self.make_job(status="cleaning")
        self.files_in_folder(job, "job.json")
        self.s3.delete_objects.return_value = {"Errors": [{"Key": "job.json", "Code": "AccessDenied"}]}

        assert self.start_over(job).status_code == 503
        job.refresh_from_db()
        assert job.status == "cancelled"

    def test_start_over_when_s3_fails_still_stops_the_job(self):
        job = self.make_job(status="cleaning")
        self.s3.get_paginator.side_effect = ClientError({"Error": {"Code": "500"}}, "ListObjectsV2")

        assert self.start_over(job).status_code == 503
        job.refresh_from_db()
        assert job.status == "cancelled"

    def test_only_authors_can_start_over(self):
        job = self.make_job(status="failed")
        self.client.force_authenticate(UserFactory())
        assert self.start_over(job).status_code == 403

    def reuse(self, job, **changes):
        url = reverse("course_from_recording:job-reuse-recording", kwargs={"job_id": job.id})
        payload = {"consent": True, "details": self.create_payload()["details"]}
        payload.update(changes)
        return self.client.post(url, payload, format="json")

    def test_a_kept_recording_starts_a_new_job_without_uploading_it_again(self):
        old = self.make_job(status="cancelled", recording_kept=True, file_size=1234)
        old.folder = services.new_job_folder(old)
        old.save()
        details = {**self.create_payload()["details"], "multiple_speakers": False}

        response = self.reuse(old, details=details)

        assert response.status_code == 200
        new = RecordingJob.objects.exclude(id=old.id).get()
        assert response.data["job"]["id"] == str(new.id)
        assert (new.status, new.original_filename, new.file_size) == ("queued", "teaching.mp3", 1234)
        assert new.metadata["multiple_speakers"] is False
        assert new.folder != old.folder
        self.s3.copy.assert_called_once_with(
            {"Bucket": "test-bucket", "Key": f"{old.folder}/0-original/teaching.mp3"},
            "test-bucket",
            f"{new.folder}/0-original/teaching.mp3",
        )
        self.s3.delete_object.assert_called_once_with(Bucket="test-bucket", Key=f"{old.folder}/0-original/teaching.mp3")
        old.refresh_from_db()
        assert not old.recording_kept
        self.redis.lpush.assert_called_once_with("studio_tool_service:jobs", f"course_from_recording:{new.id}")
        # The page shows the newest job of the course: the new one.
        latest = self.client.get(reverse("course_from_recording:jobs"), {"course_id": str(self.course.id)})
        assert latest.data["job"]["id"] == str(new.id)

    def test_reuse_needs_a_kept_recording(self):
        for job in (self.make_job(status="failed"), self.make_job(status="cancelled", recording_kept=False)):
            assert self.reuse(job).status_code == 409
        self.s3.copy.assert_not_called()

    def test_reuse_waits_for_a_recording_in_progress(self):
        old = self.make_job(status="cancelled", recording_kept=True)
        self.make_job(status="transcribing")

        assert self.reuse(old).status_code == 409

        old.refresh_from_db()
        assert old.recording_kept  # still there for when the other recording is done
        self.s3.copy.assert_not_called()

    def test_reuse_needs_consent_and_valid_details(self):
        old = self.make_job(status="cancelled", recording_kept=True)
        assert self.reuse(old, consent=False).status_code == 400
        assert self.reuse(old, details={"teacher": ""}).status_code == 400
        assert RecordingJob.objects.count() == 1

    def test_reuse_when_redis_is_down_fails_the_new_job_so_it_can_be_retried(self):
        old = self.make_job(status="cancelled", recording_kept=True)
        self.redis.lpush.side_effect = redis.ConnectionError("down")

        response = self.reuse(old)

        assert response.status_code == 200
        new = RecordingJob.objects.exclude(id=old.id).get()
        assert response.data["job"]["id"] == str(new.id)
        assert (new.status, new.error) == ("failed", "The recording could not be queued. Try again in a few minutes.")
        old.refresh_from_db()
        assert not old.recording_kept  # the recording is in the new job now

    def test_reuse_when_the_copy_fails_keeps_the_old_job_as_it_was(self):
        old = self.make_job(status="cancelled", recording_kept=True)
        self.s3.copy.side_effect = ClientError({"Error": {"Code": "500"}}, "CopyObject")

        assert self.reuse(old).status_code == 503
        assert RecordingJob.objects.count() == 1
        old.refresh_from_db()
        assert old.recording_kept

    # Prayer texts

    VERSE = "བྱང་ཆུབ་སེམས་མཆོག་རིན་པོ་ཆེ། །མ་སྐྱེས་པ་རྣམས་སྐྱེ་གྱུར་ཅིག །"

    def prayer_file(self, name="Dedication.txt", text=None):
        return SimpleUploadedFile(name, (text or self.VERSE).encode(), content_type="text/plain")

    def multipart(self, url, payload, files):
        return self.client.post(url, {"data": json.dumps(payload), "prayer_files": files}, format="multipart")

    def create_with_prayers(self, files, **changes):
        return self.multipart(reverse("course_from_recording:jobs"), self.create_payload(**changes), files)

    def add_prayer(self, job, name="Heart Sutra", position=0):
        return PrayerText.objects.create(
            job=job, name=name, filename=f"{name}.txt", text=self.VERSE, syllables=14, position=position
        )

    def test_create_with_prayer_files_keeps_their_text(self):
        response = self.create_with_prayers([self.prayer_file("Heart Sutra.txt"), self.prayer_file()])

        assert response.status_code == 201
        job = RecordingJob.objects.get()
        assert [(p.name, p.filename, p.text, p.syllables) for p in job.prayer_texts.all()] == [
            ("Heart Sutra", "Heart Sutra.txt", self.VERSE, 14), ("Dedication", "Dedication.txt", self.VERSE, 14),
        ]
        assert [prayer["name"] for prayer in response.data["job"]["prayer_texts"]] == ["Heart Sutra", "Dedication"]
        assert job.metadata["teacher"] == "Geshe Tenzin"  # the details came in the "data" field

    def test_a_job_without_prayers_has_none(self):
        assert self.create().data["job"]["prayer_texts"] == []

    def test_a_prayer_file_that_cant_be_used_creates_no_job(self):
        for files in (
            [self.prayer_file(text="Only English here, nothing to match the chanting to.")],
            [self.prayer_file("prayer.pdf")],
            [self.prayer_file(f"{n}.txt") for n in range(6)],
        ):
            response = self.create_with_prayers(files)
            assert response.status_code == 400
            assert response.data["field"] == "prayer_files"
        assert not RecordingJob.objects.exists()
        assert not PrayerText.objects.exists()

    def test_the_details_must_be_json_in_a_multipart_request(self):
        url = reverse("course_from_recording:jobs")
        response = self.client.post(url, {"data": "not json", "prayer_files": [self.prayer_file()]}, format="multipart")
        assert response.status_code == 400
        assert not RecordingJob.objects.exists()

    def test_a_new_job_keeps_the_prayers_of_the_job_started_over(self):
        old = self.make_job(status="cancelled")
        first, second = self.add_prayer(old, "Heart Sutra"), self.add_prayer(old, "Refuge", 1)

        payload = self.create_payload(keep_prayers=[str(second.id)])
        response = self.multipart(reverse("course_from_recording:jobs"), payload, [self.prayer_file()])

        assert response.status_code == 201
        new = RecordingJob.objects.exclude(id=old.id).get()
        assert [p.name for p in new.prayer_texts.all()] == ["Refuge", "Dedication"]  # kept first, then new
        assert [p.name for p in old.prayer_texts.all()] == ["Heart Sutra", "Refuge"]  # copied, not moved
        assert first.id not in {p.id for p in new.prayer_texts.all()}
        # As plain JSON too, when only kept prayers come along.
        RecordingJob.objects.filter(id=new.id).update(status="cancelled")
        assert self.create(keep_prayers=[str(first.id)]).status_code == 201
        assert [p.name for p in RecordingJob.objects.first().prayer_texts.all()] == ["Heart Sutra"]

    def test_prayers_of_another_course_cant_be_kept(self):
        other = self.make_job(status="cancelled", course_id=CourseKey.from_string("course-v1:Other+x+2026"))
        prayer = self.add_prayer(other)

        response = self.create(keep_prayers=[str(prayer.id)])

        assert response.status_code == 400
        assert "no longer there" in response.data["error"]
        assert RecordingJob.objects.count() == 1

    def test_kept_and_new_prayers_together_are_at_most_five(self):
        old = self.make_job(status="cancelled")
        kept = [str(self.add_prayer(old, f"P{n}", n).id) for n in range(3)]
        payload = self.create_payload(keep_prayers=kept)
        files = [self.prayer_file(f"{n}.txt") for n in range(3)]
        assert self.multipart(reverse("course_from_recording:jobs"), payload, files).status_code == 400

    def test_reusing_a_recording_keeps_and_adds_prayers(self):
        old = self.make_job(status="cancelled", recording_kept=True)
        old.folder = services.new_job_folder(old)
        old.save()
        prayer = self.add_prayer(old)
        url = reverse("course_from_recording:job-reuse-recording", kwargs={"job_id": old.id})
        payload = {"consent": True, "details": self.create_payload()["details"], "keep_prayers": [str(prayer.id)]}

        response = self.multipart(url, payload, [self.prayer_file()])

        assert response.status_code == 200
        new = RecordingJob.objects.exclude(id=old.id).get()
        assert new.status == "queued"
        assert [p.name for p in new.prayer_texts.all()] == ["Heart Sutra", "Dedication"]

    def test_reuse_with_a_bad_prayer_file_keeps_the_recording_for_another_try(self):
        old = self.make_job(status="cancelled", recording_kept=True)
        url = reverse("course_from_recording:job-reuse-recording", kwargs={"job_id": old.id})
        payload = {"consent": True, "details": self.create_payload()["details"]}

        assert self.multipart(url, payload, [self.prayer_file("x.pdf")]).status_code == 400

        old.refresh_from_db()
        assert old.recording_kept and RecordingJob.objects.count() == 1
        self.s3.copy.assert_not_called()

    def test_reuse_when_the_copy_fails_leaves_no_prayers_behind(self):
        old = self.make_job(status="cancelled", recording_kept=True)
        self.s3.copy.side_effect = ClientError({"Error": {"Code": "500"}}, "CopyObject")
        url = reverse("course_from_recording:job-reuse-recording", kwargs={"job_id": old.id})
        payload = {"consent": True, "details": self.create_payload()["details"]}

        assert self.multipart(url, payload, [self.prayer_file()]).status_code == 503
        assert not PrayerText.objects.exists()

    def test_starting_over_keeps_the_prayers(self):
        job = self.make_job(status="transcript_ready")
        self.add_prayer(job)
        self.s3.get_paginator.return_value.paginate.return_value = [{"Contents": []}]

        response = self.start_over(job)

        assert response.status_code == 200
        assert [prayer["name"] for prayer in response.data["job"]["prayer_texts"]] == ["Heart Sutra"]

    # Correcting the transcript

    def correct(self, job, **body):
        url = reverse("course_from_recording:job-transcript-edits", kwargs={"job_id": job.id})
        return self.client.post(url, body, format="json")

    def test_corrections_are_kept_by_line_and_can_be_undone(self):
        job = self.make_job(status="transcript_ready")

        assert self.correct(job, line=4, text="  ཆོས་ཀྱི་གཏམ། ").data == {"transcript_edits": {"4": "ཆོས་ཀྱི་གཏམ།"}}
        assert self.correct(job, line=9, text="བཀྲ་ཤིས།").status_code == 200
        response = self.correct(job, line=4, text=None)

        assert response.data == {"transcript_edits": {"9": "བཀྲ་ཤིས།"}}
        detail = self.client.get(reverse("course_from_recording:job", kwargs={"job_id": job.id}))
        assert detail.data["job"]["transcript_edits"] == {"9": "བཀྲ་ཤིས།"}

    def test_corrections_only_once_the_transcript_is_ready(self):
        job = self.make_job(status="transcribing")
        assert self.correct(job, line=0, text="x").status_code == 409

    def test_a_correction_needs_a_line_and_some_text(self):
        job = self.make_job(status="transcript_ready")
        assert self.correct(job, line=-1, text="x").status_code == 400
        assert self.correct(job, line=1, text="   ").status_code == 400
        assert self.correct(job, text="x").status_code == 400

    def test_corrections_have_a_limit(self):
        job = self.make_job(status="transcript_ready", transcript_edits={str(i): "x" for i in range(5000)})
        assert self.correct(job, line=5000, text="x").status_code == 400
        assert self.correct(job, line=1, text="y").status_code == 200  # changing one already there is fine
        assert self.correct(job, line=1, text=None).status_code == 200

    def test_only_authors_can_correct(self):
        job = self.make_job(status="transcript_ready")
        self.client.force_authenticate(UserFactory())
        assert self.correct(job, line=0, text="x").status_code == 403

    def test_starting_over_clears_the_corrections(self):
        job = self.make_job(status="transcript_ready", transcript_edits={"1": "x"})
        self.files_in_folder(job)
        self.start_over(job)
        job.refresh_from_db()
        assert job.transcript_edits == {}
