"""Read invoice files within safe limits."""

import hashlib
from pathlib import Path

from acme_invoices.domain.errors import IngestionError
from acme_invoices.domain.models import Document

MAX_BYTES = 10 * 1024 * 1024


class TextReader:
    suffixes = frozenset({".txt"})

    def read(self, path: Path) -> Document:
        if not path.is_file():
            raise IngestionError("The path is not a file.")
        if path.suffix.lower() not in self.suffixes:
            supported = ", ".join(sorted(self.suffixes))
            raise IngestionError(f"Unsupported file type. Supported so far: {supported}.")
        try:
            with path.open("rb") as file:
                content = file.read(MAX_BYTES + 1)
        except OSError as error:
            raise IngestionError("The file could not be opened.") from error
        if len(content) > MAX_BYTES:
            raise IngestionError("The file is larger than 10 MB.")
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise IngestionError("The file is not valid UTF-8 text.") from error
        return Document(name=path.name, sha256=hashlib.sha256(content).hexdigest(), text=text)
