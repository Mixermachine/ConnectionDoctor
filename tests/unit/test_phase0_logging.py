"""Phase 0 gate: redaction. A leaked token in a log line is the cheapest way to lose the system."""

from __future__ import annotations

import io
import logging

from src.logging_config import RedactionFilter, redact


def test_bearer_header_is_redacted() -> None:
    assert "redacted" in redact("Authorization: Bearer abcdef0123456789abcdef")
    assert "abcdef0123456789abcdef" not in redact("Authorization: Bearer abcdef0123456789abcdef")


def test_key_value_secrets_are_redacted() -> None:
    for line in (
        "CD_HMAC_SECRET=supersecretvalue123",
        "hmac_secret: supersecretvalue123",
        'client_token="tok_live_9f8e7d6c5b4a"',
        "password=hunter2hunter2",
    ):
        cleaned = redact(line)
        assert "redacted" in cleaned
        assert "supersecretvalue123" not in cleaned
        assert "tok_live_9f8e7d6c5b4a" not in cleaned
        assert "hunter2hunter2" not in cleaned


def test_bare_sha256_is_redacted() -> None:
    digest = "b" * 64
    assert digest not in redact(f"registered {digest}")
    assert "redacted" in redact(f"registered {digest}")


def test_ordinary_text_is_untouched() -> None:
    line = "session 42 stream 3 rx=1500 lost=2 gap_ms=120"
    assert redact(line) == line


def test_redaction_is_idempotent() -> None:
    once = redact("token=abc123def456")
    assert redact(once) == once


def test_filter_rewrites_the_record_before_any_handler() -> None:
    stream = io.StringIO()
    logger = logging.getLogger("cd.test.redaction")
    logger.handlers = [logging.StreamHandler(stream)]
    logger.addFilter(RedactionFilter())
    logger.propagate = False
    logger.setLevel(logging.INFO)

    logger.info("auth failed for token=%s", "abc123def456789012345678")
    output = stream.getvalue()
    assert "abc123def456789012345678" not in output
    assert "redacted" in output
