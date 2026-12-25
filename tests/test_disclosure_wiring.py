"""Issue #55 rework: production wiring of disclosure mode and recipient.

These tests drive the real assembly paths so deleting a disclosure_mode or
recipient argument from app_turns / assembly / cli / app_projections breaks
them:

- TurnCommands.run records the configured mode and recipient on turn.created;
- the assembled in-loop projection publisher and terminal ProjectionCommands
  persist the configured mode and recipient;
- the interactive CLI summary marker writes and replays the mode/recipient;
- full-configuration child turns and unified turns record full, not restricted.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest import mock
from uuid import UUID

from koawa_agent_v2.control.event_store import EventStoreError, StreamId
from koawa_agent_v2.disclosure import DisclosureMode, recipient_from_provider
from koawa_agent_v2.model.protocol import (
    AssistantTextItem,
    FinishReason,
    ItemCompleted,
    ItemStarted,
    ModelRequest,
    ModelStreamEvent,
    ModelTurn,
    OutputKind,
    StreamHeader,
    TurnCompleted,
    TurnStarted,
)
from koawa_agent_v2.retrieval.projection import (
    PROJECTION_PUBLISHED_EVENT,
    ResultProjectionStore,
)
from koawa_agent_v2.runtime.app import AppRuntime
from koawa_agent_v2.runtime.config import (
    PolicyConfig,
    ProviderConfig,
    RepositoryTrustMode,
    RuntimeConfig,
    SandboxConfig,
    SandboxRunner,
    TestProfileConfig,
    load_runtime_config,
)
from koawa_agent_v2.runtime.turn_conclusion import TurnConclusionStore


def _git(root: Path, *arguments: str) -> None:
    executable = shutil.which("git")
    if executable is None:
        raise unittest.SkipTest("git is not installed")
    subprocess.run(
        (executable, "-C", str(root), *arguments),
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
    )


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "wire@example.invalid")
    _git(root, "config", "user.name", "Wire Fixture")
    _git(root, "config", "core.fsmonitor", "false")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "core.filemode", "false")
    _git(root, "add", "--all")
    _git(root, "commit", "-qm", "fixture baseline")
    return root


def _config(
    repo: Path,
    *,
    disclosure_mode: DisclosureMode = DisclosureMode.FULL,
    db_name: str = "wire.sqlite3",
    **overrides,
) -> RuntimeConfig:
    values = {
        "repo": repo,
        "db": repo.parent / db_name,
        "provider": ProviderConfig(
            base_url="http://127.0.0.1:1/v1",
            api_key_env="WIRE_TEST_KEY",
            model="wire-model",
        ),
        "sandbox": SandboxConfig(
            runner=SandboxRunner.HOST,
            host_trust=RepositoryTrustMode.BUILTIN_FIXTURE,
        ),
        "test_profiles": (
            TestProfileConfig(
                "unit",
                (str(Path(sys.executable).resolve()), "-B", "-m", "unittest"),
                timeout_seconds=30,
                profile_version="v1",
            ),
        ),
        "policy": PolicyConfig(),
        "system_prompt": "Wire fixture.",
    }
    values.update(overrides)
    return RuntimeConfig(disclosure_mode=disclosure_mode, **values)


def _header(request: ModelRequest, response_id: str, sequence: int) -> StreamHeader:
    return StreamHeader(
        request.model_turn_id,
        request.provider,
        response_id,
        sequence,
        sequence,
    )


def _text_stream(request: ModelRequest, text: str) -> tuple[ModelStreamEvent, ...]:
    item = AssistantTextItem(0, "wire-text", text)
    turn = ModelTurn(
        request.model_turn_id,
        request.provider,
        request.model,
        "wire-1",
        (item,),
        FinishReason.STOP,
    )
    return (
        TurnStarted(_header(request, "wire-1", 0), request.model),
        ItemStarted(
            _header(request, "wire-1", 1), 0, item.item_id,
            OutputKind.ASSISTANT_TEXT,
        ),
        ItemCompleted(_header(request, "wire-1", 2), item),
        TurnCompleted(_header(request, "wire-1", 3), turn),
    )


class _TextModel:
    """One assistant text answer per request; also usable as a summarizer."""

    _endpoint = "wire-fixture"

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    def stream(self, request: ModelRequest) -> tuple[ModelStreamEvent, ...]:
        self.requests.append(request)
        return _text_stream(request, "wire-answer")


def _request_text(request: ModelRequest) -> str:
    parts: list[str] = []
    for item in request.input_items:
        content = getattr(item, "content", None)
        if isinstance(content, str):
            parts.append(content)
        inner = getattr(item, "item", None)
        text = getattr(inner, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


def _turn_created_events(store) -> list:
    return [
        event
        for event in store.read_all(after_position=0, limit=5_000)
        if event.event_type == "turn.created.v1"
    ]


class DisclosureWiringTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="koawa-wire-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)

    def _expected_recipient(self, config: RuntimeConfig) -> dict:
        return recipient_from_provider(config.provider).to_document()

    def test_turn_commands_run_records_configured_mode_and_recipient(self) -> None:
        repo = _init_repo(self.base / "run-repo")
        config = _config(repo, disclosure_mode=DisclosureMode.FULL)
        app = AppRuntime(config, model_client=_TextModel())
        try:
            app.run("wire task")
            created = _turn_created_events(app.assembled.store)
        finally:
            app.close()
        self.assertEqual(1, len(created))
        payload = dict(created[0].payload)
        self.assertEqual("full", payload["disclosure_mode"])
        self.assertEqual(
            self._expected_recipient(config), payload["recipient"]
        )

    def test_full_configuration_child_turn_records_full(self) -> None:
        from tests.test_lane_f_wiring import (
            _DelegatingModel,
            _config as lane_config,
            _init_repo as lane_init_repo,
        )

        repo = self.base / "delegation-repo"
        repo.mkdir()
        lane_init_repo(repo)
        config = replace(
            lane_config(repo, max_in_flight_turns=1),
            disclosure_mode=DisclosureMode.FULL,
            disclosure_mode_explicit=True,
        )
        app = AppRuntime(config, model_client=_DelegatingModel())
        try:
            app.run("delegate the reading")
            created = _turn_created_events(app.assembled.store)
        finally:
            app.close()
        # Parent and child turns both inherit the full configuration; before
        # the fix the scheduler-created child defaulted to restricted.
        self.assertGreaterEqual(len(created), 2)
        for event in created:
            payload = dict(event.payload)
            self.assertEqual("full", payload["disclosure_mode"])
            self.assertEqual(
                self._expected_recipient(config), payload["recipient"]
            )

    def test_unified_runtime_records_configured_mode_and_recipient(self) -> None:
        from koawa_agent_v2.disclosure import DisclosureRecipient
        from koawa_agent_v2.runtime.unified import UnifiedAgentRuntime

        repo = _init_repo(self.base / "unified-repo")
        recipient = DisclosureRecipient(
            provider="siliconflow",
            model="unified-model",
            endpoint="http://127.0.0.1:1/v1",
        )
        runtime = UnifiedAgentRuntime(
            db=self.base / "unified.sqlite3",
            repo=repo,
            disclosure_mode=DisclosureMode.FULL,
            recipient=recipient,
        )
        result = runtime.execute("wire goal")
        created = _turn_created_events(runtime.store)
        matching = [
            event
            for event in created
            if event.payload["turn_id"] == str(result.turn_id)
        ]
        self.assertEqual(1, len(matching))
        payload = dict(matching[0].payload)
        self.assertEqual("full", payload["disclosure_mode"])
        self.assertEqual(recipient.to_document(), payload["recipient"])

    def test_doctor_reports_missing_disclosure_mode_hint(self) -> None:
        repo = _init_repo(self.base / "doctor-repo")
        document = {
            "repo": "doctor-repo",
            "db": "doctor.sqlite3",
            "provider": {
                "base_url": "http://127.0.0.1:1/v1",
                "api_key_env": "WIRE_TEST_KEY",
                "model": "wire-model",
            },
            "sandbox": {
                "runner": "host",
                "host_trust": "builtin_fixture",
            },
            "test_profiles": [
                {
                    "profile_id": "unit",
                    "argv": [str(Path(sys.executable).resolve()), "-B"],
                }
            ],
            "policy": {},
        }
        config_path = self.base / "doctor.json"
        config_path.write_text(json.dumps(document), encoding="utf-8")
        config = load_runtime_config(config_path)
        app = AppRuntime(config)
        try:
            outcome = app.doctor()
        finally:
            app.close()
        self.assertEqual(
            "未设置,按 full",
            outcome.payload["disclosure_mode"]["value"],
        )
        self.assertIn("未设置,按 full", outcome.to_json())

        document["disclosure_mode"] = "full"
        config_path.write_text(json.dumps(document), encoding="utf-8")
        config = load_runtime_config(config_path)
        app = AppRuntime(config)
        try:
            explicit = app.doctor()
        finally:
            app.close()
        self.assertNotIn("disclosure_mode", explicit.payload)

    def test_assembled_publisher_and_conclusion_record_mode_and_recipient(self) -> None:
        from tests.test_runtime_assembly import _RepairModel
        from tests.test_wp_d_projection import (
            _assembly_config,
            _fixture_repo,
        )

        root = _fixture_repo(self.base)
        config = replace(
            _assembly_config(self.base, root),
            disclosure_mode=DisclosureMode.FULL,
            disclosure_mode_explicit=True,
        )
        app = AppRuntime(config, model_client=_RepairModel())
        try:
            outcome = app.run("make tests pass")
            turn_id = UUID(outcome.payload["turn_id"])
            events = app.assembled.store.read_stream(
                StreamId("result-projection", turn_id),
                after_version=-1,
                limit=100,
            )
            conclusions = TurnConclusionStore(
                app.assembled.store, app.assembled.runtime,
            ).load(turn_id)
        finally:
            app.close()
        self.assertTrue(outcome.ok, outcome.payload)
        published = [
            event for event in events
            if event.event_type == PROJECTION_PUBLISHED_EVENT
        ]
        self.assertTrue(published)
        for event in published:
            payload = dict(event.payload)
            self.assertEqual("full", payload["disclosure_mode"])
            self.assertEqual(
                self._expected_recipient(config), payload["recipient"]
            )
        self.assertTrue(conclusions)
        document = conclusions[-1].document()
        self.assertEqual("full", document["disclosure_mode"])
        self.assertEqual(
            self._expected_recipient(config), document["recipient"]
        )

    def test_projection_commands_terminal_publish_records_mode_and_recipient(
        self,
    ) -> None:
        from tests.test_runtime_assembly import _RepairModel
        from tests.test_wp_d_projection import (
            _assembly_config,
            _fixture_repo,
        )

        root = _fixture_repo(self.base)
        config = replace(
            _assembly_config(self.base, root),
            disclosure_mode=DisclosureMode.FULL,
            disclosure_mode_explicit=True,
        )
        app = AppRuntime(config, model_client=_RepairModel())
        try:
            real_publish = ResultProjectionStore.publish

            def flaky_publish(self, *, call_id, **kwargs):
                if call_id == "test-before":
                    raise EventStoreError("injected publication failure")
                return real_publish(self, call_id=call_id, **kwargs)

            with mock.patch.object(
                ResultProjectionStore, "publish", flaky_publish,
            ):
                outcome = app.run("make tests pass")
            turn_id = UUID(outcome.payload["turn_id"])
            turn = app.assembled.runtime.get_turn(turn_id)
            recovered = app._publish_result_projections(turn)
            events = app.assembled.store.read_stream(
                StreamId("result-projection", turn_id),
                after_version=-1,
                limit=100,
            )
        finally:
            app.close()
        self.assertTrue(outcome.ok, outcome.payload)
        self.assertEqual(2, recovered["published"], recovered)
        published = [
            event for event in events
            if event.event_type == PROJECTION_PUBLISHED_EVENT
        ]
        self.assertEqual(
            {"test-before", "test-after"},
            {event.payload["call_id"] for event in published},
        )
        for event in published:
            payload = dict(event.payload)
            self.assertEqual("full", payload["disclosure_mode"])
            self.assertEqual(
                self._expected_recipient(config), payload["recipient"]
            )

    def _terminal_turn(self, runtime, thread_id, text, *, mode, recipient) -> None:
        thread = runtime.get_thread(thread_id)
        queued = runtime.create_turn(
            thread_id,
            text,
            expected_thread_version=thread.version,
            disclosure_mode=mode,
            recipient=recipient,
        )
        running = runtime.start_turn(queued.turn_id, queued.version)
        runtime.complete_turn(
            running.turn_id,
            "old answer",
            expected_version=running.version,
            run_id=running.current_run_id,
        )

    def test_cli_summary_marker_writes_mode_and_recipient(self) -> None:
        from koawa_agent_v2.runtime.cli import _ThinkingDisplay, _interactive_main

        repo = _init_repo(self.base / "cli-write-repo")
        config = _config(
            repo,
            disclosure_mode=DisclosureMode.RESTRICTED,
            history_max_turns=1,
            compact_min_turns=1,
        )
        recipient = recipient_from_provider(config.provider)
        app = AppRuntime(config, model_client=_TextModel())
        output = StringIO()
        try:
            with mock.patch(
                "builtins.input", side_effect=["first", "second", "/exit"],
            ), redirect_stdout(output):
                exit_code = _interactive_main(
                    app, thinking=_ThinkingDisplay(),
                )
            marker = Path(str(config.db) + ".session.json")
            document = json.loads(marker.read_text(encoding="utf-8"))
        finally:
            app.close()
        self.assertEqual(0, exit_code)
        self.assertEqual(["wire-answer"], document["summaries"])
        self.assertEqual(["restricted"], document["summary_disclosure_modes"])
        self.assertEqual(
            [recipient.to_document()], document["summary_recipients"]
        )

    def _interactive_with_marker(
        self,
        repo: Path,
        *,
        mode: DisclosureMode,
        summary_text: str,
        summary_mode: str,
        summary_recipient,
        db_name: str,
    ):
        from koawa_agent_v2.runtime.cli import _ThinkingDisplay, _interactive_main

        config = _config(
            repo,
            disclosure_mode=mode,
            db_name=db_name,
            history_max_turns=1,
            compact_min_turns=1,
        )
        recipient = recipient_from_provider(config.provider)
        model = _TextModel()
        app = AppRuntime(config, model_client=model)
        try:
            runtime = app.assembled.runtime
            thread = runtime.create_thread("cli")
            for index in range(2):
                self._terminal_turn(
                    runtime,
                    thread.thread_id,
                    f"old-{index}",
                    mode=mode,
                    recipient=recipient,
                )
            marker = Path(str(config.db) + ".session.json")
            marker.write_text(
                json.dumps(
                    {
                        "thread_id": str(thread.thread_id),
                        "summaries": [summary_text],
                        "summary_disclosure_modes": [summary_mode],
                        "summary_recipients": [summary_recipient],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            output = StringIO()
            with mock.patch(
                "builtins.input", side_effect=["first", "/exit"],
            ), redirect_stdout(output):
                exit_code = _interactive_main(
                    app, thinking=_ThinkingDisplay(),
                )
            text = "\n".join(_request_text(request) for request in model.requests)
            return exit_code, text
        finally:
            app.close()

    def test_cli_initial_history_uses_configured_mode(self) -> None:
        from koawa_agent_v2.runtime.cli import _ThinkingDisplay, _interactive_main
        from uuid import uuid4

        repo = _init_repo(self.base / "cli-init-repo")
        config = _config(
            repo,
            disclosure_mode=DisclosureMode.RESTRICTED,
            db_name="cli-init.sqlite3",
            history_max_turns=1,
            compact_min_turns=1,
        )
        recipient = recipient_from_provider(config.provider)
        canary = "INITIAL-FULL-ORIGIN-CANARY"
        marker = Path(str(config.db) + ".session.json")
        marker.write_text(
            json.dumps(
                {
                    "thread_id": str(uuid4()),
                    "summaries": [canary],
                    "summary_disclosure_modes": ["full"],
                    "summary_recipients": [recipient.to_document()],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        app = AppRuntime(config, model_client=_TextModel())
        output = StringIO()
        try:
            with mock.patch(
                "builtins.input", side_effect=["one", "two", "/exit"],
            ), redirect_stdout(output):
                exit_code = _interactive_main(
                    app, thinking=_ThinkingDisplay(),
                )
            document = json.loads(marker.read_text(encoding="utf-8"))
        finally:
            app.close()
        self.assertEqual(0, exit_code)
        self.assertNotIn(canary, document["summaries"])
        self.assertEqual(["restricted"], document["summary_disclosure_modes"])

    def test_cli_reads_summary_marker_mode_and_blocks_full_origin(self) -> None:
        repo = _init_repo(self.base / "cli-read-repo")
        config = _config(repo, disclosure_mode=DisclosureMode.RESTRICTED)
        recipient = recipient_from_provider(config.provider)
        canary = "MARKER-FULL-ORIGIN-CANARY"
        exit_code, requests_text = self._interactive_with_marker(
            repo,
            mode=DisclosureMode.RESTRICTED,
            summary_text=canary,
            summary_mode="full",
            summary_recipient=recipient.to_document(),
            db_name="cli-read.sqlite3",
        )
        self.assertEqual(0, exit_code)
        self.assertNotIn(canary, requests_text)

    def test_cli_reads_summary_marker_mode_and_keeps_same_recipient(self) -> None:
        repo = _init_repo(self.base / "cli-same-repo")
        config = _config(repo, disclosure_mode=DisclosureMode.RESTRICTED)
        recipient = recipient_from_provider(config.provider)
        canary = "MARKER-SAME-RECIPIENT-CANARY"
        exit_code, requests_text = self._interactive_with_marker(
            repo,
            mode=DisclosureMode.RESTRICTED,
            summary_text=canary,
            summary_mode="restricted",
            summary_recipient=recipient.to_document(),
            db_name="cli-same.sqlite3",
        )
        self.assertEqual(0, exit_code)
        self.assertIn(canary, requests_text)


class DisclosureWiringReworkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="koawa-wire-r2-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)

    def _expected_recipient(self, config: RuntimeConfig) -> dict:
        return recipient_from_provider(config.provider).to_document()

    def test_restricted_configuration_child_turn_records_restricted(self) -> None:
        from tests.test_lane_f_wiring import (
            _DelegatingModel,
            _config as lane_config,
            _init_repo as lane_init_repo,
        )

        repo = self.base / "delegation-restricted-repo"
        repo.mkdir()
        lane_init_repo(repo)
        config = replace(
            lane_config(repo, max_in_flight_turns=1),
            disclosure_mode=DisclosureMode.RESTRICTED,
            disclosure_mode_explicit=True,
        )
        app = AppRuntime(config, model_client=_DelegatingModel())
        try:
            app.run("delegate the reading")
            created = _turn_created_events(app.assembled.store)
        finally:
            app.close()
        self.assertGreaterEqual(len(created), 2)
        for event in created:
            payload = dict(event.payload)
            self.assertEqual("restricted", payload["disclosure_mode"])
            self.assertEqual(
                self._expected_recipient(config), payload["recipient"]
            )

    def test_recipient_endpoint_strips_userinfo_query_fragment(self) -> None:
        raw_base_url = (
            "https://user:secretpw@api.example.test:8443/v1"
            "?api_key=QUERYCANARY#fragment"
        )
        config = _config(
            _init_repo(self.base / "endpoint-repo"),
            provider=ProviderConfig(
                base_url=raw_base_url,
                api_key_env="WIRE_TEST_KEY",
                model="wire-model",
            ),
        )
        sanitized = "https://api.example.test:8443/v1"
        recipient = recipient_from_provider(config.provider)
        self.assertEqual(sanitized, recipient.endpoint)
        self.assertEqual(sanitized, config.disclosure_recipient.endpoint)
        app = AppRuntime(config, model_client=_TextModel())
        try:
            app.run("wire task")
            created = _turn_created_events(app.assembled.store)
        finally:
            app.close()
        self.assertEqual(1, len(created))
        payload = dict(created[0].payload)
        recorded = dict(payload["recipient"])
        self.assertEqual(sanitized, recorded["endpoint"])
        rendered = json.dumps(payload, ensure_ascii=False, default=dict)
        for forbidden in ("secretpw", "QUERYCANARY", "fragment", "?"):
            self.assertNotIn(forbidden, rendered)

    def test_legacy_projection_without_recipient_replays_as_published(
        self,
    ) -> None:
        import hashlib
        from datetime import datetime, timezone
        from uuid import NAMESPACE_URL, uuid4, uuid5

        from koawa_agent_v2.control.durable_json import canonical_json_bytes_v1
        from koawa_agent_v2.control.event_store import (
            EventMetadata,
            IdempotencyConflict,
            NewEvent,
            StreamWrite,
        )
        from koawa_agent_v2.control.sqlite_store import SqliteEventStore
        from koawa_agent_v2.disclosure import DisclosureRecipient
        from koawa_agent_v2.retrieval.projection import (
            build_published_payload,
        )

        with tempfile.TemporaryDirectory(prefix="koawa-wire-legacy-") as raw:
            store = SqliteEventStore(Path(raw) / "legacy.sqlite3")
            turn_id, thread_id, run_id = uuid4(), uuid4(), uuid4()
            body_ref = {
                "stream": "run-execution",
                "turn_id": str(turn_id),
                "model_turn_id": "00000000-0000-5000-9000-000000000001",
                "source_content_sha256": "0" * 64,
            }
            diagnostics = {"exit_code": 0, "outcome": "passed"}
            legacy_payload = build_published_payload(
                source_kind="test",
                call_id="legacy-call",
                diagnostics=diagnostics,
                body_ref=body_ref,
            )
            legacy_payload.pop("disclosure_mode")
            identity = (
                f"{turn_id}:{body_ref['model_turn_id']}:"
                f"legacy-call:{body_ref['source_content_sha256']}"
            )
            command = uuid5(NAMESPACE_URL, f"result-projection:{identity}")
            legacy_fingerprint = hashlib.sha256(
                canonical_json_bytes_v1(legacy_payload, path="projection")
            ).hexdigest()
            legacy_event = NewEvent(
                uuid5(command, "event"),
                PROJECTION_PUBLISHED_EVENT,
                1,
                datetime.now(timezone.utc),
                legacy_payload,
                EventMetadata(
                    command,
                    turn_id,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    run_id=run_id,
                    actor="runtime",
                ),
            )
            store.append_batch(
                (
                    StreamWrite(
                        StreamId("result-projection", turn_id),
                        -1,
                        (legacy_event,),
                    ),
                ),
                idempotency_key=command,
                request_fingerprint=legacy_fingerprint,
            )

            projections = ResultProjectionStore(store)
            replayed = projections.publish(
                turn_id=turn_id,
                thread_id=thread_id,
                run_id=run_id,
                call_id="legacy-call",
                source_kind="test",
                diagnostics=diagnostics,
                body_ref=body_ref,
                disclosure_mode=DisclosureMode.FULL,
                recipient=DisclosureRecipient("provider", "model"),
            )
            self.assertEqual(legacy_fingerprint, replayed)
            events = store.read_stream(
                StreamId("result-projection", turn_id),
                after_version=-1,
                limit=100,
            )
            self.assertEqual(1, len(events))
            self.assertNotIn("recipient", dict(events[0].payload))

            with self.assertRaises(IdempotencyConflict):
                projections.publish(
                    turn_id=turn_id,
                    thread_id=thread_id,
                    run_id=run_id,
                    call_id="legacy-call",
                    source_kind="test",
                    diagnostics={"exit_code": 9, "outcome": "failed"},
                    body_ref=body_ref,
                )

    def test_unified_runtime_restricted_child_turn_records_restricted(
        self,
    ) -> None:
        from koawa_agent_v2.disclosure import DisclosureRecipient
        from koawa_agent_v2.runtime.unified import UnifiedAgentRuntime

        repo = _init_repo(self.base / "unified-restricted-repo")
        recipient = DisclosureRecipient(
            provider="siliconflow",
            model="unified-model",
            endpoint="http://127.0.0.1:1/v1",
        )
        runtime = UnifiedAgentRuntime(
            db=self.base / "unified-restricted.sqlite3",
            repo=repo,
            disclosure_mode=DisclosureMode.RESTRICTED,
            recipient=recipient,
        )
        result = runtime.execute("wire goal")
        created = _turn_created_events(runtime.store)
        self.assertGreaterEqual(len(created), 2)
        child = [
            event
            for event in created
            if str(event.payload["thread_id"]) != str(result.thread_id)
        ]
        self.assertEqual(1, len(child))
        payload = dict(child[0].payload)
        self.assertEqual("restricted", payload["disclosure_mode"])
        self.assertEqual(recipient.to_document(), payload["recipient"])


if __name__ == "__main__":
    unittest.main()
