"""Issue #55: model disclosure mode configuration (full / restricted).

Covers:
- ``disclosure_mode`` strict config parsing, fail-closed default
  (``restricted`` when omitted) and independence from ``workspace_mode``;
- the single centralized decision point (mode + recipient + purpose +
  content class + recorded origin mode);
- persisted records carry the producing mode, history/summary reuse takes
  the intersection with the current permission, and a restricted-origin
  record is never upgraded to full disclosure.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from koawa_agent_v2.control.runtime import ThreadRuntime
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.disclosure import (
    ContentClass,
    DEFAULT_DISCLOSURE_MODE,
    DisclosureContent,
    DisclosureMode,
    DisclosurePurpose,
    DisclosureRecipient,
    DisclosureSource,
    DisclosureVerdict,
    decide_disclosure,
    intersect_disclosure_modes,
    recipient_from_provider,
    recorded_disclosure_mode,
    recorded_recipient,
    reuse_recorded_decision,
)
from koawa_agent_v2.retrieval.projection import (
    ResultProjectionStore,
    build_published_payload,
    build_test_fact_payload,
    lookup_projection,
    publish_test_fact,
)
from koawa_agent_v2.runtime.config import (
    RuntimeConfigError,
    load_runtime_config,
)
from koawa_agent_v2.runtime.session import (
    SessionHistory,
    SessionHistoryLimits,
    SessionTurn,
    SummaryRecord,
)
from koawa_agent_v2.runtime.turn_conclusion import (
    TurnConclusion,
    TurnConclusionStore,
)
from koawa_agent_v2.mode_names import WorkspaceMode


def _write_config(root: Path, document: dict) -> Path:
    path = root / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class DisclosureModeConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "repo").mkdir()

    def _base_document(self) -> dict:
        return {
            "repo": "repo",
            "db": "agent.sqlite3",
            "provider": {
                "base_url": "https://api.siliconflow.cn/v1",
                "api_key_env": "SF_CodingAgentTestKey",
                "model": "Qwen/Qwen3-8B",
            },
            "sandbox": {
                "runner": "docker",
                "image_id": "sha256:" + "a" * 64,
            },
            "test_profiles": [
                {
                    "profile_id": "python_unittest",
                    "argv": ["/usr/local/bin/python", "-m", "unittest"],
                }
            ],
            "policy": {"patch_decision": "ask"},
        }

    def test_missing_disclosure_mode_defaults_to_full(self) -> None:
        document = self._base_document()
        config = load_runtime_config(_write_config(self.root, document))
        self.assertIs(config.disclosure_mode, DisclosureMode.FULL)
        self.assertIs(DEFAULT_DISCLOSURE_MODE, DisclosureMode.FULL)
        self.assertFalse(config.disclosure_mode_explicit)
        # Other existing fields keep their defaults / parsed values.
        self.assertEqual(32, config.model_rounds)
        self.assertIsNone(config.workspace_mode)

        document["workspace_mode"] = "user_trust"
        document["user_trust_mounts"] = [str(self.root / "repo")]
        config = load_runtime_config(_write_config(self.root, document))
        self.assertIs(config.disclosure_mode, DisclosureMode.FULL)
        self.assertFalse(config.disclosure_mode_explicit)
        self.assertIs(config.workspace_mode, WorkspaceMode.USER_TRUST)

    def test_each_mode_string_parses(self) -> None:
        for mode in (DisclosureMode.FULL, DisclosureMode.RESTRICTED):
            with self.subTest(mode=mode.value):
                document = self._base_document()
                document["disclosure_mode"] = mode.value
                config = load_runtime_config(_write_config(self.root, document))
                self.assertIsInstance(config.disclosure_mode, DisclosureMode)
                self.assertIs(config.disclosure_mode, mode)
                self.assertTrue(config.disclosure_mode_explicit)

    def test_invalid_modes_are_rejected_content_free(self) -> None:
        for value in (
            None,
            True,
            False,
            0,
            1,
            [],
            ["full"],
            {},
            {"mode": "full"},
            "",
            "full ",
            " full",
            "FULL",
            "Restricted",
            "limited",
            "all",
            "full\n",
        ):
            with self.subTest(value=value):
                document = self._base_document()
                document["disclosure_mode"] = value
                with self.assertRaises(RuntimeConfigError) as raised:
                    load_runtime_config(_write_config(self.root, document))
                self.assertEqual(
                    "invalid_disclosure_mode", raised.exception.code
                )
                self.assertEqual(
                    "invalid_disclosure_mode", str(raised.exception)
                )

    def test_direct_construction_rejects_non_enum_values(self) -> None:
        config = load_runtime_config(
            _write_config(self.root, self._base_document())
        )
        from dataclasses import replace

        for value in ("full", "restricted", None, True, 1):
            with self.subTest(value=value):
                with self.assertRaises(RuntimeConfigError) as raised:
                    replace(config, disclosure_mode=value)
                self.assertEqual(
                    "invalid_disclosure_mode", raised.exception.code
                )
        accepted = replace(config, disclosure_mode=DisclosureMode.FULL)
        self.assertIs(accepted.disclosure_mode, DisclosureMode.FULL)

    def test_disclosure_and_workspace_modes_are_independent(self) -> None:
        for workspace in WorkspaceMode:
            for disclosure in DisclosureMode:
                with self.subTest(
                    workspace=workspace.value, disclosure=disclosure.value
                ):
                    document = self._base_document()
                    document["workspace_mode"] = workspace.value
                    document["disclosure_mode"] = disclosure.value
                    if workspace is WorkspaceMode.USER_TRUST:
                        document["user_trust_mounts"] = [
                            str(self.root / "repo")
                        ]
                    config = load_runtime_config(
                        _write_config(self.root, document)
                    )
                    self.assertIs(config.workspace_mode, workspace)
                    self.assertIs(config.disclosure_mode, disclosure)

    def test_workspace_mode_user_trust_with_restricted_disclosure(self) -> None:
        document = self._base_document()
        document["workspace_mode"] = "user_trust"
        document["user_trust_mounts"] = [str(self.root / "repo")]
        document["disclosure_mode"] = "restricted"
        config = load_runtime_config(_write_config(self.root, document))
        self.assertIs(config.workspace_mode, WorkspaceMode.USER_TRUST)
        self.assertIs(config.disclosure_mode, DisclosureMode.RESTRICTED)


class DisclosureDecisionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.recipient = DisclosureRecipient(
            provider="siliconflow",
            model="Qwen/Qwen3-8B",
            endpoint="https://api.siliconflow.cn/v1",
        )
        self.other = DisclosureRecipient(
            provider="siliconflow",
            model="Qwen/Qwen3-5B",
            endpoint="https://api.siliconflow.cn/v1",
        )

    def _decide(
        self,
        mode: DisclosureMode,
        content_class: ContentClass,
        *,
        authorized: bool = True,
        purpose: DisclosurePurpose = DisclosurePurpose.CONTEXT_ASSEMBLY,
        produced_mode: DisclosureMode | None = None,
        recipient=None,
        bound_recipient=None,
    ):
        return decide_disclosure(
            mode,
            content=DisclosureContent(
                content_class,
                DisclosureSource.REPOSITORY,
                authorized=authorized,
                bound_recipient=bound_recipient,
            ),
            purpose=purpose,
            recipient=self.recipient if recipient is None else recipient,
            produced_mode=produced_mode,
        )

    def test_secret_is_never_disclosed_even_in_full_mode(self) -> None:
        decision = self._decide(
            DisclosureMode.FULL, ContentClass.SECRET,
            purpose=DisclosurePurpose.TOOL_RECEIPT,
        )
        self.assertIs(decision.verdict, DisclosureVerdict.WITHHOLD)
        self.assertEqual("secret_never_disclosed", decision.reason)
        self.assertFalse(decision.allowed_fixed_fields)

    def test_unauthorized_content_is_withheld_in_both_modes(self) -> None:
        for mode in DisclosureMode:
            with self.subTest(mode=mode.value):
                decision = self._decide(
                    mode, ContentClass.AUTHORIZED_SOURCE, authorized=False,
                )
                self.assertIs(decision.verdict, DisclosureVerdict.WITHHOLD)
                self.assertEqual("not_authorized", decision.reason)

    def test_authorized_source_and_synthetic_allowed_in_both_modes(self) -> None:
        for mode in DisclosureMode:
            for content_class in (
                ContentClass.RUNTIME_FIXED,
                ContentClass.AUTHORIZED_SOURCE,
                ContentClass.SYNTHETIC_DATA,
                ContentClass.FIXED_FIELDS,
            ):
                with self.subTest(mode=mode.value, content=content_class.value):
                    decision = self._decide(mode, content_class)
                    self.assertIs(decision.verdict, DisclosureVerdict.ALLOW)
                    self.assertIs(decision.mode, mode)

    def test_real_data_and_external_body_are_full_only(self) -> None:
        for content_class in (
            ContentClass.REAL_DATA, ContentClass.EXTERNAL_BODY,
        ):
            with self.subTest(content=content_class.value):
                full = self._decide(
                    DisclosureMode.FULL, content_class,
                    purpose=DisclosurePurpose.TOOL_RECEIPT,
                )
                self.assertIs(full.verdict, DisclosureVerdict.ALLOW)
                self.assertIs(full.mode, DisclosureMode.FULL)
                restricted = self._decide(
                    DisclosureMode.RESTRICTED, content_class,
                    purpose=DisclosurePurpose.TOOL_RECEIPT,
                )
                self.assertIs(
                    restricted.verdict, DisclosureVerdict.FIXED_FIELDS
                )
                self.assertIs(restricted.mode, DisclosureMode.RESTRICTED)
                self.assertTrue(restricted.allowed_fixed_fields)
                self.assertFalse(restricted.allowed_body)

    def test_recorded_restricted_result_is_not_upgraded_to_full(self) -> None:
        decision = self._decide(
            DisclosureMode.FULL,
            ContentClass.REAL_DATA,
            produced_mode=DisclosureMode.RESTRICTED,
        )
        self.assertIs(decision.verdict, DisclosureVerdict.FIXED_FIELDS)
        self.assertIs(decision.mode, DisclosureMode.RESTRICTED)
        self.assertEqual(
            "restricted_mode_withholds_body", decision.reason
        )
        # A full-origin record is still usable when the current mode is full.
        upgraded = self._decide(
            DisclosureMode.FULL,
            ContentClass.REAL_DATA,
            produced_mode=DisclosureMode.FULL,
        )
        self.assertIs(upgraded.verdict, DisclosureVerdict.ALLOW)
        self.assertIs(upgraded.mode, DisclosureMode.FULL)

    def test_full_origin_derived_content_is_blocked_when_restricted(self) -> None:
        decision = self._decide(
            DisclosureMode.RESTRICTED,
            ContentClass.DERIVED_CONTENT,
            purpose=DisclosurePurpose.SUMMARY_REUSE,
            produced_mode=DisclosureMode.FULL,
        )
        self.assertIs(decision.verdict, DisclosureVerdict.FIXED_FIELDS)
        self.assertEqual(
            "restricted_mode_blocks_full_origin_derived", decision.reason,
        )

    def test_restricted_origin_derived_content_stays_restricted_under_full(self) -> None:
        decision = self._decide(
            DisclosureMode.FULL,
            ContentClass.DERIVED_CONTENT,
            purpose=DisclosurePurpose.HISTORY_REUSE,
            produced_mode=DisclosureMode.RESTRICTED,
        )
        self.assertIs(decision.verdict, DisclosureVerdict.ALLOW)
        self.assertIs(decision.mode, DisclosureMode.RESTRICTED)
        self.assertEqual("allowed_restricted_origin", decision.reason)

    def test_legacy_history_without_recorded_mode_is_restricted(self) -> None:
        decision = self._decide(
            DisclosureMode.FULL,
            ContentClass.DERIVED_CONTENT,
            purpose=DisclosurePurpose.HISTORY_REUSE,
            produced_mode=None,
        )
        self.assertIs(decision.verdict, DisclosureVerdict.ALLOW)
        self.assertIs(decision.mode, DisclosureMode.RESTRICTED)
        # Under restricted mode unknown legacy provenance only yields fixed
        # fields; the body is never replayed.
        withheld = self._decide(
            DisclosureMode.RESTRICTED,
            ContentClass.DERIVED_CONTENT,
            purpose=DisclosurePurpose.HISTORY_REUSE,
            produced_mode=None,
        )
        self.assertIs(withheld.verdict, DisclosureVerdict.FIXED_FIELDS)
        self.assertIs(withheld.mode, DisclosureMode.RESTRICTED)
        self.assertEqual(
            "restricted_mode_unknown_provenance", withheld.reason,
        )
        # Real data from a legacy record never gains full permission.
        legacy = decide_disclosure(
            DisclosureMode.FULL,
            content=DisclosureContent(
                ContentClass.REAL_DATA,
                DisclosureSource.UNKNOWN,
                authorized=True,
            ),
            purpose=DisclosurePurpose.HISTORY_REUSE,
            recipient=self.recipient,
            produced_mode=None,
        )
        self.assertIs(legacy.verdict, DisclosureVerdict.FIXED_FIELDS)
        self.assertIs(legacy.mode, DisclosureMode.RESTRICTED)

    def test_recipient_must_match_bound_recipient(self) -> None:
        mismatch = self._decide(
            DisclosureMode.FULL,
            ContentClass.AUTHORIZED_SOURCE,
            bound_recipient=self.other,
        )
        self.assertIs(mismatch.verdict, DisclosureVerdict.WITHHOLD)
        self.assertEqual("recipient_mismatch", mismatch.reason)

        match = self._decide(
            DisclosureMode.FULL,
            ContentClass.AUTHORIZED_SOURCE,
            bound_recipient=self.recipient,
        )
        self.assertIs(match.verdict, DisclosureVerdict.ALLOW)

        unverified = decide_disclosure(
            DisclosureMode.FULL,
            content=DisclosureContent(
                ContentClass.AUTHORIZED_SOURCE,
                DisclosureSource.REPOSITORY,
                authorized=True,
                bound_recipient=self.recipient,
            ),
            purpose=DisclosurePurpose.CONTEXT_ASSEMBLY,
            recipient=None,
        )
        self.assertIs(unverified.verdict, DisclosureVerdict.WITHHOLD)
        self.assertEqual("recipient_unverified", unverified.reason)

    def test_recipient_endpoint_is_recorded_but_not_compared(self) -> None:
        other_endpoint = DisclosureRecipient(
            provider="siliconflow",
            model="Qwen/Qwen3-8B",
            endpoint="https://other.example/v1",
        )
        decision = self._decide(
            DisclosureMode.FULL,
            ContentClass.AUTHORIZED_SOURCE,
            recipient=other_endpoint,
            bound_recipient=self.recipient,
        )
        self.assertIs(decision.verdict, DisclosureVerdict.ALLOW)
        self.assertEqual(
            other_endpoint.to_document(),
            {"provider": "siliconflow", "model": "Qwen/Qwen3-8B",
             "endpoint": "https://other.example/v1"},
        )

    def test_reuse_recipient_mismatch_keeps_fixed_fields_only(self) -> None:
        decision = decide_disclosure(
            DisclosureMode.FULL,
            content=DisclosureContent(
                ContentClass.DERIVED_CONTENT,
                DisclosureSource.HISTORY,
                authorized=True,
                bound_recipient=self.other,
            ),
            purpose=DisclosurePurpose.HISTORY_REUSE,
            recipient=self.recipient,
        )
        self.assertIs(decision.verdict, DisclosureVerdict.FIXED_FIELDS)
        self.assertTrue(decision.allowed_fixed_fields)
        self.assertFalse(decision.allowed_body)
        self.assertEqual("recipient_mismatch", decision.reason)

    def test_legacy_record_without_recipient_is_unknown_provenance(self) -> None:
        record = {"disclosure_mode": "restricted"}
        self.assertIsNone(recorded_recipient(record))
        restricted = reuse_recorded_decision(
            record,
            DisclosureMode.RESTRICTED,
            content_class=ContentClass.DERIVED_CONTENT,
            purpose=DisclosurePurpose.SUMMARY_REUSE,
            source=DisclosureSource.SUMMARY,
            recipient=self.recipient,
        )
        self.assertIs(restricted.verdict, DisclosureVerdict.FIXED_FIELDS)
        self.assertFalse(restricted.allowed_body)
        full = reuse_recorded_decision(
            record,
            DisclosureMode.FULL,
            content_class=ContentClass.DERIVED_CONTENT,
            purpose=DisclosurePurpose.SUMMARY_REUSE,
            source=DisclosureSource.SUMMARY,
            recipient=self.recipient,
        )
        self.assertIs(full.verdict, DisclosureVerdict.ALLOW)
        self.assertIs(full.mode, DisclosureMode.RESTRICTED)
        self.assertEqual(
            {"provider": "siliconflow", "model": "Qwen/Qwen3-8B",
             "endpoint": "https://api.siliconflow.cn/v1"},
            recorded_recipient({"recipient": self.recipient.to_document()})
            .to_document(),
        )
        self.assertIsNone(recorded_recipient({"recipient": {"provider": ""}}))

    def test_recorded_mode_helpers_fail_closed(self) -> None:
        self.assertIsNone(recorded_disclosure_mode(None))
        self.assertIsNone(recorded_disclosure_mode({}))
        self.assertIsNone(
            recorded_disclosure_mode({"disclosure_mode": "bogus"})
        )
        self.assertIs(
            recorded_disclosure_mode({"disclosure_mode": "full"}),
            DisclosureMode.FULL,
        )
        self.assertIs(
            intersect_disclosure_modes(
                DisclosureMode.FULL, DisclosureMode.RESTRICTED
            ),
            DisclosureMode.RESTRICTED,
        )
        self.assertIs(
            intersect_disclosure_modes(DisclosureMode.FULL),
            DisclosureMode.FULL,
        )
        self.assertIs(
            intersect_disclosure_modes(DisclosureMode.FULL, None),
            DisclosureMode.RESTRICTED,
        )

    def test_reuse_recorded_decision_reads_persisted_mode(self) -> None:
        record = {"disclosure_mode": "restricted"}
        decision = reuse_recorded_decision(
            record,
            DisclosureMode.FULL,
            content_class=ContentClass.REAL_DATA,
            purpose=DisclosurePurpose.TOOL_RECEIPT,
            source=DisclosureSource.TOOL,
            recipient=self.recipient,
        )
        self.assertIs(decision.verdict, DisclosureVerdict.FIXED_FIELDS)
        self.assertIs(decision.mode, DisclosureMode.RESTRICTED)

    def test_recipient_from_provider(self) -> None:
        class _Provider:
            provider = "siliconflow"
            model = "Qwen/Qwen3-8B"
            base_url = "https://api.siliconflow.cn/v1"

        recipient = recipient_from_provider(_Provider())
        self.assertEqual("siliconflow", recipient.provider)
        self.assertEqual("Qwen/Qwen3-8B", recipient.model)
        self.assertEqual("https://api.siliconflow.cn/v1", recipient.endpoint)


class PersistedDisclosureModeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "store.sqlite3"
        self.store = SqliteEventStore(self.path)
        self.runtime = ThreadRuntime(self.store)

    def _terminal_turn(
        self, label: str, *,
        disclosure_mode: DisclosureMode = DisclosureMode.RESTRICTED,
        recipient: DisclosureRecipient | None = None,
    ):
        thread = self.runtime.create_thread("repo")
        queued = self.runtime.create_turn(
            thread.thread_id, label,
            expected_thread_version=thread.version,
            disclosure_mode=disclosure_mode,
            recipient=recipient,
        )
        running = self.runtime.start_turn(queued.turn_id, queued.version)
        self.runtime.complete_turn(
            running.turn_id,
            "done",
            expected_version=running.version,
            run_id=running.current_run_id,
        )
        return thread, running.turn_id

    def _recipient(self, model: str = "Qwen/Qwen3-8B") -> DisclosureRecipient:
        return DisclosureRecipient(
            provider="siliconflow",
            model=model,
            endpoint="https://api.siliconflow.cn/v1",
        )

    def test_turn_created_and_state_record_recipient(self) -> None:
        from koawa_agent_v2.control.event_store import StreamId

        recipient = self._recipient()
        _thread, turn_id = self._terminal_turn(
            "task", disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        created = self.store.read_stream(StreamId("turn", turn_id))[0]
        self.assertEqual("full", created.payload["disclosure_mode"])
        self.assertEqual(
            recipient.to_document(), created.payload["recipient"]
        )
        state = self.runtime.get_turn(turn_id)
        self.assertIs(state.disclosure_mode, DisclosureMode.FULL)
        self.assertEqual(recipient, state.recipient)

    def test_turn_conclusion_persists_producing_mode(self) -> None:
        _thread, turn_id = self._terminal_turn("task")
        full_store = TurnConclusionStore(
            self.store, self.runtime, disclosure_mode=DisclosureMode.FULL,
        )
        conclusion = full_store.build(turn_id)
        self.assertIs(conclusion.disclosure_mode, DisclosureMode.FULL)
        document = conclusion.document()
        self.assertEqual("full", document["disclosure_mode"])
        full_store.persist(conclusion)
        loaded = TurnConclusionStore(self.store, self.runtime).load(turn_id)
        self.assertIs(loaded[-1].disclosure_mode, DisclosureMode.FULL)
        # Legacy document without the field keeps unknown provenance.
        legacy_document = dict(document)
        legacy_document.pop("disclosure_mode")
        legacy = TurnConclusion.from_document(legacy_document)
        self.assertIsNone(legacy.disclosure_mode)

    def test_turn_conclusion_persists_recipient(self) -> None:
        recipient = self._recipient()
        _thread, turn_id = self._terminal_turn("task")
        store = TurnConclusionStore(
            self.store, self.runtime,
            disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        conclusion = store.build(turn_id)
        self.assertEqual(recipient, conclusion.recipient)
        document = conclusion.document()
        self.assertEqual(recipient.to_document(), document["recipient"])
        store.persist(conclusion)
        loaded = TurnConclusionStore(self.store, self.runtime).load(turn_id)
        self.assertEqual(recipient, loaded[-1].recipient)
        legacy_document = dict(document)
        legacy_document.pop("recipient")
        legacy = TurnConclusion.from_document(legacy_document)
        self.assertIsNone(legacy.recipient)

    def test_history_reuse_checks_recipient(self) -> None:
        canary = "recipient-history-canary-1357"
        recipient = self._recipient()
        other = self._recipient("Qwen/Qwen3-5B")
        for current, expected in (
            (other, False),
            (recipient, True),
            (
                DisclosureRecipient(
                    provider=recipient.provider,
                    model=recipient.model,
                    endpoint="https://other.example/v1",
                ),
                True,
            ),
        ):
            with self.subTest(current=current):
                history = SessionHistory(
                    provider="test",
                    disclosure_mode=DisclosureMode.FULL,
                    recipient=current,
                )
                history.append(
                    SessionTurn(
                        user_input=canary,
                        final_text="answer " + canary,
                    ),
                    disclosure_mode=DisclosureMode.FULL,
                    recipient=recipient,
                )
                rendered = "\n".join(
                    getattr(item, "content", "")
                    or getattr(getattr(item, "item", None), "text", "")
                    for item in history.context_items()
                )
                if expected:
                    self.assertIn(canary, rendered)
                else:
                    self.assertNotIn(canary, rendered)
                    self.assertIn("[session-history-withheld]", rendered)

    def test_from_thread_history_checks_recipient(self) -> None:
        canary = "thread-recipient-canary-2468"
        recipient = self._recipient()
        other = self._recipient("Qwen/Qwen3-5B")
        thread, _turn_id = self._terminal_turn(
            canary, disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        mismatched = SessionHistory.from_thread(
            self.store, self.runtime, thread.thread_id,
            provider="test",
            disclosure_mode=DisclosureMode.FULL,
            recipient=other,
        )
        rendered = "\n".join(
            getattr(item, "content", "")
            for item in mismatched.context_items()
        )
        self.assertNotIn(canary, rendered)
        self.assertIn("[session-history-withheld]", rendered)

        same = SessionHistory.from_thread(
            self.store, self.runtime, thread.thread_id,
            provider="test",
            disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        rendered_same = "\n".join(
            getattr(item, "content", "")
            or getattr(getattr(item, "item", None), "text", "")
            for item in same.context_items()
        )
        self.assertIn(canary, rendered_same)

    def test_conclusion_reuse_checks_recipient(self) -> None:
        canary = "recipient-conclusion-canary-8642"
        recipient = self._recipient()
        other = self._recipient("Qwen/Qwen3-5B")
        _thread, turn_id = self._terminal_turn(canary)
        store = TurnConclusionStore(
            self.store, self.runtime,
            disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        conclusion = replace(
            store.build(turn_id), untrusted_summary=canary,
        )
        store.persist(conclusion)

        for current, expected in ((other, False), (recipient, True)):
            with self.subTest(current=current):
                history = SessionHistory(
                    provider="test",
                    limits=SessionHistoryLimits(max_turns=1, max_chars=32_000),
                    conclusions=TurnConclusionStore(self.store, self.runtime),
                    disclosure_mode=DisclosureMode.FULL,
                    recipient=current,
                )
                history.append(SessionTurn(
                    user_input=canary, final_text=None, turn_id=turn_id,
                    status="completed",
                ))
                history.append(SessionTurn(user_input="current", final_text="ok"))
                rendered = "\n".join(
                    getattr(item, "content", "")
                    for item in history.context_items()
                )
                if expected:
                    self.assertIn(canary, rendered)
                else:
                    self.assertNotIn(canary, rendered)
                    self.assertIn("[session-conclusion-withheld]", rendered)

    def test_summary_reuse_checks_recipient(self) -> None:
        recipient = self._recipient()
        other = self._recipient("Qwen/Qwen3-5B")
        for current, expected in ((other, False), (recipient, True)):
            with self.subTest(current=current):
                seen: list[str] = []
                history = SessionHistory(
                    provider="test",
                    limits=SessionHistoryLimits(
                        max_turns=1, max_chars=32_000, compact_min_turns=2,
                    ),
                    summarize=lambda text: (
                        seen.append(text) or "fresh summary"
                    ),
                    disclosure_mode=DisclosureMode.FULL,
                    recipient=current,
                )
                history.preload_summaries([
                    SummaryRecord(
                        "recipient-summary-canary-9753",
                        DisclosureMode.FULL,
                        recipient,
                    ),
                ])
                for index in range(4):
                    history.append(
                        SessionTurn(
                            user_input=f"q{index}", final_text=f"a{index}",
                        ),
                        disclosure_mode=DisclosureMode.FULL,
                        recipient=current,
                    )
                rendered = "\n".join(
                    getattr(item, "content", "")
                    for item in history.context_items()
                )
                if expected:
                    self.assertIn("recipient-summary-canary-9753", rendered)
                else:
                    self.assertNotIn("recipient-summary-canary-9753", rendered)
                    self.assertIn("fresh summary", rendered)

    def test_legacy_summary_without_recipient_withheld_under_restricted(self) -> None:
        seen: list[str] = []
        recipient = self._recipient()
        history = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(
                max_turns=1, max_chars=32_000, compact_min_turns=2,
            ),
            summarize=lambda text: (
                seen.append(text) or "fresh restricted summary"
            ),
            disclosure_mode=DisclosureMode.RESTRICTED,
            recipient=recipient,
        )
        history.preload_summaries([
            SummaryRecord("legacy-summary-no-recipient", DisclosureMode.RESTRICTED),
        ])
        for index in range(4):
            history.append(
                SessionTurn(user_input=f"q{index}", final_text=f"a{index}"),
                disclosure_mode=DisclosureMode.RESTRICTED,
                recipient=recipient,
            )
        rendered = "\n".join(
            getattr(item, "content", "")
            for item in history.context_items()
        )
        self.assertNotIn("legacy-summary-no-recipient", rendered)
        self.assertIn("fresh restricted summary", rendered)

    def test_summary_producing_mode_is_intersection_of_turn_modes(self) -> None:
        recipient = self._recipient()
        history = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(
                max_turns=1, max_chars=32_000, compact_min_turns=2,
            ),
            summarize=lambda _text: "fresh summary",
            disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        for index in range(3):
            history.append(
                SessionTurn(user_input=f"q{index}", final_text=f"a{index}"),
                disclosure_mode=DisclosureMode.RESTRICTED,
                recipient=recipient,
            )
        history.context_items()
        records = history.export_summary_records()
        self.assertTrue(records)
        self.assertIs(records[0].disclosure_mode, DisclosureMode.RESTRICTED)
        self.assertEqual(recipient, records[0].recipient)

        unknown_history = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(
                max_turns=1, max_chars=32_000, compact_min_turns=2,
            ),
            summarize=lambda _text: "legacy-origin summary",
            disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        for index in range(3):
            unknown_history.append(
                SessionTurn(user_input=f"u{index}", final_text=f"b{index}"),
                disclosure_mode=None,
                recipient=recipient,
            )
        unknown_history.context_items()
        unknown_records = unknown_history.export_summary_records()
        self.assertTrue(unknown_records)
        self.assertIs(
            unknown_records[0].disclosure_mode, DisclosureMode.RESTRICTED,
        )

    def test_summary_record_document_round_trip_with_recipient(self) -> None:
        recipient = self._recipient()
        record = SummaryRecord("text", DisclosureMode.FULL, recipient)
        document = record.document()
        self.assertEqual(recipient.to_document(), document["recipient"])
        self.assertEqual(record, SummaryRecord.from_document(document))

    def test_full_origin_conclusion_is_withheld_when_current_mode_restricted(self) -> None:
        canary = "full-origin-conclusion-canary-9012"
        _thread, turn_id = self._terminal_turn(canary)
        full_store = TurnConclusionStore(
            self.store, self.runtime, disclosure_mode=DisclosureMode.FULL,
        )
        conclusion = replace(
            full_store.build(turn_id), untrusted_summary=canary,
        )
        full_store.persist(conclusion)

        restricted = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(max_turns=1, max_chars=32_000),
            conclusions=TurnConclusionStore(self.store, self.runtime),
            disclosure_mode=DisclosureMode.RESTRICTED,
        )
        restricted.append(SessionTurn(
            user_input=canary, final_text=None, turn_id=turn_id,
            status="completed",
        ))
        restricted.append(SessionTurn(user_input="current", final_text="ok"))
        rendered = "\n".join(
            getattr(item, "content", "")
            for item in restricted.context_items()
        )
        self.assertNotIn(canary, rendered)
        self.assertIn("[session-conclusion-withheld]", rendered)

        full = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(max_turns=1, max_chars=32_000),
            conclusions=TurnConclusionStore(self.store, self.runtime),
            disclosure_mode=DisclosureMode.FULL,
        )
        full.append(SessionTurn(
            user_input=canary, final_text=None, turn_id=turn_id,
            status="completed",
        ))
        full.append(SessionTurn(user_input="current", final_text="ok"))
        rendered_full = "\n".join(
            getattr(item, "content", "")
            for item in full.context_items()
        )
        self.assertIn(canary, rendered_full)

    def test_history_turn_from_full_origin_withheld_under_restricted(self) -> None:
        canary = "history-canary-7788"
        history = SessionHistory(
            provider="test", disclosure_mode=DisclosureMode.RESTRICTED,
        )
        history.append(
            SessionTurn(user_input=canary, final_text="answer " + canary),
            disclosure_mode=DisclosureMode.FULL,
        )
        items = history.context_items()
        rendered = "\n".join(
            getattr(item, "content", "") for item in items
        )
        self.assertNotIn(canary, rendered)
        self.assertIn("[session-history-withheld]", rendered)
        self.assertTrue(
            any(
                getattr(item, "input_id", "") == "session:0:withheld"
                for item in items
            )
        )

    def test_unmarked_history_turn_withheld_under_restricted(self) -> None:
        canary = "LEGACY-SECRET"
        history = SessionHistory(
            provider="test", disclosure_mode=DisclosureMode.RESTRICTED,
        )
        history.append(
            SessionTurn(user_input=canary, final_text="answer " + canary)
        )
        rendered = "\n".join(
            getattr(item, "content", "") for item in history.context_items()
        )
        self.assertNotIn(canary, rendered)
        self.assertIn("[session-history-withheld]", rendered)

    def test_unmarked_history_turn_allowed_as_unknown_under_full(self) -> None:
        history = SessionHistory(
            provider="test", disclosure_mode=DisclosureMode.FULL,
        )
        history.append(
            SessionTurn(user_input="legacy text", final_text="legacy answer")
        )
        rendered = chr(10).join(
            getattr(item, "content", "")
            or getattr(getattr(item, "item", None), "text", "")
            for item in history.context_items()
        )
        self.assertIn("legacy text", rendered)
        self.assertIn("legacy answer", rendered)

    def test_unmarked_summary_not_replayed_under_restricted(self) -> None:
        history = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(
                max_turns=1, max_chars=32_000, compact_min_turns=2,
            ),
            summarize=lambda _text: "fresh restricted summary",
            disclosure_mode=DisclosureMode.RESTRICTED,
        )
        history.preload_summaries(["LEGACY-FULL-SUMMARY"])
        for index in range(4):
            history.append(
                SessionTurn(user_input=f"q{index}", final_text=f"a{index}"),
                disclosure_mode=DisclosureMode.RESTRICTED,
            )
        rendered = chr(10).join(
            getattr(item, "content", "") for item in history.context_items()
        )
        self.assertNotIn("LEGACY-FULL-SUMMARY", rendered)
        self.assertIn("fresh restricted summary", rendered)

    def test_unmarked_conclusion_withheld_under_restricted(self) -> None:
        canary = "legacy-conclusion-canary"
        document = {
            "thread_id": str(uuid4()),
            "turn_id": str(uuid4()),
            "run_id": None,
            "turn_status": "failed",
            "run_status": "failed",
            "request_summary": "task",
            "error_codes": [],
            "successful_tools": [],
            "changed_files": [],
            "test_evidence_refs": [],
            "open_obligations": [],
            "uncertainty_codes": [],
            "authoritative_digest": "a" * 64,
            "untrusted_summary": canary,
            "source_heads_digest": "b" * 64,
        }
        conclusion = TurnConclusion.from_document(document)

        class _LegacyConclusions:
            def build(self, _turn_id):
                raise AssertionError("not used")

            def load(self, _turn_id):
                return (conclusion,)

        turn_id = conclusion.turn_id
        history = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(max_turns=1, max_chars=32_000),
            conclusions=_LegacyConclusions(),
            disclosure_mode=DisclosureMode.RESTRICTED,
        )
        history.append(
            SessionTurn(
                user_input="legacy", final_text=None, turn_id=turn_id,
                status="failed",
            ),
            disclosure_mode=DisclosureMode.RESTRICTED,
        )
        history.append(
            SessionTurn(user_input="current", final_text="ok"),
            disclosure_mode=DisclosureMode.RESTRICTED,
        )
        rendered = chr(10).join(
            getattr(item, "content", "") for item in history.context_items()
        )
        self.assertNotIn(canary, rendered)
        self.assertIn("[session-conclusion-withheld]", rendered)

    def test_from_thread_reads_turn_disclosure_mode_for_history_reuse(self) -> None:
        canary = "thread-history-canary-3344"
        thread, turn_id = self._terminal_turn(
            canary, disclosure_mode=DisclosureMode.FULL,
        )
        from koawa_agent_v2.control.event_store import StreamId

        created = self.store.read_stream(StreamId("turn", turn_id))[0]
        self.assertEqual("full", created.payload["disclosure_mode"])
        full_store = TurnConclusionStore(
            self.store, self.runtime, disclosure_mode=DisclosureMode.FULL,
        )
        full_store.persist(full_store.build(turn_id))

        restricted = SessionHistory.from_thread(
            self.store, self.runtime, thread.thread_id,
            provider="test",
            disclosure_mode=DisclosureMode.RESTRICTED,
        )
        rendered = "\n".join(
            getattr(item, "content", "")
            for item in restricted.context_items()
        )
        self.assertNotIn(canary, rendered)
        self.assertIn("[session-history-withheld]", rendered)

        full = SessionHistory.from_thread(
            self.store, self.runtime, thread.thread_id,
            provider="test",
            disclosure_mode=DisclosureMode.FULL,
        )
        rendered_full = "\n".join(
            getattr(item, "content", "") for item in full.context_items()
        )
        self.assertIn(canary, rendered_full)

    def test_compaction_does_not_leak_full_origin_turns(self) -> None:
        canary = "compaction-full-canary-5566"
        seen_transcripts: list[str] = []

        def summarize(text: str) -> str:
            seen_transcripts.append(text)
            return "summary:" + text

        history = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(
                max_turns=1, max_chars=32_000, compact_min_turns=2,
            ),
            summarize=summarize,
            disclosure_mode=DisclosureMode.RESTRICTED,
        )
        for index in range(2):
            history.append(
                SessionTurn(
                    user_input=f"full {index} {canary}",
                    final_text=f"answer {canary}",
                ),
                disclosure_mode=DisclosureMode.FULL,
            )
        history.append(
            SessionTurn(user_input="safe restricted", final_text="ok"),
            disclosure_mode=DisclosureMode.RESTRICTED,
        )
        rendered = "\n".join(
            getattr(item, "content", "") for item in history.context_items()
        )
        self.assertNotIn(canary, rendered)
        self.assertIn("withheld_by_disclosure_mode", rendered)
        self.assertFalse(any(canary in text for text in seen_transcripts))

    def test_full_origin_summary_not_replayed_under_restricted(self) -> None:
        history = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(
                max_turns=1, max_chars=32_000, compact_min_turns=2,
            ),
            summarize=lambda _text: "fresh restricted summary",
            disclosure_mode=DisclosureMode.RESTRICTED,
        )
        history.preload_summaries([
            SummaryRecord("full-origin-secret-summary", DisclosureMode.FULL),
        ])
        for index in range(4):
            history.append(
                SessionTurn(user_input=f"q{index}", final_text=f"a{index}"),
                disclosure_mode=DisclosureMode.RESTRICTED,
            )
        rendered = chr(10).join(
            getattr(item, "content", "") for item in history.context_items()
        )
        self.assertNotIn("full-origin-secret-summary", rendered)
        self.assertIn("fresh restricted summary", rendered)

    def test_restricted_summary_keeps_restricted_mode_under_full(self) -> None:
        history = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(
                max_turns=1, max_chars=32_000, compact_min_turns=2,
            ),
            summarize=lambda _text: "should not be called",
            disclosure_mode=DisclosureMode.FULL,
        )
        history.preload_summaries([
            SummaryRecord("restricted-persisted-summary", DisclosureMode.RESTRICTED),
        ])
        for index in range(4):
            history.append(
                SessionTurn(user_input=f"q{index}", final_text=f"a{index}")
            )
        rendered = "\n".join(
            getattr(item, "content", "")
            for item in history.context_items()
        )
        self.assertIn("restricted-persisted-summary", rendered)
        records = history.export_summary_records()
        self.assertTrue(records)
        self.assertIs(records[0].disclosure_mode, DisclosureMode.RESTRICTED)

    def test_legacy_plain_summary_is_restricted_record(self) -> None:
        history = SessionHistory(
            provider="test",
            limits=SessionHistoryLimits(
                max_turns=1, max_chars=32_000, compact_min_turns=2,
            ),
            summarize=lambda _text: "fresh",
            disclosure_mode=DisclosureMode.FULL,
        )
        history.preload_summaries(["legacy persisted summary"])
        for index in range(4):
            history.append(
                SessionTurn(user_input=f"q{index}", final_text=f"a{index}")
            )
        rendered = "\n".join(
            getattr(item, "content", "")
            for item in history.context_items()
        )
        self.assertIn("legacy persisted summary", rendered)
        self.assertIs(
            history.export_summary_records()[0].disclosure_mode,
            DisclosureMode.RESTRICTED,
        )

    def test_summary_record_document_round_trip(self) -> None:
        record = SummaryRecord("text", DisclosureMode.FULL)
        document = record.document()
        self.assertEqual(
            {"text": "text", "disclosure_mode": "full"}, document
        )
        self.assertEqual(record, SummaryRecord.from_document(document))
        legacy = SummaryRecord.from_document({"text": "legacy"})
        self.assertIsNone(legacy.disclosure_mode)

    def test_result_projection_persists_producing_mode(self) -> None:
        turn_id, thread_id = uuid4(), uuid4()
        projections = ResultProjectionStore(self.store)
        recipient = self._recipient()
        body_ref = {
            "stream": "run-execution",
            "turn_id": str(turn_id),
            "model_turn_id": str(uuid4()),
            "source_content_sha256": "a" * 64,
        }
        projections.publish(
            turn_id=turn_id,
            thread_id=thread_id,
            run_id=uuid4(),
            call_id="full-call",
            source_kind="test",
            diagnostics={"outcome": "passed"},
            body_ref=body_ref,
            disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        looked = lookup_projection(
            self.store, turn_id, "full-call",
            body_ref["model_turn_id"],
        )
        self.assertEqual("published", looked["availability"])
        self.assertEqual(
            "full", looked["projection"]["disclosure_mode"]
        )
        self.assertEqual(
            recipient.to_document(), looked["projection"]["recipient"]
        )
        self.assertEqual(
            "full",
            build_published_payload(
                source_kind="test",
                call_id="c1",
                diagnostics={},
                body_ref=body_ref,
                disclosure_mode=DisclosureMode.FULL,
            )["disclosure_mode"],
        )
        fact = {
            "turn_id": str(turn_id),
            "model_turn_id": body_ref["model_turn_id"],
            "call_id": "fact-call",
            "receipt": {"outcome": "passed"},
            "source_content_sha256": "b" * 64,
        }
        self.assertEqual(
            "restricted",
            build_test_fact_payload(fact)["disclosure_mode"],
        )
        self.assertEqual(
            "full",
            build_test_fact_payload(
                fact, disclosure_mode=DisclosureMode.FULL,
            )["disclosure_mode"],
        )
        self.assertEqual(
            recipient.to_document(),
            build_test_fact_payload(
                fact,
                disclosure_mode=DisclosureMode.FULL,
                recipient=recipient,
            )["recipient"],
        )
        publish_test_fact(
            self.store,
            turn_id=turn_id,
            thread_id=thread_id,
            run_id=uuid4(),
            fact=fact,
            disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        looked_fact = lookup_projection(
            self.store, turn_id, "fact-call",
            body_ref["model_turn_id"],
        )
        self.assertEqual(
            "full", looked_fact["projection"]["disclosure_mode"]
        )
        self.assertEqual(
            recipient.to_document(), looked_fact["projection"]["recipient"]
        )


if __name__ == "__main__":
    unittest.main()
