"""Stage 1: turn a file into structured invoice data."""

from pathlib import Path

from acme_invoices.domain.models import ExtractedInvoice
from acme_invoices.ports import DocumentReader, Extractor


def ingest(path: Path, reader: DocumentReader, extractor: Extractor) -> ExtractedInvoice:
    return extractor.extract(reader.read(path))
