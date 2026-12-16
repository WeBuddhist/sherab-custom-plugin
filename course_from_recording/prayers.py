"""
The texts of the prayers recited in a recording, from files the author uploads with it (.txt or .docx).

    read_prayer_files(files) -> [(name, filename, text, syllables)], or raises PrayerFileError for the author

The service transcribes the chanting of a job that has prayer texts and matches it to them, so the transcript and
the course show each prayer as written rather than as heard. Only the text is kept (models.PrayerText), never the
file. A .docx is a zip of XML files: its words are in word/document.xml, read here with defusedxml (no extra
library), one line per paragraph.
"""

import io
import os
import re
import zipfile

from defusedxml import ElementTree
from django.utils.translation import gettext as _

MAX_PRAYER_FILES = 5
MAX_PRAYER_BYTES = 5 * 1024 * 1024
PRAYER_EXTENSIONS = (".txt", ".docx")
# The words of a .docx, unzipped. Far more than any prayer; a zip that unpacks to more is refused (a "zip bomb").
MAX_DOCUMENT_XML_BYTES = 50 * 1024 * 1024
MIN_SYLLABLES = 10
MAX_NAME = 100

WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
TIBETAN = re.compile(r"[ༀ-࿿]")
SYLLABLE_BREAK = re.compile(r"[་-༔\s]+")  # tsheg, shad and the other marks between syllables


class PrayerFileError(ValueError):
    """A prayer file that can't be used; the message is for the author."""


def prayer_name(filename):
    """'Heart Sutra.docx' -> 'Heart Sutra'."""
    return os.path.splitext(os.path.basename(filename))[0].strip()[:MAX_NAME] or filename[:MAX_NAME]


def tibetan_syllables(text):
    return [part for part in SYLLABLE_BREAK.split(text) if TIBETAN.search(part)]


def _text_of_txt(data, filename):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    else:
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    raise PrayerFileError(_("{file} could not be read. Save it as UTF-8 text and upload it again.").format(
        file=filename
    ))


def _paragraph_lines(paragraph):
    """
    A paragraph's text, then the text of the paragraphs inside it (a text box holds its own), each read once:
    [line]. Word keeps a second copy of a text box for older programs (mc:Fallback); it is skipped.
    """
    parts, inner = [], []

    def walk(element):
        for child in element:
            if child.tag == FALLBACK:
                continue
            if child.tag == f"{WORD_NS}p":
                inner.extend(_paragraph_lines(child))
            elif child.tag == f"{WORD_NS}t":
                parts.append(child.text or "")
            elif child.tag == f"{WORD_NS}tab":
                parts.append(" ")
            elif child.tag in (f"{WORD_NS}br", f"{WORD_NS}cr"):
                parts.append("\n")
            else:
                walk(child)

    walk(paragraph)
    return ["".join(parts)] + inner


def _document_lines(element):
    """The text of every paragraph in ``element``, in order, one line each."""
    lines = []
    for child in element:
        if child.tag == FALLBACK:
            continue
        lines.extend(_paragraph_lines(child) if child.tag == f"{WORD_NS}p" else _document_lines(child))
    return lines


def _text_of_docx(data, filename):
    unreadable = PrayerFileError(_("{file} could not be read as a Word document.").format(file=filename))
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as document:
            info = document.getinfo("word/document.xml")
            if info.file_size > MAX_DOCUMENT_XML_BYTES:
                raise PrayerFileError(_("{file} is too large to read.").format(file=filename))
            root = ElementTree.fromstring(document.read(info))
        return "\n".join(_document_lines(root))
    except PrayerFileError:
        raise
    except Exception as error:  # a broken zip, no document.xml, broken, unsafe or too deeply nested XML
        raise unreadable from error


def clean_text(text):
    """Line ends made plain, spaces at the ends of lines and empty lines at the start and end removed."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join(lines).strip("\n")


def read_prayer_file(filename, data):
    """The prayer in one uploaded file: (name, text, syllables). Raises PrayerFileError."""
    extension = os.path.splitext(filename)[1].lower()
    if extension not in PRAYER_EXTENSIONS:
        raise PrayerFileError(_("{file}: upload prayers as .txt or .docx files.").format(file=filename))
    if len(data) > MAX_PRAYER_BYTES:
        raise PrayerFileError(_("{file} is larger than {size} MB.").format(
            file=filename, size=MAX_PRAYER_BYTES // (1024 * 1024)
        ))
    text = clean_text(_text_of_docx(data, filename) if extension == ".docx" else _text_of_txt(data, filename))

    letters = [char for char in text if char.isalpha() or TIBETAN.match(char)]
    tibetan = sum(1 for char in letters if TIBETAN.match(char))
    syllables = tibetan_syllables(text)
    if len(syllables) < MIN_SYLLABLES or tibetan * 2 < len(letters):
        raise PrayerFileError(_("{file} has no Tibetan text to match the chanting to.").format(file=filename))
    return prayer_name(filename), text, len(syllables)


def read_prayer_files(files, kept=0):
    """
    Every uploaded prayer file (Django UploadedFile objects), checked: [(name, filename, text, syllables)].
    ``kept``: how many prayers from an earlier job come along too, counted in the limit.
    """
    if len(files) + kept > MAX_PRAYER_FILES:
        raise PrayerFileError(_("Upload at most {count} prayer files.").format(count=MAX_PRAYER_FILES))
    read = []
    for upload in files:
        if upload.size > MAX_PRAYER_BYTES:  # before reading it into memory
            raise PrayerFileError(_("{file} is larger than {size} MB.").format(
                file=upload.name, size=MAX_PRAYER_BYTES // (1024 * 1024)
            ))
        name, text, syllables = read_prayer_file(upload.name, upload.read())
        read.append((name, upload.name, text, syllables))
    return read
