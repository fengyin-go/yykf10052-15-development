"""异常告警领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

除通用的告警确认 / 提交确认 / 撤回记录外，关联了在线验证续查受理单的场景告警
还支持「受理告警」「回查并续办（告警重试续办）」等动作，直接分派到
``app.services.recheck`` 的跨模块工作流，保证告警待办与续查状态一致。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.recheck import recheck_workflow


class AlertService(BaseModuleService):
    MODULE = "alert"
    ENTITY = "告警"
    OPERATION_TERM = "告警确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["告警编号", "告警类型", "告警时间", "处置状态", "负责人", "附注"]
    REQUIRED_FIELDS = ["告警编号", "告警类型", "告警时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"告警确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    #: 走批量续查工作流的特殊动作名 -> 工作流操作
    WORKFLOW_ACTIONS = {
        "受理告警": "accept",
        "告警受理": "accept",
        "回查并续办": "handle",
        "告警重试续办": "handle",
        "重试续办": "handle",
        "告警续办": "handle",
    }

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        workflow_op = self.WORKFLOW_ACTIONS.get(action)
        if workflow_op is None:
            return super().run_action(entry_id, action)

        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if not entry.get("续查受理号") and entry.get("来源") != "ocsp_recheck":
            return entry, "该告警未关联在线验证续查受理单，不能执行回查续办"

        ref = entry.get("告警编号") or entry_id
        if workflow_op == "accept":
            _snapshot, message = recheck_workflow.accept_alert(ref)
        else:
            _snapshot, message = recheck_workflow.handle_alert(ref)
        updated = self.get_entry(entry_id)
        return updated, message
