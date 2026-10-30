"""用户可见流式输出的节点选择器。

一个工作流可能有多个“最终结果”节点（典型是条件分支各自一条），但一次运行
实际只会执行其中一条。请求进来时无法预知分支，因此这里不在入口预先选节点，
而是在运行过程中锁定第一个真正产生事件的目标节点。

公开 API 消费 ``answer`` 事件，渠道侧消费 ``node.delta``；两者的事件字段不同，
但选择规则一致，所以共用这个选择器。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence


@dataclass
class AnswerStreamSelector:
    """从若干候选节点里自动锁定实际执行的那个。

    - ``fixed_node_id`` 存在时保持旧的“调用方指定节点”语义；
    - 否则在 ``candidates`` 为空的旧图里不接受任何事件（避免把中间节点推给用户）；
    - 有候选时只接受候选节点，并在第一个事件到达时锁定，之后忽略其他节点。
    """

    candidates: Optional[Sequence[dict[str, str]]] = None
    fixed_node_id: Optional[str] = None
    event_type: str = "answer"
    active_node_id: Optional[str] = None
    active_node_title: str = ""
    announced: bool = False
    #: 第二个候选节点也发了事件：说明图里可能存在并行执行的最终节点。
    #: 调用方只记录诊断，不打断当前流，避免一个配置问题把整次运行变成失败。
    conflict_node_id: Optional[str] = None

    def __post_init__(self) -> None:
        self._titles = {
            str(item.get("id")): str(item.get("title") or "")
            for item in (self.candidates or [])
            if item.get("id")
        }
        if self.fixed_node_id:
            self.active_node_id = self.fixed_node_id
            self.active_node_title = self._titles.get(self.fixed_node_id, "")

    @property
    def source(self) -> str:
        if self.fixed_node_id:
            return "fixed"
        return "auto" if self.candidates else "none"

    def accept(self, event: Any) -> Optional[tuple[str, str, bool]]:
        """返回 ``(node_id, chunk, started)``；不属于本次输出目标则返回 None。"""
        if getattr(event, "type", "") != self.event_type:
            return None
        payload = getattr(event, "payload", None) or {}
        node_id = str(payload.get("node_id") or "")
        if not node_id:
            return None

        if self.fixed_node_id:
            if node_id != self.fixed_node_id:
                return None
        elif self.candidates:
            if self.active_node_id is None:
                if node_id not in self._titles:
                    return None
                self.active_node_id = node_id
                self.active_node_title = self._titles.get(node_id, "")
            elif node_id != self.active_node_id:
                self.conflict_node_id = node_id
                return None
        else:
            # 旧图没有候选信息时，宁可不输出，也不要把内部 LLM 的中间结果
            # 误推给最终用户。
            return None

        key = "chunk" if self.event_type == "answer" else "delta"
        chunk = payload.get(key)
        if not isinstance(chunk, str):
            chunk = ""
        started = not self.announced
        if not chunk and not started:
            return None
        self.announced = True
        return self.active_node_id or node_id, chunk, started
