"""工作区写档位的最小出口白名单：声明式目的地 + 复用 D9 策略引擎。

本模块只做三件事，不复制 ``authorization.policy`` 的任何判定逻辑：

* :meth:`EgressAllowlist.from_declaration` 解析配置里声明的 HTTPS URL，产出
  去重排序后的 :class:`Origin` 元组；解析期间不做 DNS，也不触达网络。
* :meth:`EgressAllowlist.build_policy` 把白名单交给 :class:`PolicyEngine`。
  空白名单即网络禁用；声明了白名单但出口代理不可用时，判定由引擎给出
  ``proxy_required``（fail-closed）。
* :meth:`EgressAllowlist.resolve` 是 ``resolve_network_target`` 的薄包装，
  ``via_proxy`` 由声明的代理可用性决定，是否放行仍由 ``PolicyEngine`` 判定。

因此本模块不维护自己的 deny 表：``network_disabled`` / ``proxy_required`` /
``network_origin_denied`` 都来自 D9 引擎，错误码与既有策略面保持一致。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from ..authorization.policy import (
    DNSResolver,
    NetworkTarget,
    Origin,
    PolicyEngine,
    PolicyError,
    PolicyRule,
    normalize_https_url,
    origin_from_url,
    resolve_network_target,
)

POLICY_VERSION: Final[str] = "workspace-write-egress-v1"
MAX_ORIGINS: Final[int] = 128
MAX_DECLARATION_CHARS: Final[int] = 2048

__all__ = ["EgressAllowlist"]


@dataclass(frozen=True, slots=True)
class EgressAllowlist:
    """声明式出口白名单；``origins`` 为空表示该任务不允许任何网络目的地。"""

    origins: tuple[Origin, ...] = ()
    proxy_available: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.origins, tuple):
            raise TypeError("origins must be tuple")
        if any(not isinstance(origin, Origin) for origin in self.origins):
            raise TypeError("origins contains a non-Origin item")
        if not isinstance(self.proxy_available, bool):
            raise TypeError("proxy_available must be bool")
        origins = tuple(
            sorted(
                set(self.origins),
                key=lambda item: (item.scheme, item.host, item.port),
            )
        )
        if len(origins) > MAX_ORIGINS:
            raise PolicyError("egress_allowlist_too_large")
        object.__setattr__(self, "origins", origins)

    @property
    def enabled(self) -> bool:
        """是否声明了至少一个目的地；``False`` 等于本任务网络禁用。"""

        return bool(self.origins)

    @classmethod
    def from_declaration(
        cls,
        urls: Iterable[str],
        proxy_available: bool = False,
    ) -> "EgressAllowlist":
        """解析配置声明；只接受 HTTPS，重复目的地与非法写法都稳定拒绝。"""

        if not isinstance(proxy_available, bool):
            raise PolicyError("invalid_egress_allowlist")
        if isinstance(urls, (str, bytes, bytearray)) or not isinstance(
            urls, Iterable
        ):
            raise PolicyError("invalid_egress_allowlist")
        items = tuple(urls)
        if len(items) > MAX_ORIGINS:
            raise PolicyError("egress_allowlist_too_large")

        origins: list[Origin] = []
        for item in items:
            if (
                not isinstance(item, str)
                or not item
                or len(item) > MAX_DECLARATION_CHARS
            ):
                raise PolicyError("invalid_egress_allowlist")
            try:
                normalize_https_url(item)
                origin = origin_from_url(item)
            except PolicyError:
                raise PolicyError("invalid_egress_origin") from None
            except (TypeError, ValueError):
                raise PolicyError("invalid_egress_origin") from None
            if origin in origins:
                raise PolicyError("duplicate_egress_origin")
            origins.append(origin)
        return cls(tuple(origins), proxy_available=proxy_available)

    def build_policy(
        self, rules: Sequence[PolicyRule] = ()
    ) -> PolicyEngine:
        """构造本档位的策略引擎；``rules`` 只由调用方按任务授予。"""

        if isinstance(rules, (str, bytes, bytearray)) or not isinstance(
            rules, Iterable
        ):
            raise TypeError("rules must be an iterable of PolicyRule")
        return PolicyEngine(
            POLICY_VERSION,
            tuple(rules),
            network_enabled=bool(self.origins),
            proxy_required=True,
            allowed_origins=self.origins,
        )

    def resolve(self, url: str, resolver: DNSResolver) -> NetworkTarget:
        """解析目的地到一个全全局地址的 :class:`NetworkTarget`（不做审批）。"""

        return resolve_network_target(
            url, resolver, via_proxy=self.proxy_available
        )
