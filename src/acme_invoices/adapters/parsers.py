"""Read structured formats exactly, without an agent."""

import csv
import io
import json
import re
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any
from xml.etree.ElementTree import Element, ParseError

from defusedxml.ElementTree import fromstring

from acme_invoices.domain.errors import IngestionError
from acme_invoices.domain.models import Document, ExtractedInvoice, LineItem
from acme_invoices.domain.parsing import parse_date, parse_number
from acme_invoices.ports import Extractor

Fields = dict[str, Any]


class RoutedExtractor:
    """Send structured files to their parser and everything else to the agent."""

    def __init__(self, agent: Extractor) -> None:
        self._agent = agent

    def extract(self, document: Document) -> ExtractedInvoice:
        parser = PARSERS.get(document.format)
        if parser is None:
            return self._agent.extract(document)
        try:
            return _build(document, parser(document.text))
        except (ValueError, TypeError, RecursionError, csv.Error, ParseError) as error:
            # The original message may quote the invoice, so it is not repeated.
            kind = document.format.removeprefix(".").upper()
            raise IngestionError(f"This {kind} file is not a valid invoice.") from error


def _build(document: Document, fields: Fields) -> ExtractedInvoice:
    due_raw = _text(fields.get("due_date"))
    return ExtractedInvoice(
        source_name=document.name,
        source_sha256=document.sha256,
        source_text=document.text,
        invoice_number=_text(fields.get("invoice_number")),
        revision=_text(fields.get("revision")),
        vendor_name=_text(fields.get("vendor")),
        invoice_date=parse_date(_text(fields.get("date"))),
        due_date=parse_date(due_raw),
        due_date_raw=due_raw,
        currency=_text(fields.get("currency")) or "USD",
        lines=tuple(
            LineItem(
                item=line["item"],
                quantity=parse_number(line["quantity"]),
                unit_price=parse_number(line["unit_price"]),
                amount=_number(line.get("amount")),
                note=_text(line.get("note")),
            )
            for line in fields["lines"]
        ),
        subtotal=_number(fields.get("subtotal")),
        tax=_number(fields.get("tax")),
        shipping=_number(fields.get("shipping")),
        total=_number(fields.get("total")),
        payment_terms=_text(fields.get("payment_terms")),
        notes=_text(fields.get("notes")),
    )


def _text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ValueError("expected text")
    return str(value).strip() or None


def _number(value: object) -> Decimal | None:
    return None if value is None or value == "" else parse_number(value)


def _unique(pairs: list[tuple[str, Any]]) -> Fields:
    """Build a dictionary, refusing repeats. Two totals must not silently become one."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("repeated field")
    return fields


def _parse_json(text: str) -> Fields:
    data = json.loads(
        text, parse_float=parse_number, parse_constant=_refuse, object_pairs_hook=_unique
    )
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    vendor = data.get("vendor")
    lines = data.get("line_items") or []
    if not isinstance(lines, list):
        raise ValueError("expected a list")
    return {
        **data,
        "vendor": vendor.get("name") if isinstance(vendor, dict) else vendor,
        "tax": data.get("tax_amount", data.get("tax")),
        "lines": [_line(line) for line in lines],
    }


def _line(line: object) -> Fields:
    if not isinstance(line, dict) or not {"item", "quantity", "unit_price"} <= line.keys():
        raise ValueError("incomplete line item")
    return line


def _refuse(_: str) -> None:
    raise ValueError("NaN and Infinity are not amounts")


def _parse_csv(text: str) -> Fields:
    rows = [row for row in csv.reader(io.StringIO(text), strict=True) if any(row)]
    if not rows:
        raise ValueError("empty file")
    header = [_column(name) for name in rows[0]]
    if header == ["field", "value"]:
        return _csv_pairs(rows[1:])
    return _csv_table(header, rows[1:])


def _column(name: str) -> str:
    key = "_".join(name.lower().split())
    return {"qty": "quantity", "line_total": "amount"}.get(key, key)


def _csv_pairs(rows: list[list[str]]) -> Fields:
    """Layout with one field per row, where each "item" row starts a new line item."""
    pairs: list[tuple[str, Any]] = []
    items: list[list[tuple[str, str]]] = []
    for name, value in rows:
        key = _column(name)
        if key == "item":
            items.append([(key, value)])
        elif key in ("quantity", "unit_price", "amount", "note"):
            if not items:
                raise ValueError("value before any item")
            items[-1].append((key, value))
        else:
            pairs.append((key, value))
    return {**_unique(pairs), "lines": [_line(_unique(item)) for item in items]}


def _csv_table(header: list[str], rows: list[list[str]]) -> Fields:
    """Layout with one line item per row, followed by summary rows such as "Total:"."""
    records = [_unique(list(zip(header, row, strict=True))) for row in rows]
    items = [record for record in records if record.get("item")]
    summary = [_summary([cell for cell in row if cell]) for row in rows[len(items) :]]
    if any(record.get("item") for record in records[len(items) :]):
        raise ValueError("line item after the summary")
    shared: Fields = {}
    for name in ("invoice_number", "vendor", "date", "due_date", "currency", "payment_terms"):
        values = {record[name] for record in items if name in record}
        if len(values) > 1:
            raise ValueError("more than one invoice in the file")
        shared[name] = values.pop() if values else None
    return {**shared, **_unique(summary), "lines": [_line(item) for item in items]}


def _summary(cells: list[str]) -> tuple[str, str]:
    label, value = cells
    match = re.fullmatch(r"(subtotal|tax|shipping|total)(?: \([\d.]+%\))?:?", label.strip().lower())
    if match is None:
        raise ValueError("unknown summary row")
    return match[1], value


def _parse_xml(text: str) -> Fields:
    root = fromstring(text, forbid_dtd=True)  # raises a ValueError for anything unsafe
    if root.tag != "invoice":
        raise ValueError("not an invoice")
    names = [
        *("invoice_number", "revision", "vendor", "date", "due_date", "currency"),
        *("payment_terms", "notes", "subtotal", "shipping", "total"),
    ]
    return {
        **{name: _only(root, name) for name in names},
        "tax": _only(root, "tax_amount"),
        "lines": [
            {
                "item": _only(item, "name"),
                "quantity": _only(item, "quantity"),
                "unit_price": _only(item, "unit_price"),
                "amount": _only(item, "amount"),
                "note": _only(item, "note"),
            }
            for item in root.iterfind("line_items/item")
        ],
    }


def _only(parent: Element, name: str) -> str | None:
    found = list(parent.iter(name))
    if len(found) > 1 or any(len(element) for element in found):
        raise ValueError("repeated or nested field")
    return found[0].text if found else None


PARSERS: Mapping[str, Callable[[str], Fields]] = {
    ".csv": _parse_csv,
    ".json": _parse_json,
    ".xml": _parse_xml,
}
