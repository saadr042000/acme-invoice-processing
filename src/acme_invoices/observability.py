"""Structured events, tagged with the current run. Log identifiers and codes, never invoice text."""

import logging
from contextvars import ContextVar

run_id: ContextVar[str | None] = ContextVar("run_id", default=None)


def log_event(
    logger: logging.Logger, event: str, *, level: int = logging.INFO, **data: object
) -> None:
    logger.log(level, event, extra={"run_id": run_id.get(), "data": data})
