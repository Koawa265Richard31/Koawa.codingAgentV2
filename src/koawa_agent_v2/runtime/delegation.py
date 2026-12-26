"""CLI 交流中的委派装配(#42):根 Agent 可真委派,子回合真执行。

三层职责,全部复用既有已测机制(TaskDispatcher/AgentScheduler/ChildTurnRecovery
的既有事件路径),本模块零新事件:

- ``SingleShotChildProvider`` —— 把模型客户端适配成调度器期望的
  ``provider.run(task, tool_allowlist)`` 形状(不执行工具的单发问答)。
- ``TurnWorkerChildExecutor`` —— 子回合执行适配:交给真实 TurnWorker。
- ``DelegationTool`` —— ``dispatch_child_task`` 内置工具;Runtime 固定发起
  方身份投递 TASK,权限必须 ⊆ 父权限。
- ``ThreadDelegationRuntime`` —— 线程级惰性装配:根 Agent 签发 + 调度器。

子回合契约(#36)
----------------
两种子回合,由派单时的 ``mode`` 决定。两种都落成子 Agent 的持久
``tool_scope``——执行面按这份持久事实重建工具面,不取调用方参数。

**只读调研**(默认,``mode="research"``):子回合只能用只读工具读仓库并把
结论交回父级——不改文件、不跑测试、不再派单。``paths`` 是阅读重点提示,
``task`` 原样成为子回合的用户输入,只出现一次。

**编码**(``mode="patch"``):子回合在父级工作目录的一份**隔离副本**里用
list_files/search_text/read_file/apply_patch 改代码,并在副本上运行父级配置的
测试 profile(run_test_profile)——不能再派单。回合结束后,副本相对快照的改动
被导成一份 apply_patch 补丁,先在一份干净样本上试放验证,再经工具结果交回
父级;此时真实目录没有任何变化。落盘由父级调用自己的 apply_patch 完成:它
仍是真实目录唯一的写入者,审批与档位门照旧生效。补丁里的每一处改动都必须
落在派单时声明的 ``paths`` 里。

子回合的测试证据随补丁一起交回,只说明子回合自己的那一版副本:每次运行记
下被测副本的内容摘要,交回时核对它是不是最终交回的这一版。测试进程留下的
缓存和产物不算子回合的改动,不进入补丁。

两种子回合都是会话面回合(没有任务完成门):交付物是结论或补丁(附它自己副本
上的测试证据),所以子回合不该、也不能拿出"真实目录已改并验证过"的证据。

派单起点(#47)
-------------
编码子回合的副本默认取派单那一刻父级工作目录;父级也可以用 ``start`` 指定
``commit:<ref>``(按该提交的树建立副本)或 ``snapshot:<id>``(本会话捕获的含
未提交改动快照,由 :class:`WorkspaceSnapshotStore` 持有,可回收)。起点不可用
在签发子 Agent 之前就以稳定错误码拒绝。实际用的起点(类型 + 标识)随
``agent.spawned.v2`` 的 ``workspace_start`` 落库,执行面只按这份持久事实重建
副本。从指定起点建立的副本不按父级当前目录核对冲突(#49):补丁的
``base_sha256`` 指向起点基线,父级落盘时按既有补丁上下文核对。

本模块不读也不改配置上的档位字段——档位相关的判断(比如父级的工具面在哪个
目录)只在 config / assembly / modes 门面里做。

异步派单与等待集合(#51)
-----------------------
``dispatch_delegation`` 校验通过后立即返回"已入队 + 消息引用"(同一次调用
重放按幂等键复用已登记的子 Agent 与消息);``run_delegation(wait=False)`` 是
同一份语义的非阻塞入口,默认 ``wait=True`` 保留原来的同步回执。

父回合在等待前用 ``begin_child_wait`` 把本次要汇总的子任务集合写成带类型事件
(每个写入都带精确流版本),随后调度器再持久化 PAUSED 并释放执行名额;
``ordered_child_results`` 按持久化的投递时间(同一时间用邮箱序号)给出已就绪
结果;子任务终态落定后调度器在槽位释放之后回调 ``notify_child_settled``,单条
结果可处理即把同一个父 Turn 重新排队先处理它;集合内全部子任务都达到终态且
RESULT 都到齐才置位 ready。名额释放时按进程内维护的等待父回合索引(首次使用
才从持久等待集合加载,重启后同样能找到)重试停在 PAUSED(waiting_for_child)
的父回合:集合已就绪/有新结果就恢复名额,有尚未开跑(QUEUED)的子任务就推进
这些子任务,子任务结束后沿既有路径恢复父回合;恢复前先确认存在执行者,恢复
后的父回合交给独立后台线程(或调度器执行通道)跑完,不在释放名额的线程上同步
执行。恢复路径同样按这份持久集合补齐确认与恢复,绝不重复执行子任务。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from ..agents.control import Principal, terminal_result_identity
from ..agents.graph import (
    TERMINAL_AGENT_STATES,
    AgentError,
    AgentRecord,
    AgentState,
    ContextMode,
)
from ..agents.messages import MessageKind, MessageStatus
from ..agents.scheduler import (
    CHILD_THREAD_WORKSPACE_PREFIX,
    D11_READ_ONLY_TOOLS,
    AgentScheduler,
    ChildTurnOutcome,
    ChildTurnRequest,
    child_turn_id,
    message_error_code,
)
from ..agents.turn_dispatch import TaskDispatcher
from ..agents.turn_recovery import ChildTurnRecovery
from ..agents.turn_slots import TurnSlotPool
from ..agents.turn_wait import (
    DelegationWaitRegistry,
    WaitEntry,
    persisted_message_positions,
    persisted_message_times,
    result_ready,
)
from ..authorization.policy import Decision
from ..control.event_store import StreamId, StreamPrecondition
from ..control.models import AggregateNotFound, TURN_PAUSED, TurnStatus
from ..disclosure import (
    DEFAULT_DISCLOSURE_MODE,
    DisclosureMode,
    DisclosureRecipient,
    recipient_from_provider,
)
from ..editing.protocol import PatchLimits
from ..execution.loop import ToolExecutionContext, ToolExecutionResult
from ..execution.worker import TurnWorker
from ..model.protocol import (
    InstructionMessage,
    InstructionRole,
    ModelRequest,
    UserMessage,
)
from ..model.stream import assemble_model_stream
from .child_results import load_child_result, record_child_result
from .child_workspace import (
    CODING_TOOLS,
    ChildPatch,
    ChildTestEvidence,
    ChildTestRecorder,
    ChildWorkspace,
    build_child_registry,
    export_child_patch,
    open_child_workspace,
    open_child_workspace_from_commit,
    parent_patch_limits,
    resolve_commit_ref,
)
from .loop_factory import build_agent_loop
from .workspace_snapshots import WorkspaceSnapshotStore

_logger = logging.getLogger(__name__)

_DELEGATE_SYSTEM = (
    "你是被父 Agent 委派的子 Agent,负责一项只读调研:阅读代码、回答问题、"
    "给出有依据的结论。\n"
    "你只能使用提供的只读工具。你不能修改文件、运行测试、提交或再派单——"
    "也不要声称自己做过这些;需要改动时,把建议写给父 Agent。\n"
    "用与任务相同的语言作答。结论要具体(文件路径、符号名、依据),只报告你"
    "实际读到的内容;读不到或不确定就如实说明。"
)

_CODING_SYSTEM = (
    "你是被父 Agent 委派的子 Agent,负责完成一项编码任务:在你自己的工作副本里"
    "读代码、用 apply_patch 改代码、运行测试,然后交回说明。\n"
    "你工作在一个隔离副本上——它是派单那一刻父 Agent 工作目录的快照。你在副本"
    "里的改动不会直接落到真实目录:回合结束后改动会被导成一份补丁,由父 Agent "
    "决定是否落盘。\n"
    "你可以使用 list_files、search_text、read_file、apply_patch 和 run_test_profile。"
    "测试跑在你的副本上,通过只说明你这一版副本通过了,不代表真实目录。你不能"
    "提交或再派单,也不要声称自己做过这些。\n"
    "用与任务相同的语言作答。做完后说明:改了哪些文件、每处改动的意图、运行过"
    "哪些测试及结果、哪些你没有验证,以及你注意到的风险。只报告你实际做过的事。"
)

#: 子回合的两种形态。派单参数 ``mode`` 取这两个值之一。
MODE_RESEARCH: Final[str] = "research"
MODE_PATCH: Final[str] = "patch"
DELEGATION_MODES: Final[frozenset[str]] = frozenset({MODE_RESEARCH, MODE_PATCH})

#: 只读调研子回合最多能拿到的工具:全部是只读工具。派单时声明的 ``tools``
#: 必须是它的子集;没声明时子回合拿到整个集合(再与当前档位实际注册的取交)。
DELEGABLE_TOOLS: Final[frozenset[str]] = (
    D11_READ_ONLY_TOOLS | frozenset({"repo_map", "git_status", "git_diff"})
)

#: 两种子回合加起来,派单时允许声明的全部工具。编码子回合的持久 ``tool_scope``
#: 里有 ``apply_patch``——执行面据此认出它是编码子回合。
ALL_DELEGABLE_TOOLS: Final[frozenset[str]] = DELEGABLE_TOOLS | CODING_TOOLS

#: 任务正文上限 = 邮箱 body_ref 上限(agents/message_service.py)。超过即明确
#: 拒绝,不截断:截断会让子回合拿到半份任务而不自知。
MAX_TASK_CHARS: Final[int] = 2048

#: 经工具结果交给父级的补丁上限(字符)。协议上限之外再收一道:补丁要进父级
#: 的模型上下文,再由父级原样传给 apply_patch。超过即拒绝,该把任务拆小。
MAX_HANDOVER_PATCH_CHARS: Final[int] = 48_000

#: 每个执行器最多记住这么多子回合的结果(按回合取走;没人来取的不会一直堆着)。
_MAX_KEPT_RESULTS = 64

_EPOCH: Final[datetime] = datetime.min.replace(tzinfo=timezone.utc)


def _session_root_key(thread_id) -> str:
    """会话根的语义键：同一线程只签发一个根 Agent，重启后也按它找回。"""

    return f"session-root:{thread_id}"


def _parse_start_argument(start: str | None) -> tuple[str, str] | None:
    """解析派单起点参数:``commit:<ref>`` / ``snapshot:<id>`` / 裸提交引用。

    空串或 ``None`` 表示不指定起点(保持派单那一刻父级工作目录)。格式错误
    以 ``delegation_start_invalid`` 拒绝,不签发任何东西。
    """

    if start is None or start == "":
        return None
    if (
        not isinstance(start, str)
        or len(start) > 512
        or any(ord(char) < 32 or ord(char) == 127 or char.isspace() for char in start)
    ):
        raise AgentError("delegation_start_invalid")
    if start.startswith("snapshot:"):
        reference = start[len("snapshot:"):]
        if not reference or len(reference) > 128:
            raise AgentError("delegation_start_invalid")
        return ("snapshot", reference)
    if start.startswith("commit:"):
        reference = start[len("commit:"):]
        if not reference:
            raise AgentError("delegation_start_invalid")
        return ("commit", reference)
    return ("commit", start)


def _wait_entry_from_dispatch(item) -> WaitEntry:
    """Normalize one ``begin_child_wait`` dispatch reference.

    Accepts a dispatch receipt mapping (``child_agent_id`` / ``message_id``)
    or a two-item sequence; malformed input is a stable ``delegation_wait_invalid``
    instead of leaking ``KeyError`` / ``IndexError`` / ``ValueError``.
    """

    try:
        if isinstance(item, Mapping):
            child_raw = item["child_agent_id"]
            message_raw = item["message_id"]
        elif isinstance(item, Sequence) and not isinstance(
            item, (str, bytes, bytearray),
        ):
            if len(item) < 2:
                raise IndexError
            child_raw, message_raw = item[0], item[1]
        else:
            raise TypeError
        child_id = (
            child_raw if isinstance(child_raw, UUID)
            else UUID(str(child_raw))
        )
        message_id = (
            message_raw if isinstance(message_raw, UUID)
            else UUID(str(message_raw))
        )
    except (KeyError, IndexError, TypeError, ValueError):
        raise AgentError("delegation_wait_invalid") from None
    return WaitEntry(child_id, message_id)


def _workspace_identity_ref(root) -> str:
    """默认起点(父级当前目录)的稳定标识:不把宿主路径写进事件。"""

    try:
        resolved = str(Path(root).resolve())
    except (OSError, TypeError, ValueError):
        raise AgentError("delegation_start_unavailable") from None
    return hashlib.sha256(resolved.encode("utf-8", "surrogatepass")).hexdigest()


def _focus_context(change_scope: tuple[str, ...]) -> tuple[InstructionMessage, ...]:
    """父级声明的路径作为阅读重点提示交给只读调研子回合。

    只是提示:只读工具按仓库根工作,没有按 Agent 的路径过滤,所以这里不写
    "只能看这些路径"。
    """

    if not change_scope:
        return ()
    return (
        InstructionMessage(
            InstructionRole.DEVELOPER,
            "父 Agent 建议优先查看的路径(阅读重点,不是读取限制):"
            + "、".join(change_scope),
        ),
    )


def _coding_context(change_scope: tuple[str, ...]) -> tuple[InstructionMessage, ...]:
    """父级声明的路径作为改动范围告诉编码子回合(它在这里是有强制力的)。"""

    if not change_scope:
        return (
            InstructionMessage(
                InstructionRole.DEVELOPER,
                "父 Agent 没有限定改动范围;只改完成任务确实需要的文件。",
            ),
        )
    return (
        InstructionMessage(
            InstructionRole.DEVELOPER,
            "允许改动的范围(apply_patch 会拒绝范围外的路径,范围外的改动也会让"
            "整份补丁被拒):" + "、".join(change_scope),
        ),
    )


def _test_profiles_context(config) -> tuple[InstructionMessage, ...]:
    """把注册的测试 profile id 告诉编码子回合(与父级同一条 runtime 事实)。

    没有它,模型只能猜 profile id。只在子回合确实拿到了测试面时才附带。
    """

    profiles = tuple(getattr(config, "test_profiles", ()) or ())
    if not profiles:
        return ()
    names = ", ".join(f'"{profile.profile_id}"' for profile in profiles)
    return (
        InstructionMessage(
            InstructionRole.DEVELOPER,
            "Runtime configuration: the registered test profiles are "
            f"{names}. These are the only valid run_test_profile profile_id "
            "values; they run against your copy, not the real workspace.",
        ),
    )


def _child_worker(assembled, *, initial_context, factory, system_prompt):
    """在装配好的运行时上构造一个子回合 worker。

    构造参数与 ``AssembledRuntime.build_worker`` 保持一致(同一个 runtime、
    模型标识、输出上限、检查点库、owner 与租约),只有两处不同:Loop 来自传入
    的工厂(工具面按白名单收窄),系统指令换成委派说明。

    子回合不带父回合那条档位"写目标"说明:它描述的是父回合的写入目标,对只读
    调研是噪声,对在隔离副本里改代码的子回合是错的。本模块因此不读也不改
    配置上的档位字段——档位词汇只属于 config / assembly / modes 门面;改
    配置去掉那条说明还会重跑配置校验。

    会话面回合:没有任务完成门,也不启用 claim gate(调研结论里出现"修改了"
    多半是在描述代码的改动,不是在声称自己改了文件)。
    """

    return TurnWorker(
        assembled.runtime,
        build_agent_loop(factory, task_mode=False, claim_gate=False),
        provider=assembled.config.provider.provider,
        model=assembled.config.provider.model,
        instructions=(InstructionMessage(InstructionRole.SYSTEM, system_prompt),),
        initial_context=tuple(initial_context),
        max_output_tokens=assembled.config.provider.max_output_tokens,
        checkpoint_store=assembled.checkpoint_store,
        owner_id=assembled.config.owner_id,
        lease_seconds=assembled.config.lease_seconds,
        disclosure_mode=assembled.config.disclosure_mode,
        recipient=recipient_from_provider(assembled.config.provider),
    )


def _scoped_builder(assembled):
    """在装配好的运行时上派生只读调研子回合的 worker 工厂。

    子回合与父回合共用同一个模型客户端、账本执行器和检查点库(同一次装配的
    那几份);只有两处不同——系统指令换成委派说明,工具面按白名单收窄。收窄
    发生在 Loop 这一层:执行器与策略引擎仍是装配时的那一份,名单外的工具既
    不进模型请求也不被执行。
    """

    def build(*, allowed_tools: frozenset[str], initial_context: tuple):
        factory = assembled.loop_factory
        if factory is None:
            raise AgentError("delegation_worker_not_attached")
        return _child_worker(
            assembled,
            initial_context=initial_context,
            factory=replace(
                factory, tool_allowlist=tuple(sorted(allowed_tools)),
            ),
            system_prompt=_DELEGATE_SYSTEM,
        )

    return build


def _bind_child_policy(assembled, registry):
    """编码子回合的执行器:与父级同一个构造函数、同一套规则,只放开 apply_patch。

    在隔离副本里改文件不是对真实工作区的写入;真正的写入闸门在父级用自己的
    apply_patch 落盘那一步(审批、档位门照旧)。所以子回合的补丁决策固定为
    允许——否则操作者配了"写入要审批",就得有人去审批一次对废弃副本的写入。
    读决策沿用配置,不放宽:副本的内容就是父级目录的内容,读它要不要审批,
    应与父级一致(否则"读要审批"的配置可以被一句委派绕开)。

    复用装配层那个构造函数,规则(作用域、主体、金丝雀门、额度)不会在这里
    长出第二份。它是 assembly 的私有函数:那里改了签名,真实路径测试会先红。
    """

    from .assembly import _bind_ledger_policy

    config = assembled.config
    # 配置对象不可变;replace 会把配置校验重跑一遍(纯校验,没有 I/O)。
    child_config = replace(
        config,
        policy=replace(config.policy, patch_decision=Decision.ALLOW),
    )
    return _bind_ledger_policy(
        child_config,
        registry,
        assembled.ledger,
        assembled.approvals,
        assembled.trace_sink,
        assembled.correlation_id,
    )


@dataclass(frozen=True, slots=True)
class _CodingSession:
    """一次编码子回合的执行环境:隔离副本 + 绑定在副本上的工具面。"""

    worker: TurnWorker
    workspace: ChildWorkspace
    registry: object
    change_scope: tuple[str, ...]
    limits: PatchLimits
    #: 测试面;父级没有配置测试 profile(或配不出运行器)时为 ``None``。
    tests: ChildTestRecorder | None = None

    def export(self) -> ChildPatch:
        return export_child_patch(
            self.workspace,
            change_scope=self.change_scope,
            limits=self.limits,
            max_patch_chars=MAX_HANDOVER_PATCH_CHARS,
        )

    def test_evidence(self) -> ChildTestEvidence | None:
        """子回合在自己副本上的测试证据;没有测试面就没有证据。"""

        return None if self.tests is None else self.tests.evidence()

    def close(self) -> None:
        self.registry.close()
        self.workspace.close()


def _child_test_recorder(assembled, workspace: ChildWorkspace) -> ChildTestRecorder | None:
    """给副本配一个测试运行器;配不出来就不给子回合测试面。

    运行器与父级用同一个构造函数(同一批 profile、同一种沙箱和信任级别),只把
    工作目录换成副本。测试决策沿用配置,这里不放宽:父级要审批才能跑测试的
    配置下,子回合同样拿不到批准。
    """

    from .assembly import _build_command_runner
    from .modes.facade import host_tests_need_os_boundary

    config = assembled.config
    try:
        runner = _build_command_runner(
            replace(config, repo=workspace.root),
            assembled.store,
            user_trust=host_tests_need_os_boundary(assembled),
        )
    except Exception as error:  # noqa: BLE001 - 没有测试面不影响子回合改代码
        _logger.warning("delegation child test runner unavailable: %r", error)
        return None
    return ChildTestRecorder(
        runner, workspace, required_profiles=config.required_test_profiles or (),
    )


class CodingChildRunner:
    """给编码子回合准备隔离副本,并在副本上配出工具面。"""

    def __init__(self, assembled, *, snapshots: WorkspaceSnapshotStore | None = None) -> None:
        self._assembled = assembled
        self._snapshots = snapshots

    def open(
        self, *, allowed_tools, change_scope,
        workspace_start: tuple[str, str] | None = None,
        owner: str | None = None,
    ) -> _CodingSession:
        from .modes.facade import tool_surface_root

        assembled = self._assembled
        try:
            root = tool_surface_root(assembled)
        except Exception as error:  # noqa: BLE001 - 归成一个稳定码交回父级
            _logger.warning("delegation tool surface root failed: %r", error)
            raise AgentError("delegation_coding_unavailable") from None
        if root is None:
            raise AgentError("delegation_coding_unavailable")
        try:
            workspace = self._open_workspace(root, workspace_start, owner=owner)
        except AgentError:
            raise
        except Exception as error:  # noqa: BLE001
            _logger.warning("delegation child workspace failed: %r", error)
            raise AgentError("delegation_coding_unavailable") from None
        registry = None
        try:
            recorder = _child_test_recorder(assembled, workspace)
            registry = build_child_registry(
                workspace.root,
                change_scope=tuple(change_scope),
                protected_patterns=tuple(
                    assembled.config.policy.protected_paths
                ),
                test_recorder=recorder,
                disclosure_mode=assembled.config.disclosure_mode,
                recipient=recipient_from_provider(assembled.config.provider),
            )
            factory = assembled.loop_factory
            if factory is None:
                raise AgentError("delegation_worker_not_attached")
            context = _coding_context(tuple(change_scope))
            if recorder is not None:
                context += _test_profiles_context(assembled.config)
            worker = _child_worker(
                assembled,
                initial_context=context,
                factory=replace(
                    factory,
                    tool_executor=_bind_child_policy(assembled, registry),
                    tool_allowlist=tuple(sorted(allowed_tools)),
                ),
                system_prompt=_CODING_SYSTEM,
            )
        except BaseException:
            if registry is not None:
                registry.close()
            workspace.close()
            raise
        return _CodingSession(
            worker=worker,
            workspace=workspace,
            registry=registry,
            change_scope=tuple(change_scope),
            limits=parent_patch_limits(assembled.registry),
            tests=recorder,
        )

    def _open_workspace(
        self, root, workspace_start, *, owner: str | None = None,
    ) -> ChildWorkspace:
        """按持久起点建立副本:默认父级当前目录,或指定提交/会话快照。"""

        if workspace_start is None:
            return open_child_workspace(root)
        if not isinstance(workspace_start, tuple) or len(workspace_start) != 2:
            raise AgentError("delegation_start_invalid")
        kind, ref = workspace_start
        if kind == "workspace":
            return open_child_workspace(root)
        if kind == "commit":
            return open_child_workspace_from_commit(root, ref)
        if kind == "snapshot":
            if self._snapshots is None:
                raise AgentError("delegation_start_snapshot_missing")
            # 执行期同样核对归属:快照必须属于派单子 Agent 的那个会话线程。
            if not isinstance(owner, str) or not owner:
                raise AgentError("delegation_start_snapshot_foreign_session")
            return self._snapshots.open(ref, owner=owner)
        raise AgentError("delegation_start_invalid")


@contextmanager
def _child_reasoning(client):
    """子回合的 reasoning 片段交给带标签的显示。

    交互终端上子回合与父回合共用一份"… 思考:"显示,不区分的话子回合的思考会
    接着父回合那一行往下打。显示对象支持分作用域时就用它;没有显示(非交互
    命令)或客户端不是那个支持顶替的类,就什么都不做。
    """

    scoped = getattr(getattr(client, "reasoning_sink", None), "scoped", None)
    if not callable(scoped):
        yield
        return
    with scoped("子回合 思考"):
        yield


class SingleShotChildProvider:
    """把模型客户端适配为 ``provider.run(task, tool_allowlist)`` 形状。

    子 Agent 继承父 Agent 的模型(单配置 v1,维护者确认 2026-11-22)。这是
    不执行工具的单发问答:``tool_allowlist`` 只写进说明文本。
    """

    def __init__(
        self,
        client,
        *,
        provider: str,
        model: str,
        max_output_tokens: int = 4096,
    ) -> None:
        self._client = client
        self._provider = provider
        self._model = model
        self._max_output_tokens = max_output_tokens
        self.calls: list[str] = []

    def run(self, task: str, *, tool_allowlist: frozenset[str]) -> str:
        self.calls.append(task)
        allowlist = "、".join(sorted(tool_allowlist)) or "(无)"
        request = ModelRequest(
            model_turn_id=uuid4(),
            provider=self._provider,
            model=self._model,
            input_items=(
                InstructionMessage(InstructionRole.SYSTEM, _DELEGATE_SYSTEM),
                UserMessage(
                    input_id=f"delegate:{uuid4()}",
                    content=f"任务:{task}\n\n本次没有可调用的工具(只读边界:{allowlist})。",
                ),
            ),
            max_output_tokens=self._max_output_tokens,
        )
        turn = assemble_model_stream(self._client.stream(request))
        text = turn.final_text.strip()
        if not text:
            text = "(子代理返回了空结果)"
        return text


@dataclass(frozen=True, slots=True)
class DelegationArguments:
    """派单参数:任务、路径和工具;权限由父 Agent 决定且必须 ⊆ 父权限。"""

    task: str
    paths: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()
    #: ``research``(只读调研)或 ``patch``(在隔离副本里改代码)。
    mode: str = MODE_RESEARCH
    #: 可选起点:``commit:<ref>`` / ``snapshot:<id>``;空串 = 父级当前目录。
    start: str = ""


@dataclass(frozen=True, slots=True)
class ChildResult:
    """一个子回合跑完之后执行器记住的东西,按回合取走。

    ``patch`` 只对编码子回合有:试放验证过的补丁。子回合完成了但补丁没通过
    核对时 ``patch`` 为空、``patch_error`` 是原因。
    """

    final_text: str | None
    status: str | None
    patch: ChildPatch | None = None
    patch_error: str | None = None
    #: 编码子回合在自己副本上的测试证据;没有测试面时为 ``None``。
    tests: ChildTestEvidence | None = None
    #: 子回合失败时的稳定错误码（持久结果重放时需要还原）。
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _StoredTestEvidence:
    """Durable test evidence document replayed from the event log."""

    document: dict[str, Any]

    def to_document(self) -> dict[str, Any]:
        return dict(self.document)


class DelegationWaiting(Exception):
    """The parent Turn must persist PAUSED and wait for its queued child.

    Raised by the production dispatch tool after the wait set is durable; the
    Ledger releases the tool claim back to PREPARED and the TurnWorker pauses
    the Turn.  The exact tool call is replayed on resume and returns the
    child's completed result payload.
    """

    delegation_waiting = True
    code = "delegation_waiting"

    def __init__(self, wait_id=None) -> None:
        self.wait_id = None if wait_id is None else str(wait_id)
        super().__init__("delegation_waiting")


def _child_result_from_record(recorded) -> ChildResult:
    tests = (
        None
        if recorded.tests_document is None
        else _StoredTestEvidence(dict(recorded.tests_document))
    )
    return ChildResult(
        final_text=recorded.final_text,
        status=recorded.status,
        patch=recorded.patch,
        patch_error=recorded.patch_error,
        tests=tests,
        error_code=recorded.error_code,
    )


class TurnWorkerChildExecutor:
    """子回合 = 完整回合:把 Scheduler 创建的子 Turn 交给真实 TurnWorker。

    工具面按子 Agent 的持久 ``tool_scope`` 裁剪,而且永远不超过可委派的范围
    ——名单为空(= 不限制)的子 Agent 在这里也只拿到只读调研面。名单从控制面
    读,不取调用方参数:重启后恢复的子回合按同一份持久事实重建工具面,落库
    过的名单外调用在恢复重放时同样被拒。

    名单里有 ``apply_patch`` 的是编码子回合:它在父级工作目录的一份隔离副本
    里执行,回合结束后把改动导成补丁。副本只活一次——进程重启或等待后续跑
    时副本已经不在了,所以编码子回合不续跑,明确失败并带稳定码。

    ``starts_turn``:真实 ``TurnWorker.execute`` 自己从 QUEUED 启动 Turn,并写下
    恢复时要重放的执行种子与租约;调度器据此不再先启动一次(两边都启动即
    ``cannot start a turn in running``)。
    """

    starts_turn = True

    def __init__(
        self, runtime, *, child_record, build_worker=None, session_thread_id=None,
        event_store=None,
    ) -> None:
        self._runtime = runtime
        # ``child_record(agent_id) -> AgentRecord``:子 Agent 的持久权限事实。
        self._child_record = child_record
        # ``session_thread_id(agent_id) -> str``:签发该子 Agent 的会话线程。
        self._session_thread_id = session_thread_id
        # ``build_worker(*, allowed_tools, initial_context) -> TurnWorker``。
        self._build_worker = build_worker
        # 子回合交付结果（编码补丁与测试证据）的持久副本：崩溃重放时按它
        # 还原，而不是重新执行子回合或退回“只读调研”的说明。
        self._event_store = event_store
        self._coding = None
        self._client = None
        self._results: dict[str, ChildResult] = {}
        self.last_final_text: str | None = None
        self.last_turn_status: str | None = None

    def set_builder(self, build_worker, *, coding=None, client=None) -> None:
        """装配完成后回填 worker 工厂(attach 唯一入口,调度器持有本对象引用)。

        ``coding`` 是编码子回合的执行环境提供者;没有它,编码子回合以
        ``delegation_coding_unavailable`` 失败闭合。
        """

        self._build_worker = build_worker
        self._coding = coding
        self._client = client

    @staticmethod
    def allowed_tools(tool_scope: tuple[str, ...]) -> frozenset[str]:
        """子回合的工具面,由持久名单决定。

        名单里有 ``apply_patch`` 的是编码子回合:读三个 + apply_patch +
        run_test_profile(测试跑在它自己的副本上;父级没配测试 profile 时这一
        个不会登记)。否则是只读调研:声明了名单就取交集,没声明就是整个只读
        调研面。
        """

        declared = frozenset(tool_scope)
        if "apply_patch" in declared:
            return CODING_TOOLS & declared
        return DELEGABLE_TOOLS & declared if declared else DELEGABLE_TOOLS

    def take_result(self, turn_id) -> ChildResult | None:
        """取走某个子回合的结果。按回合取,同时跑的两次委派不会串。"""

        if turn_id is None:
            return None
        return self._results.pop(str(turn_id), None)

    def _remember(
        self,
        turn_id,
        result: ChildResult,
        *,
        child_agent_id=None,
        message_id=None,
    ) -> None:
        self._results[str(turn_id)] = result
        while len(self._results) > _MAX_KEPT_RESULTS:
            self._results.pop(next(iter(self._results)))
        if (
            self._event_store is None
            or child_agent_id is None
            or message_id is None
        ):
            return
        try:
            record_child_result(
                self._event_store,
                turn_id=UUID(str(turn_id)),
                child_agent_id=UUID(str(child_agent_id)),
                message_id=UUID(str(message_id)),
                result=result,
            )
        except Exception as exc:  # noqa: BLE001 - child Turn keeps running
            _logger.warning("delegation child result persistence failed: %r", exc)

    def execute(self, request: ChildTurnRequest) -> ChildTurnOutcome:
        if self._build_worker is None:
            return ChildTurnOutcome(
                status="failed",
                error_code="delegation:worker_not_attached",
            )
        turn = self._runtime.get_turn(request.turn_id)
        if turn.status is not TurnStatus.QUEUED:
            # 真实 TurnWorker 只从 QUEUED 启动。交到这里时已在运行或已终态的
            # Turn 不盲目再执行一次:结果如实报未知,由调度器按既有口径落定。
            return ChildTurnOutcome(
                status="outcome_unknown", error_code="child_turn_state_invalid",
            )
        try:
            child = self._child_record(request.child_agent_id)
        except AgentError as error:
            return ChildTurnOutcome(status="failed", error_code=error.code)
        # 任务正文由 TurnWorker 按回合的 user_input 放进模型请求
        # (``turn:<id>:original``),这里不再另放一份种子。
        tools = self.allowed_tools(child.tool_scope)
        if "apply_patch" in tools:
            return self._execute_coding(request, turn, child, tools)
        worker = self._build_worker(
            allowed_tools=tools,
            initial_context=_focus_context(child.change_scope),
        )
        outcome, final, status = self._run(request, turn, worker)
        stored_error = getattr(outcome, "error_code", None)
        self._remember(
            request.turn_id,
            ChildResult(
                final_text=final,
                status=status,
                error_code=(
                    None if stored_error is None
                    else message_error_code(stored_error)
                ),
            ),
            child_agent_id=getattr(request, "child_agent_id", None),
            message_id=getattr(request, "message_id", None),
        )
        return outcome

    def _execute_coding(self, request, turn, child, tools) -> ChildTurnOutcome:
        if getattr(turn, "attempt", 0) != 0 or (
            getattr(turn, "last_resume_response", None) is not None
        ):
            raise AgentError("delegation_coding_turn_not_resumable")
        if self._coding is None:
            raise AgentError("delegation_coding_unavailable")
        workspace_start = getattr(child, "workspace_start", None)
        owner = None
        if (
            isinstance(workspace_start, tuple)
            and len(workspace_start) == 2
            and workspace_start[0] == "snapshot"
        ):
            resolver = self._session_thread_id
            owner = resolver(child.agent_id) if callable(resolver) else None
        session = self._coding.open(
            allowed_tools=tools, change_scope=child.change_scope,
            workspace_start=workspace_start, owner=owner,
        )
        try:
            outcome, final, status = self._run(request, turn, session.worker)
            patch = None
            patch_error = None
            tests = None
            if status == "completed":
                # 子回合失败了就不交回它的半份改动:副本连同改动一起丢弃。
                try:
                    patch = session.export()
                    tests = session.test_evidence()
                except AgentError as error:
                    patch_error = error.code
            self._remember(
                request.turn_id,
                ChildResult(
                    final_text=final, status=status,
                    patch=patch, patch_error=patch_error, tests=tests,
                    error_code=(
                        None
                        if getattr(outcome, "error_code", None) is None
                        else message_error_code(outcome.error_code)
                    ),
                ),
                child_agent_id=getattr(request, "child_agent_id", None),
                message_id=getattr(request, "message_id", None),
            )
            return outcome
        finally:
            session.close()

    def _run(self, request, turn, worker):
        """执行子回合并映射成调度器口径;返回(结果、最终文本、回合状态)。"""

        with _child_reasoning(self._client):
            result = worker.execute(request.turn_id, turn.version)
        final = None
        if result.loop_result is not None and result.loop_result.final_text:
            final = result.loop_result.final_text.strip()
        status = result.turn.status.value
        self.last_final_text = final
        self.last_turn_status = status
        if status == "completed":
            outcome = ChildTurnOutcome(status="completed", result=final or "")
        else:
            # 失败原因在 ``turn.error``;``turn.outcome`` 是成功摘要,失败时为空。
            # 既没完成也没失败的收场(取消、等待等)一律如实报结果未知:这是
            # 子回合结果词汇里合法的状态,``"unknown"`` 不是。
            outcome = ChildTurnOutcome(
                status="failed" if status == "failed" else "outcome_unknown",
                result=final,
                error_code=result.turn.error,
            )
        return outcome, final, status


class ThreadDelegationRuntime:
    """一个会话线程的惰性委派装配:根 Agent 签发 + 调度器 + 阻塞子回合。"""

    def __init__(
        self,
        control,
        runtime,
        *,
        client,
        provider: str,
        model: str,
        max_output_tokens: int = 4096,
        max_in_flight: int | None = None,
        build_worker=None,
        child_workspace=None,
        turn_executor=None,
        snapshot_root=None,
        disclosure_mode=DEFAULT_DISCLOSURE_MODE,
        recipient=None,
    ) -> None:
        if not isinstance(disclosure_mode, DisclosureMode):
            raise TypeError("disclosure_mode must be DisclosureMode")
        if recipient is not None and not isinstance(recipient, DisclosureRecipient):
            raise TypeError("recipient must be DisclosureRecipient or None")
        # ``child_workspace``:装配层调用点仍在传,这里收下不用——编码子回合的
        # 隔离副本由 ``CodingChildRunner`` 在每次执行时现拍,不走那个旧的
        # provider。
        del child_workspace
        self._control = control
        self._runtime = runtime
        self._assembled = None
        if snapshot_root is None:
            database = getattr(control.event_store, "database_path", None)
            if database is None:
                raise TypeError(
                    "snapshot_root is required when the event store has no database path"
                )
            snapshot_root = Path(database).parent / "workspace-snapshots"
        self._snapshots = WorkspaceSnapshotStore(
            Path(snapshot_root), event_store=control.event_store,
        )
        self._roots: dict[str, Any] = {}
        self._root_runs: dict[str, Any] = {}
        self._recovered_threads: set[str] = set()
        self._counter = 0
        self._provider_adapter = SingleShotChildProvider(
            client, provider=provider, model=model,
            max_output_tokens=max_output_tokens,
        )
        self.dispatcher = TaskDispatcher(control)
        # #51 持久等待集合与父级通知索引：父回合记录要汇总的子任务集合，
        # 子任务终态落定后按这份持久事实恢复同一个 Turn。
        self.waits = DelegationWaitRegistry(control.event_store, now=control.now)
        # None = 不设上限(slots=None);否则全 Runtime 唯一一个 TurnSlotPool,
        # 同时交给调度器与恢复器,父子回合共享名额。
        self.slots = (
            None if max_in_flight is None else TurnSlotPool(max_in_flight)
        )
        self.turn_executor = (
            TurnWorkerChildExecutor(
                runtime,
                child_record=self._child_record,
                build_worker=build_worker,
                session_thread_id=self._session_thread_of_child,
                event_store=control.event_store,
            )
            if turn_executor is None
            else turn_executor
        )
        self.scheduler = AgentScheduler(
            control,
            provider=self._provider_adapter,
            runtime=runtime,
            slots=self.slots,
            turn_executor=self.turn_executor,
            lease_seconds=3600,
            disclosure_mode=disclosure_mode,
            recipient=recipient,
            on_child_settled=self._notify_child_settled,
        )
        self.recovery = ChildTurnRecovery(
            control, runtime, slots=self.slots, lease_seconds=3600,
        )
        # 名额释放时重试被名额挡住的等待父回合：释放路径是唯一必然发生的
        # 容量变化信号；待唤起父回合索引进程内维护（登记等待时加入、恢复或
        # 终态时移除），首次扫描才读持久等待集合，重启后也能找回。
        self._release_scan_lock = threading.Lock()
        self._release_scan_active = False
        self._release_scan_pending_keys: set[str] = set()
        self._waiting_parents: set[UUID] | None = None
        self._waiting_parents_lock = threading.Lock()
        # 释放路径只做恢复 + 交给执行者：父回合续跑与排队子回合推进放到独立
        # 线程，不在释放名额的线程上同步执行。
        self._continuations_lock = threading.Lock()
        self._continuations: set[threading.Thread] = set()
        self._continuation_started: dict[threading.Thread, threading.Event] = {}
        # 每个父回合同一时刻只有一个推进者：命令线程的推进与后台续跑线程
        # 一样登记在 _parent_drivers；推进期间到来的请求记在 _parent_redrive，
        # 由当前推进者结束前再跑一轮，不另起线程、也不 join 命令线程。
        self._parent_drivers: dict[UUID, threading.Thread] = {}
        self._parent_redrive: set[UUID] = set()
        # 每个父回合的驱动登记代次：每次有新驱动登记(持久推进信号与登记在
        # 同一临界区完成)就加一。失败驱动在读取等待流头做取消栅栏前后比对这个
        # 代次，保证任何接管都让它放弃取消、交给新驱动继续。
        self._parent_generation: dict[UUID, int] = {}
        # 失败驱动交接时，若当前驱动是命令线程，命令线程离开前要替后台续跑
        # 把刚恢复为 QUEUED 的父回合执行到终态；后台驱动自己会处理，不需要。
        self._parent_handoff: set[UUID] = set()
        # 装配层登记、与命令闭包无关的父回合执行者；进程重启装配好即可用。
        self._parent_executor: Callable[[UUID], object] | None = None
        # 显式登记的按回合执行者（嵌入方可覆盖默认执行者）；生产命令路径
        # 不再在暂停时注册带 event_sink 的闭包。
        self._parent_runners: dict[UUID, Callable[[UUID], object]] = {}
        if self.slots is not None:
            self.slots.add_release_listener(self._on_slot_released)

    def _child_record(self, agent_id) -> AgentRecord:
        """子 Agent 的持久权限事实(工具面、路径、scopes)从控制面读。"""

        record = self._control.graph.load(agent_id)
        if record is None:
            raise AgentError("agent_missing")
        return record

    def _session_thread_of_child(self, agent_id) -> str:
        """子 Agent 的签发会话:取 spawn 事件元数据里的会话线程 id。"""

        events = self._control.event_store.read_stream(
            StreamId("agent", agent_id), limit=1,
        )
        thread_id = events[0].metadata.thread_id if events else None
        if thread_id is None:
            raise AgentError("delegation_start_snapshot_foreign_session")
        return str(thread_id)

    def attach(self, assembled) -> None:
        """装配完成后回填:子回合执行器改用真实 TurnWorker(完整回合)。

        调度器在构造时就持有本执行器引用(AgentScheduler._turn_executor),
        所以这里只回填 worker 工厂,不替换执行器对象。自带执行器的调用方
        (它没有 ``set_builder``)自己负责它的 worker 工厂。
        """

        self._assembled = assembled
        set_builder = getattr(self.turn_executor, "set_builder", None)
        if set_builder is not None:
            set_builder(
                _scoped_builder(assembled),
                coding=CodingChildRunner(assembled, snapshots=self._snapshots),
                client=getattr(assembled, "client", None),
            )

    @property
    def last_child_result(self) -> str | None:
        return self.turn_executor.last_final_text

    def remember_handover(
        self, run_id, patch_sha256: str, *, child_agent_id: str,
        changed_files: list[str], tests: dict,
    ) -> None:
        """把交回的子补丁记进父级的验证账本:最终报告按补丁摘要把两者对上。

        只是记账,不替父级做决定。父级没有原样采纳这份补丁,它就不会出现在
        报告里;子回合的测试证据也进不了父级的完成闸门。
        """

        registry = getattr(self._assembled, "registry", None)
        record = getattr(registry, "record_child_handover", None)
        if not callable(record):
            return
        record(run_id, patch_sha256, {
            "child_agent_id": child_agent_id,
            "changed_files": list(changed_files),
            "tests": tests,
        })

    def recover_children(self, root_agent_id) -> tuple:
        """用既有 ChildTurnRecovery 逐个恢复根 Agent 的直接子 Agent(不执行)。

        子 Agent 在恢复中达到终态后，通知记录过持久等待集合的父回合；没有
        等待集合的线程不会产生任何额外事件。
        """

        reports = []
        for record in self._control.graph.children(root_agent_id):
            report = self.recovery.recover(record.agent_id)
            reports.append(report)
            # Even an already-terminal child may have settled just before the
            # notifying process died; re-checking the durable wait set is
            # read-only when no parent is waiting.
            self.notify_child_settled(record.agent_id)
        return tuple(reports)

    def recover_thread(self, thread_id) -> tuple:
        """恢复本线程根 Agent 的子回合;从未签发过根的线程返回空(不签发根)。

        根按线程的会话根键从控制面读取,不看进程内缓存:重启后缓存是空的,
        但已签发的根和它的子回合都还在,必须照样恢复。
        """

        root = self._control.find_spawned(
            parent_agent_id=None,
            semantic_idempotency_key=_session_root_key(thread_id),
        )
        if root is None:
            return ()
        return self.recover_children(root.agent_id)

    def _root_for_thread(self, thread_id):
        """F2:根 Agent 由会话签发(thread 绑定 + owner 匹配),每线程一次。"""

        key = str(thread_id)
        cached = self._roots.get(key)
        if cached is not None:
            return self._roots[key], self._root_runs[key]
        record = self._control.spawn_agent(
            parent_agent_id=None,
            task_id=f"session-root-{key[:8]}",
            principal_id="root",
            scopes=(
                "workspace.read",
                "workspace.write",
                "sandbox.test",
                "mcp.use",
            ),
            context_mode=ContextMode.FRESH,
            thread_id=thread_id,
            semantic_idempotency_key=_session_root_key(key),
        )
        fresh = self._control.graph.load(record.agent_id)
        running = self._control.start_attempt(
            fresh.agent_id,
            expected_version=fresh.version,
            lease_seconds=3600,
        )
        self._roots[key] = fresh
        self._root_runs[key] = running
        return fresh, running

    def _require_coding(self):
        """编码子回合在这套装配上有没有意义;没有就明确拒绝,不签发任何东西。

        父级自己落不了盘(策略拒绝补丁,或主体没有写权限)时,编码子回合的补丁
        没有去处。父级的工具面没有可写的目录时同理。返回父级工具面的根目录。
        """

        from .modes.facade import tool_surface_root

        assembled = self._assembled
        if assembled is None:
            raise AgentError("delegation_coding_unavailable")
        policy = assembled.config.policy
        if policy.patch_decision is Decision.DENY or (
            "workspace.write" not in policy.principal_scopes
        ):
            raise AgentError("delegation_coding_unavailable")
        try:
            root = tool_surface_root(assembled)
        except Exception as error:  # noqa: BLE001
            _logger.warning("delegation tool surface root failed: %r", error)
            root = None
        if root is None:
            raise AgentError("delegation_coding_unavailable")
        return root

    def capture_workspace_snapshot(self, *, turn_id) -> str:
        """把本会话父级当前目录(含未提交改动)捕获成可引用的快照。

        返回可直接传给 ``dispatch_child_task`` 的 ``snapshot:<id>``。
        子回合不能再捕获或引用父级会话的快照。
        """

        turn = self._runtime.get_turn(turn_id)
        if self._is_delegated_turn(turn):
            raise AgentError("delegation_nested_unsupported")
        root = self._require_coding()
        record = self._snapshots.capture(root, owner=str(turn.thread_id))
        return f"snapshot:{record.snapshot_id}"

    def reclaim_workspace_snapshot(self, *, turn_id, start: str) -> None:
        """回收本会话的一条快照;之后的派单引用会得到明确的已回收错误。"""

        turn = self._runtime.get_turn(turn_id)
        if self._is_delegated_turn(turn):
            raise AgentError("delegation_nested_unsupported")
        parsed = _parse_start_argument(start)
        if parsed is None or parsed[0] != "snapshot":
            raise AgentError("delegation_start_invalid")
        self._snapshots.reclaim(parsed[1], owner=str(turn.thread_id))

    def close(self) -> None:
        self.wait_for_continuations(timeout=10.0)
        self._snapshots.close()

    def _prepare_dispatch(
        self,
        *,
        turn_id,
        task: str,
        paths: tuple[str, ...],
        tools: tuple[str, ...],
        mode: str,
        start: str | None,
        idempotency_key: str | None = None,
    ):
        """Validate every dispatch argument before any Agent or event is written."""

        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(idempotency_key) > 256
        ):
            raise AgentError("invalid_message_idempotency")
        turn = self._runtime.get_turn(turn_id)
        thread_id = turn.thread_id
        if self._is_delegated_turn(turn):
            raise AgentError("delegation_nested_unsupported")
        if len(task) > MAX_TASK_CHARS:
            raise AgentError("delegation_task_too_long")
        if mode not in DELEGATION_MODES:
            raise AgentError("delegation_mode_invalid")
        coding = mode == MODE_PATCH
        root_path = self._require_coding() if coding else None
        surface = ALL_DELEGABLE_TOOLS if coding else DELEGABLE_TOOLS
        tools = tuple(sorted(set(tools)))
        if any(name not in surface for name in tools):
            raise AgentError("delegation_tool_not_delegable")
        workspace_start: tuple[str, str] | None = None
        parsed_start = _parse_start_argument(start)
        if parsed_start is not None:
            if not coding:
                raise AgentError("delegation_start_requires_patch_mode")
            kind, reference = parsed_start
            if kind == "commit":
                workspace_start = ("commit", resolve_commit_ref(root_path, reference))
            else:
                record = self._snapshots.require(reference, owner=str(thread_id))
                workspace_start = ("snapshot", record.snapshot_id)
        elif coding:
            workspace_start = ("workspace", _workspace_identity_ref(root_path))
        # 没声明工具 = 该模式下的整个工具面(而不是"不限制")。
        tool_scope = tools or tuple(sorted(CODING_TOOLS if coding else DELEGABLE_TOOLS))
        return turn, thread_id, tool_scope, workspace_start, idempotency_key

    def _bound_agent_for_turn(self, turn) -> AgentRecord | None:
        """The agent whose mailbox message deterministically binds this Turn."""

        try:
            thread = self._runtime.get_thread(turn.thread_id)
        except Exception:
            return None
        ref = getattr(thread, "workspace_ref", "")
        if not isinstance(ref, str) or not ref.startswith(CHILD_THREAD_WORKSPACE_PREFIX):
            return None
        try:
            agent_id = UUID(ref[len(CHILD_THREAD_WORKSPACE_PREFIX):])
            messages = self._control.mailbox.load(agent_id)
        except Exception:
            return None
        if not any(
            child_turn_id(message.message_id) == turn.turn_id
            for message in messages
        ):
            return None
        try:
            return self._control.graph.load(agent_id)
        except Exception:
            return None

    def _dispatch_parent(self, turn) -> tuple[AgentRecord, UUID]:
        """Resolve the durable parent Agent and its live run for this Turn.

        A Turn bound to a root Agent's mailbox dispatches as that root (this is
        how a scheduler-managed parent turn works).  A session Turn falls back
        to the session root keyed by its thread.
        """

        bound = self._bound_agent_for_turn(turn)
        if bound is not None:
            if bound.parent_agent_id is not None:
                raise AgentError("delegation_nested_unsupported")
            if bound.state is not AgentState.RUNNING or bound.run_id is None:
                raise AgentError("parent_agent_not_active")
            return bound, bound.run_id
        root, root_run = self._root_for_thread(turn.thread_id)
        return root, root_run.run_id

    def _dispatch_result(
        self, child: AgentRecord, message, workspace_start,
    ) -> dict[str, Any]:
        """The immediate receipt for an enqueued TASK; no child execution waits."""

        if child.state is AgentState.CREATED:
            state = "queued"
        else:
            state = child.state.value
        persisted_start = getattr(child, "workspace_start", None)
        if persisted_start is None:
            persisted_start = workspace_start
        return {
            "child_agent_id": str(child.agent_id),
            "child_state": state,
            "message_id": str(message.message_id),
            "turn_id": None,
            "result": "",
            "error_code": None,
            "slot_held": False,
            "patch": None,
            "tests": None,
            "start": (
                None
                if persisted_start is None
                else {"kind": persisted_start[0], "ref": persisted_start[1]}
            ),
        }

    def dispatch_delegation(
        self,
        *,
        turn_id,
        task: str,
        paths: tuple[str, ...] = (),
        tools: tuple[str, ...] = (),
        scopes: tuple[str, ...] = (),
        mode: str = MODE_RESEARCH,
        start: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Validate, spawn and enqueue one child TASK, then return immediately.

        The receipt carries the queued state and the mailbox message reference
        used to track the child.  Replaying the same dispatch call (same
        ``idempotency_key``) reuses the already registered Agent and message
        instead of spawning or enqueuing a second one.
        """

        turn, thread_id, tool_scope, workspace_start, idempotency_key = (
            self._prepare_dispatch(
                turn_id=turn_id, task=task, paths=paths, tools=tools,
                mode=mode, start=start, idempotency_key=idempotency_key,
            )
        )
        root, root_run_id = self._dispatch_parent(turn)
        existing = None
        existing_child = None
        existing_message = None
        if idempotency_key is not None:
            dispatch_key = idempotency_key
            existing = self._control.find_spawned(
                parent_agent_id=root.agent_id,
                semantic_idempotency_key=dispatch_key,
            )
            if existing is not None:
                # Validate the replay identity before recovery can write:
                # a rejected dispatch must leave the log untouched.
                existing_child = self._control.graph.load(existing.agent_id)
                expected_scope = tuple(sorted(set(paths)))
                if (
                    existing_child.scopes != tuple(sorted(set(scopes)))
                    or existing_child.change_scope != expected_scope
                    or existing_child.tool_scope != tool_scope
                    or getattr(existing_child, "workspace_start", None)
                    != workspace_start
                ):
                    raise AgentError("agent_spawn_idempotency_conflict")
                existing_message = next(
                    (
                        item
                        for item in self._control.mailbox.load(
                            existing_child.agent_id,
                        )
                        if item.idempotency_key == dispatch_key
                    ),
                    None,
                )
                if (
                    existing_message is not None
                    and existing_message.body_ref != task
                ):
                    raise AgentError("agent_spawn_idempotency_conflict")
        else:
            dispatch_key = f"delegate:{turn_id}:{self._counter + 1}"
        if str(thread_id) not in self._recovered_threads:
            # 首次拿到根后先恢复上次崩溃遗留的子回合事实,再开始新委派。
            self.recover_children(root.agent_id)
            self._recovered_threads.add(str(thread_id))
        if existing is not None:
            child = self._control.graph.load(existing.agent_id)
            message = next(
                (
                    item
                    for item in self._control.mailbox.load(child.agent_id)
                    if item.idempotency_key == dispatch_key
                ),
                None,
            )
            if message is None:
                message = self.dispatcher.dispatch(
                    parent_agent_id=root.agent_id,
                    child_agent_id=child.agent_id,
                    body_ref=task,
                    idempotency_key=dispatch_key,
                    parent_run_id=root_run_id,
                )
            return self._dispatch_result(child, message, workspace_start)
        next_counter = self._counter + 1
        child = self._control.spawn_agent(
            parent_agent_id=root.agent_id,
            parent_run_id=root_run_id,
            thread_id=thread_id,
            task_id=f"delegate-{next_counter}",
            principal_id=f"delegate-{next_counter}",
            scopes=tuple(sorted(set(scopes))),
            change_scope=tuple(sorted(set(paths))),
            tool_scope=tool_scope,
            workspace_start=workspace_start,
            context_mode=ContextMode.FRESH,
            semantic_idempotency_key=dispatch_key,
        )
        self._counter = next_counter
        child = self._control.graph.load(child.agent_id)
        message = self.dispatcher.dispatch(
            parent_agent_id=root.agent_id,
            child_agent_id=child.agent_id,
            body_ref=task,
            idempotency_key=dispatch_key,
            parent_run_id=root_run_id,
        )
        return self._dispatch_result(child, message, workspace_start)

    def run_delegation(
        self,
        *,
        turn_id,
        task: str,
        paths: tuple[str, ...] = (),
        tools: tuple[str, ...] = (),
        scopes: tuple[str, ...] = (),
        mode: str = MODE_RESEARCH,
        start: str | None = None,
        idempotency_key: str | None = None,
        wait: bool = True,
    ) -> dict[str, Any]:
        """真委派:签发/复用根 → 派生子 Agent → 等待子回合 → 回执。

        ``wait=False`` 时在入队后立即返回 :meth:`dispatch_delegation` 的
        "已入队 + 消息引用"回执；``wait=True``（默认）复用同一份校验、签发
        和入队语义，再等子回合收场并把结果转成回执。异步调用方在等待前通过
        :meth:`begin_child_wait` 记录要汇总的子任务集合，子任务终态落定后由
        :meth:`notify_child_settled` 恢复同一个父 Turn。

        只有会话自己的回合可以派单。子 Agent 的回合再派单时,按线程签发会话根
        会给子 Agent 另发一棵根权限完整的新树(子回合有自己的线程),绕开"子权限
        必须是父权限的子集"、委派深度和按根记账的额度。嵌套委派要按真正的父子
        树做;在那之前,子回合发出的派单一律拒绝,不签发任何东西。

        参数先全部验完再签发任何东西:被拒的派单零写入。``tools`` 必须是该
        模式可委派工具的子集,落成子 Agent 的持久 ``tool_scope``;``task`` 超长
        即拒绝。``mode="patch"`` 是编码子回合:``tools`` 留空时拿到读三个 +
        apply_patch + run_test_profile,``paths`` 是允许改动的范围(留空 = 不限制)。
        ``start`` 只在编码模式下有效:``commit:<ref>`` 从指定提交、
        ``snapshot:<id>`` 从本会话快照建立副本;省略用派单那一刻父级工作目录。
        实际用的起点(类型 + 标识)随 spawn 事件持久化。回执里的 ``tests`` 是
        子回合在自己副本上的测试证据。
        """

        receipt = self.dispatch_delegation(
            turn_id=turn_id, task=task, paths=paths, tools=tools,
            scopes=scopes, mode=mode, start=start,
            idempotency_key=idempotency_key,
        )
        if not wait:
            return receipt
        return self._finish_delegation(receipt)

    def _finish_delegation(self, receipt: dict[str, Any]) -> dict[str, Any]:
        """Drive/settle the child task named by a dispatch receipt."""

        child_agent_id = UUID(receipt["child_agent_id"])
        message_id = UUID(receipt["message_id"])
        outcome = self.scheduler.run_turn(child_agent_id)
        state = getattr(outcome, "state", "unknown")
        record = None
        take_result = getattr(self.turn_executor, "take_result", None)
        if callable(take_result):
            record = take_result(getattr(outcome, "turn_id", None))
        if record is None:
            record = self._durable_result(child_agent_id, message_id)
        if record is None:
            # 自带执行器的调用方:沿用它的"最后一次结果"。
            record = ChildResult(
                final_text=getattr(self.turn_executor, "last_final_text", None) or "",
                status=None,
            )
        if state == "idle" and record.status in ("completed", "failed", "cancelled"):
            # Idempotent replay of an already-settled child reports its final
            # state instead of the idle mailbox drain result.
            state = record.status
        error_code = (
            getattr(outcome, "error_code", None)
            or record.error_code
            or record.patch_error
        )
        return {
            "child_agent_id": str(child_agent_id),
            "child_state": state,
            "message_id": str(message_id),
            "turn_id": str(outcome.turn_id) if getattr(outcome, "turn_id", None) else None,
            "result": record.final_text or "",
            "error_code": error_code,
            "slot_held": bool(getattr(outcome, "slot_held", False)),
            "patch": record.patch,
            "tests": record.tests,
            "start": receipt.get("start"),
        }

    def run_delegation_waiting(
        self,
        *,
        turn_id,
        task: str,
        paths: tuple[str, ...] = (),
        tools: tuple[str, ...] = (),
        scopes: tuple[str, ...] = (),
        mode: str = MODE_RESEARCH,
        start: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Production tool path: enqueue immediately, wait via durable PAUSED.

        First pass persists the wait set and raises :class:`DelegationWaiting`
        so the Ledger releases the tool claim and the TurnWorker persists
        PAUSED before releasing its slot.  On the resumed replay of the exact
        same call the child is already terminal, so the durable handover result
        is returned without re-executing the child.
        """

        receipt = self.dispatch_delegation(
            turn_id=turn_id, task=task, paths=paths, tools=tools,
            scopes=scopes, mode=mode, start=start,
            idempotency_key=idempotency_key,
        )
        child = self._control.graph.load(UUID(receipt["child_agent_id"]))
        if child is not None and child.state in TERMINAL_AGENT_STATES:
            return self._finish_delegation(receipt)
        wait = self.begin_child_wait(
            parent_turn_id=turn_id, dispatches=[receipt],
        )
        raise DelegationWaiting(wait_id=wait["wait_id"])

    @property
    def slot_gate(self):
        """Shared slot accounting for session/parent TurnWorkers (#51)."""

        return self if self.slots is not None else None

    def acquire_turn_slot(self, turn_id) -> bool:
        return self.scheduler.acquire_turn_slot(turn_id)

    def release_turn_slot(self, turn_id) -> None:
        self.scheduler.release_turn_slot(turn_id)

    def advance_waiting_parent(self, parent_turn_id):
        """Run queued children of a parked parent until it is re-queued.

        Returns the parent Turn's current status.  When capacity is exhausted
        the parent stays PAUSED; the shared slot release path retries it from
        the durable wait set once capacity frees.  A child needing external
        settlement also leaves the parent parked for recovery.

        The command thread registers as this parent's active driver just like
        a background continuation: a release arriving meanwhile records a
        pending pass instead of launching a second advancer, and this call
        runs one more pass before it returns.
        """

        resolved_parent = UUID(str(parent_turn_id))
        current = threading.current_thread()
        # 后台已在推进同一个父回合时先等它结束，避免两个线程同时跑同一个
        # 子回合；后台线程自己回调到这里时不会自等。线程可能已登记但尚未
        # start()，此时不能直接 join（Python 会抛 RuntimeError），把推进留给
        # 那个即将启动的后台续跑。命令线程之间的推进不互相 join：另一个
        # 命令线程同样只是请求它结束前再推进一轮。
        active = self._active_parent_thread(resolved_parent)
        if active is not None and active is not current:
            with self._continuations_lock:
                background = active in self._continuation_started
            if background:
                if not self._join_active_continuation(active):
                    return self._parent_turn_status(resolved_parent)
            else:
                self._request_parent_redrive(resolved_parent)
                return self._parent_turn_status(resolved_parent)
        owned = False
        try:
            while True:
                with self._continuations_lock:
                    holder = self._parent_drivers.get(resolved_parent)
                    if holder is None:
                        if not owned:
                            # The command thread takes over just like a
                            # background driver: the advance request is made
                            # durable before the registration becomes visible,
                            # so a closing driver's cancel loses against it.
                            self._mark_parent_advance(resolved_parent)
                        self._parent_generation[resolved_parent] = (
                            self._parent_generation.get(
                                resolved_parent, 0,
                            ) + 1
                        )
                        self._parent_drivers[resolved_parent] = current
                        owned = True
                    elif holder is not current:
                        # A background continuation claimed the parent between
                        # the check above and this lock.
                        self._parent_redrive.add(resolved_parent)
                        return self._parent_turn_status(resolved_parent)
                    self._parent_redrive.discard(resolved_parent)
                status = self._advance_waiting_parent_pass(resolved_parent)
                drive_handoff = False
                with self._continuations_lock:
                    if resolved_parent in self._parent_redrive:
                        continue
                    if (
                        resolved_parent in self._parent_handoff
                        and status is TurnStatus.QUEUED
                    ):
                        # A failed driver handed this parent over to the
                        # command thread, which is standing in for the
                        # background continuation and must finish resuming it.
                        self._parent_handoff.discard(resolved_parent)
                        drive_handoff = True
                    elif owned and self._parent_drivers.get(
                        resolved_parent
                    ) is current:
                        self._parent_drivers.pop(resolved_parent, None)
                        owned = False
                        self._parent_handoff.discard(resolved_parent)
                    else:
                        self._parent_handoff.discard(resolved_parent)
                        return status
                if drive_handoff:
                    self._drive_resumed_parent(resolved_parent, inline=True)
                    status = self._parent_turn_status(resolved_parent)
                    pending = False
                    with self._continuations_lock:
                        if owned and self._parent_drivers.get(
                            resolved_parent
                        ) is current:
                            self._parent_drivers.pop(resolved_parent, None)
                            owned = False
                        if resolved_parent in self._parent_redrive:
                            self._parent_redrive.discard(resolved_parent)
                            pending = True
                    if pending:
                        try:
                            self._schedule_parent_advance(resolved_parent)
                        except Exception as exc:  # noqa: BLE001
                            _logger.warning(
                                "delegation handoff reschedule failed for %s: %r",
                                resolved_parent, exc,
                            )
                    return status
                return status
        except BaseException:
            pending = False
            with self._continuations_lock:
                self._parent_handoff.discard(resolved_parent)
                if owned and self._parent_drivers.get(
                    resolved_parent
                ) is current:
                    self._parent_drivers.pop(resolved_parent, None)
                    pending = resolved_parent in self._parent_redrive
                    self._parent_redrive.discard(resolved_parent)
            if pending:
                try:
                    self._schedule_parent_advance(resolved_parent)
                except Exception as exc:  # noqa: BLE001 - keep original error
                    _logger.warning(
                        "delegation advance reschedule failed for %s: %r",
                        resolved_parent, exc,
                    )
            raise

    def _parent_turn_status(self, parent_turn_id: UUID):
        try:
            return self._runtime.get_turn(parent_turn_id).status
        except AggregateNotFound:
            return None

    def _advance_waiting_parent_pass(self, resolved_parent: UUID):
        """One serialized advance pass for a parked parent."""

        for _ in range(16):
            try:
                turn = self._runtime.get_turn(resolved_parent)
            except AggregateNotFound:
                self._forget_waiting_parent(resolved_parent)
                return None
            if turn.status is not TurnStatus.PAUSED:
                if turn.is_terminal:
                    self._forget_waiting_parent(resolved_parent)
                return turn.status
            if self._pause_reason(resolved_parent) != "waiting_for_child":
                self._forget_waiting_parent(resolved_parent)
                return turn.status
            wait = self.waits.load_latest(resolved_parent)
            if wait is None:
                return turn.status
            trigger = self._fresh_ready_trigger(wait)
            if (
                trigger is not None
                or wait.ready_at is not None
                or self._wait_complete(wait)
            ):
                if self._resume_paused_parent(
                    resolved_parent, wait, trigger,
                ):
                    return self._runtime.get_turn(resolved_parent).status
            progressed = False
            for entry in wait.entries:
                child = self._control.graph.load(entry.child_agent_id)
                if child is None or child.state in TERMINAL_AGENT_STATES:
                    continue
                results = self.scheduler.run_ready(entry.child_agent_id)
                progressed = True
                current = self._runtime.get_turn(resolved_parent)
                if current.status is TurnStatus.QUEUED:
                    return current.status
                if results and results[-1].state in (
                    "deferred", "waiting", "approval", "outcome_unknown",
                ):
                    return current.status
            current = self._runtime.get_turn(resolved_parent)
            if current.status is TurnStatus.QUEUED:
                return current.status
            if not progressed:
                return current.status
        return self._runtime.get_turn(resolved_parent).status

    def _request_parent_redrive(self, parent_turn_id: UUID) -> bool:
        """Ask an active driver to run one more pass before it exits."""

        with self._continuations_lock:
            if parent_turn_id not in self._parent_drivers:
                return False
            self._parent_redrive.add(parent_turn_id)
            return True

    def register_parent_executor(self, executor: Callable[[UUID], object]) -> None:
        """Register the assembly-level way to continue a parked parent Turn.

        Unlike a per-command closure this is independent of the command that
        parked the parent and is wired when the execution plane is assembled,
        so a fresh process can drive a recovered parent as soon as it is up.
        """

        if not callable(executor):
            raise TypeError("parent executor must be callable")
        self._parent_executor = executor

    def register_parent_runner(
        self, parent_turn_id, runner: Callable[[UUID], object],
    ) -> None:
        """Register an explicit per-Turn override for the parent executor."""

        if not callable(runner):
            raise TypeError("parent runner must be callable")
        try:
            key = UUID(str(parent_turn_id))
        except (TypeError, ValueError):
            raise AgentError("delegation_wait_invalid") from None
        self._parent_runners[key] = runner

    def pause_reason(self, turn_id) -> str | None:
        """Durable last PAUSED reason for a Turn (None when never paused)."""

        return self._pause_reason(UUID(str(turn_id)))

    def _on_slot_released(self, key: str) -> None:
        """Run a release scan, remembering releases that arrive mid-scan.

        Re-entrant releases triggered by the scan itself must not recurse, but
        a release from another thread (or one that lands while the scan runs)
        cannot be dropped: it is remembered and the scan runs once more after
        the current pass finishes.
        """

        with self._release_scan_lock:
            self._release_scan_pending_keys.add(str(key))
            if self._release_scan_active:
                return
            self._release_scan_active = True
        try:
            while True:
                with self._release_scan_lock:
                    if not self._release_scan_pending_keys:
                        self._release_scan_active = False
                        return
                    released_keys = tuple(self._release_scan_pending_keys)
                    self._release_scan_pending_keys.clear()
                try:
                    self.resume_waiting_parents(released_keys=released_keys)
                except Exception as exc:  # noqa: BLE001 - release already applied
                    _logger.warning(
                        "delegation slot release scan failed: %r", exc,
                    )
        except BaseException:
            with self._release_scan_lock:
                self._release_scan_active = False
            raise

    def resume_waiting_parents(
        self,
        *,
        released_key: str | None = None,
        released_keys: Sequence[str] | None = None,
    ) -> tuple[UUID, ...]:
        """Retry parents parked on capacity when a shared slot is released.

        The in-process index of waiting parents is loaded from the durable wait
        sets on first use (so a fresh process still finds a parent left PAUSED
        after a restart) and maintained on registration/resume/terminal side.
        A release by one of the parent's own children rides the normal
        scheduler notification path; any other release also advances queued
        children and drives the resumed parent so it cannot stay parked or
        QUEUED holding the freed slot.  When several releases land before a
        rescan runs, any foreign key among them keeps ``drive`` enabled.
        """

        keys: set[str] = set()
        if released_key is not None:
            keys.add(str(released_key))
        if released_keys is not None:
            keys.update(str(key) for key in released_keys)
        resumed: list[UUID] = []
        for parent_turn_id in self._waiting_parent_ids():
            try:
                self._retry_waiting_parent(parent_turn_id, keys, resumed)
            except Exception as exc:  # noqa: BLE001 - other parents keep going
                # One parent's wait-stream/fence failure must not abort the
                # whole release scan: pending release keys are already cleared,
                # so other parked parents would miss this wakeup entirely.
                _logger.warning(
                    "delegation waiting-parent scan failed for %s: %r",
                    parent_turn_id, exc,
                )
        return tuple(resumed)

    def _retry_waiting_parent(
        self,
        parent_turn_id: UUID,
        keys: set[str],
        resumed: list[UUID],
    ) -> None:
        """Retry one parked parent; exceptions are isolated by the scan loop."""

        try:
            turn = self._runtime.get_turn(parent_turn_id)
        except AggregateNotFound:
            self._forget_waiting_parent(parent_turn_id)
            return
        if turn.status is not TurnStatus.PAUSED:
            # A scan can run between begin_child_wait and the worker
            # persisting PAUSED: a non-terminal Turn is still in flight,
            # so keep it in the index until it pauses or terminates.
            if turn.is_terminal:
                self._forget_waiting_parent(parent_turn_id)
            return
        if self._pause_reason(parent_turn_id) != "waiting_for_child":
            self._forget_waiting_parent(parent_turn_id)
            return
        wait = self.waits.load_latest(parent_turn_id)
        if wait is None:
            self._forget_waiting_parent(parent_turn_id)
            return
        own_keys = {str(parent_turn_id)}
        own_keys.update(
            str(child_turn_id(entry.child_message_id))
            for entry in wait.entries
        )
        drive = any(key not in own_keys for key in keys)
        trigger = self._fresh_ready_trigger(wait)
        if (
            trigger is not None
            or wait.ready_at is not None
            or self._wait_complete(wait)
        ):
            if self._resume_paused_parent(
                parent_turn_id, wait, trigger, drive=drive,
            ):
                resumed.append(parent_turn_id)
            return
        if drive and self._queued_children(wait):
            # A child that never started (its mailbox message is still
            # QUEUED) is only reachable through a capacity signal; hand its
            # execution to the background executor and let the normal
            # child-settled path resume and drive the parent afterwards.
            self._schedule_parent_advance(parent_turn_id)

    def _waiting_parent_ids(self) -> tuple[UUID, ...]:
        with self._waiting_parents_lock:
            if self._waiting_parents is None:
                self._waiting_parents = set(self.waits.waiting_parent_turns())
            return tuple(self._waiting_parents)

    def _remember_waiting_parent(self, parent_turn_id: UUID) -> None:
        with self._waiting_parents_lock:
            if self._waiting_parents is not None:
                self._waiting_parents.add(parent_turn_id)

    def _forget_waiting_parent(self, parent_turn_id: UUID) -> None:
        with self._waiting_parents_lock:
            if self._waiting_parents is not None:
                self._waiting_parents.discard(parent_turn_id)

    def _queued_children(self, wait) -> tuple[WaitEntry, ...]:
        """Entries whose child is not terminal and whose message is QUEUED."""

        queued: list[WaitEntry] = []
        for entry in wait.entries:
            child = self._control.graph.load(entry.child_agent_id)
            if child is None or child.state in TERMINAL_AGENT_STATES:
                continue
            messages = self._control.mailbox.load(entry.child_agent_id)
            if any(
                message.message_id == entry.child_message_id
                and message.status is MessageStatus.QUEUED
                for message in messages
            ):
                queued.append(entry)
        return tuple(queued)

    def _fresh_ready_trigger(self, wait) -> UUID | None:
        """A child whose RESULT arrived after this wait set was registered."""

        positions = persisted_message_positions(
            self._control.event_store, wait.parent_agent_id,
        )
        results = [
            message
            for message in self._control.mailbox.load(wait.parent_agent_id)
            if message.kind is MessageKind.RESULT
        ]
        for entry in wait.entries:
            for message in results:
                if message.from_agent_id != entry.child_agent_id:
                    continue
                position = positions.get(message.message_id)
                if (
                    position is not None
                    and position > wait.registered_position
                ):
                    return entry.child_agent_id
        return None

    def _resolve_parent_executor(
        self, parent_turn_id: UUID, turn,
    ) -> tuple[str, Callable[[], object]] | None:
        """How this parent Turn will be executed after it is re-queued."""

        if parent_turn_id in self._parent_runners:
            def run_registered():
                runner = self._parent_runners.pop(parent_turn_id, None)
                if runner is not None:
                    runner(parent_turn_id)
            return ("runner", run_registered)
        # A Turn deterministically bound to a scheduler-managed agent keeps
        # executing through that mailbox path; session Turns (no bound agent)
        # use the assembly-registered executor.
        bound = self._bound_agent_for_turn(turn)
        if bound is not None:
            return ("scheduler", lambda: self.scheduler.run_turn(bound.agent_id))
        executor = self._parent_executor
        if executor is not None:
            return ("runner", lambda: executor(parent_turn_id))
        return None

    def _resume_paused_parent(
        self, parent_turn_id, wait, trigger_child_id, *, drive: bool = False,
    ) -> bool:
        """Re-queue one parked parent; ``False`` when it cannot be resumed.

        The Turn is only moved out of PAUSED when an executor exists for it:
        otherwise it would sit QUEUED holding a slot nobody ever runs.
        """

        if self._wait_complete(wait) and wait.ready_at is None:
            self.waits.mark_ready(parent_turn_id)
        try:
            turn = self._runtime.get_turn(parent_turn_id)
        except AggregateNotFound:
            self._forget_waiting_parent(parent_turn_id)
            return False
        executor = self._resolve_parent_executor(parent_turn_id, turn)
        if executor is None:
            self._remember_waiting_parent(parent_turn_id)
            _logger.warning(
                "delegation parent resume skipped: no executor for %s",
                parent_turn_id,
            )
            return False
        try:
            resumed_state = self.scheduler.resume_turn(parent_turn_id)
        except AgentError as error:
            _logger.warning(
                "delegation parent resume deferred: %s", error.code,
            )
            self._remember_waiting_parent(parent_turn_id)
            return False
        if resumed_state is None:
            self._remember_waiting_parent(parent_turn_id)
            return False
        self.waits.mark_resumed(
            parent_turn_id, trigger_child_id=trigger_child_id,
        )
        self._forget_waiting_parent(parent_turn_id)
        if drive:
            self._start_parent_execution(parent_turn_id, executor)
        else:
            # A driver that owns this parent (on this thread or another) must
            # re-check the now-QUEUED Turn before it finishes.
            with self._continuations_lock:
                if parent_turn_id in self._parent_drivers:
                    self._parent_redrive.add(parent_turn_id)
        return True

    def _drive_resumed_parent(self, parent_turn_id: UUID, *, inline: bool = False) -> None:
        """Execute a just-resumed parent so it does not hold a slot unused.

        Production app turns run through the assembly-registered executor in a
        background thread; scheduler-bound parents (tests / child Turn paths)
        execute their delivered mailbox message through the scheduler.  A
        background continuation that already resumed the parent can run the
        executor inline on its own thread.
        """

        try:
            turn = self._runtime.get_turn(parent_turn_id)
        except AggregateNotFound:
            return
        executor = self._resolve_parent_executor(parent_turn_id, turn)
        if executor is None:
            _logger.warning(
                "delegation parent execution skipped: no executor for %s",
                parent_turn_id,
            )
            return
        self._start_parent_execution(parent_turn_id, executor, inline=inline)

    def _start_parent_execution(
        self,
        parent_turn_id: UUID,
        executor: tuple[str, Callable[[], object]],
        *,
        inline: bool = False,
    ) -> None:
        kind, run = executor
        current = threading.current_thread()
        with self._continuations_lock:
            active = self._parent_drivers.get(parent_turn_id)
            if active is not None and active is not current:
                # Another driver (command advance or continuation) owns this
                # parent.  Do not drop the resumed parent: mark a pending pass
                # so that driver re-checks the QUEUED Turn before it finishes.
                self._parent_redrive.add(parent_turn_id)
                return
        if kind == "scheduler" or inline or active is current:
            self._run_parent_executor(parent_turn_id, run)
            return
        self._schedule_parent_work(
            parent_turn_id,
            "continue",
            lambda: self._drive_parent_background(parent_turn_id),
        )

    def _continue_resumed_parent(self, parent_turn_id: UUID) -> None:
        """Drive one queued parent pass, resolved when the pass actually runs."""

        try:
            turn = self._runtime.get_turn(parent_turn_id)
        except AggregateNotFound:
            return
        if turn.status is not TurnStatus.QUEUED:
            return
        executor = self._resolve_parent_executor(parent_turn_id, turn)
        if executor is None:
            _logger.warning(
                "delegation parent execution skipped: no executor for %s",
                parent_turn_id,
            )
            return
        _kind, run = executor
        self._run_parent_executor(parent_turn_id, run)

    def _run_parent_executor(
        self, parent_turn_id: UUID, run: Callable[[], object],
    ) -> None:
        try:
            run()
        except Exception as exc:  # noqa: BLE001 - release path keeps going
            _logger.warning(
                "delegation parent execution failed: %r", exc,
            )

    def _schedule_parent_advance(self, parent_turn_id: UUID) -> bool:
        return self._schedule_parent_work(
            parent_turn_id, "advance",
            lambda: self._drive_parent_background(parent_turn_id),
        )

    def _active_parent_thread(self, parent_turn_id: UUID) -> threading.Thread | None:
        with self._continuations_lock:
            return self._parent_drivers.get(parent_turn_id)

    def _join_active_continuation(self, thread: threading.Thread) -> bool:
        """Join a registered continuation; ``False`` if it is not started yet.

        A thread is registered just before ``start()`` so concurrent waiters
        can find it.  Joining it before it starts raises RuntimeError, so wait
        for the target's start event first and let the caller skip its own
        pass when the thread has not even begun starting.
        """

        with self._continuations_lock:
            started = self._continuation_started.get(thread)
        if started is None:
            if thread.ident is None:
                return False
            thread.join()
            return True
        if not started.is_set():
            if thread.ident is None:
                return False
            started.wait()
        thread.join()
        return True

    def _schedule_parent_work(
        self,
        parent_turn_id: UUID,
        label: str,
        task: Callable[[], None],
        *,
        handoff_from_failure: bool = False,
    ) -> bool:
        with self._continuations_lock:
            if parent_turn_id in self._parent_drivers:
                # A request arriving while a driver is active is remembered
                # instead of spawning a concurrent advancer.
                self._parent_redrive.add(parent_turn_id)
                holder = self._parent_drivers[parent_turn_id]
                if (
                    handoff_from_failure
                    and holder not in self._continuation_started
                ):
                    # The active driver is a command thread, which would
                    # otherwise return with the parent QUEUED; tell it to run
                    # the resumed parent like a background continuation does.
                    self._parent_handoff.add(parent_turn_id)
                return False
            self._parent_handoff.discard(parent_turn_id)
            if label == "advance":
                # The durable advance request and the driver registration share
                # this critical section: a failing driver either sees this new
                # driver when it rechecks, or its cancel loses the wait-stream
                # version precondition.  A failure to persist the fence refuses
                # the takeover instead of registering an invisible driver.
                self._mark_parent_advance(parent_turn_id)
            started = threading.Event()

            def target() -> None:
                current = threading.current_thread()
                started.set()
                passes = 0
                failed = False
                try:
                    while True:
                        with self._continuations_lock:
                            self._parent_redrive.discard(parent_turn_id)
                        try:
                            task()
                        except Exception as exc:  # noqa: BLE001 - background work
                            # A failed pass is still an exit path: pending
                            # requests must be served before the driver stops,
                            # like a normal pass before the next check.
                            _logger.warning(
                                "delegation background %s failed: %r",
                                label, exc,
                            )
                            failed = True
                        passes += 1
                        with self._continuations_lock:
                            redrive = parent_turn_id in self._parent_redrive
                            if not redrive:
                                self._parent_redrive.discard(parent_turn_id)
                        if redrive and passes < 16:
                            failed = False
                            continue
                        break
                finally:
                    handoff = False
                    closing = False
                    with self._continuations_lock:
                        if self._parent_drivers.get(parent_turn_id) is current:
                            self._parent_drivers.pop(parent_turn_id, None)
                            # Atomically re-check the pending marker when the
                            # driver unregisters: a request arriving after the
                            # pre-exit check must be handed to a next driver.
                            if parent_turn_id in self._parent_redrive:
                                handoff = True
                        closing = failed and not handoff
                        if not handoff and not closing:
                            self._continuations.discard(current)
                            self._continuation_started.pop(current, None)
                    if closing:
                        try:
                            handoff = self._terminalize_failed_parent(
                                parent_turn_id, current,
                            )
                        finally:
                            if not handoff:
                                with self._continuations_lock:
                                    self._continuations.discard(current)
                                    self._continuation_started.pop(
                                        current, None,
                                    )
                    if handoff:
                        try:
                            self._schedule_parent_work(
                                parent_turn_id, label, task,
                                handoff_from_failure=True,
                            )
                        except Exception as exc:  # noqa: BLE001 - fence failed
                            # The takeover could not be fenced and was refused.
                            # Close the parent rather than leaving it parked with
                            # no driver; if it was already resumed to QUEUED, a
                            # continue driver needs no wait-stream fence.
                            _logger.warning(
                                "delegation background %s handoff failed: %r",
                                label, exc,
                            )
                            try:
                                queued = self._terminalize_failed_parent(
                                    parent_turn_id, current,
                                )
                                if queued:
                                    self._schedule_parent_work(
                                        parent_turn_id, "continue", task,
                                    )
                            except Exception as close_exc:  # noqa: BLE001
                                _logger.warning(
                                    "delegation parent handoff cleanup failed "
                                    "for %s: %r", parent_turn_id, close_exc,
                                )
                        finally:
                            with self._continuations_lock:
                                self._continuations.discard(current)
                                self._continuation_started.pop(current, None)
                    try:
                        final_turn = self._runtime.get_turn(parent_turn_id)
                    except AggregateNotFound:
                        final_turn = None
                    if final_turn is not None and final_turn.is_terminal:
                        # A terminal Turn must never keep a shared slot; a
                        # custom executor may return after settling the Turn.
                        self.scheduler.release_turn_slot(parent_turn_id)

            thread = threading.Thread(
                target=target,
                name=f"delegation-{label}-{str(parent_turn_id)[:8]}",
                daemon=True,
            )
            self._parent_drivers[parent_turn_id] = thread
            self._parent_generation[parent_turn_id] = (
                self._parent_generation.get(parent_turn_id, 0) + 1
            )
            self._continuations.add(thread)
            self._continuation_started[thread] = started
        try:
            thread.start()
        except BaseException:
            with self._continuations_lock:
                self._continuations.discard(thread)
                self._continuation_started.pop(thread, None)
                if self._parent_drivers.get(parent_turn_id) is thread:
                    self._parent_drivers.pop(parent_turn_id, None)
            raise
        return True

    def _mark_parent_advance(self, parent_turn_id: UUID) -> None:
        # Record the advance request durably before a driver is registered:
        # a failing driver closing this parent fences its cancel_turn on the
        # wait stream, so a release arriving late makes that cancel lose
        # atomically instead of cancelling a parent being driven again.
        #
        # Must be called under ``_continuations_lock``.  A failure propagates
        # to the caller, which must not register an unfenced driver.
        try:
            self.waits.mark_advance(parent_turn_id)
        except Exception as exc:  # noqa: BLE001 - fence failure is reported
            _logger.warning(
                "delegation advance signal failed for %s: %r",
                parent_turn_id, exc,
            )
            raise

    def _terminalize_failed_parent(
        self, parent_turn_id: UUID, current: threading.Thread,
    ) -> bool:
        """Terminate a parked parent whose background driver failed.

        The exception path has no pending request left to hand off; leaving
        the Turn PAUSED with a free slot and no driver would lose the wakeup
        forever.  ``turn.failed.v1`` is reserved for a RUNNING worker, so the
        operator cancel path closes the parked Turn instead.

        Returns ``True`` when another driver or a pending request took over
        while the failing driver was reading the Turn; the caller then
        schedules the normal driver path instead of cancelling a parent that
        someone else now owns.

        Takeover detection combines the driver registry with a per-parent
        generation that is bumped atomically with every driver registration
        (and the durable advance signal).  The generation is compared again
        after reading the wait head: a takeover that landed before the read
        makes the failing driver hand off, and one landing after it appends
        to the wait stream so the cancel loses its version precondition.
        """

        with self._continuations_lock:
            if self._parent_taken_over_lock(parent_turn_id, current):
                return True
            generation = self._parent_generation.get(parent_turn_id, 0)
        try:
            turn = self._runtime.get_turn(parent_turn_id)
        except AggregateNotFound:
            self._forget_waiting_parent(parent_turn_id)
            return False
        with self._continuations_lock:
            if self._parent_taken_over_lock(parent_turn_id, current) or (
                generation != self._parent_generation.get(parent_turn_id, 0)
            ):
                # A slot release arriving during the read registered a new
                # driver (or a pending pass); never cancel from the stale
                # PAUSED snapshot.
                return True
        if turn.is_terminal:
            self._forget_waiting_parent(parent_turn_id)
            return False
        if turn.status is not TurnStatus.PAUSED:
            # A concurrent resume already re-queued the Turn; let the normal
            # driver continue it rather than cancelling live work.
            return True
        wait = self.waits.load_latest(parent_turn_id)
        with self._continuations_lock:
            if self._parent_taken_over_lock(parent_turn_id, current) or (
                generation != self._parent_generation.get(parent_turn_id, 0)
            ):
                # The wait head read may have raced a takeover whose advance
                # event is now the head this driver just read; hand off instead
                # of cancelling a parent the new driver now owns.
                return True
        preconditions: tuple[StreamPrecondition, ...] = ()
        if wait is not None:
            from ..agents.turn_wait import wait_stream_id
            # A late advance request appends to the wait stream; requiring the
            # same head version makes this cancel lose atomically at commit.
            preconditions = (
                StreamPrecondition(wait_stream_id(parent_turn_id), wait.version),
            )
        try:
            self._runtime.cancel_turn(
                parent_turn_id,
                "delegation_driver_failed",
                expected_version=turn.version,
                stream_preconditions=preconditions,
            )
        except Exception as exc:  # noqa: BLE001 - diagnostic path
            _logger.warning(
                "delegation parent cancel failed for %s: %r",
                parent_turn_id, exc,
            )
            try:
                latest = self._runtime.get_turn(parent_turn_id)
            except AggregateNotFound:
                self._forget_waiting_parent(parent_turn_id)
                return False
            if latest.is_terminal:
                self._forget_waiting_parent(parent_turn_id)
                return False
            # The Turn advanced concurrently (or the cancel lost a race):
            # hand it to a fresh driver instead of leaving it with no driver.
            return True
        self._forget_waiting_parent(parent_turn_id)
        try:
            self._close_wait_children(parent_turn_id, reason="delegation_driver_failed")
        except Exception as exc:  # noqa: BLE001 - parent already terminal
            _logger.warning(
                "delegation failed-parent child cleanup failed for %s: %r",
                parent_turn_id, exc,
            )
        return False

    def _parent_taken_over_lock(
        self, parent_turn_id: UUID, current: threading.Thread,
    ) -> bool:
        """Whether another driver or a pending pass owns the parent now.

        Caller holds ``_continuations_lock``.
        """

        holder = self._parent_drivers.get(parent_turn_id)
        return (
            holder is not None and holder is not current
        ) or parent_turn_id in self._parent_redrive

    def _close_wait_children(self, parent_turn_id: UUID, *, reason: str) -> None:
        """Cancel children still pending when their parent was closed.

        A failing driver terminalizes its parked parent with ``cancel_turn``;
        children in that parent's wait set would otherwise stay CREATED (or
        keep a QUEUED TASK forever) with nobody left to drive them.  Each child
        is cancelled through the normal control-plane message commands and
        settled as CANCELLED with ``reason``; a failure on one child is logged
        so it never blocks closing the others.
        """

        wait = self.waits.load_latest(parent_turn_id)
        if wait is None:
            return
        for entry in wait.entries:
            try:
                self._close_wait_child(parent_turn_id, entry, reason=reason)
            except Exception as exc:  # noqa: BLE001 - best effort per child
                _logger.warning(
                    "delegation child cleanup failed for %s: %r",
                    entry.child_agent_id, exc,
                )

    def _close_wait_child(
        self, parent_turn_id: UUID, entry: WaitEntry, *, reason: str,
    ) -> None:
        agent_id = entry.child_agent_id
        record = self._control.graph.load(agent_id)
        if record is not None and record.state not in TERMINAL_AGENT_STATES:
            self._cancel_child_messages(parent_turn_id, record, reason=reason)
            current = self._control.graph.load(agent_id)
            if current is not None and current.state not in TERMINAL_AGENT_STATES:
                self._settle_cancelled_child(current, reason=reason)
        self._cancel_child_turn(entry, reason=reason)

    def _cancel_child_messages(
        self, parent_turn_id: UUID, record: AgentRecord, *, reason: str,
    ) -> None:
        agent_id = record.agent_id
        actor = Principal(record.principal_id, ("agents.resolve",))
        for message in self._control.mailbox.load(agent_id):
            if message.status in (MessageStatus.ACKED, MessageStatus.CANCELLED):
                continue
            try:
                if message.status in (
                    MessageStatus.QUEUED, MessageStatus.UNRESOLVED,
                ):
                    decision_id = uuid5(
                        NAMESPACE_URL,
                        "koawa-v2:delegation-cancel-child:"
                        + str(parent_turn_id)
                        + ":"
                        + str(message.message_id),
                    )
                    self._control.cancel_message(
                        agent_id,
                        message.message_id,
                        expected_delivery_attempt=message.delivery_attempt,
                        decision_id=decision_id,
                        actor=actor,
                        approval_id=None,
                        reason=reason,
                    )
                elif record.state is AgentState.RUNNING and record.run_id is not None:
                    if message.status is MessageStatus.DELIVERED:
                        self._control.record_message_result(
                            agent_id,
                            message.message_id,
                            run_id=record.run_id,
                            expected_delivery_attempt=message.delivery_attempt,
                            outcome="cancelled",
                        )
                    self._control.ack_message(
                        agent_id, message.message_id, run_id=record.run_id,
                    )
            except AgentError as error:
                _logger.warning(
                    "delegation child message cleanup failed for %s/%s: %s",
                    agent_id, message.message_id, error.code,
                )

    def _settle_cancelled_child(
        self, record: AgentRecord, *, reason: str,
    ) -> None:
        agent_id = record.agent_id
        snapshot = self._control.mailbox.snapshot(agent_id)
        if snapshot.unfinished():
            _logger.warning(
                "delegation child %s left unfinished messages: %s",
                agent_id,
                [message.status.value for message in snapshot.unfinished()],
            )
            return
        if record.state in (AgentState.CREATED, AgentState.WAITING):
            record = self._control.start_attempt(
                agent_id,
                expected_version=record.version,
                lease_seconds=3600,
            )
        if record.state is not AgentState.RUNNING or record.run_id is None:
            _logger.warning(
                "delegation child %s not terminal after cleanup: %s",
                agent_id, record.state.value,
            )
            return
        result_ref, result_digest = terminal_result_identity(
            agent_id,
            record.run_id,
            AgentState.CANCELLED,
            reason,
            snapshot.messages,
        )
        self._control.terminal(
            agent_id,
            run_id=record.run_id,
            expected_attempt=record.attempt,
            state=AgentState.CANCELLED,
            reason=reason,
            result_ref=result_ref,
            result_digest=result_digest,
            source_message_ids=tuple(
                message.message_id
                for message in snapshot.messages
                if message.status is MessageStatus.ACKED
            ),
        )

    def _cancel_child_turn(self, entry: WaitEntry, *, reason: str) -> None:
        try:
            turn = self._runtime.get_turn(child_turn_id(entry.child_message_id))
        except AggregateNotFound:
            return
        if turn.is_terminal:
            return
        try:
            cancelled = self._runtime.cancel_turn(
                turn.turn_id, reason, expected_version=turn.version,
            )
        except Exception as exc:  # noqa: BLE001 - best effort per child
            _logger.warning(
                "delegation child turn cleanup failed for %s: %r",
                turn.turn_id, exc,
            )
            return
        if not cancelled.is_terminal:
            _logger.warning(
                "delegation child turn %s not terminal after cleanup: %s",
                turn.turn_id, cancelled.status.value,
            )

    def wait_for_continuations(self, timeout: float | None = None) -> bool:
        """Wait until all background parent continuations finish.

        Returns ``True`` when no continuation is left running, ``False`` on
        timeout.  Used by probes/tests and teardown; production never waits on
        the releasing thread.  A continuation is registered just before its
        thread starts, so waiters first wait for the start event instead of
        joining a not-yet-started Thread.
        """

        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._continuations_lock:
                pending = tuple(
                    (thread, started)
                    for thread, started in self._continuation_started.items()
                    if thread is not threading.current_thread()
                )
            if not pending:
                return True
            for thread, started in pending:
                if deadline is None:
                    started.wait()
                    thread.join()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not started.wait(remaining):
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0 and thread.is_alive():
                    return False
                thread.join(max(0.0, remaining))
            with self._continuations_lock:
                if not any(
                    thread is not threading.current_thread()
                    for thread in self._continuations
                ):
                    return True
            if deadline is not None and time.monotonic() >= deadline:
                return False

    def _drive_parent_background(self, parent_turn_id: UUID) -> None:
        """Service one background pass from the parent's current durable state.

        A driver may be re-run because either an advance or a continue request
        arrived meanwhile; choosing by state keeps both kinds of pending
        requests from being swallowed by the driver's original task.
        """

        try:
            turn = self._runtime.get_turn(parent_turn_id)
        except AggregateNotFound:
            return
        if turn.status is TurnStatus.PAUSED:
            self._advance_parked_parent(parent_turn_id)
            return
        if turn.status is TurnStatus.QUEUED:
            self._continue_resumed_parent(parent_turn_id)

    def _advance_parked_parent(self, parent_turn_id: UUID) -> None:
        """Background advance for a parked parent whose child never started."""

        for _ in range(16):
            try:
                turn = self._runtime.get_turn(parent_turn_id)
            except AggregateNotFound:
                return
            if turn.status is TurnStatus.QUEUED:
                self._drive_resumed_parent(parent_turn_id, inline=True)
                return
            if turn.status is not TurnStatus.PAUSED:
                return
            if self._pause_reason(parent_turn_id) != "waiting_for_child":
                return
            wait = self.waits.load_latest(parent_turn_id)
            if wait is None:
                return
            trigger = self._fresh_ready_trigger(wait)
            if (
                trigger is not None
                or wait.ready_at is not None
                or self._wait_complete(wait)
            ):
                self._resume_paused_parent(
                    parent_turn_id, wait, trigger, drive=True,
                )
                return
            progressed = False
            for entry in self._queued_children(wait):
                result = self.scheduler.run_turn(entry.child_agent_id)
                progressed = True
                current = self._runtime.get_turn(parent_turn_id)
                if current.status is TurnStatus.QUEUED:
                    self._drive_resumed_parent(parent_turn_id, inline=True)
                    return
                if result.state in (
                    "deferred", "waiting", "approval", "outcome_unknown",
                ):
                    return
            current = self._runtime.get_turn(parent_turn_id)
            if current.status is TurnStatus.QUEUED:
                self._drive_resumed_parent(parent_turn_id, inline=True)
                return
            if not progressed:
                return

    def _durable_result(self, child_agent_id: UUID, message_id: UUID) -> ChildResult | None:
        """Rebuild a settled child's result without re-running it.

        Prefers the durably recorded handover result (which keeps the coding
        patch and test evidence across a crash); falls back to the mailbox
        summary only when no handover result was recorded.
        """

        recorded = None
        try:
            recorded = load_child_result(
                self._control.event_store,
                turn_id=child_turn_id(message_id),
            )
        except AgentError as error:
            _logger.warning("delegation child result replay invalid: %s", error.code)
        if recorded is not None and (
            recorded.child_agent_id is None
            or recorded.child_agent_id == str(child_agent_id)
        ):
            return _child_result_from_record(recorded)
        child = self._control.graph.load(child_agent_id)
        if child is None or child.state not in TERMINAL_AGENT_STATES:
            return None
        message = next(
            (
                item
                for item in self._control.mailbox.load(child_agent_id)
                if item.message_id == message_id
            ),
            None,
        )
        summary = None if message is None else message.result_summary
        if summary is None:
            summary = child.outcome
        return ChildResult(
            final_text=summary or "",
            status=child.state.value,
            patch_error=(
                None
                if message is None or not message.result_is_error
                else message.result_error_code
            ),
            error_code=(
                None
                if message is None or not message.result_is_error
                else message.result_error_code
            ),
        )

    # ------------------------------------------------------------------
    # #51 durable parent wait set, notification and ordered results
    # ------------------------------------------------------------------

    def begin_child_wait(
        self,
        *,
        parent_turn_id,
        dispatches: Sequence[Mapping[str, Any] | Sequence],
    ) -> dict[str, Any]:
        """Persist the set of child tasks this parent Turn aggregates.

        The wait set is written as typed events at the exact stream head
        version *before* the caller lets the scheduler persist PAUSED and
        release the Turn's execution slot.  Replaying the same set is
        idempotent; incremental dispatch extends the open set.
        """

        try:
            resolved_parent = UUID(str(parent_turn_id))
        except (TypeError, ValueError):
            raise AgentError("delegation_wait_invalid") from None
        try:
            items = tuple(dispatches)
        except TypeError:
            raise AgentError("delegation_wait_invalid") from None
        try:
            turn = self._runtime.get_turn(resolved_parent)
        except AggregateNotFound:
            raise AgentError("delegation_wait_turn_missing") from None
        entries: list[WaitEntry] = []
        parent_ids: set[UUID] = set()
        for item in items:
            entry = _wait_entry_from_dispatch(item)
            child_id = entry.child_agent_id
            message_id = entry.child_message_id
            child = self._control.graph.load(child_id)
            if child is None:
                raise AgentError("delegation_wait_child_missing")
            if child.parent_agent_id is None:
                raise AgentError("delegation_wait_parent_invalid")
            if not any(
                message.message_id == message_id
                for message in self._control.mailbox.load(child_id)
            ):
                raise AgentError("delegation_wait_message_missing")
            parent_ids.add(child.parent_agent_id)
            entries.append(entry)
        if not entries or len(parent_ids) != 1:
            raise AgentError("delegation_wait_parent_invalid")
        parent_agent_id = next(iter(parent_ids))
        bound = self._bound_agent_for_turn(turn)
        if bound is not None and bound.agent_id != parent_agent_id:
            raise AgentError("delegation_wait_parent_invalid")
        wait = self.waits.register_wait(
            parent_turn_id=resolved_parent,
            parent_agent_id=parent_agent_id,
            entries=tuple(entries),
        )
        self._remember_waiting_parent(resolved_parent)
        return wait.to_document()

    def _wait_complete(self, wait) -> bool:
        for entry in wait.entries:
            child = self._control.graph.load(entry.child_agent_id)
            if child is None or child.state not in TERMINAL_AGENT_STATES:
                return False
            if not result_ready(
                self._control, wait.parent_agent_id, entry.child_agent_id,
            ):
                return False
        return True

    def ordered_child_results(self, parent_turn_id) -> list[dict[str, Any]]:
        """Results already in the parent mailbox, ordered by persisted delivery
        time and then mailbox sequence (the durable tie-breaker)."""

        resolved_parent = UUID(str(parent_turn_id))
        wait = self.waits.load_latest(resolved_parent)
        if wait is None:
            return []
        child_ids = {entry.child_agent_id for entry in wait.entries}
        messages = [
            message
            for message in self._control.mailbox.load(wait.parent_agent_id)
            if message.kind is MessageKind.RESULT
            and message.from_agent_id in child_ids
        ]
        times = persisted_message_times(
            self._control.event_store, wait.parent_agent_id,
        )
        ordered = sorted(
            messages,
            key=lambda message: (
                times.get(message.message_id) is None,
                times.get(message.message_id)
                if times.get(message.message_id) is not None
                else _EPOCH,
                message.sequence,
            ),
        )
        results = []
        for message in ordered:
            child = self._control.graph.load(message.from_agent_id)
            child_messages = (
                self._control.mailbox.load(message.from_agent_id)
                if child is not None else []
            )
            summary = next(
                (
                    item.result_summary
                    for item in child_messages
                    if item.result_summary is not None
                    and item.status.value in ("acked", "result_recorded")
                ),
                None,
            )
            error_code = next(
                (
                    item.result_error_code
                    for item in child_messages
                    if item.result_error_code is not None
                ),
                None,
            )
            delivered_at = times.get(message.message_id)
            results.append({
                "message_id": str(message.message_id),
                "child_agent_id": str(message.from_agent_id),
                "sequence": message.sequence,
                "delivered_at": (
                    None if delivered_at is None else delivered_at.isoformat()
                ),
                "child_state": (
                    None if child is None else child.state.value
                ),
                "result_ref": message.body_ref,
                "result": summary,
                "error_code": error_code,
                "status": message.status.value,
                "is_error": message.result_is_error,
            })
        return results

    def child_wait_document(self, parent_turn_id) -> dict[str, Any] | None:
        """Current durable wait set, completeness and ordered results."""

        resolved_parent = UUID(str(parent_turn_id))
        wait = self.waits.load_latest(resolved_parent)
        if wait is None:
            return None
        document = wait.to_document()
        document["complete"] = self._wait_complete(wait)
        document["results"] = self.ordered_child_results(resolved_parent)
        return document

    def notify_child_settled(self, child_agent_id) -> tuple[UUID, ...]:
        """Notify waiting parents after a child reaches a final state.

        A single result that has reached the parent mailbox re-queues the
        same parent Turn so it can process that result first; the whole set
        is marked ready only once every child is terminal and every RESULT is
        present.  When the slot pool is full the parent stays PAUSED and the
        slot release path retries it from the durable wait set.
        """

        resolved_child = UUID(str(child_agent_id))
        resumed: list[UUID] = []
        for parent_turn_id in self.waits.waiters_for_child(resolved_child):
            wait = self.waits.load_latest(parent_turn_id)
            if wait is None:
                continue
            if not any(
                entry.child_agent_id == resolved_child for entry in wait.entries
            ):
                continue
            # A message that has not reached the parent mailbox yet cannot
            # wake it; the durable settlement will notify again if it is late.
            if not result_ready(
                self._control, wait.parent_agent_id, resolved_child,
            ):
                continue
            if self._wait_complete(wait) and wait.ready_at is None:
                self.waits.mark_ready(parent_turn_id)
            try:
                turn = self._runtime.get_turn(parent_turn_id)
            except AggregateNotFound:
                continue
            if turn.status is TurnStatus.PAUSED:
                if self._pause_reason(parent_turn_id) != "waiting_for_child":
                    continue
                # The parent may have re-paused after an earlier resume without
                # re-registering its wait set; keep it reachable from the slot
                # release scan when the resume below is refused for capacity.
                self._remember_waiting_parent(parent_turn_id)
                if self._resume_paused_parent(
                    parent_turn_id, wait, resolved_child,
                ):
                    resumed.append(parent_turn_id)
        return tuple(resumed)

    def _notify_child_settled(self, child_agent_id: UUID) -> None:
        self.notify_child_settled(child_agent_id)

    def _pause_reason(self, turn_id: UUID) -> str | None:
        reason = None
        cursor = -1
        while True:
            page = self._control.event_store.read_stream(
                StreamId("turn", turn_id), after_version=cursor, limit=500,
            )
            for event in page:
                if event.event_type == TURN_PAUSED:
                    value = event.payload.get("reason")
                    reason = value if isinstance(value, str) else None
            if len(page) < 500:
                return reason
            cursor = page[-1].stream_version

    def _is_delegated_turn(self, turn) -> bool:
        """这次调用是否出自子 Agent 自己的回合。

        子回合的线程工作区引用是 ``agent:<子 Agent id>``。只有当该 Agent 的邮箱里
        确有一条消息与这个 Turn 按确定性 id 绑定,才认定是子回合——不凭引用前缀
        下结论。形似子线程却核实不了的,按子回合处理(失败闭合)。绑定到根 Agent
        的回合不是子回合(调度器驱动的父回合用它作为派单发起方)。
        """

        try:
            thread = self._runtime.get_thread(turn.thread_id)
        except Exception:
            return True
        if not thread.workspace_ref.startswith(CHILD_THREAD_WORKSPACE_PREFIX):
            return False
        try:
            agent_id = UUID(thread.workspace_ref[len(CHILD_THREAD_WORKSPACE_PREFIX):])
            messages = self._control.mailbox.load(agent_id)
        except Exception:
            return True
        if not any(
            child_turn_id(message.message_id) == turn.turn_id
            for message in messages
        ):
            return False
        try:
            record = self._control.graph.load(agent_id)
        except Exception:
            return True
        if record is None:
            return True
        return record.parent_agent_id is not None


#: ``dispatch_child_task`` 结果里给父 Agent 看的一句话说明,按子回合状态区分。
_OUTCOME_NOTES: Final[dict[str, str]] = {
    "completed": (
        "子 Agent 已完成只读调研回合;它没有修改任何文件,"
        "result 是它的结论,供本 Agent 继续任务使用。"
    ),
    "failed": "子回合失败,没有可用结论;error_code 是失败原因。是否换个做法重派由本 Agent 决定。",
    "queued": "子任务已入队,尚未执行;message_id 是用于跟踪的消息引用。",
    "running": "子回合仍在运行,尚无结论。",
    "waiting": "子回合仍在等待,尚无结论。",
    "approval": "子回合在等人工审批,尚无结论。",
    "deferred": "执行名额已满,子回合还在排队,尚未执行。",
    "outcome_unknown": "子回合的结果未知:不能当作已完成,也不要直接重派。",
}
_OUTCOME_NOTE_OTHER: Final[str] = "子回合没有执行,尚无结论。"

#: 编码子回合交回补丁时给父级的说明:真实目录还没变,落盘是父级的事。
_PATCH_HANDOVER_NOTE: Final[str] = (
    "子 Agent 在自己的隔离副本里改了 changed_files 里的文件;真实目录现在还"
    "没有任何变化。patch_json 已经在一份干净的样本上试放验证过:把它原样作为 "
    "patch_json 参数调用 apply_patch 就能落盘(审批与档位门照旧生效);不认可"
    "这些改动就不要调用。preview 是这份补丁的改动摘要。tests 是子回合在它自己"
    "的副本上运行测试的证据,只说明那一版副本:current_candidate_passed 为 true "
    "表示通过的那一版就是交回的这一版;side_effect_paths 是测试进程在副本里"
    "新建或改写、没有进入补丁的文件。落盘后规定测试仍由本 Agent 在真实目录上"
    "跑。result 是它的说明。"
)
#: 同上,但这次子回合没有测试面(配置里没有可用的测试 profile)。
_PATCH_HANDOVER_NOTE_NO_TESTS: Final[str] = (
    "子 Agent 在自己的隔离副本里改了 changed_files 里的文件;真实目录现在还"
    "没有任何变化。patch_json 已经在一份干净的样本上试放验证过:把它原样作为 "
    "patch_json 参数调用 apply_patch 就能落盘(审批与档位门照旧生效);不认可"
    "这些改动就不要调用。preview 是这份补丁的改动摘要。这次子回合没有测试面,"
    "这些改动没有在副本上测过;落盘后测试由本 Agent 来跑。result 是它的说明。"
)
_PATCH_NO_CHANGE_NOTE: Final[str] = (
    "子回合已完成,但没有改动任何文件;真实目录没有变化。result 是它的说明。"
)
_PATCH_REFUSED_NOTE: Final[str] = (
    "子回合已完成,但它交回的改动没有通过核对({code}),整份改动都没有交回,"
    "真实目录没有变化。可以修正 paths 或把任务拆小后重派,也可以自己改。"
    "result 是它的说明。"
)
_PATCH_CONFLICT_NOTE: Final[str] = (
    "子回合副本里改动的 {paths} 与你当前的候选冲突(派单之后候选上有了别的"
    "写入),这些改动没有进补丁,但 conflicts 每一项带 reason、operation 和"
    "子回合想改成的内容(content)。结合你候选上的 git_diff 判断重叠后:可以"
    "抛弃;要覆盖时按当前内容构造补丁落盘;也可以基于更新后的候选重新派单。"
    "无冲突的部分照常在 patch_json 里,已试放验证。result 是它的说明。"
)
_PATCH_STARTED_HANDOVER_NOTE: Final[str] = (
    " 这份补丁以你指定的起点({kind}:{ref})为基线生成,不按你当前工作目录"
    "核对冲突;只有当前候选与起点一致时才能原样落盘,否则请结合 git_diff "
    "判断后放弃、调整或基于当前候选重新派单。"
)


def _outcome_note(state: str, outcome: dict[str, Any]) -> str:
    patch = outcome.get("patch")
    if state != "completed" or patch is None:
        return _OUTCOME_NOTES.get(state, _OUTCOME_NOTE_OTHER)
    if outcome.get("error_code"):
        return _PATCH_REFUSED_NOTE.format(code=outcome["error_code"])
    if patch.conflicts:
        return _PATCH_CONFLICT_NOTE.format(
            paths="、".join(entry["path"] for entry in patch.conflicts),
        )
    if not patch.changed_files:
        return _PATCH_NO_CHANGE_NOTE
    if outcome.get("tests") is None:
        return _PATCH_HANDOVER_NOTE_NO_TESTS
    return _PATCH_HANDOVER_NOTE


def _dispatch_key_from_context(context) -> str | None:
    """Stable idempotency key for replaying one model tool call (#51).

    The key is derived from the durable Turn and the model call identity only
    when the execution context carries a ``call_ref``; ad-hoc callers without
    one keep the historical per-dispatch counter semantics.
    """

    call_ref = getattr(context, "call_ref", None)
    turn_id = getattr(context, "turn_id", None)
    if call_ref is None or turn_id is None:
        return None
    model_turn_id = getattr(call_ref, "model_turn_id", None)
    call_id = getattr(call_ref, "call_id", None)
    if model_turn_id is None or not isinstance(call_id, str) or not call_id:
        return None
    material = f"dispatch:{turn_id}:{model_turn_id}:{call_id}"
    return "dispatch:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


class DelegationTool:
    """``dispatch_child_task`` 工具处理器:把模型调用转成真委派。"""

    def __init__(self, delegation: ThreadDelegationRuntime) -> None:
        self._delegation = delegation

    def __call__(
        self,
        arguments: Any,
        *,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        try:
            options: dict[str, Any] = {
                "turn_id": context.turn_id,
                "task": arguments.task,
                "paths": tuple(arguments.paths) if arguments.paths else (),
                "tools": tuple(arguments.tools) if arguments.tools else (),
                "scopes": tuple(arguments.scopes) if arguments.scopes else (),
                "mode": getattr(arguments, "mode", MODE_RESEARCH) or MODE_RESEARCH,
            }
            start = getattr(arguments, "start", "")
            if start:
                options["start"] = start
            dispatch_key = _dispatch_key_from_context(context)
            if dispatch_key is not None:
                options["idempotency_key"] = dispatch_key
            waiting_runner = getattr(
                self._delegation, "run_delegation_waiting", None,
            )
            if (
                dispatch_key is not None
                and getattr(context, "execution_id", None) is not None
                and callable(waiting_runner)
            ):
                outcome = waiting_runner(**options)
            else:
                outcome = self._delegation.run_delegation(**options)
        except AgentError as error:
            return ToolExecutionResult(
                json.dumps(
                    {"error": {"code": error.code}},
                    ensure_ascii=False, sort_keys=True,
                ),
                is_error=True,
            )
        state = outcome["child_state"]
        payload: dict[str, Any] = {
            "child_agent_id": outcome["child_agent_id"],
            "child_state": state,
            "result": outcome["result"],
        }
        if outcome.get("start") is not None:
            payload["start"] = outcome["start"]
        patch = outcome.get("patch")
        if patch is not None:
            payload["changed_files"] = list(patch.changed_files)
            if patch.patch_json:
                payload["patch_json"] = patch.patch_json
                payload["patch_sha256"] = patch.patch_sha256
                payload["preview"] = patch.preview
            tests = outcome.get("tests")
            if tests is not None:
                # 只说明子回合自己那一版副本;真实目录的测试由父级落盘后自己跑。
                document = tests.to_document()
                payload["tests"] = document
                if patch.patch_sha256:
                    self._delegation.remember_handover(
                        context.run_id, patch.patch_sha256,
                        child_agent_id=outcome["child_agent_id"],
                        changed_files=list(patch.changed_files),
                        tests=document,
                    )
            if patch.conflicts:
                # #49 冲突流:冲突路径的改动没有进补丁;父级可以采纳无冲突的
                # 部分,冲突的部分基于更新后的候选重新派单。
                payload["conflicts"] = list(patch.conflicts)
        if outcome.get("error_code"):
            # 失败原因交给父级:父级据此决定重试还是换个做法。
            payload["error_code"] = outcome["error_code"]
        note = _outcome_note(state, outcome)
        start = outcome.get("start")
        if (
            isinstance(start, dict)
            and start.get("kind") in ("commit", "snapshot")
            and state == "completed"
            and patch is not None
            and patch.patch_json
        ):
            note += _PATCH_STARTED_HANDOVER_NOTE.format(
                kind=start["kind"], ref=start["ref"],
            )
        payload["note"] = note
        return ToolExecutionResult(
            json.dumps(payload, ensure_ascii=False, sort_keys=True)
        )


__all__ = [
    "ALL_DELEGABLE_TOOLS",
    "CODING_TOOLS",
    "DELEGABLE_TOOLS",
    "DELEGATION_MODES",
    "MAX_HANDOVER_PATCH_CHARS",
    "MAX_TASK_CHARS",
    "MODE_PATCH",
    "MODE_RESEARCH",
    "ChildResult",
    "CodingChildRunner",
    "DelegationArguments",
    "DelegationTool",
    "DelegationWaiting",
    "SingleShotChildProvider",
    "ThreadDelegationRuntime",
    "TurnWorkerChildExecutor",
]
