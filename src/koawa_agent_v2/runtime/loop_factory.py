"""AgentLoop 工厂：把装配期参数集中一次，每个 Turn 构造独立实例。

``AgentLoop`` 持有单回合的可变状态（快照、成功写入集合、压缩 epoch）。并发
子回合如果复用同一个实例，就会互相污染，因此执行面统一通过本工厂生成
Loop。工厂只依赖 ``execution.loop`` / ``model`` 等下层模块，不感知档位、
应用层或工作区对象。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..execution.loop import AgentLoop, AgentLoopLimits
from ..model.stream import StreamLimits


@dataclass(frozen=True, slots=True)
class AgentLoopFactory:
    """一次装配的 Loop 参数集；``build`` 每次返回全新 ``AgentLoop``。"""

    client: object
    tool_executor: object
    completion_gate: object | None
    claim_gate: bool
    memory: object | None
    limits: AgentLoopLimits
    stream_limits: StreamLimits
    trace_sink: object | None
    correlation_id: object | None
    result_projection_publisher: object | None = None
    #: 工具面白名单：None = 整个已注册目录；否则每个 Loop 只看得见、只执行
    #: 名单内的工具（名字必须非空字符串，名单外的已注册工具不进入模型请求）。
    #: 被委派的子回合用它收窄工具面；执行器与策略引擎保持装配时的那一份。
    tool_allowlist: tuple[str, ...] | None = None
    disclosure_mode: object = None
    recipient: object = None

    def build(self, *, task_mode: bool = True, claim_gate: bool = False) -> AgentLoop:
        """构造一个独立 Loop。

        ``task_mode=False`` 是会话面：去掉 D5 completion gate，其余预算
        与 task 面一致；``task_mode=True`` 是任务面：保留工厂装配时的
        completion gate 与 D22 claim gate。任务面显式要求 claim gate 而工厂
        未启用时立即失败，避免静默降级成无 claim 校验的 Loop。
        """

        if task_mode:
            if claim_gate and not self.claim_gate:
                raise RuntimeError("claim_gate_requires_task_loop")
            return self._loop(
                completion_gate=self.completion_gate,
                claim_gate=self.claim_gate,
            )
        return self._loop(completion_gate=None, claim_gate=claim_gate)

    def __call__(self, *, task_mode: bool = True, claim_gate: bool = False) -> AgentLoop:
        return self.build(task_mode=task_mode, claim_gate=claim_gate)

    def _loop(self, *, completion_gate, claim_gate: bool) -> AgentLoop:
        return AgentLoop(
            self.client,
            tool_executor=self.tool_executor,
            completion_gate=completion_gate,
            claim_gate=claim_gate,
            memory=self.memory,
            limits=self.limits,
            stream_limits=self.stream_limits,
            trace_sink=self.trace_sink,
            correlation_id=self.correlation_id,
            result_projection_publisher=self.result_projection_publisher,
            tool_allowlist=self.tool_allowlist,
            **(
                {}
                if self.disclosure_mode is None
                else {
                    "disclosure_mode": self.disclosure_mode,
                    "recipient": self.recipient,
                }
            ),
        )


def build_agent_loop(
    factory: AgentLoopFactory,
    *,
    task_mode: bool = True,
    claim_gate: bool = False,
) -> AgentLoop:
    """工厂入口：每次调用都返回一个新的 ``AgentLoop`` 实例。"""

    if not isinstance(factory, AgentLoopFactory):
        raise TypeError("factory must be AgentLoopFactory")
    return factory.build(task_mode=task_mode, claim_gate=claim_gate)


__all__ = ["AgentLoopFactory", "build_agent_loop"]
