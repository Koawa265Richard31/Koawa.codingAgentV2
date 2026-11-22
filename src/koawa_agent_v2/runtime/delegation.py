"""CLI 交流中的委派装配(#42):根 Agent 可真委派,子回合真执行。

三层职责,全部复用既有已测机制(TaskDispatcher/AgentScheduler/ChildTurnRecovery
的既有事件路径),本模块零新事件:

- ``SingleShotChildProvider`` —— 把模型客户端适配成调度器期望的
  ``provider.run(task, tool_allowlist)`` 形状:单发模型调用(子 Agent 继承
  父 Agent 的模型,单配置 v1,维护者确认 2026-11-22;无工具执行,输出
  调研/结论文本)。
- ``SingleShotTurnExecutor`` —— 调度器执行适配:ChildTurnRequest →
  ChildTurnOutcome(completed/failed),记录最近一次子回合文本供工具回执。
- ``DelegationTool`` —— ``dispatch_child_task`` 内置工具:父 Agent 在回合中
  调用;参数里的 scopes/change_scope 就是父 Agent 决定的子权限(必须 ⊆ 父
  权限,越界被既有 spawn 门拒绝);Runtime 固定发起方身份投递 TASK。
- ``ThreadDelegationRuntime`` —— 线程级惰性装配:每会话线程一次性签发根
  Agent(F2:thread 绑定 + owner 匹配),构造 TaskDispatcher、TurnSlotPool
  与 AgentScheduler,并阻塞执行子回合。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from ..execution.loop import ToolExecutionContext, ToolExecutionResult
from ..model.protocol import (
    InstructionMessage,
    InstructionRole,
    ModelRequest,
    UserMessage,
)
from ..model.stream import assemble_model_stream
from ..agents.graph import AgentError, AgentState, ContextMode
from ..agents.messages import MessageKind
from ..agents.scheduler import AgentScheduler, ChildTurnOutcome, ProviderChildTurnExecutor
from ..agents.turn_dispatch import TaskDispatcher
from ..agents.turn_slots import TurnSlotPool

_DELEGATE_SYSTEM = (
    "你是被父 Agent 委派的子 Agent。完成给定的调研/分析任务,"
    "以简洁的中文返回结构化结论(事实、依据、结论)。"
    "本档位为只读调研:不执行工具、不修改文件;"
    "声明的工具白名单仅作为权限边界的描述,不会被执行。"
)

MAX_BODY_REF_CHARS = 512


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
    """派单参数,对齐 multi-agent-turn-design.md:「任务、路径、工具和起点」。

    权限由父 Agent 决定,必须 ⊆ 父权限;起点快照 v1 只收参数面,
    完整快照谱系随 #36。
    """

    task: str
    paths: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    start_commit: str | None = None
    scopes: tuple[str, ...] = ()


class TurnWorkerChildExecutor:
    """子回合 = 完整回合:把 Scheduler 创建的子 Turn 交给真实 TurnWorker + AgentLoop。

    设计稿(受理节):Scheduler 领件后创建与 message_id 绑定的独立子 Turn,
    交给现有 TurnWorker 和 AgentLoop —— 子回合走与主回合相同的全部门
    (D22 claim / D5 验证 / R4 计量),读码、改码、跑测试在自己的线程里完成。
    模型继承父 Agent(单配置 v1,#42 决策);并发子回合的独立 Loop 谱系与
    workspace 隔离属 #36 后续。
    """

    def __init__(self, build_worker, runtime) -> None:
        self._build_worker = build_worker
        self._runtime = runtime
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
        error_code = f"d2:{result.turn.outcome}" if result.turn.outcome else None
        return ChildTurnOutcome(
            status="failed" if result.turn.status.value == "failed" else "unknown",
            result=final,
            error_code=error_code,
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
        max_in_flight: int = 4,
    ) -> None:
        self._control = control
        self._runtime = runtime
        self._client = client
        self._provider_name = provider
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._roots: dict[str, Any] = {}
        self._root_runs: dict[str, Any] = {}
        self._children: dict[str, Any] = {}
        self._counter = 0
        self._provider_adapter = SingleShotChildProvider(
            client, provider=provider, model=model,
            max_output_tokens=max_output_tokens,
        )
        self.dispatcher = TaskDispatcher(control)
        self.slots = TurnSlotPool(max_in_flight)
        self.turn_executor = TurnWorkerChildExecutor(None, runtime)
        self.scheduler = AgentScheduler(
            control,
            provider=self._provider_adapter,
            runtime=runtime,
            slots=self.slots,
            turn_executor=self.turn_executor,
            lease_seconds=3600,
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
            semantic_idempotency_key=f"session-root:{key}",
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
        """真委派:签发/复用根 → 派生子 Agent → 阻塞执行子回合 → 回执。"""

        turn = self._runtime.get_turn(turn_id)
        thread_id = turn.thread_id
        root, root_run = self._root_for_thread(thread_id)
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
        result_text = self.turn_executor.last_result or ""
        return {
            "child_agent_id": str(child.agent_id),
            "child_state": state,
            "message_id": str(message.message_id),
            "turn_id": str(outcome.turn_id) if getattr(outcome, "turn_id", None) else None,
            "result": result_text,
            "slot_held": bool(getattr(outcome, "slot_held", False)),
        }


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
                start_commit=arguments.start_commit,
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
        payload = {
            "child_agent_id": outcome["child_agent_id"],
            "child_state": outcome["child_state"],
            "result": outcome["result"],
            "note": (
                "子 Agent 已在父权限子集内完成委派回合;"
                "结果为子代理的调研结论,供本 Agent 继续任务使用。"
            ),
        }
        return ToolExecutionResult(
            json.dumps(payload, ensure_ascii=False, sort_keys=True)
        )


__all__ = [
    "DelegationArguments",
    "DelegationTool",
    "SingleShotChildProvider",
    "ThreadDelegationRuntime",
]
