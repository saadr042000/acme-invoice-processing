"""Structured events, tagged with the current run. Log identifiers and codes, never invoice text."""

import json
import logging
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

run_id: ContextVar[str | None] = ContextVar("run_id", default=None)


def log_event(
    logger: logging.Logger, event: str, *, level: int = logging.INFO, **data: object
) -> None:
    logger.log(level, event, extra={"run_id": run_id.get(), "data": data})


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
                "level": record.levelname,
                "run_id": getattr(record, "run_id", None),
                "event": record.getMessage(),
                **getattr(record, "data", {}),
            }
        )


def start_logging(path: Path) -> logging.Handler:
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(_JsonFormatter())
    logger = logging.getLogger("acme_invoices")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    return handler


def stop_logging(handler: logging.Handler) -> None:
    logging.getLogger("acme_invoices").removeHandler(handler)
    handler.close()
