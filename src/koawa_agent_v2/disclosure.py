"""Runtime-to-model disclosure contract: two modes, one decision point.

The workspace permission mode decides which local paths and actions the
Runtime may use; this module decides which content may be sent to the model
(``docs/open-active/model-disclosure.md``).  Both dimensions are independent:
``user_trust`` may be combined with restricted disclosure.

Two disclosure modes exist:

- ``full``: content authorized for the actual model recipient may be sent
  with its full body (authorized source, diff, tool results, ...).  Runtime
  self-use host environment and service credentials stay local.
- ``restricted``: authorized source/tests, synthetic data and explicitly
  allowed fixed fields may be sent.  Real environment configuration, real
  business data and derived values stay local; unknown/mixed content falls
  back to fixed fields only.

Every model-facing entry point (context assembly, tool receipts, history and
summary reuse) calls :func:`decide_disclosure` so the mode, actual recipient,
purpose and content class are checked in one place.  Persisted records carry
the mode that was active when they were produced; reusing them intersects
that recorded mode with the current mode, so a restricted result never gains
full disclosure permission later.  Records without a recorded mode carry an
unknown provenance: in restricted mode their free-text body is withheld and
only fixed fields remain (fail closed); in full mode authorized legacy
content may still be sent, but it is never upgraded to full provenance.
Existing configs that omit ``disclosure_mode`` default to full (the
pre-upgrade behavior); restricted is an explicit user choice.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit, urlunsplit

__all__ = [
    "ContentClass",
    "DEFAULT_DISCLOSURE_MODE",
    "DisclosureContent",
    "DisclosureDecision",
    "DisclosureMode",
    "DisclosurePurpose",
    "DisclosureRecipient",
    "DisclosureSource",
    "DisclosureVerdict",
    "FILE_CONTENT_WITHHELD_NOTICE",
    "FileDisclosureResult",
    "decide_disclosure",
    "decide_file_disclosure",
    "intersect_disclosure_modes",
    "recipient_from_provider",
    "recorded_disclosure_mode",
    "recorded_recipient",
    "reuse_recorded_decision",
]


class DisclosureMode(StrEnum):
    """Content disclosure mode: full body or restricted disclosure."""

    FULL = "full"
    RESTRICTED = "restricted"


# Missing configuration keeps the pre-upgrade behavior (full); restricted is
# the user's explicit choice.
DEFAULT_DISCLOSURE_MODE = DisclosureMode.FULL


class DisclosurePurpose(StrEnum):
    """Why the content is about to be sent to the model."""

    CONTEXT_ASSEMBLY = "context_assembly"
    TOOL_RECEIPT = "tool_receipt"
    HISTORY_REUSE = "history_reuse"
    SUMMARY_REUSE = "summary_reuse"


class ContentClass(StrEnum):
    """Coarse content classes from the model-disclosure contract."""

    # Runtime-authored system instructions, fixed approvals, plan state and
    # fixed status fields: safe fixed content.
    RUNTIME_FIXED = "runtime_fixed"
    # Authorized repository source/tests/diff and other shareable code.
    AUTHORIZED_SOURCE = "authorized_source"
    # Approved synthetic data (never real business data).
    SYNTHETIC_DATA = "synthetic_data"
    # Explicitly allowed structured fields; never free-text bodies.
    FIXED_FIELDS = "fixed_fields"
    # Real environment configuration or real business data (and derived
    # values containing actual data).
    REAL_DATA = "real_data"
    # External/tool body whose source cannot be confirmed as shareable.
    EXTERNAL_BODY = "external_body"
    # History entries and model summaries derived from prior content.
    DERIVED_CONTENT = "derived_content"
    # Runtime-self host environment or service credentials: never sent.
    SECRET = "secret"


class DisclosureSource(StrEnum):
    """Data provenance retained across Runtime storage."""

    RUNTIME = "runtime"
    USER = "user"
    REPOSITORY = "repository_file"
    TOOL = "tool_result"
    MCP = "mcp_receipt"
    ENVIRONMENT = "environment"
    HISTORY = "history"
    SUMMARY = "summary"
    UNKNOWN = "unknown"


class DisclosureVerdict(StrEnum):
    """Result of the centralized disclosure decision."""

    # The content body may be sent to the recipient.
    ALLOW = "allow"
    # Only explicitly permitted fixed fields (status/refs) may be sent.
    FIXED_FIELDS = "fixed_fields"
    # Nothing from the content may be sent.
    WITHHOLD = "withhold"


def _sanitized_endpoint(endpoint: str) -> str | None:
    """Keep only scheme + host (+ port) + path; drop userinfo/query/fragment.

    Malformed or host-less endpoints return None so a persisted recipient
    never carries userinfo or other unparseable input.
    """

    try:
        parsed = urlsplit(endpoint)
        host = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        port = None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


@dataclass(frozen=True, slots=True)
class DisclosureRecipient:
    """The actual model recipient being checked (never a credential value)."""

    provider: str
    model: str
    endpoint: str | None = None

    def __post_init__(self) -> None:
        for name in ("provider", "model"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty text")
        if self.endpoint is not None and (
            not isinstance(self.endpoint, str) or not self.endpoint.strip()
        ):
            raise ValueError("endpoint must be non-empty text or None")
        if self.endpoint is not None:
            # Persisted records must never carry userinfo, query or fragment
            # from the configured base_url; malformed or host-less URLs drop
            # the endpoint entirely.
            object.__setattr__(
                self, "endpoint", _sanitized_endpoint(self.endpoint),
            )

    def same_identity(self, other: "DisclosureRecipient | None") -> bool:
        """Recipient identity is provider + model; endpoint never participates."""

        return (
            isinstance(other, DisclosureRecipient)
            and self.provider == other.provider
            and self.model == other.model
        )

    def to_document(self) -> dict[str, str]:
        document = {"provider": self.provider, "model": self.model}
        if self.endpoint is not None:
            document["endpoint"] = self.endpoint
        return document


@dataclass(frozen=True, slots=True)
class DisclosureContent:
    """One piece of content and its authorization for the model."""

    content_class: ContentClass
    source: DisclosureSource = DisclosureSource.UNKNOWN
    authorized: bool = False
    # Recipient bound by an approval/record; when set the actual recipient
    # must match by provider + model.  None means the content itself is not
    # recipient-bound when ``recipient_known`` is true; for a reused legacy
    # record without a recorded recipient, ``recipient_known`` is false and
    # the missing recipient is treated like unknown provenance.
    bound_recipient: DisclosureRecipient | None = None
    recipient_known: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.content_class, ContentClass):
            raise TypeError("content_class must be ContentClass")
        if not isinstance(self.source, DisclosureSource):
            raise TypeError("source must be DisclosureSource")
        if not isinstance(self.authorized, bool):
            raise TypeError("authorized must be bool")
        if self.bound_recipient is not None and not isinstance(
            self.bound_recipient, DisclosureRecipient
        ):
            raise TypeError("bound_recipient must be DisclosureRecipient or None")
        if not isinstance(self.recipient_known, bool):
            raise TypeError("recipient_known must be bool")


@dataclass(frozen=True, slots=True)
class DisclosureDecision:
    """Centralized verdict carrying the effective (intersected) mode."""

    verdict: DisclosureVerdict
    mode: DisclosureMode
    reason: str
    purpose: DisclosurePurpose

    @property
    def allowed_body(self) -> bool:
        return self.verdict is DisclosureVerdict.ALLOW

    @property
    def allowed_fixed_fields(self) -> bool:
        return self.verdict in (
            DisclosureVerdict.ALLOW,
            DisclosureVerdict.FIXED_FIELDS,
        )


def intersect_disclosure_modes(
    *modes: DisclosureMode | None,
) -> DisclosureMode:
    """Intersection of permissions: restricted wins, None/missing is restricted."""

    result = DisclosureMode.FULL
    for mode in modes:
        if mode is None:
            return DisclosureMode.RESTRICTED
        if not isinstance(mode, DisclosureMode):
            raise TypeError("mode must be DisclosureMode or None")
        if mode is DisclosureMode.RESTRICTED:
            result = DisclosureMode.RESTRICTED
    return result


def recorded_disclosure_mode(
    document: Mapping[str, Any] | None,
) -> DisclosureMode | None:
    """Read the persisted producing mode; missing/invalid means unknown (None).

    Unknown legacy provenance is distinct from an explicitly recorded
    ``restricted`` mode: a restricted-origin record was produced under the
    restricted disclosure policy and stays restricted, while an unmarked
    legacy record could contain full-origin content and must not replay its
    body in restricted mode.
    """

    if not isinstance(document, Mapping):
        return None
    raw = document.get("disclosure_mode")
    if isinstance(raw, DisclosureMode):
        return raw
    if isinstance(raw, str):
        try:
            return DisclosureMode(raw)
        except ValueError:
            return None
    return None


def recipient_from_provider(provider: object) -> DisclosureRecipient:
    """Build the actual recipient identity from a ProviderConfig-like object."""

    return DisclosureRecipient(
        provider=str(getattr(provider, "provider")),
        model=str(getattr(provider, "model")),
        endpoint=getattr(provider, "base_url", None),
    )


def recorded_recipient(
    document: Mapping[str, Any] | None,
) -> DisclosureRecipient | None:
    """Read the persisted producing recipient; missing/invalid means unknown."""

    if not isinstance(document, Mapping):
        return None
    raw = document.get("recipient")
    if isinstance(raw, DisclosureRecipient):
        return raw
    if not isinstance(raw, Mapping):
        return None
    provider = raw.get("provider")
    model = raw.get("model")
    endpoint = raw.get("endpoint")
    if not isinstance(provider, str) or not provider.strip():
        return None
    if not isinstance(model, str) or not model.strip():
        return None
    if endpoint is not None and (
        not isinstance(endpoint, str) or not endpoint.strip()
    ):
        return None
    try:
        return DisclosureRecipient(provider, model, endpoint)
    except (TypeError, ValueError):
        return None


def decide_disclosure(
    current_mode: DisclosureMode,
    *,
    content: DisclosureContent,
    purpose: DisclosurePurpose,
    recipient: DisclosureRecipient | None = None,
    produced_mode: DisclosureMode | None = None,
) -> DisclosureDecision:
    """The single arbitration point for sending content to the model.

    ``produced_mode`` is the mode recorded when persisted content was
    produced.  For history/summary reuse a missing recorded mode or a
    missing recorded recipient (``recipient_known=False``) is treated as
    unknown provenance: restricted withholds the body, full allows legacy
    content without upgrading it to full origin.  A bound recipient is
    compared by provider + model only (endpoint never participates).  The
    effective mode is the intersection of current and recorded permissions,
    so restricted-origin content never becomes full content.
    """

    if not isinstance(current_mode, DisclosureMode):
        raise TypeError("current_mode must be DisclosureMode")
    if not isinstance(content, DisclosureContent):
        raise TypeError("content must be DisclosureContent")
    if not isinstance(purpose, DisclosurePurpose):
        raise TypeError("purpose must be DisclosurePurpose")
    if recipient is not None and not isinstance(recipient, DisclosureRecipient):
        raise TypeError("recipient must be DisclosureRecipient or None")
    if produced_mode is not None and not isinstance(produced_mode, DisclosureMode):
        raise TypeError("produced_mode must be DisclosureMode or None")

    reuse = purpose in (
        DisclosurePurpose.HISTORY_REUSE,
        DisclosurePurpose.SUMMARY_REUSE,
    )
    unknown_origin = reuse and produced_mode is None
    if produced_mode is not None:
        effective = intersect_disclosure_modes(current_mode, produced_mode)
    elif reuse:
        # Legacy history/summary records have no recorded mode: fail closed
        # unless the current mode permits full authorized content.
        effective = DisclosureMode.RESTRICTED
    else:
        effective = current_mode

    if content.bound_recipient is not None:
        if recipient is None:
            return DisclosureDecision(
                DisclosureVerdict.WITHHOLD, effective, "recipient_unverified",
                purpose,
            )
        if not recipient.same_identity(content.bound_recipient):
            # Reusing a recorded history/summary/conclusion for another
            # provider or model keeps only the fixed fields; ad-hoc context
            # assembly with a bound recipient withholds the content entirely.
            verdict = (
                DisclosureVerdict.FIXED_FIELDS
                if reuse
                else DisclosureVerdict.WITHHOLD
            )
            return DisclosureDecision(
                verdict, effective, "recipient_mismatch", purpose,
            )

    if not content.authorized:
        return DisclosureDecision(
            DisclosureVerdict.WITHHOLD, effective, "not_authorized", purpose,
        )
    if content.content_class is ContentClass.SECRET:
        return DisclosureDecision(
            DisclosureVerdict.WITHHOLD,
            effective,
            "secret_never_disclosed",
            purpose,
        )

    if content.content_class is ContentClass.DERIVED_CONTENT:
        unknown_recipient = reuse and not content.recipient_known
        if unknown_origin or unknown_recipient:
            if current_mode is DisclosureMode.RESTRICTED:
                return DisclosureDecision(
                    DisclosureVerdict.FIXED_FIELDS,
                    DisclosureMode.RESTRICTED,
                    "restricted_mode_unknown_provenance",
                    purpose,
                )
            # Authorized legacy content may be used in full mode, but it is
            # never marked as full-origin provenance.
            return DisclosureDecision(
                DisclosureVerdict.ALLOW,
                DisclosureMode.RESTRICTED,
                "allowed_legacy_under_full_mode",
                purpose,
            )
        if produced_mode is DisclosureMode.FULL and current_mode is DisclosureMode.RESTRICTED:
            return DisclosureDecision(
                DisclosureVerdict.FIXED_FIELDS,
                DisclosureMode.RESTRICTED,
                "restricted_mode_blocks_full_origin_derived",
                purpose,
            )
        reason = (
            "allowed_restricted_origin"
            if effective is DisclosureMode.RESTRICTED
            else "allowed"
        )
        return DisclosureDecision(
            DisclosureVerdict.ALLOW, effective, reason, purpose,
        )

    if content.content_class in (
        ContentClass.RUNTIME_FIXED,
        ContentClass.AUTHORIZED_SOURCE,
        ContentClass.SYNTHETIC_DATA,
        ContentClass.FIXED_FIELDS,
    ):
        reason = (
            "allowed_restricted_origin"
            if effective is DisclosureMode.RESTRICTED
            else "allowed"
        )
        return DisclosureDecision(
            DisclosureVerdict.ALLOW, effective, reason, purpose,
        )

    # REAL_DATA and EXTERNAL_BODY: full mode may release an authorized body;
    # restricted (or restricted-origin) content only yields fixed fields.
    if effective is DisclosureMode.FULL:
        return DisclosureDecision(
            DisclosureVerdict.ALLOW, effective, "allowed_full_mode", purpose,
        )
    return DisclosureDecision(
        DisclosureVerdict.FIXED_FIELDS,
        effective,
        "restricted_mode_withholds_body",
        purpose,
    )


def reuse_recorded_decision(
    record: Mapping[str, Any] | None,
    current_mode: DisclosureMode,
    *,
    content_class: ContentClass,
    purpose: DisclosurePurpose,
    source: DisclosureSource = DisclosureSource.UNKNOWN,
    recipient: DisclosureRecipient | None = None,
    authorized: bool = True,
    bound_recipient: DisclosureRecipient | None = None,
    recipient_known: bool | None = None,
) -> DisclosureDecision:
    """Decide reuse of one persisted record using its recorded mode/recipient."""

    if bound_recipient is None:
        bound_recipient = recorded_recipient(record)
    if recipient_known is None:
        recipient_known = bound_recipient is not None
    return decide_disclosure(
        current_mode,
        content=DisclosureContent(
            content_class, source, authorized=authorized,
            bound_recipient=bound_recipient,
            recipient_known=recipient_known,
        ),
        purpose=purpose,
        recipient=recipient,
        produced_mode=recorded_disclosure_mode(record),
    )


# ---------------------------------------------------------------------------
# File disclosure rule (shared by AGENTS.md injection and read_file)
# ---------------------------------------------------------------------------

FILE_CONTENT_WITHHELD_NOTICE = (
    "[file-content-withheld] 当前披露模式下不可披露该文件正文。"
)

_SECRET_FILE_NAME = re.compile(
    r"(?i)^(?:\.env(?:\..*)?|\.netrc|\.npmrc|\.pypirc|\.htpasswd|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)|"
    r"credentials(?:\..*)?|"
    r"secrets?\.(?:json|ya?ml|toml|ini|conf|cfg|properties)|"
    r".*\.(?:pem|key|p12|pfx|jks|keystore))$"
)
_REAL_DATA_FILE_NAME = re.compile(
    r"(?i)^(?:.*\.(?:sqlite3?|db|csv|tsv|parquet|xlsx?|log|dump|bak)|"
    r".*\.local\.(?:json|ya?ml|toml|ini|conf|cfg|properties))$"
)
_PRIVATE_PATH_SEGMENTS = frozenset({".ssh", ".aws", ".gnupg"})


def _file_path_class(path: str) -> ContentClass | None:
    normalized = str(path).replace("\\", "/").strip("/")
    segments = [segment for segment in normalized.split("/") if segment]
    base = segments[-1].lower() if segments else ""
    # Public keys are ordinary files even inside .ssh/.aws/.gnupg: check
    # *.pub before the private key directory segments.
    if base.endswith(".pub"):
        return None
    if any(segment.lower() in _PRIVATE_PATH_SEGMENTS for segment in segments[:-1]):
        return ContentClass.SECRET
    if _SECRET_FILE_NAME.match(base):
        return ContentClass.SECRET
    if _REAL_DATA_FILE_NAME.match(base):
        return ContentClass.REAL_DATA
    return None


@dataclass(frozen=True, slots=True)
class FileDisclosureResult:
    """Visible file text plus the centralized decision behind it."""

    verdict: DisclosureVerdict
    content: str
    withheld_lines: int
    decision: DisclosureDecision

    @property
    def allowed_body(self) -> bool:
        return self.verdict is DisclosureVerdict.ALLOW


def _file_decision(
    current_mode: DisclosureMode,
    *,
    content_class: ContentClass,
    source: DisclosureSource,
    authorized: bool,
    purpose: DisclosurePurpose,
    recipient: DisclosureRecipient | None,
) -> DisclosureDecision:
    return decide_disclosure(
        current_mode,
        content=DisclosureContent(
            content_class, source, authorized=authorized,
        ),
        purpose=purpose,
        recipient=recipient,
    )


def _visible_line(
    line: str,
    *,
    in_pem_body: bool,
    mode: DisclosureMode,
    is_source: bool,
    in_multiline_literal: bool = False,
) -> tuple[str, ContentClass]:
    """Apply the shared file-type redaction rule and return the visible line."""

    # Lazy import avoids disclosure -> recovery/__init__ -> control.models ->
    # disclosure at module import time.
    from .recovery.redaction import (
        REDACTED,
        redact_credential_line,
        redact_real_data_line,
        redact_source_real_data_line,
        redact_strict_line,
        split_line_ending,
    )

    body, ending = split_line_ending(line)
    if not body.strip():
        return line, ContentClass.AUTHORIZED_SOURCE
    if in_pem_body:
        indentation = body[: len(body) - len(body.lstrip())]
        return indentation + REDACTED + ending, ContentClass.SECRET
    if is_source:
        # Source files only redact credential literals, known token shapes,
        # credential-bearing URLs and PEM bodies; identifiers and expressions
        # stay untouched.  Restricted mode additionally redacts real-data
        # literals (real-data keys and DB/cache protocol URLs) in source; both
        # rules run on the same line so a credential hit cannot hide them.
        credential_line = redact_credential_line(line)
        if mode is DisclosureMode.RESTRICTED:
            real_line = redact_source_real_data_line(credential_line)
            if credential_line != line:
                return real_line, ContentClass.SECRET
            if real_line != line:
                return real_line, ContentClass.REAL_DATA
            return line, ContentClass.AUTHORIZED_SOURCE
        if credential_line != line:
            return credential_line, ContentClass.SECRET
        return line, ContentClass.AUTHORIZED_SOURCE
    # Non-source files follow the strict persisted-text policy; restricted
    # mode also redacts real-data values even when the line holds credentials.
    credential_line = redact_strict_line(
        line, keep_triple_delimiters=in_multiline_literal,
    )
    real_line = redact_real_data_line(credential_line)
    if mode is DisclosureMode.RESTRICTED:
        if credential_line != line:
            return real_line, ContentClass.SECRET
        if real_line != credential_line:
            return real_line, ContentClass.REAL_DATA
        return line, ContentClass.AUTHORIZED_SOURCE
    if credential_line != line:
        return credential_line, ContentClass.SECRET
    if real_line != credential_line:
        return credential_line, ContentClass.REAL_DATA
    return line, ContentClass.AUTHORIZED_SOURCE


def decide_file_disclosure(
    current_mode: DisclosureMode,
    *,
    path: str,
    content: str,
    purpose: DisclosurePurpose = DisclosurePurpose.CONTEXT_ASSEMBLY,
    recipient: DisclosureRecipient | None = None,
    source: DisclosureSource = DisclosureSource.REPOSITORY,
    authorized: bool = True,
    full_content: str | None = None,
    line_offset: int = 0,
) -> FileDisclosureResult:
    """Apply the shared file disclosure rule to one repository file body.

    Only credential and real-data *files* (for example ``.env`` or ``*.key``)
    are withheld as a whole; public keys (``*.pub``) are ordinary files even
    inside ``.ssh``/``.aws``/``.gnupg``.  An unauthorized file body is never
    returned (whole-content withholding).  For authorized ordinary files the
    body stays line-for-line: source files (``redaction.SOURCE_EXTENSIONS``)
    redact only credential literals, known token shapes, credential-bearing
    URLs and PEM bodies, while non-source files follow the strict persisted
    policy and restricted mode also redacts real-data connection strings in
    place; restricted mode adds real-data literals and DB/cache protocol URLs
    for source files too.  String literals keep their prefixes and triple
    quotes; multi-line sensitive literals redact each body line in place
    without changing the line count.  Real-data files are withheld whole in
    restricted mode and readable in full mode (with credential values still
    redacted in place).  Private-key PEM blocks inside an ordinary file redact
    only the block body lines.
    """

    if not isinstance(current_mode, DisclosureMode):
        raise TypeError("current_mode must be DisclosureMode")
    if not isinstance(path, str):
        raise TypeError("path must be str")
    if not isinstance(content, str):
        raise TypeError("content must be str")
    if not isinstance(purpose, DisclosurePurpose):
        raise TypeError("purpose must be DisclosurePurpose")
    if recipient is not None and not isinstance(recipient, DisclosureRecipient):
        raise TypeError("recipient must be DisclosureRecipient or None")
    if not isinstance(source, DisclosureSource):
        raise TypeError("source must be DisclosureSource")
    if not isinstance(authorized, bool):
        raise TypeError("authorized must be bool")
    if full_content is not None and not isinstance(full_content, str):
        raise TypeError("full_content must be str or None")
    if not isinstance(line_offset, int) or isinstance(line_offset, bool) or line_offset < 0:
        raise TypeError("line_offset must be an int >= 0")

    from .recovery.redaction import (
        is_source_path,
        pem_block_flags,
        redact_multiline_literals,
        split_line_ending,
    )

    path_class = _file_path_class(path)
    is_source = is_source_path(path)
    lines = content.splitlines(keepends=True)
    total_lines = len(lines)

    def file_decision(content_class: ContentClass) -> DisclosureDecision:
        return _file_decision(
            current_mode,
            content_class=content_class,
            source=source,
            authorized=authorized,
            purpose=purpose,
            recipient=recipient,
        )

    if path_class is ContentClass.SECRET:
        decision = file_decision(ContentClass.SECRET)
        return FileDisclosureResult(
            DisclosureVerdict.WITHHOLD,
            FILE_CONTENT_WITHHELD_NOTICE,
            total_lines,
            decision,
        )

    if path_class is ContentClass.REAL_DATA:
        decision = file_decision(ContentClass.REAL_DATA)
        if not decision.allowed_body:
            return FileDisclosureResult(
                DisclosureVerdict.FIXED_FIELDS,
                FILE_CONTENT_WITHHELD_NOTICE,
                total_lines,
                decision,
            )
    else:
        decision = file_decision(ContentClass.AUTHORIZED_SOURCE)
        if not decision.allowed_body:
            return FileDisclosureResult(
                DisclosureVerdict.WITHHOLD,
                FILE_CONTENT_WITHHELD_NOTICE,
                total_lines,
                decision,
            )

    context_lines = (
        full_content.splitlines()
        if full_content is not None
        else content.splitlines()
    )
    context_flags = pem_block_flags(context_lines)
    selected_flags = context_flags[line_offset : line_offset + total_lines]
    multiline_source = full_content if full_content is not None else content
    multiline_text, multiline_classes_full = redact_multiline_literals(
        multiline_source,
        source=is_source,
        restricted=current_mode is DisclosureMode.RESTRICTED,
    )
    if full_content is not None:
        full_multiline_lines = multiline_text.splitlines(keepends=True)
        multiline_classes: dict[int, str] = {}
        multiline_lines: list[str] = []
        for local_index, line in enumerate(lines):
            global_index = line_offset + local_index
            transformed = (
                full_multiline_lines[global_index]
                if global_index < len(full_multiline_lines)
                else line
            )
            _, local_ending = split_line_ending(line)
            transformed_body, _ = split_line_ending(transformed)
            multiline_lines.append(transformed_body + local_ending)
            if global_index in multiline_classes_full:
                multiline_classes[local_index] = multiline_classes_full[
                    global_index
                ]
    else:
        multiline_classes = multiline_classes_full
        multiline_lines = multiline_text.splitlines(keepends=True)
    kept: list[str] = []
    withheld_lines = 0
    allowed_decision: DisclosureDecision | None = None
    for index, line in enumerate(lines):
        in_pem_body = (
            selected_flags[index] if index < len(selected_flags) else False
        )
        multiline_class = multiline_classes.get(index)
        candidate = (
            multiline_lines[index]
            if multiline_class is not None and index < len(multiline_lines)
            else line
        )
        visible, line_class = _visible_line(
            candidate,
            in_pem_body=in_pem_body,
            mode=current_mode,
            is_source=is_source,
            in_multiline_literal=multiline_class is not None,
        )
        if multiline_class == "secret":
            line_class = ContentClass.SECRET
        elif multiline_class == "real_data" and (
            line_class is not ContentClass.SECRET
        ):
            line_class = ContentClass.REAL_DATA
        if path_class is ContentClass.REAL_DATA:
            line_class = ContentClass.REAL_DATA
        if in_pem_body or visible != line:
            withheld_lines += 1
        if line_class is ContentClass.AUTHORIZED_SOURCE:
            allowed_decision = allowed_decision or file_decision(line_class)
        kept.append(visible)
    if path_class is ContentClass.REAL_DATA:
        allowed_decision = file_decision(ContentClass.REAL_DATA)
    return FileDisclosureResult(
        DisclosureVerdict.ALLOW,
        "".join(kept),
        withheld_lines,
        allowed_decision or file_decision(ContentClass.AUTHORIZED_SOURCE),
    )
