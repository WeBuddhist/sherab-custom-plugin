"""
What a course already has, in short, for the service to continue it when a recording is added.

    course_so_far(course_key) -> {"course_name": ..., "sections": [{"title": ..., "lessons": [{"title", "summary"}]}]}

Taken when the author asks for a suggestion (views.JobSuggestCourseView) and kept on the job (course_context);
the service puts it in the AI's prompts. An empty course gives {}, and so does a course that can't be read: the
suggestion is then made as for a new course, which is no worse than before.

section_numbers(course_key, locators) -> [3, None, ...]: where sections a job wrote are in the outline today, for
the tool page's "Course ready" screen (the author may have moved or deleted them in Studio since).

A lesson's summary is the text of its "Key points" page when the recording tool wrote it, else of its first
text component, cut short. The whole is kept small: every title stays, and if it is still too long the summaries
of the earliest sections go first, since the AI continues from the end.
"""

import logging
import re

from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import UsageKey
from xmodule.modulestore.django import modulestore

from .course import LABELS, OLD_LABELS

log = logging.getLogger(__name__)

SUMMARY_CHARS = 300
TOTAL_CHARS = 12000


def html_to_text(html):
    """The readable text of an HTML component: no scripts, styles or tags, whitespace collapsed."""
    html = re.sub(r"(?is)<(script|style)\b.*?>.*?</\1>", " ", html or "")
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&amp;", "&")
    return re.sub(r"\s+", " ", text).strip()


def _cut(text, limit):
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _text_of(unit):
    """The text of a unit's HTML components."""
    return " ".join(
        html_to_text(getattr(component, "data", ""))
        for component in unit.get_children()
        if component.category == "html"
    ).strip()


def lesson_summary(subsection):
    units = subsection.get_children()
    key_points = [unit for unit in units if unit.display_name == LABELS["key_points"]]
    for unit in key_points + units:
        text = _text_of(unit)
        if text:
            # The tool's "Key points" page starts with its main content's heading (or the one it had before).
            for heading in (LABELS["summary"], *OLD_LABELS["summary"]):
                if text.startswith(heading):
                    text = text.removeprefix(heading).strip()
                    break
            return _cut(text, SUMMARY_CHARS)
    return ""


def _size(sections):
    return sum(
        len(section["title"]) + sum(len(lesson["title"]) + len(lesson["summary"]) for lesson in section["lessons"])
        for section in sections
    )


def course_so_far(course_key):
    try:
        course = modulestore().get_course(course_key, depth=None)
        if course is None:
            return {}
        sections = [
            {
                "title": chapter.display_name_with_default,
                "lessons": [
                    {"title": subsection.display_name_with_default, "summary": lesson_summary(subsection)}
                    for subsection in chapter.get_children()
                ],
            }
            for chapter in course.get_children()
        ]
    except Exception:  # pylint: disable=broad-except
        # Not worth stopping the suggestion for: it is made as for a new course.
        log.exception("Could not read the outline of course %s for a recording job", course_key)
        return {}
    if not sections:
        return {}

    for section in sections:
        if _size(sections) <= TOTAL_CHARS:
            break
        for lesson in section["lessons"]:
            lesson["summary"] = ""
    return {"course_name": course.display_name_with_default, "sections": sections}


def section_numbers(course_key, locators):
    """
    Where each of these sections is in the course outline today: its number (1 for the first section), or None
    for one deleted since. Matched by block id, which stays the same however the key is written. None as a
    whole when the course can't be read.
    """
    try:
        course = modulestore().get_course(course_key, depth=0)
        order = {child.block_id: number for number, child in enumerate(course.children, start=1)}
    except Exception:  # pylint: disable=broad-except
        log.exception("Could not read the outline of course %s for a recording job", course_key)
        return None

    def number(locator):
        try:
            return order.get(UsageKey.from_string(locator).block_id)
        except InvalidKeyError:
            return None

    return [number(locator) for locator in locators]
