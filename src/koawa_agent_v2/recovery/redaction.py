"""Deterministic redaction for D6 persisted model context and tool data.

This is the single owner of credential-shape detection.  ``redact_text`` keeps
the broad persisted-text policy, while ``redact_credential_line`` and
``redact_real_data_line`` expose literal-aware per-line rules for the file
disclosure path so authorized source code (for example
``token = CancellationToken()`` or ``max_tokens = 512``) is not rewritten.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence


REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|authorization|access[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|private[_-]?key|password|passwd|secret|token|credential)s?(?:$|[_-])",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_OPENAI_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
_KEY_SHAPE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}"
    r"|(?:ghp|gho|ghu|ghs|ghr|github_pat|xox[baprs])_[A-Za-z0-9_-]{8,}"
    r"|AKIA[0-9A-Z]{16})\b"
)
_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret)"
    r"\s*([:=])\s*([^\s,;]+)"
)
_CREDENTIAL_KEY_BODY = (
    r"(?:(?:[a-z0-9]+[_-])*"
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"private[_-]?key|password|passwd|secret|token|credential|credentials|"
    r"aws_secret_access_key|pgpassword|mysql_pwd)|"
    r"(?:proxy[_-])?authorization)"
)
_QUOTED_CREDENTIAL = re.compile(
    rf"""(?ix)(?P<keyquote>["'])(?P<key>{_CREDENTIAL_KEY_BODY})(?P=keyquote)"""
    r"""(?P<sep>\s*(?::=|:|=)(?!=)\s*)"""
    r"""(?P<value>"[^"]*"|'[^']*'|[^\s,;)}\]]+)"""
)
_BARE_CREDENTIAL = re.compile(
    rf"""(?ix)(?<![a-z0-9_])(?P<key>{_CREDENTIAL_KEY_BODY})"""
    r"""(?P<sep>\s*(?::=|:|=)(?!=)\s*)"""
    r"""(?P<value>"[^"]*"|'[^']*'|[^\s,;)}\]]+)"""
)
_REAL_DATA_KEY_BODY = (
    r"database_url|db_url|dsn|connection_string|redis_url|"
    r"mongo(?:db)?_uri|pgpassword|mysql_pwd|aws_secret_access_key"
)
_QUOTED_REAL_DATA = re.compile(
    rf"""(?ix)(?P<keyquote>["'])(?P<key>{_REAL_DATA_KEY_BODY})(?P=keyquote)"""
    r"""(?P<sep>\s*(?::=|:|=)(?!=)\s*)"""
    r"""(?P<value>"[^"]*"|'[^']*'|[^\s,;)}\]]+)"""
)
_BARE_REAL_DATA = re.compile(
    rf"""(?ix)(?<![a-z0-9_])(?P<key>{_REAL_DATA_KEY_BODY})"""
    r"""(?P<sep>\s*(?::=|:|=)(?!=)\s*)"""
    r"""(?P<value>"[^"]*"|'[^']*'|[^\s,;)}\]]+)"""
)
_REAL_DATA_URL = re.compile(
    r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|"
    r"amqp|amqps|mssql|sqlserver)://[^\s\"'`<>]+"
)
_URL_WITH_CREDENTIALS = re.compile(
    r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/@\"'`<>]+:[^\s/@\"'`<>]*@[^\s\"'`<>]+"
)
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_INLINE_PEM = re.compile(
    r"(?P<begin>-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)"
    r"(?P<body>.*?)"
    r"(?P<end>-----END [A-Z0-9 ]*PRIVATE KEY-----)"
)
_CODE_VALUE_WORDS = frozenset({
    "none", "true", "false", "null", "nil", "undefined", "object", "str",
    "int", "bool", "bytes", "float", "list", "dict", "tuple", "set",
    "frozenset", "any", "optional", "unknown", "void", "self", "this",
    "super", "new", "var", "const", "let", "function", "return", "class",
    "def", "import", "from", "pass", "break", "continue", "elif", "while",
    "try", "except", "finally", "raise", "lambda", "yield", "await", "async",
    "uuid", "ulid", "uri", "url", "id", "path", "datetime", "timestamp",
    "mapping", "sequence", "callable", "type", "tuple", "bool",
})
_EXPRESSION_CONTINUATION = (
    "or", "and", "if", "else", "for", "in", "is", "not", "as", "with",
    "lambda", "await", "yield",
)


def _looks_like_key_identifier(key: str, value: str) -> bool:
    """True when a value is just the key name or a code identifier for it."""

    key_lower = key.lower()
    value_lower = value.lower()
    if value_lower == key_lower:
        return True
    if "_" in value_lower and (
        key_lower.endswith(value_lower) or value_lower.endswith(key_lower)
    ):
        return True
    return key_lower.endswith("_" + value_lower) or value_lower.endswith(
        "_" + key_lower
    )


def _expression_continues(tail: str) -> bool:
    if not tail:
        return False
    if tail[0] in "\r\n":
        return False
    stripped = tail.lstrip(" \t")
    if not stripped:
        return False
    if stripped[0] in "+-*/%<>=&|^~.?_":
        return True
    if stripped[0].isalpha():
        lowered = stripped.lower()
        for word in _EXPRESSION_CONTINUATION:
            if lowered.startswith(word) and (
                len(lowered) == len(word) or not lowered[len(word)].isalnum()
            ):
                return True
        # Another word after the value means prose or a multi-token
        # expression (for example a comment or ``a or b``).
        return True
    return False


def _looks_like_code_value(value: str) -> bool:
    if any(char in value for char in '.()[]{}\'"`'):
        return True
    if value.lower() in _CODE_VALUE_WORDS:
        return True
    if value.startswith("$"):
        return True
    if value.isalpha():
        # Underscore-separated identifiers and PascalCase type names are code;
        # plain lowercase/all-uppercase literals remain redactable values.
        if "_" in value:
            return True
        if value[0].isupper() and not value.isupper():
            return True
    if "_" in value and not any(char.isdigit() for char in value):
        parts = value.split("_")
        if all(part.isalpha() for part in parts if part):
            return True
    return False


def _redact_value(key: str, value: str, *, tail: str = "") -> str:
    """Redact a credential assignment value when it is a literal.

    Quoted values are credential literals unless they merely repeat the key
    name (for example ``"requires_authorization"`` for a
    ``PREP_REQUIRES_AUTHORIZATION`` name).  Bare values are redacted unless
    they are clearly code (expressions, calls, member access, identifiers for
    the key name, type words or PascalCase type names).  Short, all-letter,
    numeric and punctuation-bearing literals are still credentials.
    """

    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        if not inner or _looks_like_key_identifier(key, inner):
            return value
        return f"{value[0]}{REDACTED}{value[0]}"
    if not value or value == REDACTED:
        return value
    if _looks_like_key_identifier(key, value):
        return value
    if _looks_like_code_value(value):
        return value
    if _expression_continues(tail):
        return value
    return REDACTED


def _redact_assignment_pattern(pattern: re.Pattern[str], text: str) -> str:
    quoted_key = pattern is _QUOTED_CREDENTIAL

    def replace(match: re.Match[str]) -> str:
        key = match.group("key")
        value = match.group("value")
        start, end = match.span("value")
        if (
            quoted_key
            and not value.startswith(("\"", "'"))
            and value.isidentifier()
            and text[: match.start()].rstrip().endswith(("{", "}", ","))
        ):
            # A bare identifier as a dict value (for example
            # ``{"api_key": secret}``) is a variable reference, not a literal.
            return match.group(0)
        redacted = _redact_value(key, value, tail=text[end:])
        if redacted == value:
            return match.group(0)
        relative_start = start - match.start()
        relative_end = end - match.start()
        whole = match.group(0)
        return whole[:relative_start] + redacted + whole[relative_end:]

    return pattern.sub(replace, text)


def redact_credential_line(line: str) -> str:
    """Redact credential-shaped literals in one line, preserving the line."""

    redacted = _BEARER.sub(REDACTED, line)
    redacted = _KEY_SHAPE.sub(REDACTED, redacted)
    redacted = _URL_WITH_CREDENTIALS.sub(REDACTED, redacted)
    redacted = _redact_assignment_pattern(_QUOTED_CREDENTIAL, redacted)
    redacted = _redact_assignment_pattern(_BARE_CREDENTIAL, redacted)

    def replace_inline_pem(match: re.Match[str]) -> str:
        body = match.group("body")
        if not body.strip():
            return match.group(0)
        return match.group("begin") + REDACTED + match.group("end")

    return _INLINE_PEM.sub(replace_inline_pem, redacted)


def redact_real_data_line(line: str) -> str:
    """Redact real-data values (connection URLs / DSNs) in place."""

    redacted = _REAL_DATA_URL.sub(REDACTED, line)
    redacted = _redact_assignment_pattern(_QUOTED_REAL_DATA, redacted)
    redacted = _redact_assignment_pattern(_BARE_REAL_DATA, redacted)
    return redacted


def pem_block_flags(lines: Sequence[str]) -> tuple[bool, ...]:
    """Mark lines that are the body of a private-key PEM block."""

    flags: list[bool] = []
    in_block = False
    for line in lines:
        if in_block:
            if _PEM_END.search(line):
                in_block = False
                flags.append(False)
            else:
                flags.append(True)
            continue
        if _PEM_BEGIN.search(line) and not _PEM_END.search(line):
            in_block = True
        flags.append(False)
    return tuple(flags)


def redact_text(value: str) -> str:
    """Remove common credential shapes while preserving useful surrounding text."""

    redacted = _BEARER.sub(REDACTED, value)
    redacted = _OPENAI_KEY.sub(REDACTED, redacted)
    lines = redacted.splitlines(keepends=True)
    flags = pem_block_flags(lines)
    output: list[str] = []
    for line, in_pem_body in zip(lines, flags):
        if in_pem_body:
            ending = line[len(line.rstrip("\r\n")) :]
            output.append(REDACTED + ending)
        else:
            output.append(redact_credential_line(line))
    return "".join(output) if output else ""


def redact_json_value(value: Any, *, key: str | None = None) -> Any:
    """Recursively redact sensitive fields and strings from a JSON-compatible value."""

    if key is not None and _SENSITIVE_KEY.search(key):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            str(item_key): redact_json_value(item, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [redact_json_value(item) for item in value]
    return value


def redact_arguments_json(value: str) -> str:
    """Redact a tool arguments document without changing whether it is valid JSON."""

    try:
        parsed = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return redact_text(value)
    return json.dumps(
        redact_json_value(parsed),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
