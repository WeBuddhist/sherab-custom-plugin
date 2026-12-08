"""
Tests for outline.course_so_far: what a course already has, for the AI to continue it. Run under CMS test
settings.
"""

from unittest import mock

from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

from course_from_recording import outline
from course_from_recording.course import LABELS


class CourseSoFarTest(ModuleStoreTestCase):
    def setUp(self):
        super().setUp()
        self.course = CourseFactory.create(display_name="Demo course")

    def section(self, title, lessons=()):
        """``lessons``: (title, [(page title, html), ...]) subsections."""
        chapter = BlockFactory.create(parent=self.course, category="chapter", display_name=title)
        for lesson_title, pages in lessons:
            sequential = BlockFactory.create(parent=chapter, category="sequential", display_name=lesson_title)
            for page_title, html in pages:
                vertical = BlockFactory.create(parent=sequential, category="vertical", display_name=page_title)
                if html is not None:
                    BlockFactory.create(parent=vertical, category="html", display_name=page_title, data=html)

    def test_an_empty_course_has_nothing(self):
        assert outline.course_so_far(self.course.id) == {}

    def test_titles_in_order_with_short_summaries(self):
        self.section("༡། ཐོག་མ།", [
            # A lesson the tool wrote: the summary comes from its Key points page, not the Listen page.
            ("སྐྱབས་འགྲོ།", [
                (LABELS["listen"], "<p>གསུང་ཆོས་ཀྱི་ཚིག</p>"),
                (LABELS["key_points"], f"<h3>{LABELS['summary']}</h3><p>སྐྱབས་འགྲོའི་ &amp; བསྡུས་དོན།</p>"),
            ]),
            # A lesson written by hand: its first text.
            ("Lesson by hand", [("Intro", None), ("Reading", "<script>x()</script><p>First&nbsp;words.</p>")]),
        ])
        self.section("Empty section")

        assert outline.course_so_far(self.course.id) == {
            "course_name": "Demo course",
            "sections": [
                {"title": "༡། ཐོག་མ།", "lessons": [
                    {"title": "སྐྱབས་འགྲོ།", "summary": "སྐྱབས་འགྲོའི་ & བསྡུས་དོན།"},
                    {"title": "Lesson by hand", "summary": "First words."},
                ]},
                {"title": "Empty section", "lessons": []},
            ],
        }

    def test_a_long_summary_is_cut(self):
        self.section("ཀ", [("ཁ", [("Page", "<p>" + "a" * 1000 + "</p>")])])
        summary = outline.course_so_far(self.course.id)["sections"][0]["lessons"][0]["summary"]
        assert len(summary) == outline.SUMMARY_CHARS and summary.endswith("…")

    def test_too_long_drops_the_earliest_summaries_first(self):
        for title in ("one", "two", "three"):
            self.section(title, [(f"{title} lesson", [(f"{title} page", f"<p>{title * 10}</p>")])])

        with mock.patch.object(outline, "TOTAL_CHARS", 100):
            sections = outline.course_so_far(self.course.id)["sections"]

        assert [section["title"] for section in sections] == ["one", "two", "three"]  # every title stays
        summaries = [section["lessons"][0]["summary"] for section in sections]
        assert summaries == ["", "", "three" * 10]

    def test_a_course_that_cant_be_read_has_nothing(self):
        with mock.patch.object(outline, "modulestore", side_effect=RuntimeError("down")):
            assert outline.course_so_far(self.course.id) == {}
