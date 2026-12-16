"""Reading the prayer files an author uploads with a recording (prayers.py)."""

import io
import zipfile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from course_from_recording import prayers

VERSE = "བྱང་ཆུབ་སེམས་མཆོག་རིན་པོ་ཆེ། །མ་སྐྱེས་པ་རྣམས་སྐྱེ་གྱུར་ཅིག །"
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def docx(*paragraphs, xml=None):
    body = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    document = xml or f'<?xml version="1.0"?><w:document {W}><w:body>{body}</w:body></w:document>'
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("word/document.xml", document)
    return data.getvalue()


def test_a_text_file_in_utf8_with_or_without_a_bom():
    for data in (VERSE.encode(), b"\xef\xbb\xbf" + VERSE.encode()):
        name, text, syllables = prayers.read_prayer_file("Dedication.txt", data)
        assert (name, text, syllables) == ("Dedication", VERSE, 14)


def test_a_text_file_in_utf16():
    assert prayers.read_prayer_file("བསྔོ་བ།.TXT", VERSE.encode("utf-16"))[1] == VERSE


def test_a_text_file_in_another_encoding_is_explained():
    with pytest.raises(prayers.PrayerFileError, match="Save it as UTF-8"):
        prayers.read_prayer_file("old.txt", b"\xff" + VERSE.encode())


def test_a_word_document_one_line_per_paragraph():
    first, second = VERSE.split(" ", 1)
    name, text, _ = prayers.read_prayer_file("Heart Sutra.docx", docx(first, second))
    assert name == "Heart Sutra"
    assert text == f"{first}\n{second}"


def test_tabs_and_line_breaks_in_a_word_document():
    xml = (f'<w:document {W}><w:body><w:p><w:r><w:t>བྱང་ཆུབ་སེམས་མཆོག</w:t><w:tab/>'
           f"<w:t>རིན་པོ་ཆེ།</w:t><w:br/><w:t>མ་སྐྱེས་པ་རྣམས་སྐྱེ་གྱུར་ཅིག</w:t></w:r></w:p></w:body></w:document>")
    assert prayers.read_prayer_file("a.docx", docx(xml=xml))[1] == (
        "བྱང་ཆུབ་སེམས་མཆོག རིན་པོ་ཆེ།\nམ་སྐྱེས་པ་རྣམས་སྐྱེ་གྱུར་ཅིག"
    )


def test_the_text_of_a_text_box_is_read_once():
    # Word writes a text box twice: as it is (mc:Choice) and for older programs (mc:Fallback).
    first, second = VERSE.split(" ", 1)
    box = f"<w:txbxContent><w:p><w:r><w:t>{second}</w:t></w:r></w:p></w:txbxContent>"
    xml = (f'<w:document {W} xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"><w:body>'
           f"<w:p><w:r><w:t>{first}</w:t></w:r><w:r><mc:AlternateContent><mc:Choice>{box}</mc:Choice>"
           f"<mc:Fallback><w:pict>{box}</w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>"
           "</w:body></w:document>")
    assert prayers.read_prayer_file("a.docx", docx(xml=xml))[1] == f"{first}\n{second}"


def test_a_broken_or_unsafe_word_document_is_refused():
    entity = (f'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x "{VERSE}">]>'
              f"<w:document {W}><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>")
    for data in (b"not a zip", docx(xml="<w:document"), docx(xml=entity)):
        with pytest.raises(prayers.PrayerFileError, match="could not be read as a Word document"):
            prayers.read_prayer_file("broken.docx", data)


def test_only_tibetan_text_can_be_matched():
    with pytest.raises(prayers.PrayerFileError, match="no Tibetan text"):
        prayers.read_prayer_file("english.txt", ("May all beings be happy. " * 20).encode())
    with pytest.raises(prayers.PrayerFileError, match="no Tibetan text"):
        prayers.read_prayer_file("short.txt", "ཨོཾ་མ་ཎི།".encode())
    # Some English (a title, a note) next to the Tibetan is fine.
    assert prayers.read_prayer_file("mixed.txt", f"Dedication\n{VERSE}".encode())[2] == 14


def test_only_text_and_word_files_up_to_the_size_limit():
    with pytest.raises(prayers.PrayerFileError, match=r"\.txt or \.docx"):
        prayers.read_prayer_file("prayer.pdf", VERSE.encode())
    with pytest.raises(prayers.PrayerFileError, match="larger than 5 MB"):
        prayers.read_prayer_file("long.txt", VERSE.encode() * 70000)


def test_at_most_five_files_counting_those_kept():
    files = [SimpleUploadedFile(f"{n}.txt", VERSE.encode()) for n in range(3)]
    assert [name for name, *_ in prayers.read_prayer_files(files, kept=2)] == ["0", "1", "2"]
    with pytest.raises(prayers.PrayerFileError, match="at most 5"):
        prayers.read_prayer_files(files, kept=3)


def test_a_file_too_large_is_refused_before_it_is_read():
    upload = SimpleUploadedFile("long.txt", b"x")
    upload.size = prayers.MAX_PRAYER_BYTES + 1
    with pytest.raises(prayers.PrayerFileError, match="larger than 5 MB"):
        prayers.read_prayer_files([upload])
