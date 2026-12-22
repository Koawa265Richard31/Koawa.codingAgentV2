"""会话级工作区快照(#47):含父级未提交改动的可引用起点。

默认的编码子回合从派单那一刻父级工作目录拍副本;父级也可以先把当前目录
(含未提交改动)捕获成本会话的快照,再在派单时引用它。快照内容用
:func:`open_child_workspace` 的同一套列举/复制/清单机制落地,不另起一套
文件快照格式。

快照属于捕获它的会话(线程);引用解析分三种不可用情形:不存在/已回收/
不属于本会话。元数据是纯 JSON(``<id>.json``),快照目录只包含工作区文件
本身,因此可以直接作为 ``open_child_workspace`` 的源目录。回收只删快照目录,
保留元数据墓碑,以便后续引用得到明确的"已回收"错误。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ..agents.graph import AgentError
from .child_workspace import (
    DEFAULT_MAX_SNAPSHOT_BYTES,
    DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
    DEFAULT_MAX_SNAPSHOT_FILES,
    ChildWorkspace,
    open_child_workspace,
)

_SNAPSHOT_ID = re.compile(r"[0-9a-f]{32}\Z")
_DEFAULT_MAX_PER_SESSION = 16


@dataclass(frozen=True, slots=True)
class SnapshotRecord:
    snapshot_id: str
    owner: str
    state: str
    manifest_digest: str


class WorkspaceSnapshotStore:
    """快照文件目录 + JSON 元数据;每次捕获与回收都落盘。"""

    def __init__(
        self,
        root: Path | None = None,
        *,
        max_per_session: int = _DEFAULT_MAX_PER_SESSION,
    ) -> None:
        if (
            not isinstance(max_per_session, int)
            or isinstance(max_per_session, bool)
            or max_per_session < 1
        ):
            raise ValueError("max_per_session must be a positive integer")
        self._root = Path(root) if root is not None else None
        self._max_per_session = max_per_session
        self._lock = threading.RLock()
        self._records: dict[str, SnapshotRecord] | None = None
        self._closed = False

    @property
    def root(self) -> Path | None:
        return self._root

    def _ensure_root(self) -> Path:
        if self._closed:
            raise AgentError("delegation_start_unavailable")
        if self._root is None:
            self._root = Path(tempfile.mkdtemp(prefix="koawa-workspace-snapshots-"))
        self._root.mkdir(parents=True, exist_ok=True)
        return self._root

    def _meta_path(self, snapshot_id: str) -> Path:
        assert self._root is not None
        return self._root / f"{snapshot_id}.json"

    @staticmethod
    def _validate_id(snapshot_id: object) -> str:
        if not isinstance(snapshot_id, str) or _SNAPSHOT_ID.fullmatch(snapshot_id) is None:
            raise AgentError("delegation_start_invalid")
        return snapshot_id

    def _write_meta(self, record: SnapshotRecord) -> None:
        root = self._ensure_root()
        target = self._meta_path(record.snapshot_id)
        document = {
            "schema_version": 1,
            "snapshot_id": record.snapshot_id,
            "owner": record.owner,
            "state": record.state,
            "manifest_digest": record.manifest_digest,
        }
        temporary = root / f".{record.snapshot_id}.json.tmp"
        try:
            temporary.write_text(
                json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            temporary.replace(target)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise AgentError("delegation_start_unavailable") from None

    def _read_meta(self, snapshot_id: str) -> SnapshotRecord | None:
        root = self._ensure_root()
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
        state = document.get("state")
        digest = document.get("manifest_digest")
        if not all(isinstance(item, str) and item for item in (owner, state, digest)):
            return None
        if state not in ("active", "reclaimed"):
            return None
        return SnapshotRecord(snapshot_id, owner, state, digest)

    def _load_records(self) -> dict[str, SnapshotRecord]:
        if self._records is not None:
            return self._records
        records: dict[str, SnapshotRecord] = {}
        root = self._root
        if root is not None and root.is_dir():
            for path in sorted(root.glob("*.json")):
                snapshot_id = path.stem
                if _SNAPSHOT_ID.fullmatch(snapshot_id) is None:
                    continue
                record = self._read_meta(snapshot_id)
                if record is not None:
                    records[snapshot_id] = record
        self._records = records
        return records

    @staticmethod
    def _manifest_digest(manifest: dict[str, str]) -> str:
        return hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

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

        if not isinstance(owner, str) or not owner:
            raise TypeError("owner must be a non-empty string")
        with self._lock:
            records = self._load_records()
            root = self._ensure_root()
            snapshot_id = uuid4().hex
            while snapshot_id in records or (root / snapshot_id).exists():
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
            record = SnapshotRecord(
                snapshot_id=snapshot_id,
                owner=owner,
                state="active",
                manifest_digest=self._manifest_digest(captured.manifest),
            )
            try:
                self._write_meta(record)
            except BaseException:
                shutil.rmtree(target, ignore_errors=True)
                raise
            records[snapshot_id] = record
            self._evict_oldest(owner)
            return record

    def _evict_oldest(self, owner: str) -> None:
        records = self._load_records()
        active = [
            record
            for record in records.values()
            if record.owner == owner and record.state == "active"
        ]
        if len(active) <= self._max_per_session:
            return
        active.sort(key=lambda item: self._mtime(item.snapshot_id))
        for record in active[: len(active) - self._max_per_session]:
            self.reclaim(record.snapshot_id, owner=owner)

    def _mtime(self, snapshot_id: str) -> float:
        assert self._root is not None
        try:
            return self._meta_path(snapshot_id).stat().st_mtime
        except OSError:
            return 0.0

    def _require(self, snapshot_id: str, *, owner: str | None) -> SnapshotRecord:
        record = self._load_records().get(snapshot_id)
        if record is None:
            record = self._read_meta(snapshot_id)
            if record is not None:
                self._load_records()[snapshot_id] = record
        if record is None:
            raise AgentError("delegation_start_snapshot_missing")
        if owner is not None and record.owner != owner:
            raise AgentError("delegation_start_snapshot_foreign_session")
        if record.state == "reclaimed":
            raise AgentError("delegation_start_snapshot_reclaimed")
        assert self._root is not None
        if not (self._root / snapshot_id).is_dir():
            raise AgentError("delegation_start_snapshot_reclaimed")
        return record

    def require(self, snapshot_id: object, *, owner: str) -> SnapshotRecord:
        """校验引用可用且属于 ``owner``;返回记录,不可用时抛稳定码。"""

        if not isinstance(owner, str) or not owner:
            raise TypeError("owner must be a non-empty string")
        with self._lock:
            return self._require(self._validate_id(snapshot_id), owner=owner)

    def open(
        self,
        snapshot_id: object,
        *,
        owner: str | None = None,
        parent_dir=None,
        max_files: int = DEFAULT_MAX_SNAPSHOT_FILES,
        max_total_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
        max_file_bytes: int = DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
    ) -> ChildWorkspace:
        """从快照建立子回合副本;副本不按父级当前目录核对冲突。

        ``owner`` 省略时只核对快照仍有效(供执行面按已落库的起点重建副本;
        归属校验在派单时完成)。
        """

        if owner is not None and (not isinstance(owner, str) or not owner):
            raise TypeError("owner must be a non-empty string or None")
        with self._lock:
            record = self._require(self._validate_id(snapshot_id), owner=owner)
            source = self._root / record.snapshot_id  # type: ignore[operator]
        return open_child_workspace(
            source,
            max_files=max_files,
            max_total_bytes=max_total_bytes,
            max_file_bytes=max_file_bytes,
            parent_dir=parent_dir,
            check_parent_conflicts=False,
        )

    def reclaim(self, snapshot_id: object, *, owner: str) -> None:
        """回收快照:删掉快照目录、保留元数据墓碑;重复回收是空操作。"""

        if not isinstance(owner, str) or not owner:
            raise TypeError("owner must be a non-empty string")
        with self._lock:
            validated = self._validate_id(snapshot_id)
            records = self._load_records()
            record = records.get(validated) or self._read_meta(validated)
            if record is None:
                raise AgentError("delegation_start_snapshot_missing")
            if record.owner != owner:
                raise AgentError("delegation_start_snapshot_foreign_session")
            if record.state == "reclaimed":
                records[validated] = record
                return
            assert self._root is not None
            shutil.rmtree(self._root / validated, ignore_errors=True)
            updated = SnapshotRecord(
                validated, record.owner, "reclaimed", record.manifest_digest,
            )
            self._write_meta(updated)
            records[validated] = updated

    def close(self) -> None:
        """删掉本存储根目录;已关闭后重复调用是空操作。"""

        with self._lock:
            if self._closed:
                return
            self._closed = True
            root = self._root
            self._records = {}
            if root is not None:
                shutil.rmtree(root, ignore_errors=True)


__all__ = ["SnapshotRecord", "WorkspaceSnapshotStore"]
