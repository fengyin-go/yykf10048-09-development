"""争议复核单领域服务：承载回执争议的提出异议、复核和重新结案。

复核单自身不直接改回执，签发结论时通过 closure.py 在同一次写事务内
更新回执、租约和本复核单；租约分配是结案终态的唯一办理方。
"""
from __future__ import annotations

from typing import Any

from app.services import closure
from app.services.base import BaseModuleService


class DisputeService(BaseModuleService):
    MODULE = "dispute"
    ENTITY = "争议复核单"
    OPERATION_TERM = "复核受理"
    ACTION_HOLD = None
    LIST_FIELDS = ["复核单编号", "关联租约", "原结案回执", "争议回执", "复核结论", "复核轮次",
                   "负责人", "附注"]
    REQUIRED_FIELDS = ["复核单编号", "关联租约", "原结案回执", "争议回执"]
    STATUS_ORDER = ["争议待复核", "复核中", "已驳回", "已维持原结案", "复核终结"]
    ACTION_RULES = {
        "受理复核": "复核中",
        "提交确认": "复核中",
        "复核确认": "已驳回",
        "复核拒绝": "已驳回",
        "重新结案": "已维持原结案",
        "复核终结": "复核终结",
    }
    ACTION_ALIASES = {
        "复核": "复核确认",
        "受理": "受理复核",
        "维持原结案": "重新结案",
        "结案": "重新结案",
    }
    NEGATIVE_ACTIONS = ["复核确认", "复核拒绝"]
    STATUS_KEEP_ACTIONS = ()
    MANAGED_ACTIONS = ("受理复核", "复核确认", "复核拒绝", "重新结案", "复核终结")
    DONE_STATUSES = ("复核终结",)
    RELATED_MODULES = (closure.CALLBACK, closure.LEASE)

    def validate_create(self, values: dict[str, Any]) -> str | None:
        lease_no = str(values.get("关联租约") or "")
        original_no = str(values.get("原结案回执") or "")
        disputed_no = str(values.get("争议回执") or "")
        lease = closure.lease_of(lease_no)
        if lease is None:
            return f"租约 {lease_no} 不存在"
        if closure.original_receipt_no(lease) != original_no:
            return f"原结案回执 {original_no} 与租约当前结案不一致"
        disputed = closure.receipt_of(disputed_no)
        if disputed is None:
            return f"争议回执 {disputed_no} 不存在"
        if str(disputed.get("关联租约", "")) != lease_no:
            return f"争议回执 {disputed_no} 不属于租约 {lease_no}"
        if closure.is_rejected(disputed):
            return f"争议回执 {disputed_no} 已被复核拒绝，不能再次提出争议"
        return None

    def _lease(self, sheet: dict[str, Any]) -> dict[str, Any] | None:
        return closure.lease_of(str(sheet.get("关联租约", "")))

    def _disputed_receipt(self, sheet: dict[str, Any]) -> dict[str, Any] | None:
        return closure.receipt_of(str(sheet.get("争议回执", "")))

    def on_managed_action(
        self, entry: dict[str, Any], action: str, remark: str | None
    ) -> tuple[str | None, str]:
        lease = self._lease(entry)
        if lease is None:
            return "复核单关联的租约不存在", ""

        if action == "受理复核":
            if str(entry.get("status")) not in ("争议待复核", "复核中"):
                return f"复核单当前为{entry.get('status')}，不能重复受理", ""
            if str(entry.get("复核轮次")) != str(closure.round_no(lease)):
                return "复核单属于上一轮结案，不能在本轮受理", ""
            if closure.ruling_issued(lease):
                return "本轮复核结论已签发，不能再次受理", ""
            if remark and not entry.get("复核意见"):
                entry["复核意见"] = remark
            entry["受理时间"] = closure.now_text()
            return None, f"争议复核单 {entry.get('复核单编号')} 已受理"

        if action in ("复核确认", "复核拒绝"):
            if action == "复核拒绝" and not (remark or "").strip():
                return "复核拒绝必须写明拒绝理由", ""
            receipt = self._disputed_receipt(entry)
            if receipt is None:
                return "复核单的争议回执不存在，无法复核", ""
            result, message = closure.issue_ruling(
                lease, entry, receipt,
                operator=closure.text(entry.get("负责人")),)
            if result is None:
                return message, ""
            if remark:
                entry["复核说明"] = remark
            return None, message

        if action == "重新结案":
            if str(entry.get("status")) not in ("已维持原结案", "复核终结"):
                return "复核结论尚未签发，不能重新结案", ""
            original_no = str(entry.get("原结案回执") or closure.original_receipt_no(lease))
            original = closure.receipt_of(original_no)
            if original is None:
                return f"原结案回执 {original_no} 不存在，无法重新结案", ""
            result, message = closure.close_with_receipt(lease, original)
            if result is None:
                return message, ""
            entry["重新结案时间"] = closure.now_text()
            return None, message

        if action == "复核终结":
            if str(entry.get("status")) not in (closure.REJECTED, "已维持原结案", "复核终结"):
                return "复核结论签发后才能终结复核单", ""
            closure.finalize_sheet(entry, reason=remark or "",
                                   operator=closure.text(entry.get("负责人")))
            return None, f"复核单 {entry.get('复核单编号')} 已复核终结"

        return f"动作「{action}」不属于{self.MODULE}可执行范围", ""
