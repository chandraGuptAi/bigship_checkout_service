"""Structured JSON logging with PII redaction.

Redaction is defence in depth. Call sites must still never pass OTPs, tokens, phone numbers or addresses.
Extra fields are passed with ``logger.info("msg", extra={"ctx": {...}})``. Only the ``ctx`` mapping is emitted,
after redaction.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)

REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(
    r"(pass(word)?|secret|token|otp|(^|_)code$|authori[sz]ation|cookie|api[_-]?key|phone|mobile|msisdn|e-?mail|"
    r"address|line[12]|landmark|(^|_)name$|pepper|signature|verifier|session)",
    re.IGNORECASE,
)
# Indian mobile numbers with optional +91/0 prefix and separators, and generic long digit runs.
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+")
_MAX_DEPTH = 6


def mask_text(text: str) -> str:
    text = _BEARER_RE.sub("Bearer " + REDACTED, text)
    text = _EMAIL_RE.sub("[EMAIL]", text)
    return _PHONE_RE.sub("[PHONE]", text)


def redact(value: Any, *, _depth: int = 0) -> Any:
    """Return a copy of ``value`` with sensitive keys replaced and PII patterns masked in strings."""
    if _depth > _MAX_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            out[key] = REDACTED if _SENSITIVE_KEY.search(key) else redact(v, _depth=_depth + 1)
        return out
    if isinstance(value, list | tuple | set):
        return [redact(v, _depth=_depth + 1) for v in value]
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, int | float | bool) or value is None:
        return value
    return mask_text(str(value))


class JsonFormatter(logging.Formatter):
    def __init__(self, *, service: str, environment: str) -> None:
        super().__init__()
        self._service = service
        self._environment = environment

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": mask_text(record.getMessage()),
            "service": self._service,
            "env": self._environment,
        }
        if rid := request_id_var.get():
            payload["request_id"] = rid
        if tid := trace_id_var.get():
            payload["trace_id"] = tid
        ctx = getattr(record, "ctx", None)
        if isinstance(ctx, dict) and ctx:
            payload["ctx"] = redact(ctx)
        if record.exc_info and record.exc_info[0] is not None:
            # Type and location only. Exception messages and stack frames may contain PII or secrets.
            exc_type = record.exc_info[0]
            tb = record.exc_info[2]
            while tb is not None and tb.tb_next is not None:
                tb = tb.tb_next
            payload["exc_type"] = f"{exc_type.__module__}.{exc_type.__qualname__}"
            if tb is not None:
                payload["exc_at"] = f"{tb.tb_frame.f_code.co_filename.rsplit('app', 1)[-1]}:{tb.tb_lineno}"
        return json.dumps(payload, ensure_ascii=False, default=str)


class _PlainFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = f"{record.levelname:<7} {record.name}: {mask_text(record.getMessage())}"
        ctx = getattr(record, "ctx", None)
        if isinstance(ctx, dict) and ctx:
            base += " " + json.dumps(redact(ctx), default=str)
        if rid := request_id_var.get():
            base += f" [rid={rid}]"
        return base


def configure_logging(*, level: str, json_logs: bool, service: str, environment: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service=service, environment=environment) if json_logs else _PlainFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Uvicorn's access log prints raw paths and client addresses; our middleware emits a redacted access log instead.
    logging.getLogger("uvicorn.access").disabled = True
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers[:] = []
        lg.propagate = True
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
