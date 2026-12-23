import importlib.metadata
import logging
import mimetypes
import random
import socket
from pathlib import Path
from urllib.parse import urlparse

import pytest
from django.conf import settings
from documents.parsers import ParseError
from gotenberg_client.options import PdfAFormat
from paperless.parsers import ParserProtocol
from paperless.parsers.registry import get_parser_registry
from PIL import Image

import paperlessngx_default_parser.parsers as parsers_module
from paperlessngx_default_parser.parsers import DefaultDocumentParser

# --- identity and interface ---


def test_implements_parser_protocol(parser):
    assert isinstance(parser, ParserProtocol)


def test_version_comes_from_package_metadata():
    assert DefaultDocumentParser.version == importlib.metadata.version(
        "paperlessngx_default_parser"
    )


def test_produces_pdf_rendition_but_no_archive(parser):
    assert parser.can_produce_archive is False
    assert parser.requires_pdf_rendition is True


def test_date_is_not_determined(parser, utf8_file):
    assert parser.get_date() is None


def test_temporary_directory_is_removed_on_exit(scratch_dir):
    with DefaultDocumentParser() as parser:
        tempdir = parser._tempdir
        assert tempdir.is_dir()
        assert tempdir.parent == scratch_dir
    assert not tempdir.exists()


# --- supported mime types ---


MIME_TYPES = (
    "# comment line\n"
    "\n"
    "   \n"
    "application/x-with-extensions\tfoo bar\n"
    "application/x-several-tabs\t\t\tbaz\n"
    "application/x-spaces    qux quux\n"
    "application/x-without-extension\n"
    "application/x-trailing-comment\tabc # comment\n"
    "text/plain\tasc txt\n"
)


def test_supported_mime_types_are_read_from_etc_mime_types(mime_types_file):
    mime_types_file(MIME_TYPES)

    supported = DefaultDocumentParser.supported_mime_types()

    assert supported["application/x-with-extensions"] == ".foo"
    assert supported["application/x-several-tabs"] == ".baz"
    assert supported["application/x-spaces"] == ".qux"
    assert supported["application/x-without-extension"] == ""
    assert supported["application/x-trailing-comment"] == ".abc"
    assert "#" not in supported


def test_etc_mime_types_decides_the_default_extension(mime_types_file):
    # Python itself prefers .txt, but /etc/mime.types lists .asc first (behaviour of version 3.0.1)
    mime_types_file(MIME_TYPES)

    assert DefaultDocumentParser.supported_mime_types()["text/plain"] == ".asc"


def test_supported_mime_types_include_those_known_to_python(mime_types_file):
    mime_types_file("")

    supported = DefaultDocumentParser.supported_mime_types()

    assert supported["application/pdf"] == ".pdf"
    assert supported["text/plain"] == mimetypes.guess_extension("text/plain")


def test_missing_etc_mime_types_logs_warning(mime_types_file, caplog):
    mime_types_file(None)

    with caplog.at_level(logging.WARNING, logger=parsers_module.logger.name):
        supported = DefaultDocumentParser.supported_mime_types()

    assert supported["application/pdf"] == ".pdf"
    assert "Could not read /etc/mime.types" in caplog.text


def test_every_extension_known_to_python_is_accepted_by_paperless(mime_types_file):
    """
    Paperless-ngx accepts a file in the consumption directory if its extension is one mimetypes knows
    for a supported mime type, or the parser's default extension. Every extension mimetypes knows must
    therefore belong to a supported mime type.
    """
    mime_types_file("")
    supported = DefaultDocumentParser.supported_mime_types()

    for extension, mime_type in mimetypes.types_map.items():
        assert mime_type in supported, extension


def test_supported_mime_types_are_cached(mime_types_file):
    mime_types_file(MIME_TYPES)
    first = DefaultDocumentParser.supported_mime_types()

    mime_types_file("application/x-other\tother\n")

    assert DefaultDocumentParser.supported_mime_types() is first


# --- score and parser selection ---


@pytest.mark.parametrize("mime_type", ["text/plain", "application/x-anything"])
def test_score_is_lowest_priority(mime_type):
    assert DefaultDocumentParser.score(mime_type, "file") == -100


def test_registry_prefers_built_in_parser():
    assert (
        get_parser_registry().get_parser_for_file("text/plain", "file.txt")
        is not DefaultDocumentParser
    )


def test_registry_falls_back_to_default_parser(mime_types_file):
    mime_types_file("application/x-only-known-to-default-parser\n")

    assert (
        get_parser_registry().get_parser_for_file(
            "application/x-only-known-to-default-parser", "file"
        )
        is DefaultDocumentParser
    )


# --- text detection ---


@pytest.mark.parametrize(
    ("sample", "expected_encoding"),
    [
        ("utf8_file", "utf-8"),
        ("cp1252_file", "Windows-1252"),
        ("utf16_file", "UTF-16"),
        ("gzip_file", None),
        ("random_binary_file", None),
        ("empty_file", None),
    ],
)
def test_detect_text_encoding(parser, request, sample, expected_encoding):
    path = request.getfixturevalue(sample)
    assert parser._detect_text_encoding(path) == expected_encoding


def test_binary_with_detected_encoding_is_rejected_by_printable_ratio(
    parser, make_file
):
    # chardet reports an encoding for this data (cp1026), only the share of printable characters
    # (about 76%) shows that it is not text
    rng = random.Random(3)
    alphabet = list(range(0x20, 0x7F)) * 3 + list(range(0x80, 0x100))
    path = make_file("pseudo_text.bin", bytes(rng.choice(alphabet) for _ in range(20_000)))

    # precondition: chardet does detect an encoding, so the printable check is what rejects it
    detector = parsers_module.UniversalDetector()
    detector.feed(path.read_bytes())
    detector.close()
    assert detector.result["encoding"] is not None

    assert parser._detect_text_encoding(path) is None


def test_nul_byte_in_sample_is_binary(parser, make_file):
    path = make_file("nul.txt", b"some text\x00more text\n" * 10)
    assert parser._detect_text_encoding(path) is None


def test_only_the_start_of_a_file_is_examined(parser, make_file):
    text = b"plain text line\n" * (DefaultDocumentParser.TEXT_SAMPLE_SIZE // 16)
    path = make_file("text_then_binary.bin", text + bytes(range(1, 32)) * 10_000)
    assert parser._detect_text_encoding(path) == "ascii"


# --- parse ---


@pytest.mark.parametrize(
    ("sample", "expected_text"),
    [
        ("utf8_file", "Grüße aus München\nZeile 2\n"),
        ("cp1252_file", "Grüße aus München, schöne Grüße\n" * 20),
        ("utf16_file", "Grüße aus München\n" * 50),
    ],
)
def test_parse_text_file(parser, gotenberg, request, sample, expected_text):
    path = request.getfixturevalue(sample)

    parser.parse(path, "text/plain")

    assert parser.get_text() == expected_text
    assert '<meta charset="utf-8">' in gotenberg.html
    assert "<pre>Grüße aus München" in gotenberg.html
    assert parser.get_archive_path().read_bytes().startswith(b"%PDF")


@pytest.mark.parametrize("sample", ["gzip_file", "random_binary_file", "empty_file"])
def test_parse_binary_file_creates_note(
    parser, gotenberg, request, sample
):
    path = request.getfixturevalue(sample)

    parser.parse(path, "application/octet-stream")

    assert parser.get_text() == ""
    assert "This document was archived by a default parser" in gotenberg.html
    assert f"<b>original file name:</b> {path.name}" in gotenberg.html
    assert "<b>mime type:</b> application/octet-stream" in gotenberg.html
    assert parser.get_archive_path().is_file()


def test_parse_escapes_html_in_content(parser, gotenberg, make_file):
    path = make_file(
        "evil.txt", b'<iframe src="file:///etc/passwd"></iframe><b>bold</b>\n'
    )

    parser.parse(path, "text/plain")

    # the searchable text is kept as is, only the HTML for the PDF is escaped
    assert parser.get_text() == '<iframe src="file:///etc/passwd"></iframe><b>bold</b>\n'
    assert "<iframe" not in gotenberg.html
    assert "&lt;iframe src=&quot;file:///etc/passwd&quot;&gt;" in gotenberg.html


def test_parse_escapes_html_in_note(parser, gotenberg, make_file):
    path = make_file("<img src=x>.bin", b"\x00\x01\x02")

    parser.parse(path, 'application/x-"<evil>')

    assert "<img" not in gotenberg.html
    assert "&lt;img src=x&gt;.bin" in gotenberg.html
    assert "application/x-&quot;&lt;evil&gt;" in gotenberg.html


def test_parse_nul_byte_after_sample_gives_no_text(parser, gotenberg, make_file):
    text = b"plain text line\n" * (DefaultDocumentParser.TEXT_SAMPLE_SIZE // 16 + 1)
    path = make_file("late_nul.txt", text + b"\x00tail")

    parser.parse(path, "text/plain")

    assert parser.get_text() == ""
    assert "This document was archived by a default parser" in gotenberg.html


def test_parse_keeps_long_text_complete(parser, gotenberg, make_file):
    # no length limit: everything is stored as content and so fully searchable
    text = "".join(f"Zeile {i}: Grüße\n" for i in range(150_000))
    path = make_file("long.txt", text.encode())

    parser.parse(path, "text/plain")

    assert len(text) > 2_000_000
    assert parser.get_text() == text
    assert gotenberg.html.endswith("Zeile 149999: Grüße\n</pre></HTML>")


def test_parse_falls_back_to_note_if_file_cannot_be_decoded(
    parser, gotenberg, make_file, caplog
):
    # ASCII in the sample, invalid UTF-8 after it: reading the whole file fails
    text = b"plain text line\n" * (DefaultDocumentParser.TEXT_SAMPLE_SIZE // 16 + 1)
    path = make_file("broken.txt", text + b"\xff\xfe\xfa")
    parser._detect_text_encoding = lambda _: "utf-8"

    with caplog.at_level(logging.DEBUG, logger=parsers_module.logger.name):
        parser.parse(path, "text/plain")

    assert parser.get_text() == ""
    assert "This document was archived by a default parser" in gotenberg.html
    assert "treating it as binary" in caplog.text


# --- PDF conversion ---


@pytest.mark.parametrize(
    ("output_type", "expected_formats"),
    [
        ("pdf", []),
        ("pdfa", [PdfAFormat.A2b]),
        ("pdfa-1", [PdfAFormat.A2b]),
        ("pdfa-2", [PdfAFormat.A2b]),
        ("pdfa-3", [PdfAFormat.A3b]),
    ],
)
def test_pdf_format_follows_ocr_output_type(
    parser, gotenberg, settings, utf8_file, output_type, expected_formats
):
    settings.OCR_OUTPUT_TYPE = output_type

    parser.parse(utf8_file, "text/plain")

    assert gotenberg.pdf_formats == expected_formats


def test_pdfa1_logs_warning(parser, gotenberg, settings, utf8_file, caplog):
    settings.OCR_OUTPUT_TYPE = "pdfa-1"

    with caplog.at_level(logging.WARNING, logger=parsers_module.logger.name):
        parser.parse(utf8_file, "text/plain")

    assert "Gotenberg does not support PDF/A-1a" in caplog.text


def test_gotenberg_error_raises_parse_error(parser, gotenberg, utf8_file):
    gotenberg.error = ConnectionError("Gotenberg not reachable")

    with pytest.raises(ParseError, match="Gotenberg not reachable"):
        parser.parse(utf8_file, "text/plain")


# --- page count ---


def test_page_count_before_parse_is_none(parser, utf8_file):
    assert parser.get_page_count(utf8_file, "text/plain") is None


def test_page_count_is_taken_from_generated_pdf(parser, gotenberg, utf8_file):
    parser.parse(utf8_file, "text/plain")

    assert parser.get_page_count(utf8_file, "text/plain") == 1


def test_page_count_of_broken_pdf_is_none(parser, gotenberg, utf8_file, caplog):
    parser.parse(utf8_file, "text/plain")
    parser.get_archive_path().write_bytes(b"not a pdf")

    with caplog.at_level(logging.WARNING, logger=parsers_module.logger.name):
        assert parser.get_page_count(utf8_file, "text/plain") is None
    assert "Unable to determine PDF page count" in caplog.text


# --- thumbnail ---


def test_thumbnail_is_rendered_from_pdf(parser, gotenberg, utf8_file):
    parser.parse(utf8_file, "text/plain")

    thumbnail = parser.get_thumbnail(utf8_file, "text/plain")

    assert isinstance(thumbnail, Path)
    assert thumbnail.name == "convert.webp"
    with Image.open(thumbnail) as image:
        assert image.format == "WEBP"
        assert image.width == 500


def test_thumbnail_without_pdf_draws_text(parser, utf8_file):
    thumbnail = parser.get_thumbnail(utf8_file, "text/plain")

    assert thumbnail.name == "thumb.webp"
    with Image.open(thumbnail) as image:
        assert image.size == (500, 700)


def test_thumbnail_falls_back_if_rendering_fails(
    parser, gotenberg, utf8_file, monkeypatch, caplog
):
    def broken(*args, **kwargs):
        raise RuntimeError("pdftoppm missing")

    monkeypatch.setattr(parsers_module, "make_thumbnail_from_pdf", broken)
    parser.parse(utf8_file, "text/plain")

    with caplog.at_level(logging.WARNING, logger=parsers_module.logger.name):
        thumbnail = parser.get_thumbnail(utf8_file, "text/plain")

    assert thumbnail.name == "thumb.webp"
    assert "Could not render thumbnail" in caplog.text


def test_fallback_thumbnail_draws_limited_number_of_lines(parser, monkeypatch):
    drawn = []
    monkeypatch.setattr(
        parsers_module.ImageDraw.ImageDraw,
        "text",
        lambda self, xy, text, **kwargs: drawn.append(text),
    )
    parser._text = "\n".join(f"line {i}" for i in range(100))

    parser.get_thumbnail(Path("file.txt"), "text/plain")

    assert drawn[0].splitlines() == [
        f"line {i}" for i in range(DefaultDocumentParser.THUMBNAIL_MAX_LINES)
    ]


# --- metadata ---


def _metadata(entries) -> dict[str, str]:
    assert all(
        entry["namespace"] == "" and entry["prefix"] == "default_parser"
        for entry in entries
    )
    return {entry["key"]: entry["value"] for entry in entries}


def test_metadata_of_text_file(parser, cp1252_file):
    metadata = _metadata(parser.extract_metadata(cp1252_file, "text/plain"))

    assert metadata["content"] == "text"
    assert metadata["encoding"] == "Windows-1252"
    assert "text" in metadata["file_type"]


def test_metadata_of_binary_file(parser, gzip_file):
    metadata = _metadata(parser.extract_metadata(gzip_file, "application/gzip"))

    assert metadata["content"] == "binary"
    assert "encoding" not in metadata
    assert metadata["file_type"].startswith("gzip compressed data")


def test_metadata_without_libmagic(parser, utf8_file, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("libmagic broken")

    monkeypatch.setattr(parsers_module.magic, "from_file", broken)

    with caplog.at_level(logging.WARNING, logger=parsers_module.logger.name):
        metadata = _metadata(parser.extract_metadata(utf8_file, "text/plain"))

    assert metadata == {"content": "text", "encoding": "utf-8"}
    assert "Could not determine file type" in caplog.text


def test_metadata_of_empty_file(parser, empty_file):
    metadata = _metadata(parser.extract_metadata(empty_file, "text/plain"))

    assert metadata == {"file_type": "empty", "content": "empty"}


def test_metadata_agrees_with_parse_on_nul_after_sample(parser, gotenberg, make_file):
    text = b"plain text line\n" * (DefaultDocumentParser.TEXT_SAMPLE_SIZE // 16 + 1)
    path = make_file("late_nul.txt", text + b"\x00tail")

    parser.parse(path, "text/plain")
    metadata = _metadata(parser.extract_metadata(path, "text/plain"))

    assert parser.get_text() == ""
    assert metadata["content"] == "binary"


def test_metadata_of_missing_file_does_not_raise(parser, tmp_path):
    assert parser.extract_metadata(tmp_path / "missing", "text/plain") == []


# --- integration with a real Gotenberg ---


def _gotenberg_reachable() -> bool:
    url = urlparse(settings.TIKA_GOTENBERG_ENDPOINT)
    try:
        with socket.create_connection((url.hostname, url.port or 80), timeout=1):
            return True
    except OSError:
        return False


@pytest.fixture
def real_gotenberg():
    if not _gotenberg_reachable():
        pytest.skip(f"Gotenberg not reachable at {settings.TIKA_GOTENBERG_ENDPOINT}")


@pytest.mark.gotenberg
@pytest.mark.usefixtures("real_gotenberg")
def test_gotenberg_renders_text_with_umlauts(parser, utf8_file):
    import pikepdf
    from pdfminer.high_level import extract_text

    parser.parse(utf8_file, "text/plain")

    pdf = parser.get_archive_path()
    with pikepdf.open(pdf) as document:
        assert len(document.pages) == 1
    assert "Grüße aus München" in extract_text(pdf)


@pytest.mark.gotenberg
@pytest.mark.usefixtures("real_gotenberg")
def test_gotenberg_shows_html_as_text(parser, make_file):
    from pdfminer.high_level import extract_text

    path = make_file("evil.txt", b"<b>not bold</b> <iframe src='file:///etc/passwd'></iframe>\n")

    parser.parse(path, "text/plain")

    text = extract_text(parser.get_archive_path())
    assert "<b>not bold</b>" in text
    assert "<iframe src='file:///etc/passwd'></iframe>" in text
    assert "root:" not in text


@pytest.mark.gotenberg
@pytest.mark.usefixtures("real_gotenberg")
def test_gotenberg_page_count_of_multi_page_text(parser, make_file):
    import pikepdf

    path = make_file("pages.txt", "".join(f"line {i}\n" for i in range(500)).encode())

    parser.parse(path, "text/plain")

    with pikepdf.open(parser.get_archive_path()) as document:
        expected = len(document.pages)
    assert expected > 1
    assert parser.get_page_count(path, "text/plain") == expected
