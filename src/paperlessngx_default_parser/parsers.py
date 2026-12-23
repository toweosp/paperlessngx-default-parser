import functools
import html
import importlib.metadata
import logging
import mimetypes
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from string import Template
from types import TracebackType
from typing import Self

import magic
from chardet import UniversalDetector
from django.conf import settings
from documents.parsers import ParseError, make_thumbnail_from_pdf
from gotenberg_client import GotenbergClient
from gotenberg_client.options import PdfAFormat
from paperless.models import OutputTypeChoices
from paperless.parsers import MetadataEntry, ParserContext
from paperless.parsers.utils import get_page_count_for_pdf
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger("paperless.parsing.paperlessngx_default_parser")


@dataclass(frozen=True, slots=True)
class ExtractedText:
    text: str
    encoding: str


class DefaultDocumentParser:
    """
    This parser can be used to archive documents of arbitrary mime types with Paperless-ngx version 3.0.0 and above.
    If it parses a document with known encoding the content of the file is stored in the document's content metadata and a PDF with its
    content is generated.
    Otherwise the content metadata is left empty and a pdf containing a note regarding the use of this parser is generated.
    """

    name = "Paperless-ngx default parser"
    version = importlib.metadata.version("paperlessngx_default_parser")
    author = "toweosp"
    url = "https://github.com/toweosp/paperlessngx-default-parser"

    html_note = Template(
        """
    <HTML>
    <head><meta charset="utf-8"></head>
    This document was archived by a default parser for Paperless-ngx. 
    <p>
    <b>original file name:</b> $file_name<br>
    <b>mime type:</b> $mime_type<br>
    <p>
    Download original file to work with it.
    </HTML>
    """
    )

    note = Template(
        """
    This document was archived by a default parser for Paperless-ngx. 

    original file name: $file_name
    mime type: $mime_type

    Download original file to work with it.
    """
    )

    def __init__(self, logging_group: object = None) -> None:
        settings.SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
        self._tempdir = Path(
            tempfile.mkdtemp(prefix="paperless-", dir=settings.SCRATCH_DIR)
        )
        self._text: str = ""
        self._archive_path: Path | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        shutil.rmtree(self._tempdir, ignore_errors=True)

    def configure(self, context: ParserContext) -> None:
        pass

    MIME_TYPES_FILE = "/etc/mime.types"

    @classmethod
    @functools.cache
    def supported_mime_types(cls) -> dict[str, str]:
        """
        This parser handles documents of all mime types known to Python's mimetypes module
        and all mime types listed in /etc/mime.types, including those without a file extension.

        Python's mimetypes module is what Paperless-ngx itself uses to determine the accepted file extensions
        in the consumption directory, but it ignores entries without an extension. Those are read from
        /etc/mime.types directly. Its first extension is used as the default extension, otherwise the one
        mimetypes prefers.

        The result is cached, changes to /etc/mime.types require a restart of Paperless-ngx.
        """
        mimetypes.init()
        known_types = set(mimetypes.types_map.values()) | set(
            mimetypes.common_types.values()
        )
        mimetype_defaultextension_map = {
            mime_type: mimetypes.guess_extension(mime_type) or ""
            for mime_type in known_types
        }

        try:
            with open(cls.MIME_TYPES_FILE) as file:
                for line in file:
                    # columns are separated by any whitespace: mime type, followed by its extensions
                    columns = line.split("#", 1)[0].split()
                    if not columns:
                        continue  # empty or comment line
                    mime_type, *extensions = columns
                    mimetype_defaultextension_map[mime_type] = (
                        f".{extensions[0]}" if extensions else ""
                    )
        except OSError as err:
            logger.warning(
                "Could not read %s, supporting only the mime types known to Python: %s",
                cls.MIME_TYPES_FILE,
                err,
            )

        return mimetype_defaultextension_map

    @classmethod
    def score(
        cls,
        mime_type: str,
        filename: str,
        path: "Path | None" = None,
    ) -> int | None:
        """Only handle file if no other parser is suitable (lowest possible priority)."""
        return -100

    @property
    def can_produce_archive(self) -> bool:
        return False

    @property
    def requires_pdf_rendition(self) -> bool:
        return True

    # text detection: only the start of a file is examined
    TEXT_SAMPLE_SIZE = 64 * 1024
    # minimum share of printable characters for a file to be treated as text
    MIN_PRINTABLE_RATIO = 0.95

    # maximum number of text lines drawn on a fallback thumbnail
    THUMBNAIL_MAX_LINES = 30  # about as many lines as fit on 700px at font size 20

    def get_thumbnail(self, document_path: Path, mime_type: str) -> Path:
        """
        Render the thumbnail from the PDF generated by parse(), like Paperless-ngx does for its own documents.
        Fall back to drawing the text directly if there is no PDF or rendering it fails.
        """
        if self._archive_path is not None and self._archive_path.is_file():
            try:
                return make_thumbnail_from_pdf(self._archive_path, self._tempdir)
            except Exception:
                logger.warning(
                    "Could not render thumbnail from %s, drawing text instead",
                    self._archive_path,
                    exc_info=True,
                )
        return self._draw_thumbnail(document_path, mime_type)

    def _draw_thumbnail(self, document_path: Path, mime_type: str) -> Path:
        img = Image.new("RGB", (500, 700), color="white")
        draw = ImageDraw.Draw(img)
        font = ImageFont.truetype(
            font=settings.THUMBNAIL_FONT_NAME,
            size=20,
            layout_engine=ImageFont.Layout.BASIC,
        )
        thumbnail_text = (
            self._text
            if self._text
            else self.note.substitute(mime_type=mime_type, file_name=str(document_path.name))
        )
        thumbnail_text = "\n".join(thumbnail_text.splitlines()[: self.THUMBNAIL_MAX_LINES])
        draw.text((5, 5), thumbnail_text, font=font, fill="black")

        out_path = self._tempdir / "thumb.webp"
        img.save(out_path, format="WEBP")
        return out_path

    def parse(
        self,
        document_path: Path,
        mime_type: str,
        *,
        produce_archive: bool = True,
    ):

        extracted = self._extract_text(document_path)
        if extracted is None:
            self._text = ""
            pdf_output = self._html_note(document_path, mime_type)
        else:
            self._text = extracted.text
            pdf_output = (
                '<HTML><head><meta charset="utf-8"></head>'
                f"<pre>{html.escape(extracted.text)}</pre></HTML>"
            )

        self._archive_path = self.convert_to_pdf(pdf_output)

    def _extract_text(self, document_path: Path) -> "ExtractedText | None":
        """
        Return the complete text of the file, or None if it is not text.
        Used by parse() and extract_metadata(), so both judge a file by the same part of it.
        """
        encoding = self._detect_text_encoding(document_path)
        if not encoding:
            return None

        try:
            with open(document_path, "r", encoding=encoding) as file:
                text = file.read()
        except Exception:
            # e.g. bytes after the examined sample which are invalid in the detected encoding
            logger.debug(
                "Could not read %s as %s, treating it as binary",
                document_path,
                encoding,
                exc_info=True,
            )
            return None

        # deal with postgresql not allowing NUL bytes in text fields. The sample was checked already,
        # but NUL bytes may still occur after it
        if "\x00" in text:
            logger.debug("%s: NUL byte found, treating it as binary", document_path.name)
            return None

        return ExtractedText(text=text, encoding=encoding)

    def _detect_text_encoding(self, document_path: Path) -> str | None:
        """
        Return the encoding of the file if its start looks like text, otherwise None.

        chardet reports an encoding for almost any binary data (e.g. Windows-1252, where every byte is a
        valid character), so a detected encoding alone does not mean the file is text. The decoded sample
        must also consist almost entirely of printable characters.
        """
        with open(document_path, "rb") as file:
            sample = file.read(self.TEXT_SAMPLE_SIZE)
        if not sample:
            return None

        detector = UniversalDetector()
        detector.feed(sample)
        detector.close()
        # chardet's confidence is not used: it is very low for correctly detected single-byte encodings
        # like Windows-1252, the share of printable characters below is the reliable criterion
        encoding = detector.result["encoding"]
        if not encoding:
            logger.debug("%s: no encoding detected", document_path.name)
            return None

        try:
            # the sample may end within a multibyte character: replace it instead of failing
            decoded = sample.decode(encoding, errors="replace")
        except LookupError:
            logger.debug("%s: unknown encoding %s", document_path.name, encoding)
            return None

        # checked after decoding, so UTF-16 text (NUL bytes in its raw form) is still accepted
        if not decoded or "\x00" in decoded:
            return None

        printable = sum(c.isprintable() or c in "\n\r\t\f" for c in decoded)
        ratio = printable / len(decoded)
        if ratio < self.MIN_PRINTABLE_RATIO:
            logger.debug(
                "%s: treated as binary, only %.0f%% printable characters as %s",
                document_path.name,
                ratio * 100,
                encoding,
            )
            return None

        return encoding

    def _html_note(self, document_path: Path, mime_type: str) -> str:
        return self.html_note.substitute(
            mime_type=html.escape(mime_type),
            file_name=html.escape(document_path.name),
        )

    def convert_to_pdf(self, content: str):
        pdf_path = Path(self._tempdir) / "convert.pdf"

        with (
            GotenbergClient(
                host=settings.TIKA_GOTENBERG_ENDPOINT,
                timeout=settings.CELERY_TASK_TIME_LIMIT,
            ) as client,
            client.chromium.html_to_pdf() as route,
        ):
            # Set the output format of the resulting PDF
            if settings.OCR_OUTPUT_TYPE in {
                OutputTypeChoices.PDF_A,
                OutputTypeChoices.PDF_A2,
            }:
                route.pdf_format(PdfAFormat.A2b)
            elif settings.OCR_OUTPUT_TYPE == OutputTypeChoices.PDF_A1:
                logger.warning(
                    "Gotenberg does not support PDF/A-1a, choosing PDF/A-2b instead",
                )
                route.pdf_format(PdfAFormat.A2b)
            elif settings.OCR_OUTPUT_TYPE == OutputTypeChoices.PDF_A3:
                route.pdf_format(PdfAFormat.A3b)

            try:
                index_file_path = Path(self._tempdir) / "index.html"
                with open(index_file_path, "x", encoding="utf-8") as index_file:
                    index_file.write(content)
                    index_file.close()
                response = route.index(index_file_path).run()
                pdf_path.write_bytes(response.content)

                return pdf_path

            except Exception as err:
                raise ParseError(
                    f"Error while converting document to PDF: {err}",
                ) from err

    def get_text(self) -> str:
        return self._text

    def get_date(self) -> "datetime | None":
        return None

    def get_archive_path(self) -> Path | None:
        return self._archive_path

    def get_page_count(self, document_path: Path, mime_type: str) -> int | None:
        """
        Number of pages of the PDF generated by parse(), as for the built-in Tika and mail parsers.
        None if parse() has not been called yet or the page count cannot be determined.
        """
        if self._archive_path is None or not self._archive_path.is_file():
            return None
        return get_page_count_for_pdf(self._archive_path, log=logger)

    # prefix of the metadata entries returned by extract_metadata
    METADATA_PREFIX = "default_parser"

    def extract_metadata(
        self, document_path: Path, mime_type: str
    ) -> list[MetadataEntry]:
        """
        Describe the file beyond what Paperless-ngx shows anyway (name, size, mime type, checksum).
        Must not raise: every entry is collected independently, failures are logged and skipped.
        """
        entries: list[MetadataEntry] = []

        def add(key: str, value: str) -> None:
            entries.append(
                {
                    "namespace": "",
                    "prefix": self.METADATA_PREFIX,
                    "key": key,
                    "value": value,
                }
            )

        try:
            add("file_type", magic.from_file(str(document_path)))
        except Exception:
            logger.warning(
                "Could not determine file type of %s", document_path, exc_info=True
            )

        try:
            if document_path.stat().st_size == 0:
                add("content", "empty")
                return entries
            extracted = self._extract_text(document_path)
        except Exception:
            logger.warning(
                "Could not examine content of %s", document_path, exc_info=True
            )
            return entries

        if extracted is None:
            add("content", "binary")
        else:
            add("content", "text")
            add("encoding", extracted.encoding)

        return entries
