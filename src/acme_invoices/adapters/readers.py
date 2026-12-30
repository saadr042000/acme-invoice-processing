"""Read invoice files within safe limits."""

import hashlib
import io
from pathlib import Path

import pdfplumber

from acme_invoices.domain.errors import IngestionError
from acme_invoices.domain.models import Document

MAX_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 50
SUPPORTED = frozenset({".csv", ".json", ".pdf", ".txt", ".xml"})


class FileReader:
    def read(self, path: Path) -> Document:
        if not path.is_file():
            raise IngestionError("The path is not a file.")
        file_format = path.suffix.lower()
        if file_format not in SUPPORTED:
            raise IngestionError(
                f"Unsupported file type. Supported: {', '.join(sorted(SUPPORTED))}."
            )
        try:
            with path.open("rb") as file:
                content = file.read(MAX_BYTES + 1)
        except OSError as error:
            raise IngestionError("The file could not be opened.") from error
        if len(content) > MAX_BYTES:
            raise IngestionError("The file is larger than 10 MB.")
        text = _pdf_text(content) if file_format == ".pdf" else _plain_text(content)
        return Document(
            name=path.name,
            format=file_format,
            sha256=hashlib.sha256(content).hexdigest(),
            text=text,
        )


def _plain_text(content: bytes) -> str:
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise IngestionError("The file is not valid UTF-8 text.") from error


def _pdf_text(content: bytes) -> str:
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            if len(pdf.pages) > MAX_PDF_PAGES:
                raise IngestionError(f"The PDF has more than {MAX_PDF_PAGES} pages.")
            text = "\n".join(page.extract_text() for page in pdf.pages)
    except IngestionError:
        raise
    except Exception as error:  # the PDF library raises many types for damaged files
        raise IngestionError("The PDF is damaged or protected.") from error
    if not text.strip():
        raise IngestionError("The PDF has no text. Scanned images are not supported.")
    return text
