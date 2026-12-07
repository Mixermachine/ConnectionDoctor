"""Logging with mandatory secret redaction.

Plan §8.7: the token itself is never logged and ``CD_*_SECRET|TOKEN`` values are redacted at the
logging layer. Redaction is a ``logging.Filter`` rather than a formatter trick so it applies to
every handler, including ones added later (uvicorn, aiohttp access logs, tracebacks).
"""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config.settings import settings

# Keys whose *value* must never be logged. Matched by key name, so the pattern does not depend on
# already knowing the secret.
_SECRET_KEY = (
    r"[A-Za-z0-9_.\-]*(?:secret|token|password|passwd|api[_-]?key|authorization)[A-Za-z0-9_.\-]*"
)

# Order matters. The bearer rule must run before the generic key/value rule, otherwise
# `Authorization: Bearer <token>` redacts the literal word "Bearer" and leaves the token behind.
_REDACTORS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization: Bearer <token>
    (
        re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{8,}"),
        r"\1 <redacted>",
    ),
    # key="value"  /  "key": "value"
    (
        re.compile(rf'(?i)(["\']?)({_SECRET_KEY})\1\s*[=:]\s*"([^"]*)"'),
        lambda m: f'{m.group(1)}{m.group(2)}{m.group(1)}="<redacted>"',
    ),
    # key='value'
    (
        re.compile(rf"(?i)([\"']?)({_SECRET_KEY})\1\s*[=:]\s*'([^']*)'"),
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(1)}='<redacted>'",
    ),
    # key=value / key: value (unquoted)
    (
        re.compile(rf"(?i)\b({_SECRET_KEY})\s*[=:]\s*([^\s,;&'\")\]\[]+)"),
        r"\1=<redacted>",
    ),
    # A bare 64-hex string is a sha256 our formats use for tokens; treat it as a secret.
    (
        re.compile(r"\b[0-9a-f]{64}\b"),
        "<redacted-hex64>",
    ),
)


def redact(text: str) -> str:
    """Remove secret-looking material from a string. Idempotent."""
    for pattern, replacement in _REDACTORS:
        text = pattern.sub(replacement, text)
    return text


class RedactionFilter(logging.Filter):
    """Rewrite the formatted message in place, before any handler emits it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - a broken record must not crash logging
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        if record.exc_info and record.exc_info[0] is not None:
            try:
                rendered = logging.Formatter().formatException(record.exc_info)
            except Exception:  # pragma: no cover
                return True
            record.exc_text = redact(rendered)
            record.exc_info = None
        return True


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(
    level: str | None = None,
    log_dir: Path | None = None,
    file_name: str | None = None,
) -> logging.Logger:
    """Configure stdout + rotating file logging. Safe to call twice."""
    root = logging.getLogger()
    if getattr(root, "_cd_configured", False):
        return logging.getLogger("connectiondoctor")

    level_name = (level or settings.log_level).upper()
    root.setLevel(getattr(logging, level_name, logging.INFO))

    formatter = _RedactingFormatter(
        "%(asctime)s %(levelname)-7s %(name)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z"
    )
    redaction = RedactionFilter()

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(formatter)
    stream.addFilter(redaction)
    root.addHandler(stream)

    directory = log_dir or settings.log_dir
    try:
        directory.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            directory / (file_name or settings.log_file_name),
            maxBytes=settings.log_max_bytes,
            backupCount=settings.log_backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redaction)
        root.addHandler(file_handler)
    except OSError:
        # A read-only root filesystem must not stop the service; stdout remains the source of truth.
        root.warning("file logging unavailable; continuing with stdout only")

    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    root._cd_configured = True  # type: ignore[attr-defined]
    return logging.getLogger("connectiondoctor")
