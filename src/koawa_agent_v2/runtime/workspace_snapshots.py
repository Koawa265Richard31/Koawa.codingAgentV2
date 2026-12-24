"""会话级工作区快照(#47):含父级未提交改动的可引用起点。

默认的编码子回合从派单那一刻父级工作目录拍副本;父级也可以先把当前目录
(含未提交改动)捕获成本会话的快照,再在派单时引用它。快照内容用
:func:`open_child_workspace` 的同一套列举/复制/清单机制落地,不另起一套
文件快照格式。

快照属于捕获它的会话(线程);引用解析分三种不可用情形:不存在/已回收/
不属于本会话。捕获与回收是状态变更,各写成一条带类型的事件(按会话线程
一条流,带精确的期望流版本);生命周期状态(active/reclaimed)由事件流派生,
磁盘上的 ``<id>.json`` 只保留不可变的身份与属主信息。回收只删快照目录,
保留元数据身份,以便后续引用得到明确的"已回收"错误。快照根目录由装配层
放在会话账本同目录,``close()`` 不删,重启后新 store 从事件与磁盘身份重新
加载。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from ..agents.graph import TERMINAL_AGENT_STATES, AgentError, AgentGraph
from ..control.event_store import EventMetadata, NewEvent, StreamId, StreamWrite
from .child_workspace import (
    DEFAULT_MAX_SNAPSHOT_BYTES,
    DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
    DEFAULT_MAX_SNAPSHOT_FILES,
    ChildWorkspace,
    open_child_workspace,
)

_SNAPSHOT_ID = re.compile(r"[0-9a-f]{32}\Z")
_OWNER = re.compile(r"[0-9A-Za-z][0-9A-Za-z_.-]{0,127}\Z")
_DEFAULT_MAX_PER_SESSION = 16

#: 会话快照事件流类别与生命周期事件名。
_SNAPSHOT_STREAM_CATEGORY = "workspace-snapshot"
_CAPTURED_EVENT = "workspace.snapshot.captured.v1"
_RECLAIMED_EVENT = "workspace.snapshot.reclaimed.v1"


@dataclass(frozen=True, slots=True)
class SnapshotRecord:
    snapshot_id: str
    owner: str
    state: str
    manifest_digest: str


class WorkspaceSnapshotStore:
    """快照文件目录 + 不可变身份元数据 + 事件流派生的生命周期状态。

    捕获与回收各追加一条事件到属主会话的快照事件流(``expected_version``
    取当时流头,精确匹配);``active``/``reclaimed`` 只在重放事件流时决定,
    磁盘元数据不承载可变状态。
    """

    def __init__(
        self,
        root,
        *,
        event_store,
        max_per_session: int = _DEFAULT_MAX_PER_SESSION,
    ) -> None:
        if root is None:
            raise ValueError("root must be a path")
        for method in ("read_stream", "read_all", "append_batch"):
            if not callable(getattr(event_store, method, None)):
                raise TypeError("event_store must implement the EventStore boundary")
        if (
            not isinstance(max_per_session, int)
            or isinstance(max_per_session, bool)
            or max_per_session < 1
        ):
            raise ValueError("max_per_session must be a positive integer")
        self._root = Path(root)
        self._event_store = event_store
        self._max_per_session = max_per_session
        self._lock = threading.RLock()
        self._closed = False

    @property
    def root(self) -> Path:
        return self._root

    def _ensure_root(self) -> Path:
        if self._closed:
            raise AgentError("delegation_start_unavailable")
        self._root.mkdir(parents=True, exist_ok=True)
        return self._root

    def _meta_path(self, snapshot_id: str) -> Path:
        return self._root / f"{snapshot_id}.json"

    @staticmethod
    def _validate_id(snapshot_id: object) -> str:
        if not isinstance(snapshot_id, str) or _SNAPSHOT_ID.fullmatch(snapshot_id) is None:
            raise AgentError("delegation_start_invalid")
        return snapshot_id

    @staticmethod
    def _validate_owner(owner: object) -> str:
        if not isinstance(owner, str) or _OWNER.fullmatch(owner) is None:
            raise TypeError("owner must be a non-empty stable identifier")
        return owner

    @staticmethod
    def _owner_stream(owner: str) -> StreamId:
        try:
            aggregate_id = UUID(owner)
        except ValueError:
            aggregate_id = uuid5(
                NAMESPACE_URL, "koawa-v2:workspace-snapshot:" + owner,
            )
        return StreamId(_SNAPSHOT_STREAM_CATEGORY, aggregate_id)

    def _now(self) -> datetime:
        clock = getattr(self._event_store, "database_time", None)
        value = clock() if callable(clock) else datetime.now(timezone.utc)
        if value.tzinfo is None or value.utcoffset() is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _owner_events(self, owner: str) -> tuple:
        stream = self._owner_stream(owner)
        values = []
        cursor = -1
        while True:
            page = self._event_store.read_stream(
                stream, after_version=cursor, limit=500,
            )
            values.extend(page)
            if page:
                cursor = page[-1].stream_version
            if len(page) < 500:
                return tuple(values)

    def _stream_head(self, owner: str) -> int:
        events = self._owner_events(owner)
        return events[-1].stream_version if events else -1

    def _append(
        self,
        owner: str,
        event_type: str,
        payload: dict,
        *,
        expected_version: int,
    ) -> None:
        command_id = uuid4()
        try:
            thread_id: UUID | None = UUID(owner)
        except ValueError:
            thread_id = None
        try:
            event = NewEvent(
                event_id=uuid4(),
                event_type=event_type,
                schema_version=int(event_type.rsplit(".v", 1)[1]),
                occurred_at=self._now(),
                payload=payload,
                metadata=EventMetadata(
                    command_id=command_id,
                    correlation_id=uuid5(command_id, "correlation"),
                    thread_id=thread_id,
                    actor="workspace-snapshot",
                ),
            )
            self._event_store.append_batch(
                (
                    StreamWrite(
                        self._owner_stream(owner), expected_version, (event,),
                    ),
                ),
                idempotency_key=command_id,
            )
        except AgentError:
            raise
        except Exception:
            raise AgentError("delegation_start_unavailable") from None

    def _write_meta(self, snapshot_id: str, owner: str) -> None:
        root = self._ensure_root()
        target = self._meta_path(snapshot_id)
        document = {
            "schema_version": 1,
            "snapshot_id": snapshot_id,
            "owner": owner,
        }
        temporary = root / f".{snapshot_id}.json.tmp"
        try:
            temporary.write_text(
                json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            temporary.replace(target)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise AgentError("delegation_start_unavailable") from None

    def _read_meta(self, snapshot_id: str) -> tuple[str, str] | None:
        """读不可变身份元数据;返回 ``(snapshot_id, owner)``,坏文件返回 None。"""

        path = self._meta_path(snapshot_id)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            document = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(document, dict) or document.get("schema_version") != 1:
            return None
        if document.get("snapshot_id") != snapshot_id:
            return None
        owner = document.get("owner")
        if not isinstance(owner, str) or _OWNER.fullmatch(owner) is None:
            return None
        return snapshot_id, owner

    def _records(self, owner: str) -> dict[str, SnapshotRecord]:
        """从属主事件流重放出快照记录(status 顺序即捕获顺序)。"""

        records: dict[str, SnapshotRecord] = {}
        for event in self._owner_events(owner):
            payload = event.payload
            snapshot_id = payload.get("snapshot_id")
            if not isinstance(snapshot_id, str) or _SNAPSHOT_ID.fullmatch(snapshot_id) is None:
                raise AgentError("delegation_start_unavailable")
            if payload.get("owner") != owner:
                raise AgentError("delegation_start_unavailable")
            if event.event_type == _CAPTURED_EVENT:
                digest = payload.get("manifest_digest")
                if not isinstance(digest, str) or not digest:
                    raise AgentError("delegation_start_unavailable")
                records[snapshot_id] = SnapshotRecord(
                    snapshot_id, owner, "active", digest,
                )
            elif event.event_type == _RECLAIMED_EVENT:
                previous = records.get(snapshot_id)
                if previous is not None:
                    records[snapshot_id] = replace(previous, state="reclaimed")
            else:
                raise AgentError("delegation_start_unavailable")
        return records

    @staticmethod
    def _manifest_digest(manifest: dict[str, str]) -> str:
        return hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _is_referenced(self, snapshot_id: str) -> bool:
        """是否仍被未终态子 Agent 的持久起点引用。"""

        graph = AgentGraph(self._event_store)
        cursor = 0
        while True:
            page = self._event_store.read_all(after_position=cursor, limit=500)
            for event in page:
                if event.event_type != "agent.spawned.v2":
                    continue
                start = event.payload.get("workspace_start")
                if (
                    not isinstance(start, Mapping)
                    or start.get("kind") != "snapshot"
                    or start.get("ref") != snapshot_id
                ):
                    continue
                raw_agent = event.payload.get("agent_id")
                try:
                    agent_id = UUID(raw_agent)
                except (TypeError, ValueError):
                    return True
                record = graph.load(agent_id)
                # 找不到记录的引用按仍被引用处理(失败闭合),宁可不回收。
                if record is None or record.state not in TERMINAL_AGENT_STATES:
                    return True
            if page:
                cursor = page[-1].global_position
            if len(page) < 500:
                return False

    def capture(
        self,
        source_root,
        *,
        owner: str,
        max_files: int = DEFAULT_MAX_SNAPSHOT_FILES,
        max_total_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
        max_file_bytes: int = DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
    ) -> SnapshotRecord:
        """把父级当前目录(含未提交改动)拍成快照并返回记录。"""

        owner = self._validate_owner(owner)
        with self._lock:
            if self._closed:
                raise AgentError("delegation_start_unavailable")
            _ = self._ensure_root()
            active = [
                record
                for record in self._records(owner).values()
                if record.state == "active"
            ]
            if len(active) >= self._max_per_session:
                needed = len(active) + 1 - self._max_per_session
                candidates = [
                    record
                    for record in active
                    if not self._is_referenced(record.snapshot_id)
                ]
                if len(candidates) < needed:
                    raise AgentError("delegation_start_snapshot_in_use")
                for record in candidates[:needed]:
                    self._reclaim_locked(
                        record.snapshot_id, owner=owner, reason="capacity",
                    )
            records = self._records(owner)
            snapshot_id = uuid4().hex
            root = self._root
            while (
                snapshot_id in records
                or (root / snapshot_id).exists()
                or self._meta_path(snapshot_id).exists()
            ):
                snapshot_id = uuid4().hex
            captured = open_child_workspace(
                source_root,
                max_files=max_files,
                max_total_bytes=max_total_bytes,
                max_file_bytes=max_file_bytes,
                parent_dir=root,
                check_parent_conflicts=False,
            )
            target = root / snapshot_id
            try:
                captured.root.rename(target)
            except BaseException:
                captured.close()
                raise
            captured.root = target
            captured.closed = True
            digest = self._manifest_digest(captured.manifest)
            try:
                self._write_meta(snapshot_id, owner)
                self._append(
                    owner,
                    _CAPTURED_EVENT,
                    {
                        "snapshot_id": snapshot_id,
                        "owner": owner,
                        "manifest_digest": digest,
                    },
                    expected_version=self._stream_head(owner),
                )
            except BaseException:
                shutil.rmtree(target, ignore_errors=True)
                self._meta_path(snapshot_id).unlink(missing_ok=True)
                raise
            return SnapshotRecord(snapshot_id, owner, "active", digest)

    def _require_locked(self, snapshot_id: str, *, owner: str) -> SnapshotRecord:
        records = self._records(owner)
        record = records.get(snapshot_id)
        if record is None:
            meta = self._read_meta(snapshot_id)
            if meta is not None and meta[1] != owner:
                raise AgentError("delegation_start_snapshot_foreign_session")
            raise AgentError("delegation_start_snapshot_missing")
        if record.state == "reclaimed":
            raise AgentError("delegation_start_snapshot_reclaimed")
        if not (self._root / snapshot_id).is_dir():
            raise AgentError("delegation_start_snapshot_missing")
        return record

    def require(self, snapshot_id: object, *, owner: str) -> SnapshotRecord:
        """校验引用可用且属于 ``owner``;返回记录,不可用时抛稳定码。"""

        owner = self._validate_owner(owner)
        with self._lock:
            return self._require_locked(self._validate_id(snapshot_id), owner=owner)

    def open(
        self,
        snapshot_id: object,
        *,
        owner: str,
        parent_dir=None,
        max_files: int = DEFAULT_MAX_SNAPSHOT_FILES,
        max_total_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
        max_file_bytes: int = DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
    ) -> ChildWorkspace:
        """从快照建立子回合副本;副本不按父级当前目录核对冲突。

        打开时核对快照目录内容派生出的清单摘要与捕获时记录的一致,内容被
        改动过就拒绝。引用必须属于 ``owner`` 会话。
        """

        owner = self._validate_owner(owner)
        with self._lock:
            record = self._require_locked(self._validate_id(snapshot_id), owner=owner)
            source = self._root / record.snapshot_id
            workspace = open_child_workspace(
                source,
                max_files=max_files,
                max_total_bytes=max_total_bytes,
                max_file_bytes=max_file_bytes,
                parent_dir=parent_dir,
                check_parent_conflicts=False,
            )
            try:
                if self._manifest_digest(workspace.manifest) != record.manifest_digest:
                    raise AgentError("delegation_start_snapshot_corrupt")
            except BaseException:
                workspace.close()
                raise
            return workspace

    def _reclaim_locked(self, snapshot_id: str, *, owner: str, reason: str) -> None:
        records = self._records(owner)
        record = records.get(snapshot_id)
        if record is None:
            raise AgentError("delegation_start_snapshot_missing")
        if record.state == "reclaimed":
            return
        if self._is_referenced(snapshot_id):
            raise AgentError("delegation_start_snapshot_in_use")
        self._append(
            owner,
            _RECLAIMED_EVENT,
            {"snapshot_id": snapshot_id, "owner": owner, "reason": reason},
            expected_version=self._stream_head(owner),
        )
        shutil.rmtree(self._root / snapshot_id, ignore_errors=True)

    def reclaim(self, snapshot_id: object, *, owner: str) -> None:
        """回收快照:删掉快照目录、保留身份元数据;重复回收是空操作。

        仍被未终态子 Agent 引用的快照不能回收,返回稳定错误码。
        """

        owner = self._validate_owner(owner)
        with self._lock:
            validated = self._validate_id(snapshot_id)
            records = self._records(owner)
            record = records.get(validated)
            if record is None:
                meta = self._read_meta(validated)
                if meta is not None and meta[1] != owner:
                    raise AgentError("delegation_start_snapshot_foreign_session")
                raise AgentError("delegation_start_snapshot_missing")
            if record.state == "reclaimed":
                return
            self._reclaim_locked(validated, owner=owner, reason="explicit")

    def close(self) -> None:
        """标记存储关闭;磁盘上的快照与元数据保留,供重启后重新加载。"""

        with self._lock:
            self._closed = True


__all__ = ["SnapshotRecord", "WorkspaceSnapshotStore"]
