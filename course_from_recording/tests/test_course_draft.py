"""
Tests for phase 2: the draft course (suggest, shape, build) and writing it into Studio. Run under CMS
test settings.
"""

import io
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest import mock

import redis
from botocore.exceptions import ClientError
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from opaque_keys.edx.keys import UsageKey
from rest_framework.test import APIClient

from ai_course_creator.services import course_builder, llm_client
from common.djangoapps.student.tests.factories import UserFactory
from course_from_recording import course, services
from course_from_recording.models import RecordingJob
from course_from_recording.tests import views_outside_transactions
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

PUBLIC_URL = "https://public-assets.s3.ap-south-1.amazonaws.com"
CONFIG = {
    "REDIS_URL": "redis://redis:6379/3",
    "QUEUE": "studio_tool_service:jobs",
    "BUCKET": "private-bucket",
    "PREFIX": "studio-tools",
    "TOKEN": "secret-token",
    "PUBLIC_BUCKET": "public-assets",
    "PUBLIC_URL": PUBLIC_URL,
}

# What the service wrote in 3-transcript/transcript.json: the teacher's lines and everyone else's turns.
TRANSCRIPT = [
    {"start": 0.0, "end": 10.0, "speaker": "teacher", "text": "ཀ་ཁ།", "warnings": []},
    {"start": 10.0, "end": 20.0, "speaker": "translator", "text": None, "warnings": []},
    {"start": 20.0, "end": 30.0, "speaker": "teacher", "text": "ག་ང།", "warnings": []},
    {"start": 30.0, "end": 40.0, "speaker": "teacher", "text": "ཅ་ཆ།", "warnings": []},
    {"start": 40.0, "end": 55.0, "speaker": "teacher", "text": "ཇ་ཉ།", "warnings": []},
    {"start": 55.0, "end": 70.0, "speaker": "translator", "text": None, "warnings": []},
    {"start": 70.0, "end": 80.0, "speaker": "teacher", "text": "ཏ་ཐ།", "warnings": []},
    {"start": 80.0, "end": 90.0, "speaker": "no speech", "text": None, "warnings": []},
]


def lesson(lesson_id, title, first, last, start, end, include=True):
    return {
        "id": lesson_id,
        "title": title,
        "include": include,
        "first_line": first,
        "last_line": last,
        "start": start,
        "end": end,
        "minutes": round((end - start) / 60, 1),
        "summary": "བསྡུས་དོན་ཞིག",
        "key_points": ["གནད་དང་པོ།", "གནད་གཉིས་པ།", "གནད་གསུམ་པ།"],
        "mcq": [
            {"question": "སྐྱབས་གནས་གང་ཡིན།", "options": ["སངས་རྒྱས།", "དཀོན་མཆོག་གསུམ།", "བླ་མ།"], "answer": 1,
             "explanation": "དཀོན་མཆོག་གསུམ་ལ་སྐྱབས་སུ་འགྲོ།"},
            {"question": "དྲི་བ་གཉིས་པ།", "options": ["ཡིན།", "མིན།"], "answer": 0, "explanation": ""},
        ],
        "reflection": ["བསམ་ཞིབ་དང་པོ།", "བསམ་ཞིབ་གཉིས་པ།", "བསམ་ཞིབ་གསུམ་པ།"],
    }


def a_draft():
    return {
        "version": 1,
        "course_title": "བྱང་ཆུབ་སེམས་དཔའི་སྤྱོད་པ།",
        "sections": [
            {"id": "s1", "title": "ལེའུ་དང་པོ།", "lessons": [
                lesson("s1-l1", "སྐྱབས་འགྲོ།", 0, 3, 0.0, 40.0),
                lesson("s1-l2", "སེམས་བསྐྱེད།", 4, 5, 40.0, 70.0, include=False),
            ]},
            {"id": "s2", "title": "ལེའུ་གཉིས་པ།", "lessons": [lesson("s2-l1", "བསྔོ་བ།", 6, 7, 70.0, 90.0)]},
        ],
    }


def a_long_draft(lessons):
    """A draft of two sections with ``lessons`` lessons in all, one transcript line each."""
    made = [lesson(f"l{n}", f"སློབ་ཚན་{n}", n, n, float(n), n + 1.0) for n in range(lessons)]
    half = lessons // 2
    return {
        "version": 1,
        "course_title": "གསུང་ཆོས།",
        "sections": [
            {"id": "s1", "title": "ལེའུ་དང་པོ།", "lessons": made[:half]},
            {"id": "s2", "title": "ལེའུ་གཉིས་པ།", "lessons": made[half:]},
        ],
    }


def add_section(course, title, lessons=()):
    """A section already in the course: ``lessons`` are (title, page title, page html) subsections."""
    chapter = BlockFactory.create(parent=course, category="chapter", display_name=title)
    for lesson_title, page_title, html in lessons:
        sequential = BlockFactory.create(parent=chapter, category="sequential", display_name=lesson_title)
        vertical = BlockFactory.create(parent=sequential, category="vertical", display_name=page_title)
        BlockFactory.create(parent=vertical, category="html", display_name=page_title, data=html)
    return chapter


def not_found(*_args, **_kwargs):
    raise ClientError({"Error": {"Code": "404"}}, "HeadObject")


@override_settings(STUDIO_TOOL_SERVICE=CONFIG)
class CourseDraftTestCase(ModuleStoreTestCase):
    def setUp(self):
        super().setUp()
        self.course = CourseFactory.create()
        self.s3 = mock.MagicMock()
        self.s3.generate_presigned_url.return_value = "https://s3.example/signed"
        self.s3.get_object.side_effect = lambda **_: {"Body": io.BytesIO(json.dumps(TRANSCRIPT).encode())}
        self.s3.head_object.side_effect = not_found
        self.redis = mock.MagicMock()
        for name, fake in (("s3_client", self.s3), ("redis_client", self.redis)):
            patcher = mock.patch(f"course_from_recording.services.{name}", return_value=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_job(self, **fields):
        values = {
            "course_id": self.course.id,
            "user": self.user,  # ModuleStoreTestCase's user is global staff
            "status": "course_draft_ready",
            "metadata": {"teacher": "Geshe Tenzin", "multiple_speakers": True, "teacher_language": "bo",
                         "translator_language": "Ladakhi"},
            "original_filename": "teaching.mp3",
            "content_type": "audio/mpeg",
            "file_size": 1000,
            "results": {"transcript_json": "3-transcript/transcript.json"},
            "course_draft": a_draft(),
        }
        values.update(fields)
        return RecordingJob.objects.create(**values)


class AuthorDraftAPITest(CourseDraftTestCase):
    """suggest/, course-draft/ and build/ for the course's authors."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        views_outside_transactions(self)

    def call(self, name, job, method="post", body=None):
        url = reverse(f"course_from_recording:{name}", kwargs={"job_id": job.id})
        return getattr(self.client, method)(url, body or {}, format="json")

    def test_suggesting_queues_a_checked_transcript(self):
        job = self.make_job(status="transcript_ready", course_draft={})

        response = self.call("job-suggest", job)

        assert response.status_code == 200
        assert response.data["job"]["status"] == "queued"
        self.redis.lpush.assert_called_once_with("studio_tool_service:jobs", f"course_from_recording:{job.id}")

    def test_suggesting_keeps_what_the_course_already_has(self):
        add_section(self.course, "༡། ཐོག་མ།", [("སྐྱབས་འགྲོ།", course.LABELS["key_points"],
                                              f"<h3>{course.LABELS['summary']}</h3><p>སྐྱབས་འགྲོའི་བསྡུས་དོན།</p>")])
        job = self.make_job(status="transcript_ready", course_draft={})

        assert self.call("job-suggest", job).status_code == 200

        job.refresh_from_db()
        assert job.course_context == {
            "course_name": self.course.display_name,
            "sections": [{"title": "༡། ཐོག་མ།", "lessons": [
                {"title": "སྐྱབས་འགྲོ།", "summary": "སྐྱབས་འགྲོའི་བསྡུས་དོན།"}
            ]}],
        }

    def test_a_new_course_has_nothing_to_continue(self):
        job = self.make_job(status="transcript_ready", course_draft={})
        assert self.call("job-suggest", job).status_code == 200
        job.refresh_from_db()
        assert job.course_context == {}

    def test_suggesting_only_from_a_checked_transcript(self):
        for status in ("transcribing", "course_draft_ready", "course_ready"):
            assert self.call("job-suggest", self.make_job(status=status)).status_code == 409
        self.redis.lpush.assert_not_called()

    def test_the_job_shows_its_draft(self):
        job = self.make_job()
        data = self.client.get(reverse("course_from_recording:job", kwargs={"job_id": job.id})).data["job"]
        assert data["course_draft"]["sections"][0]["title"] == "ལེའུ་དང་པོ།"
        assert (data["course_approved"], data["course_sections"]) == (False, [])

    def test_the_author_renames_switches_off_and_edits(self):
        job = self.make_job()
        draft = a_draft()
        draft["sections"][0]["title"] = "ལེའུ་དང་པོ། སྐྱབས་འགྲོ།"
        draft["sections"][1]["lessons"][0]["include"] = False
        draft["sections"][0]["lessons"][0]["mcq"][0]["answer"] = 2
        draft["sections"][0]["lessons"][0]["reflection"] = ["བསམ་ཞིབ་གཅིག་པུ།"]

        response = self.call("job-course-draft", job, "put", draft)

        assert response.status_code == 200
        job.refresh_from_db()
        assert job.course_draft["sections"][0]["title"] == "ལེའུ་དང་པོ། སྐྱབས་འགྲོ།"
        assert job.course_draft["sections"][1]["lessons"][0]["include"] is False
        assert job.course_draft["sections"][0]["lessons"][0]["mcq"][0]["answer"] == 2
        assert job.course_draft["sections"][0]["lessons"][0]["reflection"] == ["བསམ་ཞིབ་གཅིག་པུ།"]

    def test_the_author_makes_it_one_section_and_back(self):
        job = self.make_job()
        draft = {**a_draft(), "single_section": True, "course_title": "སྐྱབས་འགྲོ་དང་བསྔོ་བ།"}

        assert self.call("job-course-draft", job, "put", draft).status_code == 200
        job.refresh_from_db()
        assert (job.course_draft["single_section"], job.course_draft["course_title"]) == (True, "སྐྱབས་འགྲོ་དང་བསྔོ་བ།")
        assert len(job.course_draft["sections"]) == 2  # the suggested sections stay, to switch back to

        assert self.call("job-course-draft", job, "put", {**draft, "single_section": False}).status_code == 200
        job.refresh_from_db()
        assert job.course_draft["single_section"] is False

    def test_one_section_needs_a_title(self):
        job = self.make_job()
        draft = {**a_draft(), "single_section": True, "course_title": "  "}
        assert self.call("job-course-draft", job, "put", draft).status_code == 400

    def test_one_section_holds_at_most_fifty_kept_lessons(self):
        job = self.make_job(course_draft=a_long_draft(51))
        draft = {**a_long_draft(51), "single_section": True}

        assert self.call("job-course-draft", job, "put", draft).status_code == 400

        draft["sections"][0]["lessons"][0]["include"] = False  # lessons switched off don't count
        assert self.call("job-course-draft", job, "put", draft).status_code == 200

    def test_lessons_cant_be_moved_added_or_removed(self):
        job = self.make_job()
        moved, added, removed, reordered = a_draft(), a_draft(), a_draft(), a_draft()
        moved["sections"][0]["lessons"][0]["last_line"] = 2
        added["sections"][1]["lessons"].append(lesson("s2-l2", "གསར་པ།", 8, 9, 90.0, 99.0))
        removed["sections"].pop()
        # The last lesson put first, in a section of its own: out of the order of the teaching.
        reordered["sections"] = [
            {"id": "s0", "title": "ཐོག་མ།", "lessons": reordered["sections"][1]["lessons"]},
            reordered["sections"][0],
        ]

        for draft in (moved, added, removed, reordered):
            assert self.call("job-course-draft", job, "put", draft).status_code == 400
        job.refresh_from_db()
        assert job.course_draft == a_draft()

    def test_the_author_starts_a_new_section_at_a_lesson(self):
        job = self.make_job()
        draft = a_draft()
        first = draft["sections"][0]
        draft["sections"][:1] = [
            {**first, "lessons": first["lessons"][:1]},
            {"id": "new-1", "title": "ལེའུ་གསར་པ།", "lessons": first["lessons"][1:]},
        ]

        assert self.call("job-course-draft", job, "put", draft).status_code == 200
        job.refresh_from_db()
        assert [section["id"] for section in job.course_draft["sections"]] == ["s1", "new-1", "s2"]
        assert [lesson["id"] for lesson in job.course_draft["sections"][1]["lessons"]] == ["s1-l2"]

    def test_the_author_merges_two_sections(self):
        job = self.make_job()
        draft = a_draft()
        draft["sections"] = [{**draft["sections"][0], "lessons": [
            lesson for section in draft["sections"] for lesson in section["lessons"]
        ]}]

        assert self.call("job-course-draft", job, "put", draft).status_code == 200
        job.refresh_from_db()
        assert [lesson["id"] for lesson in job.course_draft["sections"][0]["lessons"]] == ["s1-l1", "s1-l2", "s2-l1"]

    def test_the_author_moves_a_lesson_into_the_next_section(self):
        job = self.make_job()
        draft = a_draft()
        last = draft["sections"][0]["lessons"].pop()
        draft["sections"][1]["lessons"].insert(0, last)

        assert self.call("job-course-draft", job, "put", draft).status_code == 200
        job.refresh_from_db()
        assert [lesson["id"] for lesson in job.course_draft["sections"][1]["lessons"]] == ["s1-l2", "s2-l1"]

    def test_a_section_cant_be_left_empty(self):
        job = self.make_job()
        draft = a_draft()
        draft["sections"].append({"id": "empty", "title": "སྟོང་པ།", "lessons": []})

        assert self.call("job-course-draft", job, "put", draft).status_code == 400

    def test_a_regrouped_draft_is_written_in_its_new_sections(self):
        draft = a_draft()
        draft["sections"][0]["lessons"][1]["include"] = True
        first = draft["sections"][0]
        draft["sections"][:1] = [
            {**first, "lessons": first["lessons"][:1]},
            {"id": "new-1", "title": "ལེའུ་གསར་པ།", "lessons": first["lessons"][1:]},
        ]

        written = course.build_course_json(draft, [], {}, {}, "ལོ་ཙཱ་བ།")

        assert [len(section["subsections"]) for section in written["sections"]] == [1, 1, 1]
        assert written["sections"][1]["title"].endswith("ལེའུ་གསར་པ།")

    def test_a_question_needs_different_options_and_a_real_answer(self):
        job = self.make_job()
        same, outside = a_draft(), a_draft()
        same["sections"][0]["lessons"][0]["mcq"][0]["options"] = ["ཀ", "ཀ", "ཁ"]
        outside["sections"][0]["lessons"][0]["mcq"][0]["answer"] = 3
        for draft in (same, outside):
            assert self.call("job-course-draft", job, "put", draft).status_code == 400

    def test_the_draft_can_only_change_before_the_course_is_made(self):
        job = self.make_job(status="cutting_audio")
        assert self.call("job-course-draft", job, "put", a_draft()).status_code == 409

    def test_building_needs_the_teachers_review(self):
        job = self.make_job()
        response = self.call("job-build", job, body={"approved": False})
        assert response.status_code == 400
        job.refresh_from_db()
        assert (job.status, job.course_approved_at) == ("course_draft_ready", None)
        self.redis.lpush.assert_not_called()

    def test_building_needs_a_lesson(self):
        draft = a_draft()
        for section in draft["sections"]:
            for item in section["lessons"]:
                item["include"] = False
        job = self.make_job(course_draft=draft)
        assert self.call("job-build", job, body={"approved": True}).status_code == 400

    def test_building_queues_the_approved_draft(self):
        job = self.make_job()

        response = self.call("job-build", job, body={"approved": True})

        assert response.status_code == 200
        assert (response.data["job"]["status"], response.data["job"]["course_approved"]) == ("queued", True)
        self.redis.lpush.assert_called_once_with("studio_tool_service:jobs", f"course_from_recording:{job.id}")
        assert self.call("job-build", job, body={"approved": True}).status_code == 409

    def test_the_approval_is_undone_when_the_job_cant_be_queued(self):
        job = self.make_job()
        self.redis.lpush.side_effect = redis.ConnectionError("down")

        assert self.call("job-build", job, body={"approved": True}).status_code == 503

        job.refresh_from_db()
        assert (job.status, job.course_approved_at) == ("course_draft_ready", None)

    def test_starting_over_clears_the_draft(self):
        job = self.make_job(course_approved_at="2026-11-06T10:00:00Z", course_sections=["block-v1:x"])
        self.s3.get_paginator.return_value.paginate.return_value = []

        assert self.call("job-start-over", job, body={"keep_recording": True}).status_code == 200

        job.refresh_from_db()
        assert (job.course_draft, job.course_approved_at) == ({}, None)
        assert job.course_sections == ["block-v1:x"]  # the course already written stays as it is


class ServiceDraftAPITest(CourseDraftTestCase):
    """The service reports the suggested draft (PATCH) and reads the job (GET)."""

    def setUp(self):
        super().setUp()
        self.client = APIClient(HTTP_X_SERVICE_TOKEN="secret-token")

    def url(self, job):
        return reverse("course_from_recording:service-job", kwargs={"job_id": job.id})

    def test_the_service_reports_the_suggested_draft(self):
        job = self.make_job(status="suggesting", course_draft={})

        response = self.client.patch(self.url(job), {"status": "course_draft_ready", "course_draft": a_draft()},
                                     format="json")

        assert response.status_code == 200
        job.refresh_from_db()
        assert (job.status, job.progress) == ("course_draft_ready", 100)
        assert job.course_draft["sections"][1]["lessons"][0]["title"] == "བསྔོ་བ།"

    def test_a_draft_comes_with_its_status_and_the_other_way_round(self):
        job = self.make_job(status="suggesting", course_draft={})
        for body in ({"progress": 50, "course_draft": a_draft()}, {"status": "course_draft_ready"}):
            assert self.client.patch(self.url(job), body, format="json").status_code == 400

    def test_a_broken_draft_is_refused(self):
        job = self.make_job(status="suggesting", course_draft={})
        draft = a_draft()
        draft["sections"][1]["lessons"][0]["first_line"] = 2  # overlaps the lesson before it
        response = self.client.patch(self.url(job), {"status": "course_draft_ready", "course_draft": draft},
                                     format="json")
        assert response.status_code == 400

    def test_the_service_reads_the_draft_and_whether_it_was_approved(self):
        job = self.make_job(status="queued", course_approved_at="2026-11-06T10:00:00Z")
        data = self.client.get(self.url(job)).data
        assert (data["course_approved"], data["course_draft"]) == (True, a_draft())

    def test_the_service_reads_what_the_course_already_had(self):
        context = {"course_name": "Demo", "sections": [{"title": "༡། ཐོག་མ།", "lessons": []}]}
        job = self.make_job(status="suggesting", course_context=context)
        assert self.client.get(self.url(job)).data["course_context"] == context

    def test_cutting_and_writing_are_running_steps(self):
        job = self.make_job(status="queued")
        for step in ("cutting_audio", "writing_course"):
            assert self.client.patch(self.url(job), {"status": step, "progress": 10}, format="json").status_code == 200


class WriteCourseTest(CourseDraftTestCase):
    """service/jobs/<id>/course/: copy the clips to the public bucket and write the course."""

    AUDIO = {
        "s1-l1": {"tracks": {"bo": "5-lessons/lesson-1-1_bo.mp3", "translator": "5-lessons/lesson-1-1_translator.mp3"}},
        "s2-l1": {"tracks": {"bo": "5-lessons/lesson-2-1_bo.mp3"}},
    }

    def setUp(self):
        super().setUp()
        self.client = APIClient(HTTP_X_SERVICE_TOKEN="secret-token")
        self.store = modulestore()

    def write(self, job, audio=None):
        url = reverse("course_from_recording:service-job-course", kwargs={"job_id": job.id})
        return self.client.post(url, {"lessons": audio or self.AUDIO}, format="json")

    def block(self, key):
        return self.store.get_item(UsageKey.from_string(key) if isinstance(key, str) else key)

    def test_writes_each_kept_lesson_as_four_pages(self):
        job = self.make_job(status="writing_course", transcript_edits={"3": "ཅ་ཆ་ཇ།"})

        response = self.write(job)

        assert response.status_code == 200
        assert response.data["status"] == "course_ready"
        job.refresh_from_db()
        assert (job.status, job.progress) == ("course_ready", 100)
        assert job.course_sections == response.data["sections"]
        assert len(job.course_sections) == 2

        first, second = (self.block(key) for key in job.course_sections)
        assert (first.display_name, second.display_name) == ("༡། ལེའུ་དང་པོ།", "༢། ལེའུ་གཉིས་པ།")
        # The lesson switched off is left out.
        assert [sub.display_name for sub in first.get_children()] == ["སྐྱབས་འགྲོ།"]
        units = first.get_children()[0].get_children()
        assert [unit.display_name for unit in units] == [
            course.LABELS["listen"], course.LABELS["key_points"], course.LABELS["check"], course.LABELS["reflect"]
        ]

        listen = units[0].get_children()[0].data
        assert f'src="{PUBLIC_URL}/course-audio/' in listen
        assert "lesson-1-1_bo.mp3" in listen and "lesson-1-1_translator.mp3" in listen
        assert "Ladakhi" in listen  # the translator's player is labelled with the translator's language
        # The teacher's own words, with the author's correction, a paragraph per turn.
        assert "<p>ཀ་ཁ།</p>" in listen and "<p>ག་ང། ཅ་ཆ་ཇ།</p>" in listen

        key_points = units[1].get_children()[0].data
        assert "བསྡུས་དོན་ཞིག" in key_points and "<li>གནད་གཉིས་པ།</li>" in key_points

        questions = units[2].get_children()
        assert len(questions) == 2
        assert '<choice correct="true">དཀོན་མཆོག་གསུམ།</choice>' in questions[0].data
        assert '<choice correct="false">སངས་རྒྱས།</choice>' in questions[0].data
        assert f"<p>{course.LABELS['explanation']}</p>" in questions[0].data
        # Practice: no limit of its own, so the course's setting applies (none here: unlimited).
        assert questions[0].max_attempts is None

        assert "<li>བསམ་ཞིབ་གཉིས་པ།</li>" in units[3].get_children()[0].data

        # Lesson 2-1 has only the Tibetan track.
        listen_2 = second.get_children()[0].get_children()[0].get_children()[0].data
        assert "lesson-2-1_bo.mp3" in listen_2 and "translator" not in listen_2

        # Nothing is published. (Sections and subsections are always "published" containers in Open edX; the
        # pages inside them stay drafts, so learners see none of it until an author publishes.)
        assert not any(self.store.has_published_version(unit) for unit in units)

    def test_sections_are_numbered_on_from_the_course(self):
        for title in ("ཀ", "ཁ", "ག", "ང"):
            add_section(self.course, title)
        job = self.make_job(status="writing_course")

        assert self.write(job).data["status"] == "course_ready"

        titles = [chapter.display_name for chapter in self.store.get_course(self.course.id).get_children()]
        assert titles == ["ཀ", "ཁ", "ག", "ང", "༥། ལེའུ་དང་པོ།", "༦། ལེའུ་གཉིས་པ།"]

    def test_a_section_with_no_kept_lesson_takes_no_number(self):
        draft = a_draft()
        draft["sections"][0]["lessons"][0]["include"] = False
        job = self.make_job(status="writing_course", course_draft=draft)

        self.write(job, {"s2-l1": self.AUDIO["s2-l1"]})

        job.refresh_from_db()
        assert [self.block(key).display_name for key in job.course_sections] == ["༡། ལེའུ་གཉིས་པ།"]

    def test_one_section_holds_every_kept_lesson(self):
        add_section(self.course, "ཀ")
        draft = {**a_draft(), "single_section": True, "course_title": "སྐྱབས་འགྲོ་དང་བསྔོ་བ།"}
        job = self.make_job(status="writing_course", course_draft=draft)

        assert self.write(job).data["status"] == "course_ready"

        job.refresh_from_db()
        assert len(job.course_sections) == 1
        section = self.block(job.course_sections[0])
        assert section.display_name == "༢། སྐྱབས་འགྲོ་དང་བསྔོ་བ།"
        assert [sub.display_name for sub in section.get_children()] == ["སྐྱབས་འགྲོ།", "བསྔོ་བ།"]

    def test_the_clips_are_copied_to_the_public_bucket(self):
        job = self.make_job(status="writing_course")

        self.write(job)

        copies = {call.kwargs["Key"]: call.kwargs for call in self.s3.copy_object.call_args_list}
        folder = job.folder.split("/course-from-recording/")[1]
        key = f"course-audio/{folder}/lesson-1-1_bo.mp3"
        assert set(copies) == {key, f"course-audio/{folder}/lesson-1-1_translator.mp3",
                               f"course-audio/{folder}/lesson-2-1_bo.mp3"}
        assert copies[key]["Bucket"] == "public-assets"
        assert copies[key]["CopySource"] == {
            "Bucket": "private-bucket", "Key": f"{job.folder}/5-lessons/lesson-1-1_bo.mp3"
        }
        assert (copies[key]["ContentType"], copies[key]["MetadataDirective"]) == ("audio/mpeg", "REPLACE")

    def test_a_clip_already_in_the_public_bucket_is_not_copied_again(self):
        self.s3.head_object.side_effect = None
        self.write(self.make_job(status="writing_course"))
        self.s3.copy_object.assert_not_called()

    def test_writing_again_answers_with_the_course_already_written(self):
        job = self.make_job(status="writing_course")
        first = self.write(job).data["sections"]

        again = self.write(job)

        assert (again.status_code, again.data["sections"]) == (200, first)
        assert len(self.store.get_course(self.course.id).children) == 2

    def test_only_while_writing_the_course(self):
        response = self.write(self.make_job(status="cutting_audio"))
        assert (response.status_code, response.data["status"]) == (409, "cutting_audio")

    def test_fails_when_the_author_can_no_longer_edit_the_course(self):
        job = self.make_job(status="writing_course", user=UserFactory())

        response = self.write(job)

        assert (response.status_code, response.data["status"]) == (200, "failed")
        job.refresh_from_db()
        assert job.error == "The person who started this can no longer edit this course."
        assert self.store.get_course(self.course.id).children == []

    @override_settings(STUDIO_TOOL_SERVICE={**CONFIG, "PUBLIC_BUCKET": ""})
    def test_fails_without_the_public_bucket(self):
        job = self.make_job(status="writing_course")
        assert self.write(job).data["status"] == "failed"
        job.refresh_from_db()
        assert job.error == "The public audio bucket is not set up on this server."

    def test_fails_when_a_lessons_audio_is_missing(self):
        job = self.make_job(status="writing_course")
        assert self.write(job, {"s1-l1": self.AUDIO["s1-l1"]}).data["status"] == "failed"
        assert self.store.get_course(self.course.id).children == []

    def test_fails_when_a_lesson_has_no_tibetan_track(self):
        job = self.make_job(status="writing_course")
        audio = {**self.AUDIO, "s2-l1": {"tracks": {"translator": "5-lessons/lesson-2-1_translator.mp3"}}}

        assert self.write(job, audio).data["status"] == "failed"

        job.refresh_from_db()
        assert job.error == "The audio of some lessons is missing: s2-l1."
        assert self.store.get_course(self.course.id).children == []

    def test_chanting_and_prayers_come_first_on_the_listen_page(self):
        job = self.make_job(status="writing_course")
        audio = {**self.AUDIO, "s1-l1": {"tracks": {
            **self.AUDIO["s1-l1"]["tracks"], "recitation": "5-lessons/lesson-1-1_recitation.mp3",
        }}}

        assert self.write(job, audio).data["status"] == "course_ready"

        job.refresh_from_db()
        first, second = (self.block(key) for key in job.course_sections)
        listen = first.get_children()[0].get_children()[0].get_children()[0].data
        heading = f"<h3>{course.LABELS['recitation']}</h3>"
        # Under its own heading, before the teacher's Tibetan track.
        assert heading in listen
        assert listen.index(heading) < listen.index("lesson-1-1_recitation.mp3") < listen.index("lesson-1-1_bo.mp3")
        # A lesson without chanting has no recitation part.
        listen_2 = second.get_children()[0].get_children()[0].get_children()[0].data
        assert heading not in listen_2 and "recitation" not in listen_2
        # The clip is copied to the public bucket like the others.
        folder = job.folder.split("/course-from-recording/")[1]
        copied = {call.kwargs["Key"] for call in self.s3.copy_object.call_args_list}
        assert f"course-audio/{folder}/lesson-1-1_recitation.mp3" in copied

    def test_the_prayers_matched_to_the_chanting_are_under_its_audio(self):
        def chanting(start, end, prayer=None):
            return {"start": start, "end": end, "speaker": "chanting", "text": "ཀ་ཀ།", "warnings": [],
                    **({"prayer": prayer} if prayer else {})}

        # The second lesson (70-90 s) ends with chanting: two lines of one prayer, a weak match, and no match.
        lines = TRANSCRIPT[:7] + [
            chanting(80.0, 83.0, {"name": "Heart Sutra", "text": "ཤེས་རབ། །\nཕ་རོལ།", "score": 0.9, "weak": False}),
            chanting(83.0, 85.0, {"name": "Heart Sutra", "text": "སྙིང་པོ།", "score": 0.8, "weak": False}),
            chanting(85.0, 87.0, {"name": "Dedication", "text": "བསྔོ་བ།", "score": 0.4, "weak": True}),
            chanting(87.0, 89.0),
        ]
        self.s3.get_object.side_effect = lambda **_: {"Body": io.BytesIO(json.dumps(lines).encode())}
        job = self.make_job(status="writing_course")
        audio = {**self.AUDIO, "s2-l1": {"tracks": {
            "bo": "5-lessons/lesson-2-1_bo.mp3", "recitation": "5-lessons/lesson-2-1_recitation.mp3",
        }}}

        assert self.write(job, audio).data["status"] == "course_ready"

        job.refresh_from_db()
        first, second = (self.block(key) for key in job.course_sections)
        listen = second.get_children()[0].get_children()[0].get_children()[0].data
        # One block per prayer, its verse lines kept.
        assert '<h4>Heart Sutra</h4>\n<div lang="bo">\n<p>ཤེས་རབ། །<br>\nཕ་རོལ། སྙིང་པོ།</p>\n</div>' in listen
        assert listen.index("lesson-2-1_recitation.mp3") < listen.index("Heart Sutra") < listen.index("lesson-2-1_bo")
        assert "Dedication" not in listen and "བསྔོ་བ།" not in listen  # a weak match isn't shown to learners
        # The first lesson has no chanting: no recitation part.
        listen_1 = first.get_children()[0].get_children()[0].get_children()[0].data
        assert course.LABELS["recitation"] not in listen_1

    def test_an_unknown_track_is_refused(self):
        job = self.make_job(status="writing_course")
        tracks = {"bo": "5-lessons/lesson-2-1_bo.mp3", "music": "5-lessons/lesson-2-1_music.mp3"}
        audio = {**self.AUDIO, "s2-l1": {"tracks": tracks}}

        views_outside_transactions(self)
        response = self.write(job, audio)

        assert response.status_code == 400
        assert "Unknown audio track: music." in str(response.data)
        assert self.s3.copy_object.call_count == 0  # nothing was copied or written

    def test_a_course_still_being_written_is_not_written_again(self):
        job = self.make_job(status="writing_course")
        lock = f"course_from_recording:writing_course:{job.id}"
        cache.add(lock, True)
        self.addCleanup(cache.delete, lock)

        response = self.write(job)

        assert response.status_code == 503  # the service asks again later
        assert self.store.get_course(self.course.id).children == []
        job.refresh_from_db()
        assert job.status == "writing_course"

    def test_a_course_written_but_not_marked_ready_is_only_marked(self):
        job = self.make_job(status="writing_course", course_sections=["block-v1:x+y+z+type@chapter+block@a"])

        response = self.write(job)

        assert (response.data["status"], response.data["sections"]) == ("course_ready", job.course_sections)
        assert self.store.get_course(self.course.id).children == []  # nothing written a second time
        job.refresh_from_db()
        assert job.status == "course_ready"

    def test_a_start_over_while_writing_stays_and_keeps_the_sections(self):
        job = self.make_job(status="writing_course")
        real = course.write_course

        def start_over_meanwhile(*args):
            sections = real(*args)
            RecordingJob.objects.filter(id=job.id).update(status="cancelled")
            return sections

        with mock.patch("course_from_recording.views_service.write_course", side_effect=start_over_meanwhile):
            response = self.write(job)

        assert response.data["status"] == "cancelled"
        job.refresh_from_db()
        assert job.status == "cancelled"
        assert len(job.course_sections) == 2  # the sections written stay in the course, and are on record

    def files_in_folder(self, job, *paths):
        self.s3.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": f"{services.job_folder(job)}/{path}"} for path in paths]}
        ]

    def deleted_keys(self):
        return sorted(
            item["Key"] for call in self.s3.delete_objects.call_args_list for item in call.kwargs["Delete"]["Objects"]
        )

    def test_once_written_the_jobs_own_files_are_deleted_recording_and_all(self):
        job = self.make_job(
            status="writing_course",
            speaker_groups=[{"group": "1", "minutes": 3.0, "samples": ["1-voices/samples/voice-1_sample-1.mp3"]}],
        )
        self.files_in_folder(job, "0-original/teaching.mp3", "3-transcript/transcript.json", "5-lessons/a_bo.mp3")

        assert self.write(job).data["status"] == "course_ready"

        folder = services.job_folder(job)
        assert self.deleted_keys() == [
            f"{folder}/0-original/teaching.mp3",
            f"{folder}/3-transcript/transcript.json",
            f"{folder}/5-lessons/a_bo.mp3",
        ]
        # Only the job's own folder, in the tool's bucket: the course's clips were copied to the public one.
        paginate = self.s3.get_paginator.return_value.paginate
        paginate.assert_called_once_with(Bucket="private-bucket", Prefix=f"{folder}/")
        assert self.s3.copy_object.call_args.kwargs["Bucket"] == "public-assets"
        job.refresh_from_db()
        assert (job.results, job.speaker_groups, job.recording_kept) == ({}, [], False)
        assert len(job.course_sections) == 2

    def test_files_that_could_not_be_deleted_are_deleted_when_the_service_calls_again(self):
        job = self.make_job(status="writing_course")
        self.files_in_folder(job, "0-original/teaching.mp3")
        self.s3.delete_objects.side_effect = ClientError({"Error": {"Code": "500"}}, "DeleteObjects")

        response = self.write(job)

        assert (response.status_code, response.data["status"]) == (200, "course_ready")  # the course is fine
        job.refresh_from_db()
        assert job.results  # still on record, so they are deleted next time

        self.s3.delete_objects.side_effect = None
        assert self.write(job).data["status"] == "course_ready"
        job.refresh_from_db()
        assert job.results == {}
        assert self.s3.delete_objects.call_count == 2

    def test_files_s3_refuses_to_delete_stay_on_record(self):
        # S3 answers 200 and lists the files it kept, e.g. when Studio's key may not delete.
        job = self.make_job(status="writing_course")
        self.files_in_folder(job, "0-original/teaching.mp3")
        self.s3.delete_objects.return_value = {
            "Errors": [{"Key": f"{services.job_folder(job)}/0-original/teaching.mp3", "Code": "AccessDenied"}]
        }

        assert self.write(job).data["status"] == "course_ready"
        job.refresh_from_db()
        assert job.results  # so the command tries again

    def test_a_failed_write_keeps_the_files_for_retry(self):
        job = self.make_job(status="writing_course")
        with mock.patch("course_from_recording.views_service.write_course", side_effect=RuntimeError("boom")):
            assert self.write(job).data["status"] == "failed"
        self.s3.delete_objects.assert_not_called()
        job.refresh_from_db()
        assert job.results

    def test_a_failed_page_removes_everything_written(self):
        job = self.make_job(status="writing_course")
        real = course_builder._create_component  # pylint: disable=protected-access

        def no_questions(store, user, parent, component):
            if component.get("type") == "problem":
                raise ValueError("broken")
            return real(store, user, parent, component)

        with mock.patch.object(course_builder, "_create_component", side_effect=no_questions):
            response = self.write(job)

        assert response.data["status"] == "failed"
        assert self.store.get_course(self.course.id).children == []

    def test_an_unexpected_error_fails_the_job_instead_of_answering_500(self):
        job = self.make_job(status="writing_course")
        with mock.patch("course_from_recording.views_service.write_course", side_effect=RuntimeError("boom")):
            response = self.write(job)
        assert (response.status_code, response.data["status"]) == (200, "failed")


class RecitationTextsTest(SimpleTestCase):
    @staticmethod
    def line(start, speaker="chanting", name=None, text="ཀ།", weak=False, verse_end=False):
        prayer = {"name": name, "text": text, "score": 0.9, "weak": weak, "verse_end": verse_end} if name else None
        return {"start": start, "end": start + 1, "speaker": speaker, **({"prayer": prayer} if prayer else {})}

    def test_neighbouring_lines_of_a_prayer_are_one_and_a_pause_does_not_end_it(self):
        lines = [self.line(0, name="A", text="ཀ།"), self.line(1, "no speech"), self.line(2, name="A", text="ཁ།"),
                 self.line(3, name="B", text="ག།"), self.line(4, "teacher"), self.line(5, name="B", text="ང།")]
        assert course.recitation_texts(lines, 0, 10) == [("A", "ཀ། ཁ།"), ("B", "ག།"), ("B", "ང།")]

    def test_a_line_that_ends_a_verse_puts_the_next_on_a_line_of_its_own(self):
        lines = [self.line(0, name="A", text="ཀ།"), self.line(1, name="A", text="ཁ།", verse_end=True),
                 self.line(2, name="A", text="ག།"), self.line(3, name="A", text="ང།", verse_end=True)]
        assert course.recitation_texts(lines, 0, 10) == [("A", "ཀ། ཁ།\nག། ང།")]
        assert "<p>ཀ། ཁ།<br>\nག། ང།</p>" in course.listen_html({}, "", [], course.recitation_texts(lines, 0, 10))

    def test_only_lines_in_the_lesson_and_good_matches(self):
        lines = [self.line(0, name="A"), self.line(5, name="B"), self.line(6, name="C", weak=True), self.line(7),
                 self.line(9, name="D")]
        assert course.recitation_texts(lines, 5, 9) == [("B", "ཀ།")]

    def test_a_transcript_from_before_prayer_texts_has_none(self):
        assert course.recitation_texts(TRANSCRIPT, 0, 90) == []


class TeacherParagraphsTest(SimpleTestCase):
    def test_one_paragraph_per_turn_with_the_corrections(self):
        assert course.teacher_paragraphs(TRANSCRIPT, {"3": "ཅ་ཆ་ཇ།"}, 0, 7) == [
            "ཀ་ཁ།", "ག་ང། ཅ་ཆ་ཇ། ཇ་ཉ།", "ཏ་ཐ།"
        ]

    def test_a_long_turn_is_split(self):
        lines = [{"speaker": "teacher", "text": str(number)} for number in range(14)]
        paragraphs = course.teacher_paragraphs(lines, {}, 0, 13)
        assert [len(paragraph.split()) for paragraph in paragraphs] == [6, 6, 2]


class BuilderOptionsTest(SimpleTestCase):
    """The two options added to the AI course creator's builder, off by default."""

    def test_the_explanation_heading_is_english_unless_given(self):
        question = {"problemType": "multiplechoice", "question": "Q", "choices": ["A", "B"], "correct": ["A"],
                    "explanation": "Because."}
        assert "<p>Explanation</p>" in course_builder.build_problem_olx(question)
        assert "<p>འགྲེལ་བཤད།</p>" in course_builder.build_problem_olx({**question, "explanationLabel": "འགྲེལ་བཤད།"})

    def test_an_unknown_question_type_keeps_the_heading(self):
        question = {"problemType": "multiple-choice", "question": "Q", "choices": ["A", "B"], "correct": ["A"],
                    "explanation": "Because.", "explanationLabel": "འགྲེལ་བཤད།"}
        assert "<p>འགྲེལ་བཤད།</p>" in course_builder.build_problem_olx(question)

    def test_one_try_unless_given(self):
        create = course_builder._create_component  # pylint: disable=protected-access
        question = {"type": "problem", "question": "Q", "choices": ["A"], "correct": ["A"]}

        def tries(**fields):
            block = SimpleNamespace()
            with mock.patch(
                "cms.djangoapps.contentstore.xblock_storage_handlers.create_xblock.create_xblock", return_value=block
            ):
                create(mock.MagicMock(), mock.MagicMock(), "parent", {**question, **fields})
            return getattr(block, "max_attempts", "unset")

        assert tries() == 1
        assert tries(maxAttempts=3) == 3
        assert tries(maxAttempts=None) == "unset"  # the course's Maximum Attempts setting applies
        # A model's odd values count as one try.
        assert [tries(maxAttempts=value) for value in ("3", 0, -2, True, 2.5)] == [1] * 5

    def test_strict_fails_the_whole_build_on_one_bad_page(self):
        create_xblock = "cms.djangoapps.contentstore.xblock_storage_handlers.create_xblock.create_xblock"
        course_json = {"sections": [{"title": "S", "subsections": [{"title": "L", "units": [
            {"title": "U", "components": [{"type": "html", "body": "x"}]}
        ]}]}]}
        store = mock.MagicMock()
        section = mock.MagicMock(location="block-v1:A+B+C+type@chapter+block@s")
        with mock.patch("xmodule.modulestore.django.modulestore", return_value=store), \
                mock.patch.object(course_builder, "user_can_author", return_value=True), \
                mock.patch(create_xblock, return_value=section), \
                mock.patch.object(course_builder, "_create_component", side_effect=ValueError("broken")):
            # Skipped by default...
            result = course_builder.apply_course_json("course-v1:A+B+C", mock.MagicMock(), course_json)
            assert result["counts"]["components"] == 0
            store.delete_item.assert_not_called()
            # ...but strict removes what was made and fails.
            with self.assertRaises(course_builder.CourseBuildError):
                course_builder.apply_course_json("course-v1:A+B+C", mock.MagicMock(), course_json, strict=True)
        store.delete_item.assert_called_once()


class OpenRouterClientTest(SimpleTestCase):
    """The AI course creator's OpenRouter client."""

    def test_retry_after_in_seconds_or_as_a_date(self):
        retry_after = llm_client._retry_after_header  # pylint: disable=protected-access
        assert (retry_after("7"), retry_after(None), retry_after("soon")) == (7.0, None, None)
        assert retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0  # a date in the past: no wait
        assert 50 < retry_after("Wed, 21 Oct 2099 07:28:00 GMT")  # a date ahead: the time until then

    def test_a_dropped_stream_is_tried_again(self):
        import requests  # pylint: disable=import-outside-toplevel
        error = requests.exceptions.ChunkedEncodingError("cut")
        assert llm_client._is_server_unavailable(error)  # pylint: disable=protected-access

    def test_the_stream_is_read_as_utf8(self):
        import requests  # pylint: disable=import-outside-toplevel
        resp = requests.models.Response()
        resp.status_code = 200
        resp.headers["Content-Type"] = "text/event-stream"  # no charset: requests would assume Latin-1
        chunk = {"choices": [{"delta": {"content": "བཀྲ་ཤིས་བདེ་ལེགས།"}}]}
        resp.raw = io.BytesIO(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n".encode())
        assert list(llm_client._stream_chunks(resp)) == ["བཀྲ་ཤིས་བདེ་ལེགས།"]  # pylint: disable=protected-access


def test_draft_fixture_is_valid():
    """The fixture itself passes the draft's own checks, so the tests above test what they claim."""
    from course_from_recording.serializers import CourseDraftSerializer

    serializer = CourseDraftSerializer(data=deepcopy(a_draft()))
    assert serializer.is_valid(), serializer.errors


class DeleteFinishedRecordingFilesTest(CourseDraftTestCase):
    """The delete_finished_recording_files command."""

    def run_command(self, *args):
        out = io.StringIO()
        call_command("delete_finished_recording_files", *args, stdout=out)
        return out.getvalue()

    def listed_folders(self):
        return sorted(
            call.kwargs["Prefix"] for call in self.s3.get_paginator.return_value.paginate.call_args_list
        )

    def test_deletes_the_files_of_finished_recordings_only(self):
        finished = self.make_job(status="course_ready")
        already_done = self.make_job(status="course_ready", results={})
        in_progress = self.make_job(status="course_draft_ready")
        self.s3.get_paginator.return_value.paginate.return_value = [{"Contents": [{"Key": "some/file.mp3"}]}]

        output = self.run_command()

        assert self.listed_folders() == [f"{services.job_folder(finished)}/"]
        assert "Deleted the files of 1 finished recordings." in output
        for job, results in ((finished, {}), (already_done, {}), (in_progress, in_progress.results)):
            job.refresh_from_db()
            assert job.results == results

    def test_dry_run_deletes_nothing(self):
        job = self.make_job(status="course_ready")

        output = self.run_command("--dry-run")

        assert services.job_folder(job) in output
        self.s3.delete_objects.assert_not_called()
        job.refresh_from_db()
        assert job.results

    def test_folders_it_could_not_delete_fail_the_command_and_stay_on_record(self):
        job = self.make_job(status="course_ready")
        self.s3.get_paginator.return_value.paginate.return_value = [{"Contents": [{"Key": "some/file.mp3"}]}]
        self.s3.delete_objects.return_value = {"Errors": [{"Key": "some/file.mp3", "Code": "AccessDenied"}]}

        with self.assertRaises(CommandError):
            self.run_command()
        job.refresh_from_db()
        assert job.results

    def test_nothing_to_do(self):
        self.make_job(status="course_ready", results={})
        assert "No finished recordings have files left." in self.run_command()
        self.s3.get_paginator.assert_not_called()
