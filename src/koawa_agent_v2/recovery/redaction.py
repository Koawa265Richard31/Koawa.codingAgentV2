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
- ``redact_source_real_data_line`` adds the restricted-mode source rule:
  string literals after a real-data key and database/cache protocol URLs are
  replaced, while identifiers and expressions (``dsn = value``,
  ``{"database_url": dsn}``) stay intact.
- ``is_source_path`` owns the source extension whitelist shared with the
  file disclosure rule; everything not in it takes the strict policy.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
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

# One vocabulary shared by JSON key redaction and text/file key detection.
_SENSITIVE_WORDS = (
    r"api[_-]?keys?"
    r"|access[_-]?tokens?"
    r"|refresh[_-]?tokens?"
    r"|client[_-]?secrets?"
    r"|private[_-]?keys?"
    r"|secret[_-]?keys?"
    r"|passwords?|passwds?"
    r"|secrets?"
    r"|tokens?"
    r"|credentials?"
    r"|authorizations?"
    r"|pgpassword|mysql_pwd"
)
# Source files keep token counts such as ``max_tokens`` untouched: the
# plural ``tokens`` is only a strict/non-source key.
_SOURCE_SENSITIVE_WORDS = (
    r"api[_-]?keys?"
    r"|access[_-]?tokens?"
    r"|refresh[_-]?tokens?"
    r"|client[_-]?secrets?"
    r"|private[_-]?keys?"
    r"|secret[_-]?keys?"
    r"|passwords?|passwds?"
    r"|secrets?"
    r"|token"
    r"|credentials?"
    r"|authorizations?"
    r"|aws_secret_access_key|pgpassword|mysql_pwd"
)
# JSON keys and strict text/file keys share one boundary character class:
# underscore, hyphen and dot segments (``provider.api_key``,
# ``api_key_v2.0``).
_KEY_BOUNDARY = r"[._-]"
_SENSITIVE_KEY = re.compile(
    rf"(?:^|{_KEY_BOUNDARY})(?:{_SENSITIVE_WORDS})(?:$|{_KEY_BOUNDARY})",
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
# Strict/non-source key body: the full key token around a sensitive segment,
# using the same boundary characters as ``_SENSITIVE_KEY``.
_KEY_PREFIX = r"[._-]*(?:[a-z0-9]+[._-]+)*"
_KEY_SUFFIX = r"(?:[._-]+[a-z0-9]+)*[._-]*"
_CREDENTIAL_KEY_BODY = (
    rf"{_KEY_PREFIX}(?:{_SENSITIVE_WORDS}){_KEY_SUFFIX}"
)
# Source files keep identifiers untouched: a credential key only allows
# underscore/hyphen boundary characters around the credential word, never
# an ordinary English suffix (``token_count``, ``api_key_env``, ...).
_SOURCE_KEY_PREFIX = r"[_-]*(?:[a-z0-9]+[_-]+)*"
_SOURCE_KEY_SUFFIX = r"[_-]*"
_SOURCE_CREDENTIAL_KEY_BODY = (
    rf"{_SOURCE_KEY_PREFIX}(?:{_SOURCE_SENSITIVE_WORDS}){_SOURCE_KEY_SUFFIX}"
)
# Type annotations allowed between ``key:`` and ``=`` in source files: real
# type syntax only (names, dotted names, brackets/angle args and unions), not
# an ordinary multi-word phrase.
_TYPE_NAME = r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"
_TYPE_ARGS = r"""[A-Za-z0-9_.,\s\[\]<>|"']*"""
_TYPE_ATOM = rf"{_TYPE_NAME}(?:\[{_TYPE_ARGS}\]|<{_TYPE_ARGS}>)?"
_TYPE_EXPR = rf"{_TYPE_ATOM}(?:\s*\|\s*{_TYPE_ATOM})*"
_CREDENTIAL_SEP = (
    r"\s*(?:"
    r":=\s*"
    r"|=(?!=)\s*"
    r"|:\s*(?:" + _TYPE_EXPR + r"\s*=\s*)?"
    r")"
)
_STRING_PREFIX = r"(?:[rRuUbBfF]{1,2})?"
_TRIPLE_DOUBLE_QUOTED = r'(?s:"""(?:\\.|(?!""").)*""")'
_TRIPLE_SINGLE_QUOTED = r"(?s:'''(?:\\.|(?!''').)*''')"
_SINGLE_QUOTED_STRING = (
    r'(?!""")(?:"(?:[^"\\\n]|\\.)*")'
    r"|(?!''')(?:'(?:[^'\\\n]|\\.)*')"
)
_QUOTED_STRING = (
    rf"{_STRING_PREFIX}(?:{_TRIPLE_DOUBLE_QUOTED}"
    rf"|{_TRIPLE_SINGLE_QUOTED}|{_SINGLE_QUOTED_STRING})"
)
_LITERAL_HEAD = re.compile(
    r"(?i)(?P<prefix>[rubf]{0,2})(?P<quote>\"\"\"|'''|\"|')"
)
_NUMERIC_LITERAL = (
    r"-?(?:\d[\d_]*(?:\.\d[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?"
    r"(?![A-Za-z0-9_])"
)
_TRIPLE_QUOTE_START = "(?:[rRuUbBfF]{1,2})?(?:\"\"\"|''')"
_NEXT_ASSIGNMENT = (
    rf"(?:[A-Za-z_][A-Za-z0-9_.-]*(?:=(?!=)|:(?!//))"
    rf"|(?:{_SENSITIVE_WORDS})\s*(?:=(?!=)|:(?!//)))"
)


def _compile_strict_patterns(
    *, keep_triple_delimiters: bool,
) -> tuple[re.Pattern[str], re.Pattern[str]]:
    # Inside a multi-line literal, the bare ``"""`` / ``'''`` delimiter after
    # a key must stay in place; everywhere else an unclosed triple-quoted
    # value is still a strict value and is redacted to the end of the line.
    word = (
        rf"(?!{_TRIPLE_QUOTE_START})[^\s,;]+"
        if keep_triple_delimiters
        else r"[^\s,;]+"
    )
    phrase = rf"{word}(?:[ \t]+(?!{_NEXT_ASSIGNMENT}){word})*"
    value = rf"(?P<value>{_QUOTED_STRING}|\[REDACTED\]|{phrase})"
    quoted = re.compile(
        rf"""(?ix)(?P<keyquote>["'])(?P<key>{_CREDENTIAL_KEY_BODY})"""
        rf"""(?P=keyquote){_CREDENTIAL_SEP}{value}"""
    )
    bare = re.compile(
        rf"""(?ix)(?<![a-z0-9_])(?P<key>{_CREDENTIAL_KEY_BODY})"""
        rf"""{_CREDENTIAL_SEP}{value}"""
    )
    return quoted, bare


_QUOTED_CREDENTIAL, _BARE_CREDENTIAL = _compile_strict_patterns(
    keep_triple_delimiters=False,
)
_QUOTED_CREDENTIAL_MULTILINE, _BARE_CREDENTIAL_MULTILINE = (
    _compile_strict_patterns(keep_triple_delimiters=True)
)
_LITERAL_VALUE = rf"(?P<value>{_QUOTED_STRING}|{_NUMERIC_LITERAL})"
_SOURCE_QUOTED_CREDENTIAL = re.compile(
    rf"""(?ix)(?P<keyquote>["'])(?P<key>{_SOURCE_CREDENTIAL_KEY_BODY})"""
    rf"""(?P=keyquote){_CREDENTIAL_SEP}{_LITERAL_VALUE}"""
)
_SOURCE_BARE_CREDENTIAL = re.compile(
    rf"""(?ix)(?<![a-z0-9_])(?P<key>{_SOURCE_CREDENTIAL_KEY_BODY})"""
    rf"""{_CREDENTIAL_SEP}{_LITERAL_VALUE}"""
)
_REAL_DATA_KEY_BODY = (
    r"database_url|db_url|dsn|connection_string|redis_url|"
    r"mongo(?:db)?_uri|pgpassword|mysql_pwd|aws_secret_access_key"
)
_REAL_DATA_VALUE = (
    r"""(?P<value>\[REDACTED\](?:[ \t]+[^\s,;)}]+)*(?=$|[\s,;)}])"""
    rf"""|{_QUOTED_STRING}"""
    r"|\[REDACTED\][^\s,;)}]*"
    r"|[^\s,;)}\]]+)"
)
_QUOTED_REAL_DATA = re.compile(
    rf"""(?ix)(?P<keyquote>["'])(?P<key>{_REAL_DATA_KEY_BODY})(?P=keyquote)"""
    r"""(?P<sep>\s*(?::=|:|=)(?!=)\s*)"""
    + _REAL_DATA_VALUE
)
_BARE_REAL_DATA = re.compile(
    rf"""(?ix)(?<![a-z0-9_])(?P<key>{_REAL_DATA_KEY_BODY})"""
    r"""(?P<sep>\s*(?::=|:|=)(?!=)\s*)"""
    + _REAL_DATA_VALUE
)
_SOURCE_QUOTED_REAL_DATA = re.compile(
    rf"""(?ix)(?P<keyquote>["'])(?P<key>{_REAL_DATA_KEY_BODY})"""
    rf"""(?P=keyquote){_CREDENTIAL_SEP}(?P<value>{_QUOTED_STRING})"""
)
_SOURCE_BARE_REAL_DATA = re.compile(
    rf"""(?ix)(?<![a-z0-9_])(?P<key>{_REAL_DATA_KEY_BODY})"""
    rf"""{_CREDENTIAL_SEP}(?P<value>{_QUOTED_STRING})"""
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


def _redact_url(match: re.Match[str]) -> str:
    """Replace a URL match but keep trailing config delimiters (`,` / `;`)."""

    text = match.group(0)
    trimmed = text.rstrip(";,")
    return REDACTED + text[len(trimmed) :]


def _apply_token_shapes(line: str) -> str:
    redacted = _BEARER.sub(REDACTED, line)
    redacted = _KEY_SHAPE.sub(REDACTED, redacted)
    redacted = _JWT.sub(REDACTED, redacted)
    return _URL_WITH_CREDENTIALS.sub(_redact_url, redacted)


def _string_literal_body(value: str) -> str | None:
    head = _LITERAL_HEAD.match(value)
    if head is None:
        return None
    quote = head.group("quote")
    prefix = head.group("prefix")
    opening = len(prefix) + len(quote)
    if len(value) < opening + len(quote) or not value.endswith(quote):
        return None
    return value[opening:-len(quote)]


_LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"


def split_line_ending(line: str) -> tuple[str, str]:
    """Split one ``str.splitlines(keepends=True)`` line into body and ending."""

    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line and line[-1] in _LINE_BREAKS:
        return line[:-1], line[-1]
    return line, ""


def _has_line_break(text: str) -> bool:
    return any(character in text for character in _LINE_BREAKS)


def _line_index(starts: Sequence[int], position: int) -> int:
    return max(bisect_right(starts, position) - 1, 0)


def _redact_multiline_body(body: str) -> str:
    output: list[str] = []
    for line in body.splitlines(keepends=True):
        content, ending = split_line_ending(line)
        if content.strip():
            indent = content[: len(content) - len(content.lstrip())]
            output.append(indent + REDACTED + ending)
        else:
            output.append(line)
    return "".join(output)


def _redact_string_literal(value: str) -> str | None:
    body = _string_literal_body(value)
    if body is None:
        return None
    head = _LITERAL_HEAD.match(value)
    if head is None:
        return None
    prefix = head.group("prefix")
    quote = head.group("quote")
    redacted_body = (
        _redact_multiline_body(body)
        if _has_line_break(body)
        else REDACTED
    )
    return f"{prefix}{quote}{redacted_body}{quote}"


def _redact_strict_value(value: str) -> str:
    if value == REDACTED:
        return value
    literal = _redact_string_literal(value)
    if literal is not None:
        return literal
    return REDACTED


def _redact_literal_value(value: str) -> str:
    literal = _redact_string_literal(value)
    return literal if literal is not None else REDACTED


def _is_key_name_literal(key: str, value: str) -> bool:
    """True when a literal merely names the key (for example SECRET="secret")."""

    inner = _string_literal_body(value)
    if inner is None:
        inner = value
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


def redact_source_real_data_line(line: str) -> str:
    """Restricted-mode source rule: real-data literals and DB/cache URLs.

    Only string literals after a real-data key and database/cache protocol
    URLs are replaced; identifiers and expressions such as ``dsn = value`` or
    ``{"database_url": dsn}`` stay intact.
    """

    redacted = _REAL_DATA_URL.sub(_redact_url, line)
    redacted = _replace_value(
        _SOURCE_QUOTED_REAL_DATA, redacted, strict=True,
    )
    redacted = _replace_value(_SOURCE_BARE_REAL_DATA, redacted, strict=True)
    return redacted


def redact_strict_line(
    line: str, *, keep_triple_delimiters: bool = False,
) -> str:
    """Apply the strict rule: every value after a credential key is replaced.

    ``keep_triple_delimiters`` is set for lines that belong to a multi-line
    sensitive literal whose body was already redacted; it keeps the bare
    ``\"\"\"`` / ``'''`` opening delimiter from being treated as a value.
    """

    quoted, bare = (
        (_QUOTED_CREDENTIAL_MULTILINE, _BARE_CREDENTIAL_MULTILINE)
        if keep_triple_delimiters
        else (_QUOTED_CREDENTIAL, _BARE_CREDENTIAL)
    )
    redacted = _apply_token_shapes(line)
    redacted = _replace_value(quoted, redacted, strict=True)
    redacted = _replace_value(bare, redacted, strict=True)
    return _replace_inline_pem(redacted)


def redact_real_data_line(line: str) -> str:
    """Redact real-data values (connection URLs / DSNs) in place."""

    redacted = _REAL_DATA_URL.sub(_redact_url, line)

    def replace(match: re.Match[str]) -> str:
        value = match.group("value")
        if value == REDACTED:
            return match.group(0)
        new_value = _redact_literal_value(value)
        if new_value == value:
            return match.group(0)
        start, end = match.span("value")
        relative_start = start - match.start()
        relative_end = end - match.start()
        whole = match.group(0)
        return whole[:relative_start] + new_value + whole[relative_end:]

    redacted = _QUOTED_REAL_DATA.sub(replace, redacted)
    return _BARE_REAL_DATA.sub(replace, redacted)


def redact_multiline_literals(
    content: str,
    *,
    source: bool,
    restricted: bool,
) -> tuple[str, dict[int, str]]:
    """Redact sensitive triple-quoted literals that span lines.

    Single-line literals are handled by the line rules.  Each body line of a
    multi-line literal is replaced by ``[REDACTED]`` with the line count
    unchanged; returns the updated text and the touched line map
    (``"secret"`` / ``"real_data"``) so callers can classify those lines.
    """

    touched: dict[int, str] = {}

    def apply(patterns: tuple[re.Pattern[str], ...], label: str) -> None:
        nonlocal content
        for pattern in patterns:
            text = content
            starts = [0]
            offset = 0
            for line in text.splitlines(keepends=True):
                offset += len(line)
                starts.append(offset)

            def replace(match: re.Match[str]) -> str:
                value = match.group("value")
                if not _has_line_break(value):
                    return match.group(0)
                start_line = _line_index(starts, match.start())
                end_position = max(match.end("value") - 1, match.start())
                end_line = _line_index(starts, end_position)
                for line_number in range(start_line, end_line + 1):
                    if label == "secret" or line_number not in touched:
                        touched[line_number] = label
                new_value = _redact_literal_value(value)
                if new_value == value:
                    return match.group(0)
                value_start = match.start("value") - match.start()
                whole = match.group(0)
                return (
                    whole[:value_start]
                    + new_value
                    + whole[value_start + len(value) :]
                )

            content = pattern.sub(replace, text)

    credential_patterns = (
        (_SOURCE_QUOTED_CREDENTIAL, _SOURCE_BARE_CREDENTIAL)
        if source
        else (_QUOTED_CREDENTIAL, _BARE_CREDENTIAL)
    )
    apply(credential_patterns, "secret")
    if restricted:
        real_patterns = (
            (_SOURCE_QUOTED_REAL_DATA, _SOURCE_BARE_REAL_DATA)
            if source
            else (_QUOTED_REAL_DATA, _BARE_REAL_DATA)
        )
        apply(real_patterns, "real_data")
    return content, touched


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
    redacted, multiline_touched = redact_multiline_literals(
        redacted, source=False, restricted=False,
    )
    lines = redacted.splitlines(keepends=True)
    flags = pem_block_flags(lines)
    output: list[str] = []
    for index, (line, in_pem_body) in enumerate(zip(lines, flags)):
        if in_pem_body:
            _, ending = split_line_ending(line)
            output.append(REDACTED + ending)
        else:
            output.append(
                redact_strict_line(
                    line, keep_triple_delimiters=index in multiline_touched,
                )
            )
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
