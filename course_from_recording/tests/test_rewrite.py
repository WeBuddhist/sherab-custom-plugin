"""
Tests for lessons written again by the AI, combined or split (course_from_recording.rewrite). Run under CMS test
settings.
"""

import io
import json
from datetime import timedelta

import redis
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from course_from_recording.models import RecordingJob
from course_from_recording.tests import views_outside_transactions
from course_from_recording.tests.test_course_draft import (
    CourseDraftTestCase, a_draft, a_long_draft, lesson, not_found,
)

# What the service sends back: the AI's lesson for the teacher's words of both.
WRITTEN = {
    "title": "སྐྱབས་འགྲོ་དང་སེམས་བསྐྱེད།",
    "summary": "བསྡུས་དོན་གསར་པ།",
    "key_points": ["གནད་གསར་པ།"],
    "mcq": [{"question": "དྲི་བ།", "options": ["ཡིན།", "མིན།"], "answer": 0, "explanation": ""}],
    "reflection": ["བསམ་ཞིབ་གསར་པ།"],
}


def both_kept():
    """a_draft() with its first section's two lessons kept, ready to combine."""
    draft = a_draft()
    draft["sections"][0]["lessons"][1]["include"] = True
    return draft


def combined(draft, written_lesson, section=0, at=0):
    """``draft`` with the two lessons at ``at`` in ``section`` replaced by ``written_lesson``."""
    lessons = draft["sections"][section]["lessons"]
    lessons[at:at + 2] = [written_lesson]
    return draft


class CombineTestCase(CourseDraftTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.service = APIClient(HTTP_X_SERVICE_TOKEN="secret-token")
        views_outside_transactions(self)

    def call(self, name, job, method="post", body=None):
        url = reverse(f"course_from_recording:{name}", kwargs={"job_id": job.id})
        return getattr(self.client, method)(url, body or {}, format="json")

    def ask(self, job, first, second, draft):
        return self.call("job-combine", job, body={"lessons": [first, second], "course_draft": draft})

    def answer(self, job, **body):
        url = reverse("course_from_recording:service-job-rewritten", kwargs={"job_id": job.id})
        return self.service.post(url, body, format="json")

    def written(self, job, first="s1-l1", second="s1-l2", draft=None):
        """Ask for ``first`` and ``second`` combined, and have the service answer; returns the combined lesson."""
        assert self.ask(job, first, second, draft or both_kept()).status_code == 200
        job.refresh_from_db()
        assert self.answer(job, id=job.lesson_rewrite["id"], lessons=[WRITTEN]).status_code == 200
        job.refresh_from_db()
        return job.lesson_rewrite["result"][0]


class AuthorCombineTest(CombineTestCase):
    def test_asking_saves_the_draft_and_queues_the_job(self):
        job = self.make_job()
        draft = both_kept()
        draft["sections"][1]["title"] = "ལེའུ་གཉིས་པ། བསྔོ་བ།"  # an edit made just before asking

        response = self.ask(job, "s1-l1", "s1-l2", draft)

        assert response.status_code == 200
        self.redis.lpush.assert_called_once_with("studio_tool_service:jobs:quick", f"course_from_recording:{job.id}")
        job.refresh_from_db()
        # The author goes on shaping the course meanwhile.
        assert job.status == "course_draft_ready"
        assert job.course_draft["sections"][1]["title"] == "ལེའུ་གཉིས་པ། བསྔོ་བ།"
        shown = response.data["job"]["lesson_rewrite"]
        assert (shown["state"], shown["lessons"]) == ("writing", ["s1-l1", "s1-l2"])
        assert [item["id"] for item in shown["originals"]] == ["s1-l1", "s1-l2"]

    def test_only_two_kept_lessons_side_by_side_in_a_section(self):
        job = self.make_job()
        assert self.ask(job, "s1-l1", "s1-l2", a_draft()).status_code == 400  # the second is switched off
        assert self.ask(job, "s1-l2", "s2-l1", both_kept()).status_code == 400  # in two sections
        assert self.ask(job, "s1-l2", "s1-l1", both_kept()).status_code == 400  # the wrong way round
        assert self.ask(job, "s1-l1", "s9", both_kept()).status_code == 400
        self.redis.lpush.assert_not_called()

    def test_one_at_a_time_and_the_course_waits_for_it(self):
        job = self.make_job()
        assert self.ask(job, "s1-l1", "s1-l2", both_kept()).status_code == 200

        assert self.ask(job, "s1-l1", "s1-l2", both_kept()).status_code == 409
        assert self.call("job-build", job, body={"approved": True}).status_code == 409
        # The two being combined stay side by side meanwhile; everything else may change.
        apart = both_kept()
        apart["sections"].insert(1, {"id": "s3", "title": "གསར་པ།", "lessons": [apart["sections"][0]["lessons"].pop()]})
        assert self.call("job-course-draft", job, "put", apart).status_code == 409
        renamed = both_kept()
        renamed["sections"][0]["title"] = "མིང་གསར་པ།"
        assert self.call("job-course-draft", job, "put", renamed).status_code == 200

    def test_the_request_fails_when_the_job_cant_be_queued(self):
        job = self.make_job()
        self.redis.lpush.side_effect = redis.ConnectionError("down")

        assert self.ask(job, "s1-l1", "s1-l2", both_kept()).status_code == 503

        job.refresh_from_db()
        assert job.lesson_rewrite["state"] == "failed"
        self.redis.lpush.side_effect = None
        assert self.call("job-build", job, body={"approved": True}).status_code == 200

    def test_a_request_that_takes_too_long_has_failed(self):
        job = self.make_job()
        assert self.ask(job, "s1-l1", "s1-l2", both_kept()).status_code == 200
        RecordingJob.objects.filter(id=job.id).update(lesson_rewrite={
            **RecordingJob.objects.get(id=job.id).lesson_rewrite,
            "started": (timezone.now() - timedelta(minutes=11)).isoformat(),
        })

        shown = self.call("job", job, "get").data["job"]["lesson_rewrite"]
        assert shown["state"] == "failed"
        job.refresh_from_db()
        assert self.answer(job, id=job.lesson_rewrite["id"], lessons=[WRITTEN]).status_code == 409
        assert self.call("job-build", job, body={"approved": True}).status_code == 200

    def test_the_combined_lesson_goes_in_and_can_be_undone(self):
        job = self.make_job()
        lesson = self.written(job)
        # Its text is kept, for the page to reset it to later.
        assert self.call("job", job, "get").data["job"]["rewritten_texts"] == [{"id": "c0-5", "text": WRITTEN}]

        assert self.call("job", job, "get").data["job"]["lesson_rewrite"]["state"] == "done"
        assert lesson["id"] == "c0-5"
        assert (lesson["title"], lesson["include"]) == (WRITTEN["title"], True)
        # It covers both: from where the first starts to where the second ends.
        assert (lesson["first_line"], lesson["last_line"], lesson["start"], lesson["end"]) == (0, 5, 0.0, 70.0)
        assert lesson["minutes"] == 1.2  # 0.7 + 0.5

        # The author's page puts it in place of the two.
        assert self.call("job-course-draft", job, "put", combined(both_kept(), lesson)).status_code == 200
        job.refresh_from_db()
        assert job.lesson_rewrite["state"] == "applied"
        assert [item["id"] for item in job.course_draft["sections"][0]["lessons"]] == ["c0-5"]

        # Undo: the two come back as they were.
        assert self.call("job-course-draft", job, "put", both_kept()).status_code == 200
        # But never only one of them, or the combined one with one of them.
        only_first = both_kept()
        only_first["sections"][0]["lessons"].pop()
        with_one = combined(both_kept(), lesson)
        with_one["sections"][0]["lessons"].append(a_draft()["sections"][0]["lessons"][1])
        for draft in (only_first, with_one):
            assert self.call("job-course-draft", job, "put", draft).status_code == 400

    def test_a_combined_lesson_can_be_combined_again(self):
        start = a_long_draft(6)  # s1: l0, l1, l2; s2: l3, l4, l5
        job = self.make_job(course_draft=start)
        first = self.written(job, "l0", "l1", start)
        once = combined(a_long_draft(6), first)
        assert self.call("job-course-draft", job, "put", once).status_code == 200

        second = self.written(job, first["id"], "l2", once)
        assert (second["id"], second["first_line"], second["last_line"]) == ("c0-2", 0, 2)
        twice = combined(a_long_draft(6), second, at=0)
        twice["sections"][0]["lessons"] = [second]
        assert self.call("job-course-draft", job, "put", twice).status_code == 200

        # Any of the three steps may stand in the draft.
        for draft in (start, once, twice):
            assert self.call("job-course-draft", job, "put", draft).status_code == 200

    def test_starting_over_forgets_the_rewritten_lessons(self):
        job = self.make_job()
        self.written(job)
        self.s3.get_paginator.return_value.paginate.return_value = []

        assert self.call("job-start-over", job, body={"keep_recording": True}).status_code == 200

        job.refresh_from_db()
        assert (job.lesson_rewrite, job.rewritten_lessons) == ({}, {})


class AuthorSplitTest(CombineTestCase):
    """The transcript (test_course_draft.TRANSCRIPT): s1-l1 is lines 0-3 (0-40 s); line 1 is the translator."""

    def split(self, job, lesson_id, line, draft=None):
        return self.call("job-split", job, body={"lesson": lesson_id, "line": line,
                                                 "course_draft": draft or a_draft()})

    def halves(self, job, lesson_id="s1-l1", line=2, draft=None):
        assert self.split(job, lesson_id, line, draft).status_code == 200
        job.refresh_from_db()
        assert self.answer(job, id=job.lesson_rewrite["id"], lessons=[WRITTEN, WRITTEN]).status_code == 200
        job.refresh_from_db()
        return job.lesson_rewrite["result"]

    def test_asking_works_out_the_two_halves_and_queues_the_job(self):
        job = self.make_job()

        response = self.split(job, "s1-l1", 2)

        assert response.status_code == 200
        self.redis.lpush.assert_called_once_with("studio_tool_service:jobs:quick", f"course_from_recording:{job.id}")
        job.refresh_from_db()
        assert (job.status, job.lesson_rewrite["kind"], job.lesson_rewrite["lessons"]) == (
            "course_draft_ready", "split", ["s1-l1"])
        # The second half starts with the teacher's line 2, at 20 s.
        parts = job.lesson_rewrite["parts"]
        assert [(p["id"], p["first_line"], p["last_line"], p["start"], p["end"]) for p in parts] == [
            ("p0-1", 0, 1, 0.0, 20.0), ("p2-3", 2, 3, 20.0, 40.0),
        ]

    def test_only_at_a_line_the_teacher_says_inside_a_kept_lesson(self):
        job = self.make_job()
        assert self.split(job, "s1-l1", 1).status_code == 400  # the translator's line
        assert self.split(job, "s1-l1", 4).status_code == 400  # the next lesson's
        assert self.split(job, "s1-l1", 0).status_code == 400  # its first line: nothing before it
        assert self.split(job, "s1-l2", 4).status_code == 400  # switched off
        assert self.split(job, "s9", 2).status_code == 400
        self.redis.lpush.assert_not_called()

    def test_an_unreadable_transcript_is_said(self):
        job = self.make_job()
        self.s3.get_object.side_effect = not_found
        assert self.split(job, "s1-l1", 2).status_code == 503
        job.refresh_from_db()
        assert job.lesson_rewrite == {}

    def test_the_halves_go_in_and_can_be_undone_or_combined_again(self):
        job = self.make_job()
        first, second = self.halves(job)
        assert [first["id"], second["id"]] == ["p0-1", "p2-3"]
        assert (first["title"], first["minutes"], second["minutes"]) == (WRITTEN["title"], 0.3, 0.3)

        split = a_draft()
        split["sections"][0]["lessons"][0:1] = [first, second]
        assert self.call("job-course-draft", job, "put", split).status_code == 200
        job.refresh_from_db()
        assert job.lesson_rewrite["state"] == "applied"

        # Undo, or only one half (the other's lines left out): the first is fine, the second refused.
        assert self.call("job-course-draft", job, "put", a_draft()).status_code == 200
        one_half = a_draft()
        one_half["sections"][0]["lessons"][0:1] = [first]
        assert self.call("job-course-draft", job, "put", one_half).status_code == 400

        # The halves combined again: one lesson over the same lines as the first one SherabAI suggested.
        assert self.call("job-course-draft", job, "put", split).status_code == 200
        again = self.combine_halves(job, split)
        assert (again["id"], again["first_line"], again["last_line"]) == ("c0-3", 0, 3)

    def combine_halves(self, job, split):
        assert self.ask(job, "p0-1", "p2-3", split).status_code == 200
        job.refresh_from_db()
        assert self.answer(job, id=job.lesson_rewrite["id"], lessons=[WRITTEN]).status_code == 200
        job.refresh_from_db()
        return job.lesson_rewrite["result"][0]

    def test_a_combined_lesson_can_be_split(self):
        job = self.make_job()
        joined = self.written(job)  # s1-l1 and s1-l2: lines 0-5
        draft = combined(both_kept(), joined)
        assert self.call("job-course-draft", job, "put", draft).status_code == 200

        first, second = self.halves(job, joined["id"], 4, draft)

        assert [(first["first_line"], first["last_line"]), (second["first_line"], second["last_line"])] == [
            (0, 3), (4, 5)]
        draft["sections"][0]["lessons"] = [first, second]
        assert self.call("job-course-draft", job, "put", draft).status_code == 200


class AuthorMoveLineTest(CombineTestCase):
    """The transcript (test_course_draft.TRANSCRIPT): the teacher says lines 0, 2, 3, 4 and 6."""

    def move(self, job, lesson_id, line, draft=None):
        return self.call("job-move-line", job, body={"lesson": lesson_id, "line": line,
                                                     "course_draft": draft or both_kept()})

    def test_the_next_lesson_starts_earlier(self):
        job = self.make_job()  # s1-l1 is lines 0-3, s1-l2 lines 4-5

        assert self.move(job, "s1-l1", 3).status_code == 200

        job.refresh_from_db()
        assert (job.lesson_rewrite["kind"], job.lesson_rewrite["lessons"]) == ("move", ["s1-l1", "s1-l2"])
        assert [(p["id"], p["first_line"], p["last_line"], p["start"], p["end"])
                for p in job.lesson_rewrite["parts"]] == [("p0-2", 0, 2, 0.0, 30.0), ("p3-5", 3, 5, 30.0, 70.0)]
        self.redis.lpush.assert_called_once_with("studio_tool_service:jobs:quick", f"course_from_recording:{job.id}")

    def test_the_next_lesson_starts_later_and_the_draft_takes_the_two(self):
        draft = both_kept()
        first, second = draft["sections"][0]["lessons"]
        first.update(last_line=1, end=20.0)
        second.update(first_line=2, start=20.0)
        job = self.make_job(course_draft=draft)

        assert self.move(job, "s1-l1", 3, draft).status_code == 200
        job.refresh_from_db()
        assert [(p["first_line"], p["last_line"]) for p in job.lesson_rewrite["parts"]] == [(0, 2), (3, 5)]
        assert self.answer(job, id=job.lesson_rewrite["id"], lessons=[WRITTEN, WRITTEN]).status_code == 200
        job.refresh_from_db()
        moved = draft.copy()
        moved["sections"] = [dict(section) for section in draft["sections"]]
        moved["sections"][0]["lessons"] = job.lesson_rewrite["result"]
        assert self.call("job-course-draft", job, "put", moved).status_code == 200

    def test_only_to_another_line_the_teacher_says_between_two_kept_neighbours(self):
        job = self.make_job()
        assert self.move(job, "s1-l1", 4).status_code == 400  # where the next one starts already
        assert self.move(job, "s1-l1", 5).status_code == 400  # the translator's line
        assert self.move(job, "s1-l1", 6).status_code == 400  # past the next lesson
        assert self.move(job, "s2-l1", 7).status_code == 400  # the last lesson of its section: no next one
        assert self.move(job, "s1-l1", 3, a_draft()).status_code == 400  # the next one is switched off
        self.redis.lpush.assert_not_called()


class RewriteSafetyTest(CombineTestCase):
    """What keeps the editing features from getting in each other's way."""

    def test_a_full_section_cant_be_split(self):
        full = a_long_draft(100)  # two sections of 50 one-line lessons
        for item in full["sections"][0]["lessons"]:
            item["last_line"] = item["first_line"]
        job = self.make_job(course_draft=full)
        response = self.call("job-split", job, body={"lesson": "l0", "line": 1, "course_draft": full})
        assert response.status_code == 400
        assert "at most 50" in response.data["error"]

    def test_one_section_of_fifty_kept_lessons_cant_be_split(self):
        draft = a_long_draft(50)
        draft["single_section"] = True
        # A lesson over two lines (0-1), the teacher saying both, so it could be split if there were room.
        draft["sections"][0]["lessons"][0] = lesson("l0", "ཀ", 0, 1, 0.0, 2.0)
        draft["sections"][0]["lessons"].pop(1)
        draft["sections"][1]["lessons"].append(lesson("x", "ཁ", 50, 50, 50.0, 51.0))  # 50 in all again
        job = self.make_job(course_draft=draft)
        self.s3.get_object.side_effect = lambda **_: {"Body": io.BytesIO(json.dumps(
            [{"start": float(n), "end": n + 1.0, "speaker": "teacher", "text": "ཀ།", "warnings": []} for n in range(51)]
        ).encode())}
        response = self.call("job-split", job, body={"lesson": "l0", "line": 1, "course_draft": draft})
        assert (response.status_code, "at most 50" in response.data["error"]) == (400, True)
        draft["sections"][1]["lessons"][-1]["include"] = False  # one fewer kept: room again
        assert self.call("job-split", job, body={"lesson": "l0", "line": 1, "course_draft": draft}).status_code == 200

    def test_one_section_mode_still_keeps_each_section_within_fifty(self):
        # 49 lessons kept in all, but a section of 50 (one switched off): split, it would hold 51, and the draft
        # could no longer be saved.
        draft = a_long_draft(100)
        first, second = draft["sections"][0]["lessons"], draft["sections"][1]["lessons"]
        first[0:2] = [lesson("l0", "ཀ", 0, 1, 0.0, 2.0)]
        first.append(second.pop(0))
        for item in second:
            item["include"] = False
        first[-2]["include"] = False
        draft["single_section"] = True
        job = self.make_job(course_draft=draft)
        lines = [{"start": float(n), "end": n + 1.0, "speaker": "teacher", "text": "ཀ།", "warnings": []}
                 for n in range(101)]
        self.s3.get_object.side_effect = lambda **_: {"Body": io.BytesIO(json.dumps(lines).encode())}

        response = self.call("job-split", job, body={"lesson": "l0", "line": 1, "course_draft": draft})

        assert (response.status_code, "at most 50" in response.data["error"]) == (400, True)
        self.redis.lpush.assert_not_called()

    def test_the_course_waits_for_written_lessons_to_go_in(self):
        job = self.make_job()
        written = self.written(job)
        # Written, but not yet in the saved draft: created now, the course would leave them out.
        assert self.call("job-build", job, body={"approved": True}).status_code == 409

        assert self.call("job-course-draft", job, "put", combined(both_kept(), written)).status_code == 200
        assert self.call("job-build", job, body={"approved": True}).status_code == 200

    def test_written_lessons_that_can_no_longer_go_in_dont_hold_up_the_course(self):
        job = self.make_job()
        self.written(job)
        # The lessons they replace are no longer side by side (e.g. changed in another tab since).
        apart = both_kept()
        apart["sections"].insert(1, {"id": "s3", "title": "གསར་པ།", "lessons": [apart["sections"][0]["lessons"].pop()]})
        RecordingJob.objects.filter(id=job.id).update(course_draft=apart)
        assert self.call("job-build", job, body={"approved": True}).status_code == 200

    def test_the_page_says_it_has_the_lessons(self):
        job = self.make_job()
        self.written(job)

        assert self.call("job-rewrite-seen", job, body={"id": "another"}).data["state"] == "done"
        assert self.call("job-rewrite-seen", job, body={"id": job.lesson_rewrite["id"]}).data["state"] == "applied"
        job.refresh_from_db()
        assert job.lesson_rewrite["state"] == "applied"

    def test_a_save_from_an_older_copy_is_refused(self):
        job = self.make_job()
        assert self.call("job", job, "get").data["job"]["draft_revision"] == 0

        first = self.call("job-course-draft", job, "put", {**a_draft(), "revision": 0})
        assert (first.status_code, first.data["draft_revision"]) == (200, 1)
        # Another tab still showing revision 0.
        stale = self.call("job-course-draft", job, "put", {**a_draft(), "revision": 0})
        assert (stale.status_code, stale.data["stale"]) == (409, True)
        assert self.call("job-split", job, body={"lesson": "s1-l1", "line": 2, "course_draft": a_draft(),
                                                 "revision": 0}).status_code == 409
        # Asking for lessons to be written again is a save too.
        asked = self.call("job-split", job, body={"lesson": "s1-l1", "line": 2, "course_draft": a_draft(),
                                                  "revision": 1})
        assert (asked.status_code, asked.data["job"]["draft_revision"]) == (200, 2)


class ServiceCombineTest(CombineTestCase):
    def test_the_service_reads_the_two_lessons(self):
        job = self.make_job()
        url = reverse("course_from_recording:service-job", kwargs={"job_id": job.id})
        assert self.service.get(url).data["lesson_rewrite"] is None

        self.ask(job, "s1-l1", "s1-l2", both_kept())

        job.refresh_from_db()
        shown = self.service.get(url).data["lesson_rewrite"]
        assert (shown["id"], shown["kind"]) == (job.lesson_rewrite["id"], "combine")
        assert [item["id"] for item in shown["originals"]] == ["s1-l1", "s1-l2"]
        assert shown["parts"] == [{"id": "c0-5", "first_line": 0, "last_line": 5, "start": 0.0, "end": 70.0,
                                   "minutes": 1.2}]

    def test_the_service_says_why_it_couldnt(self):
        job = self.make_job()
        self.ask(job, "s1-l1", "s1-l2", both_kept())
        job.refresh_from_db()

        assert self.answer(job, id=job.lesson_rewrite["id"], error="The AI model is busy.").status_code == 200

        shown = self.call("job", job, "get").data["job"]["lesson_rewrite"]
        assert (shown["state"], shown["error"]) == ("failed", "The AI model is busy.")
        # Asking again is allowed.
        assert self.ask(job, "s1-l1", "s1-l2", both_kept()).status_code == 200

    def test_an_answer_to_another_request_is_refused(self):
        job = self.make_job()
        self.ask(job, "s1-l1", "s1-l2", both_kept())
        job.refresh_from_db()

        assert self.answer(job, id="someone-else", lessons=[WRITTEN]).status_code == 409
        assert self.answer(job, id=job.lesson_rewrite["id"]).status_code == 400  # neither lessons nor an error
        assert self.answer(job, id=job.lesson_rewrite["id"], lessons=[WRITTEN, WRITTEN]).status_code == 400  # 1 part
        assert self.answer(job, id=job.lesson_rewrite["id"], lessons=[WRITTEN]).status_code == 200
        assert self.answer(job, id=job.lesson_rewrite["id"], lessons=[WRITTEN]).status_code == 409  # answered already

    def test_an_answer_after_starting_over_is_refused(self):
        job = self.make_job()
        self.ask(job, "s1-l1", "s1-l2", both_kept())
        job.refresh_from_db()
        request_id = job.lesson_rewrite["id"]
        RecordingJob.objects.filter(id=job.id).update(status="cancelled")

        response = self.answer(job, id=request_id, lessons=[WRITTEN])

        assert (response.status_code, response.data["status"]) == (409, "cancelled")
