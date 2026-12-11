"""CLI 交流中的委派装配(#42):根 Agent 可真委派,子回合真执行。

三层职责,全部复用既有已测机制(TaskDispatcher/AgentScheduler/ChildTurnRecovery
的既有事件路径),本模块零新事件:

- ``SingleShotChildProvider`` —— 把模型客户端适配成调度器期望的
  ``provider.run(task, tool_allowlist)`` 形状(不执行工具的单发问答)。
- ``TurnWorkerChildExecutor`` —— 子回合执行适配:交给真实 TurnWorker。
- ``DelegationTool`` —— ``dispatch_child_task`` 内置工具;Runtime 固定发起
  方身份投递 TASK,权限必须 ⊆ 父权限。
- ``ThreadDelegationRuntime`` —— 线程级惰性装配:根 Agent 签发 + 调度器。

子回合契约(#36,v1 = 只读调研)
--------------------------------
父级派单时声明的 ``tools`` 落成子 Agent 的持久 ``tool_scope``,执行面按它裁剪
子回合的工具面:子回合只能用只读工具读仓库并把结论交回父级——不改文件、不
跑测试、不再派单。``paths`` 是给子回合的阅读重点提示(持久 ``change_scope``
照旧记录),``task`` 原样成为子回合的用户输入,只出现一次。子回合是会话面
回合(没有任务完成门):调研结论就是它的交付物,所以它不该、也不能拿出
"改了文件并验证过"的证据。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any, Final
from uuid import UUID, uuid4

from ..agents.graph import AgentError, AgentRecord, ContextMode
from ..agents.scheduler import (
    CHILD_THREAD_WORKSPACE_PREFIX,
    D11_READ_ONLY_TOOLS,
    AgentScheduler,
    ChildTurnOutcome,
    ChildTurnRequest,
    child_turn_id,
)
from ..agents.turn_dispatch import TaskDispatcher
from ..agents.turn_recovery import ChildTurnRecovery
from ..agents.turn_slots import TurnSlotPool
from ..control.models import TurnStatus
from ..execution.loop import ToolExecutionContext, ToolExecutionResult
from ..execution.worker import TurnWorker
from ..model.protocol import (
    InstructionMessage,
    InstructionRole,
    ModelRequest,
    UserMessage,
)
from ..model.stream import assemble_model_stream
from .loop_factory import build_agent_loop

_DELEGATE_SYSTEM = (
    "你是被父 Agent 委派的子 Agent,负责一项只读调研:阅读代码、回答问题、"
    "给出有依据的结论。\n"
    "你只能使用提供的只读工具。你不能修改文件、运行测试、提交或再派单——"
    "也不要声称自己做过这些;需要改动时,把建议写给父 Agent。\n"
    "用与任务相同的语言作答。结论要具体(文件路径、符号名、依据),只报告你"
    "实际读到的内容;读不到或不确定就如实说明。"
)

#: 被委派的子回合最多能拿到的工具:全部是只读工具。派单时声明的 ``tools``
#: 必须是它的子集;没声明时子回合拿到整个集合(再与当前档位实际注册的取交)。
DELEGABLE_TOOLS: Final[frozenset[str]] = (
    D11_READ_ONLY_TOOLS | frozenset({"repo_map", "git_status", "git_diff"})
)

#: 任务正文上限 = 邮箱 body_ref 上限(agents/message_service.py)。超过即明确
#: 拒绝,不截断:截断会让子回合拿到半份任务而不自知。
MAX_TASK_CHARS: Final[int] = 2048


def _session_root_key(thread_id) -> str:
    """会话根的语义键：同一线程只签发一个根 Agent，重启后也按它找回。"""

    return f"session-root:{thread_id}"


def _focus_context(change_scope: tuple[str, ...]) -> tuple[InstructionMessage, ...]:
    """父级声明的路径作为阅读重点提示交给子回合。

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


def _child_worker(assembled, *, initial_context, factory, system_prompt):
    """在装配好的运行时上构造一个子回合 worker。

    构造参数与 ``AssembledRuntime.build_worker`` 保持一致(同一个 runtime、
    模型标识、输出上限、检查点库、owner 与租约),只有两处不同:Loop 来自传入
    的工厂(工具面按白名单收窄),系统指令换成委派说明。

    子回合不带父回合那条档位"写目标"说明:它描述的是父回合的写入目标,对只读
    调研是噪声,对在隔离副本里改代码的子回合是错的。本模块因此不读也不改
    配置上的档位字段——档位词汇只属于 config / assembly / modes 门面;改
    配置去掉那条说明还会重跑配置校验,read_only 且没登记测试 profile 的
    配置会在派子回合时被拒。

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


class TurnWorkerChildExecutor:
    """子回合 = 完整回合:把 Scheduler 创建的子 Turn 交给真实 TurnWorker。

    子回合是只读调研:工具面按子 Agent 的持久 ``tool_scope`` 裁剪,且永远不
    超过 ``DELEGABLE_TOOLS``——名单为空(= 不限制)的子 Agent 在这里也只拿到
    只读调研面。名单从控制面读,不取调用方参数:重启后恢复的子回合按同一份
    持久事实重建工具面,落库过的名单外调用在恢复重放时同样被拒。

    ``starts_turn``:真实 ``TurnWorker.execute`` 自己从 QUEUED 启动 Turn,并写下
    恢复时要重放的执行种子与租约;调度器据此不再先启动一次(两边都启动即
    ``cannot start a turn in running``)。
    """

    starts_turn = True

    def __init__(self, runtime, *, child_record, build_worker=None) -> None:
        self._runtime = runtime
        # ``child_record(agent_id) -> AgentRecord``:子 Agent 的持久权限事实。
        self._child_record = child_record
        # ``build_worker(*, allowed_tools, initial_context) -> TurnWorker``。
        self._build_worker = build_worker
        self.last_final_text: str | None = None
        self.last_turn_status: str | None = None

    def set_builder(self, build_worker) -> None:
        """装配完成后回填 worker 工厂(attach 唯一入口,调度器持有本对象引用)。"""

        self._build_worker = build_worker

    @staticmethod
    def allowed_tools(tool_scope: tuple[str, ...]) -> frozenset[str]:
        """子回合的工具面:声明了名单就取交集,没声明就是整个只读调研面。"""

        declared = frozenset(tool_scope)
        return DELEGABLE_TOOLS & declared if declared else DELEGABLE_TOOLS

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
        worker = self._build_worker(
            allowed_tools=self.allowed_tools(child.tool_scope),
            initial_context=_focus_context(child.change_scope),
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
        # ``child_workspace``:装配层调用点仍在传,v1 的子回合是只读调研、
        # 与父回合读同一棵树,不准备子工作区,所以收下不用。
        del child_workspace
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
            TurnWorkerChildExecutor(
                runtime,
                child_record=self._child_record,
                build_worker=build_worker,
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
        )
        self.recovery = ChildTurnRecovery(
            control, runtime, slots=self.slots, lease_seconds=3600,
        )

    def _child_record(self, agent_id) -> AgentRecord:
        """子 Agent 的持久权限事实(工具面、路径、scopes)从控制面读。"""

        record = self._control.graph.load(agent_id)
        if record is None:
            raise AgentError("agent_missing")
        return record

    def attach(self, assembled) -> None:
        """装配完成后回填:子回合执行器改用真实 TurnWorker(完整回合)。

        调度器在构造时就持有本执行器引用(AgentScheduler._turn_executor),
        所以这里只回填 worker 工厂,不替换执行器对象。自带执行器的调用方
        (它没有 ``set_builder``)自己负责它的 worker 工厂。
        """

        set_builder = getattr(self.turn_executor, "set_builder", None)
        if set_builder is not None:
            set_builder(_scoped_builder(assembled))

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
        scopes: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """真委派:签发/复用根 → 派生子 Agent → 阻塞执行子回合 → 回执。

        只有会话自己的回合可以派单。子 Agent 的回合再派单时,按线程签发会话根
        会给子 Agent 另发一棵根权限完整的新树(子回合有自己的线程),绕开"子权限
        必须是父权限的子集"、委派深度和按根记账的额度。嵌套委派要按真正的父子
        树做;在那之前,子回合发出的派单一律拒绝,不签发任何东西。

        参数先全部验完再签发任何东西:被拒的派单零写入。``tools`` 必须是只读
        调研面的子集,落成子 Agent 的持久 ``tool_scope``;``task`` 超长即拒绝。
        """

        turn = self._runtime.get_turn(turn_id)
        thread_id = turn.thread_id
        if self._is_delegated_turn(turn):
            raise AgentError("delegation_nested_unsupported")
        if len(task) > MAX_TASK_CHARS:
            raise AgentError("delegation_task_too_long")
        tools = tuple(sorted(set(tools)))
        if any(name not in DELEGABLE_TOOLS for name in tools):
            raise AgentError("delegation_tool_not_delegable")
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
            # 没声明工具 = 整个只读调研面(而不是"不限制")。
            tool_scope=tools or tuple(sorted(DELEGABLE_TOOLS)),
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
            body_ref=task,
            idempotency_key=f"delegate:{turn_id}:{self._counter}",
            parent_run_id=root_run.run_id,
        )
        outcome = self.scheduler.run_turn(child.agent_id)
        state = getattr(outcome, "state", "unknown")
        result_text = getattr(self.turn_executor, "last_final_text", None) or ""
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
    "completed": (
        "子 Agent 已完成只读调研回合;它没有修改任何文件,"
        "result 是它的结论,供本 Agent 继续任务使用。"
    ),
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
        try:
            outcome = self._delegation.run_delegation(
                turn_id=context.turn_id,
                task=arguments.task,
                paths=tuple(arguments.paths) if arguments.paths else (),
                tools=tuple(arguments.tools) if arguments.tools else (),
                scopes=tuple(arguments.scopes) if arguments.scopes else (),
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
    "DELEGABLE_TOOLS",
    "DelegationArguments",
    "DelegationTool",
    "SingleShotChildProvider",
    "ThreadDelegationRuntime",
    "TurnWorkerChildExecutor",
]
