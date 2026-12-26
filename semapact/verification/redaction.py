"""Single-authority redaction and context-hygiene pipeline for independent checks.

All check evidence, error summaries, and agent feedback pointers must pass through
this module before entering a CheckResult, operational history, or CLI/PR output.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any

MAX_FEEDBACK_SUMMARY_CHARS = 512
MAX_FEEDBACK_POINTERS = 10
MAX_POINTER_HINT_CHARS = 160
MAX_POINTER_LOCATION_CHARS = 256
MAX_POINTER_RULE_ID_CHARS = 128

FORBIDDEN_SAMPLE_KEYS: frozenset[str] = frozenset(
    {
        "failed_samples",
        "failed_rows",
        "failing_rows",
        "raw_rows",
        "row_samples",
        "sample_rows",
        "sample_values",
    }
)

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "access_key",
    "authorization",
    "cookie",
    "credential",
    "passwd",
    "password",
    "pat",
    "private_key",
    "secret",
)

_SENSITIVE_TOKEN_KEYS: frozenset[str] = frozenset(
    {
        "access_token",
        "api_token",
        "auth_token",
        "bearer_token",
        "client_token",
        "csrf_token",
        "id_token",
        "oauth_token",
        "personal_access_token",
        "refresh_token",
        "service_token",
        "session_token",
        "token",
    }
)

_TRACEBACK_START_RE = re.compile(r"(?im)^\s*Traceback \(most recent call last\):[\s\S]*$")
_STACK_FRAME_RE = re.compile(r'(?im)^\s*File "[^"]+", line \d+, in [^\n]+.*$')

_SECRET_TEXT_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{4,}"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)\bdapi[A-Za-z0-9._-]{4,}\b"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"(https?://)[^/\s@]+@"), r"\1[REDACTED]@"),
    (
        re.compile(
            r"(?i)\b(password|passwd|pwd|token|secret|api_key|apikey)\s*=\s*(?:'[^']*'|\"[^\"]*\"|[^;\s&,'\"]+)"
        ),
        r"\1=[REDACTED]",
    ),
)


def is_forbidden_sample_key(key: str) -> bool:
    """Return True if a dictionary key represents forbidden raw row/sample data."""
    normalized = key.strip().casefold().replace("-", "_")
    return normalized in FORBIDDEN_SAMPLE_KEYS


def contains_forbidden_sample_keys(payload: Any) -> bool:
    """Recursively check whether a payload contains any forbidden sample keys."""
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if is_forbidden_sample_key(str(key)):
                return True
            if contains_forbidden_sample_keys(value):
                return True
    elif isinstance(payload, (list, tuple)):
        return any(contains_forbidden_sample_keys(item) for item in payload)
    return False


def _is_sensitive_key(key: str) -> bool:
    normalized = key.strip().casefold().replace("-", "_")
    if normalized in _SENSITIVE_TOKEN_KEYS or any(
        normalized.endswith(f"_{tok}") for tok in _SENSITIVE_TOKEN_KEYS if tok != "token"
    ):
        return True
    return any(
        normalized == token or normalized.endswith(f"_{token}") or normalized.startswith(f"{token}_")
        for token in _SENSITIVE_KEY_TOKENS
    )


def contains_unredacted_secrets(payload: Any) -> bool:
    """Return True if a payload contains unredacted sensitive keys or inline secret patterns."""
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if _is_sensitive_key(str(key)) and value is not None and value != "[REDACTED]":
                return True
            if contains_unredacted_secrets(value):
                return True
        return False
    if isinstance(payload, (list, tuple)):
        return any(contains_unredacted_secrets(item) for item in payload)
    if isinstance(payload, str):
        normalized = " ".join(payload.split())
        return redact_text(payload) != normalized
    return False


def _redact_text_unbounded(text: str) -> str:
    cleaned = _TRACEBACK_START_RE.sub("[TRACEBACK REDACTED]", text)
    cleaned = _STACK_FRAME_RE.sub("[STACK FRAME REDACTED]", cleaned)
    for pattern, replacement in _SECRET_TEXT_REPLACEMENTS:
        cleaned = pattern.sub(replacement, cleaned)
    return " ".join(cleaned.split())


def _find_trailing_redaction_boundary(text: str) -> int:
    starts: list[int] = []
    for pattern, replacement in _SECRET_TEXT_REPLACEMENTS:
        for match in pattern.finditer(text):
            if match.expand(replacement) != match.group(0):
                starts.append(match.start())
    return min(starts) if starts else 0


def redact_text(text: str, *, max_chars: int | None = None) -> str:
    """Strip raw stack traces, redact credentials/tokens, and bound length deterministically."""
    cleaned = _redact_text_unbounded(text)
    if max_chars is None:
        return cleaned
    truncated = truncate_bounded_text(cleaned, max_chars=max_chars)
    while _redact_text_unbounded(truncated) != truncated:
        cut_at = _find_trailing_redaction_boundary(truncated)
        if cut_at <= 0:
            return "..."[:max_chars]
        truncated = truncated[:cut_at].rstrip() + "..."
    return truncated


def truncate_bounded_text(text: str, *, max_chars: int) -> str:
    """Truncate text deterministically to at most max_chars characters."""
    if max_chars < 4:
        raise ValueError("max_chars must be at least 4")
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def redact_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a deep-copied, redacted JSON-safe evidence dictionary.

    - Strips forbidden raw-row/sample keys (`include_failed_samples=False` semantics)
      and records `samples_redacted: True` in the enclosing mapping.
    - Masks values under sensitive credential key names.
    - Redacts tokens, URL credentials, connection-string secrets, and tracebacks in strings.
    - Never mutates the caller's mapping.
    """
    if payload is None:
        return {}
    copied = copy.deepcopy(dict(payload))
    return _redact_mapping(copied)


def _redact_mapping(mapping: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    samples_stripped = False
    for raw_key in sorted(mapping.keys(), key=str):
        key = str(raw_key)
        value = mapping[raw_key]
        if is_forbidden_sample_key(key):
            samples_stripped = True
            continue
        if _is_sensitive_key(key):
            result[key] = "[REDACTED]"
            continue
        result[key] = _redact_value(value)
    if samples_stripped:
        result["samples_redacted"] = True
    return result


def _redact_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return _redact_mapping(value)
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    return redact_text(str(value))
