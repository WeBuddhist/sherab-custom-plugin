"""
Lessons of the draft written again by the AI: two neighbouring lessons combined into one, one lesson split in two
at a line of its transcript, or the line between two neighbouring lessons moved.

The author asks (views.JobCombineLessonsView, views.JobSplitLessonView, views.JobMoveLineView). Studio works out
the new lessons' places in the recording (``parts``), keeps the request on the job (``lesson_rewrite``) and puts
the job on the service's queue; the job stays at course_draft_ready, so the author goes on shaping the rest. The
service asks the AI to write each part from the teacher's words in it, and sends them back
(views_service.ServiceRewrittenLessonsView).
Studio keeps them with the request; the author's page puts them in place of the lessons they replace and saves
the draft, and from then the request is "applied". The page keeps what they replaced, so the author can undo.

The draft check (``lessons_fit``) then has to know which lessons may stand in the draft: those SherabAI suggested
(``rewritten_lessons["base"]``, taken at the first request) and each one written since (``["made"]``). Lessons
follow each other with nothing left out: each starts on the line after the one before it ends, from the first
suggested lesson's first line to the last one's last line.

    lesson_rewrite = {"id", "kind": "combine" | "split" | "move", "lessons": [ids replaced], "originals": [them],
                      "parts": [where each new lesson is], "state", "error", "result": [new lessons], "started"}
    state: "writing" -> "done" (written) -> "applied" (in the saved draft), or "failed"
"""

import uuid
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _

from .serializers import draft_lessons

WRITING, DONE, APPLIED, FAILED = "writing", "done", "applied", "failed"
COMBINE, SPLIT, MOVE = "combine", "split", "move"
# What the AI writes for a lesson, and "Reset to SherabAI's suggestion" puts back.
TEXT_FIELDS = ("title", "summary", "key_points", "mcq", "reflection")

# Far longer than the AI takes; after it, a request still "writing" (e.g. the service stopped) has failed, so
# the author isn't kept from creating the course for good.
TOO_LONG = timedelta(minutes=10)


def took_too_long_message():
    return _("SherabAI took too long to write these subsections. Try again.")


def span(lesson):
    """What may not change about a lesson: its id and where it is in the recording."""
    return [lesson["id"], lesson["first_line"], lesson["last_line"], lesson["start"], lesson["end"]]


def part(prefix, first_line, last_line, start, end):
    """A new lesson's place in the recording. Its id is new (named by its lines), so audio cut earlier for another
    lesson is never taken for it."""
    return {
        "id": f"{prefix}{first_line}-{last_line}",
        "first_line": first_line,
        "last_line": last_line,
        "start": start,
        "end": end,
        "minutes": round((end - start) / 60, 1),
    }


def current(job):
    """The job's latest request, with one that has been writing for too long counted as failed."""
    request = dict(job.lesson_rewrite or {})
    if request.get("state") == WRITING:
        started = parse_datetime(request.get("started") or "")
        if started is None or timezone.now() - started > TOO_LONG:
            request.update(state=FAILED, error=took_too_long_message())
    return request


def is_writing(job):
    return current(job).get("state") == WRITING


def lessons_fit(draft, job):
    """
    True if the draft's lessons are ones that may stand in it: until one has been written again, the saved draft's,
    in the same order and at the same places; after, any the AI suggested or wrote, following each other through
    the whole recording with nothing left out or repeated.
    """
    known = job.rewritten_lessons or {}
    if not known.get("base"):
        return draft_lessons(draft) == draft_lessons(job.course_draft)
    spans = {item[0]: item for item in known["base"]}
    spans.update({lesson_id: made["span"] for lesson_id, made in known.get("made", {}).items()})
    lessons = draft_lessons(draft)
    if not lessons or any(spans.get(item[0]) != list(item) for item in lessons):
        return False
    base = known["base"]
    if lessons[0][1] != base[0][1] or lessons[-1][2] != base[-1][2]:
        return False
    return all(after[1] == before[2] + 1 for before, after in zip(lessons, lessons[1:]))


def neighbours(draft, first_id, second_id):
    """The two lessons, if ``second_id`` comes straight after ``first_id`` in the same section; else None."""
    for section in draft["sections"]:
        ids = [lesson["id"] for lesson in section["lessons"]]
        if first_id in ids:
            at = ids.index(first_id)
            if at + 1 < len(ids) and ids[at + 1] == second_id:
                return section["lessons"][at], section["lessons"][at + 1]
            return None
    return None


def section_of(draft, lesson_id):
    return next((section for section in draft["sections"]
                 if lesson_id in {lesson["id"] for lesson in section["lessons"]}), None)


def find(draft, lesson_id):
    return next((lesson for lesson in _lessons(draft) if lesson["id"] == lesson_id), None)


def still_together(draft, request):
    """The lessons being written again are still in the draft, as they were asked for (side by side, for two)."""
    ids = request["lessons"]
    if len(ids) == 2:
        return neighbours(draft, *ids) is not None
    return find(draft, ids[0]) is not None


def combined_part(first, second):
    return part("c", first["first_line"], second["last_line"], first["start"], second["end"])


def _cut(first, second, line, lines, edits):
    """
    The two lessons over ``first``'s start to ``second``'s end (the same lesson, for a split) when the second starts
    at transcript line ``line``; or None if it can't: the line must be after the first's first line, no later than
    the second's last, and one the teacher says (so each part has the teacher's words).
    """
    if not first["first_line"] < line <= second["last_line"] or line >= len(lines):
        return None
    said = lines[line]
    if said.get("speaker") != "teacher" or not (edits.get(str(line)) or said.get("text") or "").strip():
        return None
    at = round(float(said["start"]), 2)
    if not first["start"] < at < second["end"]:
        return None
    return [
        part("p", first["first_line"], line - 1, first["start"], at),
        part("p", line, second["last_line"], at, second["end"]),
    ]


def split_parts(lesson, line, lines, edits):
    """The two halves of ``lesson`` if it is split before transcript line ``line``, or None if it can't be."""
    return _cut(lesson, lesson, line, lines, edits)


def moved_parts(first, second, line, lines, edits):
    """
    Two neighbouring lessons with the line between them moved, so the second starts at transcript line ``line``
    (earlier, taking the first's last lines, or later, giving its own first lines to the first); or None if it
    can't be, or if the line is where the second already starts.
    """
    if line == second["first_line"]:
        return None
    return _cut(first, second, line, lines, edits)


def start(job, draft, kind, originals, parts, line=None):
    """Note the request on the job (not saved here). ``draft`` is the author's latest, already checked."""
    if not (job.rewritten_lessons or {}).get("base"):
        # The first request: every lesson in the saved draft is one SherabAI suggested.
        job.rewritten_lessons = {"base": [span(lesson) for lesson in _lessons(job.course_draft)], "made": {}}
    job.course_draft = draft
    job.lesson_rewrite = {
        "id": uuid.uuid4().hex,
        "kind": kind,
        "lessons": [lesson["id"] for lesson in originals],
        "originals": originals,
        "parts": parts,
        "line": line,
        "state": WRITING,
        "error": "",
        "started": timezone.now().isoformat(),
    }


def finish(job, contents):
    """
    The service wrote the new lessons (``contents``, one per part: title, summary, key points, questions,
    reflection): keep them with the request, ready for the author's page to put in place, and note each one.
    """
    result = [{**content, **place, "include": True} for content, place in zip(contents, job.lesson_rewrite["parts"])]
    made = dict(job.rewritten_lessons.get("made", {}))
    for lesson, content in zip(result, contents):
        # Its text too, for "Reset to SherabAI's suggestion" on it later (suggested_texts).
        made[lesson["id"]] = {"span": span(lesson), "text": dict(content)}
    job.rewritten_lessons = {**job.rewritten_lessons, "made": made}
    job.lesson_rewrite = {**job.lesson_rewrite, "state": DONE, "result": result}


def suggested_texts(job):
    """
    What the AI wrote for each lesson it wrote again, [{id, text: {title, summary, key_points, mcq, reflection}}],
    for the author's page to reset that lesson to; the first suggestion has the others' text. A list, not keyed by
    id: the page turns keys into camelCase, which would change ids such as "c0-5".
    """
    texts = {}
    # The latest request's lessons keep their text with it (also for lessons written before the text was kept).
    for lesson in (job.lesson_rewrite or {}).get("result") or []:
        texts[lesson["id"]] = {key: lesson[key] for key in TEXT_FIELDS if key in lesson}
    for lesson_id, item in (job.rewritten_lessons or {}).get("made", {}).items():
        if item.get("text"):
            texts[lesson_id] = item["text"]
    return [{"id": lesson_id, "text": text} for lesson_id, text in texts.items()]


def fail(job, message):
    job.lesson_rewrite = {**job.lesson_rewrite, "state": FAILED, "error": message}


def note_seen(job, request_id):
    """The author's page has the new lessons and has put them in its draft: from now on they are the page's to keep
    or undo, as any change, so a page opened again doesn't put them in a second time."""
    request = job.lesson_rewrite or {}
    if request.get("id") == request_id and request.get("state") == DONE:
        job.lesson_rewrite = {**request, "state": APPLIED}


def note_saved(job, draft):
    """A saved draft with the new lessons in it: the author's page has put them in place."""
    request = job.lesson_rewrite or {}
    if request.get("state") == DONE:
        ids = {lesson["id"] for lesson in _lessons(draft)}
        if all(lesson["id"] in ids for lesson in request["result"]):
            job.lesson_rewrite = {**request, "state": APPLIED}


def for_author(job):
    """The request as the author's page sees it."""
    request = current(job)
    if not request:
        return None
    return {key: request.get(key) for key in ("id", "kind", "lessons", "originals", "line", "state", "error", "result")}


def for_service(job):
    """What the service needs to write it: the request's id and kind, the lessons it replaces, and the new parts."""
    request = current(job)
    if request.get("state") != WRITING:
        return None
    return {key: request[key] for key in ("id", "kind", "originals", "parts")}


def _lessons(draft):
    return [lesson for section in (draft or {}).get("sections", []) for lesson in section["lessons"]]
