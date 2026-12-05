"""CLI 交流中的委派装配(#42):根 Agent 可真委派,子回合真执行。

三层职责,全部复用既有已测机制(TaskDispatcher/AgentScheduler/ChildTurnRecovery
的既有事件路径),本模块零新事件:

- ``SingleShotChildProvider`` —— 把模型客户端适配成调度器期望的
  ``provider.run(task, tool_allowlist)`` 形状(只读调研结论)。
- ``TurnWorkerChildExecutor`` —— 子回合执行适配:交给真实 TurnWorker。
- ``DelegationTool`` —— ``dispatch_child_task`` 内置工具;Runtime 固定发
  起方身份投递 TASK,权限必须 ⊆ 父权限。
- ``ThreadDelegationRuntime`` —— 线程级惰性装配:根 Agent 签发 + 调度器。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID, uuid4

from ..execution.loop import ToolExecutionContext, ToolExecutionResult
from ..model.protocol import (
    InstructionMessage,
    InstructionRole,
    ModelRequest,
    UserMessage,
)
from ..model.stream import assemble_model_stream
from ..agents.graph import AgentError, ContextMode
from ..agents.scheduler import (
    CHILD_THREAD_WORKSPACE_PREFIX,
    AgentScheduler,
    ChildTurnOutcome,
    child_turn_id,
)
from ..agents.turn_dispatch import TaskDispatcher
from ..agents.turn_recovery import ChildTurnRecovery
from ..agents.turn_slots import TurnSlotPool
from ..control.models import TurnStatus

_DELEGATE_SYSTEM = (
    "你是被父 Agent 委派的子 Agent。完成给定的调研/分析任务,"
    "以简洁的中文返回结构化结论(事实、依据、结论)。"
    "本档位为只读调研:不执行工具、不修改文件;"
    "声明的工具白名单仅作为权限边界的描述,不会被执行。"
)

MAX_BODY_REF_CHARS = 512


def _session_root_key(thread_id) -> str:
    """会话根的语义键：同一线程只签发一个根 Agent，重启后也按它找回。"""

    return f"session-root:{thread_id}"


class SingleShotChildProvider:
    """把模型客户端适配为 ``provider.run(task, tool_allowlist)`` 形状。

    子 Agent 继承父 Agent 的模型(单配置 v1,维护者确认 2026-11-22);
    ``tool_allowlist`` 仅作为权限边界声明写入子回合说明文本,v1 不执行工具。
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
                    content=(
                        f"任务:{task}\n\n"
                        f"本回合的工具白名单(只读边界,不执行):{allowlist}"
                    ),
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
    """派单参数:任务、路径、工具和起点;权限由父 Agent 决定且必须 ⊆ 父权限。"""

    task: str
    paths: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    # 空串等价于未声明起点（schema 只支持 string，故不用 None）。
    start_commit: str = ""
    scopes: tuple[str, ...] = ()


class TurnWorkerChildExecutor:
    """子回合 = 完整回合:把 Scheduler 创建的子 Turn 交给真实 TurnWorker。

    子回合走与主回合相同的全部门(D22 claim / D5 验证 / R4 计量);并发
    子回合的独立 Loop 谱系与 workspace 隔离属 #36 后续。

    ``starts_turn``:真实 ``TurnWorker.execute`` 自己从 QUEUED 启动 Turn,并写下
    恢复时要重放的执行种子与租约;调度器据此不再先启动一次(两边都启动即
    ``cannot start a turn in running``)。
    """

    starts_turn = True

    def __init__(self, build_worker, runtime, child_workspace=None) -> None:
        self._build_worker = build_worker
        self._runtime = runtime
        # 可选:在 build_worker 之前准备子回合工作区（workspace_write 交付
        # 接线）。失败即子回合失败，不重试、不投递。
        self._child_workspace = child_workspace
        self.last_final_text: str | None = None
        self.last_turn_status: str | None = None

    def set_builder(self, build_worker) -> None:
        """装配完成后回填 worker 工厂(attach 唯一入口,调度器持有本对象引用)。"""

        self._build_worker = build_worker

    def execute(self, request) -> ChildTurnOutcome:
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
        if self._child_workspace is not None:
            prepared = self._prepare_child_workspace(request, turn)
            if not prepared:
                return ChildTurnOutcome(
                    status="failed",
                    error_code="workspace_write_child_prepare_failed",
                )
        seed = UserMessage(
            input_id=f"delegate-task:{request.turn_id}",
            content=request.task_ref,
        )
        worker = self._build_worker(
            initial_context=(seed,),
            task_mode=True,
            claim_gate=True,
        )
        result = worker.execute(request.turn_id, turn.version)
        final = None
        if result.loop_result is not None and result.loop_result.final_text:
            final = result.loop_result.final_text.strip()
        self.last_final_text = final
        self.last_turn_status = result.turn.status.value
        if result.turn.status.value == "completed":
            return ChildTurnOutcome(status="completed", result=final or "")
        # 失败原因在 ``turn.error``；``turn.outcome`` 是成功摘要，失败时为空。
        # 既没完成也没失败的收场（取消、等待等）一律如实报结果未知：这是
        # 子回合结果词汇里合法的状态，``"unknown"`` 不是。
        failed = result.turn.status.value == "failed"
        return ChildTurnOutcome(
            status="failed" if failed else "outcome_unknown",
            result=final,
            error_code=result.turn.error,
        )

    def _prepare_child_workspace(self, request, turn) -> bool:
        """调用子工作区准备回调；异常或显式 False 都按失败闭合。"""

        try:
            prepared = self._child_workspace(
                parent_agent_id=request.parent_agent_id,
                agent_id=request.child_agent_id,
                run_id=turn.current_run_id,
            )
        except Exception:
            return False
        return prepared is not False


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
    ) -> None:
        self._control = control
        self._runtime = runtime
        self._roots: dict[str, Any] = {}
        self._root_runs: dict[str, Any] = {}
        self._recovered_threads: set[str] = set()
        self._counter = 0
        self._provider_adapter = SingleShotChildProvider(
            client, provider=provider, model=model,
            max_output_tokens=max_output_tokens,
        )
        self.dispatcher = TaskDispatcher(control)
        # None = 不设上限（slots=None）；否则全 Runtime 唯一一个 TurnSlotPool，
        # 同时交给调度器与恢复器，父子回合共享名额。
        self.slots = (
            None if max_in_flight is None else TurnSlotPool(max_in_flight)
        )
        self.turn_executor = (
            TurnWorkerChildExecutor(build_worker, runtime, child_workspace)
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
        )
        self.recovery = ChildTurnRecovery(
            control, runtime, slots=self.slots, lease_seconds=3600,
        )

    def attach(self, assembled) -> None:
        """装配完成后回填:子回合执行器改用真实 TurnWorker(完整回合)。

        调度器在构造时就持有本执行器引用(AgentScheduler._turn_executor),
        所以这里只回填 worker 工厂,不替换执行器对象。
        """

        self.turn_executor.set_builder(assembled.build_worker)

    @property
    def last_child_result(self) -> str | None:
        return self.turn_executor.last_final_text

    def recover_children(self, root_agent_id) -> tuple:
        """用既有 ChildTurnRecovery 逐个恢复根 Agent 的直接子 Agent（不执行）。"""

        return tuple(
            self.recovery.recover(record.agent_id)
            for record in self._control.graph.children(root_agent_id)
        )

    def recover_thread(self, thread_id) -> tuple:
        """恢复本线程根 Agent 的子回合；从未签发过根的线程返回空（不签发根）。

        根按线程的会话根键从控制面读取，不看进程内缓存：重启后缓存是空的，
        但已签发的根和它的子回合都还在，必须照样恢复。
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

    def run_delegation(
        self,
        *,
        turn_id,
        task: str,
        paths: tuple[str, ...] = (),
        tools: tuple[str, ...] = (),
        start_commit: str | None = None,
        scopes: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """真委派:签发/复用根 → 派生子 Agent → 阻塞执行子回合 → 回执。

        只有会话自己的回合可以派单。子 Agent 的回合再派单时,按线程签发会话根
        会给子 Agent 另发一棵根权限完整的新树(子回合有自己的线程),绕开"子权限
        必须是父权限的子集"、委派深度和按根记账的额度。嵌套委派要按真正的父子
        树做;在那之前,子回合发出的派单一律拒绝,不签发任何东西。
        """

        turn = self._runtime.get_turn(turn_id)
        thread_id = turn.thread_id
        if self._is_delegated_turn(turn):
            raise AgentError("delegation_nested_unsupported")
        root, root_run = self._root_for_thread(thread_id)
        if str(thread_id) not in self._recovered_threads:
            # 首次拿到根后先恢复上次崩溃遗留的子回合事实，再开始新委派。
            self.recover_children(root.agent_id)
            self._recovered_threads.add(str(thread_id))
        self._counter += 1
        delegate_name = f"delegate-{self._counter}"
        child = self._control.spawn_agent(
            parent_agent_id=root.agent_id,
            parent_run_id=root_run.run_id,
            task_id=f"delegate-{self._counter}",
            principal_id=delegate_name,
            scopes=tuple(sorted(set(scopes))),
            change_scope=tuple(sorted(set(paths))),
            context_mode=ContextMode.FRESH,
            semantic_idempotency_key=f"delegate:{turn_id}:{self._counter}",
        )
        child = self._control.graph.load(child.agent_id)
        child_run = self._control.start_attempt(
            child.agent_id,
            expected_version=child.version,
            lease_seconds=3600,
        )
        message = self.dispatcher.dispatch(
            parent_agent_id=root.agent_id,
            child_agent_id=child.agent_id,
            body_ref=task[:MAX_BODY_REF_CHARS],
            idempotency_key=f"delegate:{turn_id}:{self._counter}",
            parent_run_id=root_run.run_id,
        )
        outcome = self.scheduler.run_turn(child.agent_id)
        state = getattr(outcome, "state", "unknown")
        result_text = self.turn_executor.last_final_text or ""
        return {
            "child_agent_id": str(child.agent_id),
            "child_state": state,
            "message_id": str(message.message_id),
            "turn_id": str(outcome.turn_id) if getattr(outcome, "turn_id", None) else None,
            "result": result_text,
            "error_code": getattr(outcome, "error_code", None),
            "slot_held": bool(getattr(outcome, "slot_held", False)),
        }

    def _is_delegated_turn(self, turn) -> bool:
        """这次调用是否出自子 Agent 自己的回合。

        子回合的线程工作区引用是 ``agent:<子 Agent id>``。只有当该 Agent 的邮箱里
        确有一条消息与这个 Turn 按确定性 id 绑定,才认定是子回合——不凭引用前缀
        下结论。形似子线程却核实不了的,按子回合处理(失败闭合)。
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
        return any(
            child_turn_id(message.message_id) == turn.turn_id for message in messages
        )


#: ``dispatch_child_task`` 结果里给父 Agent 看的一句话说明，按子回合状态区分。
_OUTCOME_NOTES: Final[dict[str, str]] = {
    "completed": "子 Agent 已完成委派回合;result 是它的结论,供本 Agent 继续任务使用。",
    "failed": "子回合失败,没有可用结论;error_code 是失败原因。是否换个做法重派由本 Agent 决定。",
    "waiting": "子回合仍在等待,尚无结论。",
    "approval": "子回合在等人工审批,尚无结论。",
    "deferred": "执行名额已满,子回合还在排队,尚未执行。",
    "outcome_unknown": "子回合的结果未知:不能当作已完成,也不要直接重派。",
}
_OUTCOME_NOTE_OTHER: Final[str] = "子回合没有执行,尚无结论。"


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
        paths = tuple(arguments.paths) if arguments.paths else ()
        tools = tuple(arguments.tools) if arguments.tools else ()
        scopes = tuple(arguments.scopes) if arguments.scopes else ()
        change_scope = paths
        try:
            outcome = self._delegation.run_delegation(
                turn_id=context.turn_id,
                task=arguments.task,
                paths=paths,
                tools=tools,
                start_commit=arguments.start_commit or None,
                scopes=scopes,
            )
        except AgentError as error:
            return ToolExecutionResult(
                json.dumps(
                    {"error": {"code": error.code}},
                    ensure_ascii=False, sort_keys=True,
                ),
                is_error=True,
            )
        state = outcome["child_state"]
        payload = {
            "child_agent_id": outcome["child_agent_id"],
            "child_state": state,
            "result": outcome["result"],
            "note": _OUTCOME_NOTES.get(state, _OUTCOME_NOTE_OTHER),
        }
        if outcome.get("error_code"):
            # 失败原因交给父级:父级据此决定重试还是换个做法。
            payload["error_code"] = outcome["error_code"]
        return ToolExecutionResult(
            json.dumps(payload, ensure_ascii=False, sort_keys=True)
        )


__all__ = [
    "DelegationArguments",
    "DelegationTool",
    "SingleShotChildProvider",
    "ThreadDelegationRuntime",
]
