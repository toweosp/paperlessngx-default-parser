import io
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Self

import pytest
from PIL import Image

import paperlessngx_default_parser.parsers as parsers_module
from paperlessngx_default_parser.parsers import DefaultDocumentParser


def _make_pdf() -> bytes:
    """A small, valid one-page PDF, standing in for Gotenberg's output."""
    buffer = io.BytesIO()
    Image.new("RGB", (595, 842), color="white").save(buffer, format="PDF")
    return buffer.getvalue()


PDF_BYTES = _make_pdf()


class FakeGotenberg:
    """
    Replaces gotenberg_client.GotenbergClient: records what the parser sends and returns a real PDF.

    Mirrors the calls the parser makes:
    GotenbergClient(...) -> client.chromium.html_to_pdf() -> route.pdf_format(...), route.index(...).run()
    """

    def __init__(self) -> None:
        self.html: str | None = None
        self.pdf_formats: list = []
        self.error: Exception | None = None

    # GotenbergClient(host=..., timeout=...) and the context managers
    def __call__(self, host: str, timeout: int) -> "FakeGotenberg":
        return self

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args) -> None:
        pass

    @property
    def chromium(self) -> "FakeGotenberg":
        return self

    def html_to_pdf(self) -> "FakeGotenberg":
        return self

    def pdf_format(self, pdf_format) -> None:
        self.pdf_formats.append(pdf_format)

    def index(self, index_file: Path) -> "FakeGotenberg":
        # read as UTF-8 on purpose: the parser must write the HTML file in UTF-8
        self.html = Path(index_file).read_bytes().decode("utf-8")
        return self

    def run(self) -> SimpleNamespace:
        if self.error is not None:
            raise self.error
        return SimpleNamespace(content=PDF_BYTES)


@pytest.fixture(autouse=True)
def scratch_dir(settings, tmp_path: Path) -> Path:
    """Keep the parser's temporary directories inside the test's tmp_path."""
    settings.SCRATCH_DIR = tmp_path / "scratch"
    return settings.SCRATCH_DIR


@pytest.fixture(autouse=True)
def clear_mime_type_cache():
    """supported_mime_types() is cached: start every test with an empty cache."""
    DefaultDocumentParser.supported_mime_types.cache_clear()
    yield
    DefaultDocumentParser.supported_mime_types.cache_clear()


@pytest.fixture
def gotenberg(monkeypatch) -> FakeGotenberg:
    fake = FakeGotenberg()
    monkeypatch.setattr(parsers_module, "GotenbergClient", fake)
    return fake


@pytest.fixture
def parser():
    with DefaultDocumentParser() as parser:
        yield parser


@pytest.fixture
def mime_types_file(monkeypatch):
    """
    Replace /etc/mime.types with the given content.
    Returns a function taking the file content, or None to simulate a missing file.
    """
    real_open = open

    def install(content: str | None) -> None:
        def fake_open(file, *args, **kwargs):
            if str(file) == "/etc/mime.types":
                if content is None:
                    raise FileNotFoundError(file)
                return io.StringIO(content)
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(parsers_module, "open", fake_open, raising=False)

    return install


# --- sample files, generated so that no binary files need to be kept in the repository ---


@pytest.fixture
def make_file(tmp_path: Path):
    def make(name: str, content: bytes) -> Path:
        path = tmp_path / "samples" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)
        return path

    return make


@pytest.fixture
def utf8_file(make_file) -> Path:
    return make_file("utf8.txt", "Grüße aus München\nZeile 2\n".encode())


@pytest.fixture
def cp1252_file(make_file) -> Path:
    return make_file(
        "cp1252.txt", ("Grüße aus München, schöne Grüße\n" * 20).encode("cp1252")
    )


@pytest.fixture
def utf16_file(make_file) -> Path:
    return make_file("utf16.txt", ("Grüße aus München\n" * 50).encode("utf-16"))


@pytest.fixture
def gzip_file(make_file) -> Path:
    import gzip

    return make_file(
        "data.gz", gzip.compress("\n".join(map(str, range(5000))).encode())
    )


@pytest.fixture
def random_binary_file(make_file) -> Path:
    """Binary data without any NUL byte: the case the old NUL check did not catch."""
    rng = random.Random(1)
    return make_file("random.bin", bytes(rng.randrange(1, 256) for _ in range(50_000)))


@pytest.fixture
def empty_file(make_file) -> Path:
    return make_file("empty.txt", b"")
