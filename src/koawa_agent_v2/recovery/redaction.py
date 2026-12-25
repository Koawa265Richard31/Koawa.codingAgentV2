"""Deterministic redaction for persisted data and file disclosure.

This is the single owner of credential-shape detection.  Redaction is chosen
by file type and value syntax, never by guessing whether a value "looks like
code":

- ``redact_strict_line`` / ``redact_text`` apply the strict policy used for
  persisted model context and tool data (D6) and for non-source files: the
  value after a credential key is always replaced, whatever it looks like.
- ``redact_credential_line`` applies the source-file rule: only string and
  numeric literals after a credential key (plus known token shapes,
  credential-bearing URLs and PEM block bodies) are replaced, so identifiers,
  attribute access, calls and keyword-variable references stay intact.
- ``is_source_path`` owns the source extension whitelist shared with the
  file disclosure rule; everything not in it takes the strict policy.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence


REDACTED = "[REDACTED]"

#: File extensions whose bodies follow the literal-aware source-file rule.
#: Scripts and configuration/markup files (sh, ps1, bat, yaml, ini, md, ...)
#: are deliberately NOT source files: they take the strict policy.
SOURCE_EXTENSIONS = frozenset({
    "py", "pyi", "pyx",
    "js", "jsx", "mjs", "cjs",
    "ts", "tsx", "mts", "cts",
    "java", "kt", "kts",
    "go", "rs",
    "c", "h", "cc", "cpp", "cxx", "hpp", "hh",
    "cs", "rb", "php", "swift", "scala", "dart",
    "lua", "pl", "pm", "r",
})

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
_JWT = re.compile(
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"(?![A-Za-z0-9_-])"
)
# Kept verbatim for config_loading's credential-shape rejection check.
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
# Type annotations allowed between ``key:`` and ``=`` in source files.
_TYPE_EXPR = r"[A-Za-z_][A-Za-z0-9_.\[\], |<>]*?(?=\s*=)"
_CREDENTIAL_SEP = (
    r"\s*(?:"
    r":=\s*"
    r"|=(?!=)\s*"
    r"|:\s*(?:" + _TYPE_EXPR + r"\s*=\s*)?"
    r")"
)
_QUOTED_STRING = r""""(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'"""
_NUMERIC_LITERAL = (
    r"-?(?:\d[\d_]*(?:\.\d[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?"
    r"(?![A-Za-z0-9_])"
)
_STRICT_TOKEN = r"[^\s,;]+"
_STRICT_VALUE = (
    rf"(?P<value>{_QUOTED_STRING}|\[REDACTED\]|{_STRICT_TOKEN})"
)
_LITERAL_VALUE = rf"(?P<value>{_QUOTED_STRING}|{_NUMERIC_LITERAL})"
_QUOTED_CREDENTIAL = re.compile(
    rf"""(?ix)(?P<keyquote>["'])(?P<key>{_CREDENTIAL_KEY_BODY})"""
    rf"""(?P=keyquote){_CREDENTIAL_SEP}{_STRICT_VALUE}"""
)
_BARE_CREDENTIAL = re.compile(
    rf"""(?ix)(?<![a-z0-9_])(?P<key>{_CREDENTIAL_KEY_BODY})"""
    rf"""{_CREDENTIAL_SEP}{_STRICT_VALUE}"""
)
_SOURCE_QUOTED_CREDENTIAL = re.compile(
    rf"""(?ix)(?P<keyquote>["'])(?P<key>{_CREDENTIAL_KEY_BODY})"""
    rf"""(?P=keyquote){_CREDENTIAL_SEP}{_LITERAL_VALUE}"""
)
_SOURCE_BARE_CREDENTIAL = re.compile(
    rf"""(?ix)(?<![a-z0-9_])(?P<key>{_CREDENTIAL_KEY_BODY})"""
    rf"""{_CREDENTIAL_SEP}{_LITERAL_VALUE}"""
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


def is_source_path(path: str) -> bool:
    """True when ``path`` has a source-code extension from the single list."""

    if not isinstance(path, str):
        return False
    name = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if "." not in name:
        return False
    return name.rsplit(".", 1)[-1].lower() in SOURCE_EXTENSIONS


def _apply_token_shapes(line: str) -> str:
    redacted = _BEARER.sub(REDACTED, line)
    redacted = _KEY_SHAPE.sub(REDACTED, redacted)
    redacted = _JWT.sub(REDACTED, redacted)
    return _URL_WITH_CREDENTIALS.sub(REDACTED, redacted)


def _redact_strict_value(value: str) -> str:
    if value == REDACTED:
        return value
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return f"{value[0]}{REDACTED}{value[0]}"
    return REDACTED


def _redact_literal_value(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return f"{value[0]}{REDACTED}{value[0]}"
    return REDACTED


def _is_key_name_literal(key: str, value: str) -> bool:
    """True when a literal merely names the key (for example SECRET="secret")."""

    inner = value
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
    if not inner:
        return False
    key_lower = key.lower()
    value_lower = inner.lower()
    if value_lower == key_lower:
        return True
    if key_lower.endswith("_" + value_lower) or value_lower.endswith(
        "_" + key_lower
    ):
        return True
    return "_" in value_lower and (
        key_lower.endswith(value_lower) or value_lower.endswith(key_lower)
    )


def _replace_value(pattern: re.Pattern[str], text: str, *, strict: bool) -> str:
    def replace(match: re.Match[str]) -> str:
        value = match.group("value")
        if not strict and _is_key_name_literal(match.group("key"), value):
            return match.group(0)
        redacted = (
            _redact_strict_value(value)
            if strict
            else _redact_literal_value(value)
        )
        if redacted == value:
            return match.group(0)
        start, end = match.span("value")
        relative_start = start - match.start()
        relative_end = end - match.start()
        whole = match.group(0)
        return whole[:relative_start] + redacted + whole[relative_end:]

    return pattern.sub(replace, text)


def _replace_inline_pem(line: str) -> str:
    def replace(match: re.Match[str]) -> str:
        body = match.group("body")
        if not body.strip():
            return match.group(0)
        return match.group("begin") + REDACTED + match.group("end")

    return _INLINE_PEM.sub(replace, line)


def redact_credential_line(line: str) -> str:
    """Apply the source-file rule: only credential literals and token shapes."""

    redacted = _apply_token_shapes(line)
    redacted = _replace_value(
        _SOURCE_QUOTED_CREDENTIAL, redacted, strict=False,
    )
    redacted = _replace_value(_SOURCE_BARE_CREDENTIAL, redacted, strict=False)
    return _replace_inline_pem(redacted)


def redact_strict_line(line: str) -> str:
    """Apply the strict rule: every value after a credential key is replaced."""

    redacted = _apply_token_shapes(line)
    redacted = _replace_value(_QUOTED_CREDENTIAL, redacted, strict=True)
    redacted = _replace_value(_BARE_CREDENTIAL, redacted, strict=True)
    return _replace_inline_pem(redacted)


def redact_real_data_line(line: str) -> str:
    """Redact real-data values (connection URLs / DSNs) in place."""

    redacted = _REAL_DATA_URL.sub(REDACTED, line)

    def replace(match: re.Match[str]) -> str:
        value = match.group("value")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            new_value = f"{value[0]}{REDACTED}{value[0]}"
        else:
            new_value = REDACTED
        if new_value == value:
            return match.group(0)
        start, end = match.span("value")
        relative_start = start - match.start()
        relative_end = end - match.start()
        whole = match.group(0)
        return whole[:relative_start] + new_value + whole[relative_end:]

    redacted = _QUOTED_REAL_DATA.sub(replace, redacted)
    return _BARE_REAL_DATA.sub(replace, redacted)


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
            output.append(redact_strict_line(line))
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
