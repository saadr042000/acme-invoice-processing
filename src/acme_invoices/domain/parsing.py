"""Turn written numbers and dates into values. Refuse anything ambiguous."""

import re
from datetime import date, datetime
from decimal import Decimal

_NUMBER = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
# Acme is a US company, so 01/02/2026 is January 2.
_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y", "%b %d %Y", "%B %d %Y")


def parse_number(value: object) -> Decimal:
    """Accept 1500, "$1,500.00", "-$5" and "($5)". Raise ValueError for anything else."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    if not isinstance(value, str):
        raise ValueError("not a number")
    text = value.strip()
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    elif text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1]
    text = text.removeprefix("$").strip()
    if not _NUMBER.fullmatch(text):
        raise ValueError("not a number")
    number = Decimal(text.replace(",", ""))
    return -number if negative else number


def parse_date(value: str | None) -> date | None:
    """Return None if the date is missing or unclear. The caller keeps the original text."""
    text = " ".join((value or "").replace(",", " ").split())
    for date_format in _DATE_FORMATS:
        try:
            return datetime.strptime(text, date_format).date()
        except ValueError:
            continue
    return None
