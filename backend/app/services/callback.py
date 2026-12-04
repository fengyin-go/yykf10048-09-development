"""回执核验领域服务：回执确认与争议复核的提出异议、复核和重新结案。

回执状态流转：
    草稿 / 待确认 / 已确认
        └─ 回执确认 / 提交确认        （原有流程）
    已结案 ← 结案（由租约分配按回执办结写入，见 closure.py）
    争议待复核 ← 提出异议
    已驳回   ← 复核拒绝（永久失去原结案资格）
    复核终结 ← 复核终结
"""
from __future__ import annotations

from typing import Any

from app.services import closure
from app.services.base import BaseModuleService


class CallbackService(BaseModuleService):
    MODULE = "callback"
    ENTITY = "回执"
    OPERATION_TERM = "回执确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["回执编号", "关联租约", "回执状态", "回执结果", "回执时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["回执编号", "关联租约", "回执状态"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回", "已结案", "争议待复核",
                    "已驳回", "复核终结"]
    ACTION_RULES = {
        "回执确认": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "提出异议": "争议待复核",
        "复核确认": "已驳回",
        "复核拒绝": "已驳回",
        "重新结案": "已结案",
        "补证办理": "已结案",
        "复核终结": "复核终结",
        "凭据补交": "已结案",
    }
    ACTION_ALIASES = {"复核": "复核确认", "补证": "补证办理"}
    NEGATIVE_ACTIONS = ["撤回记录", "复核确认", "复核拒绝"]
    STATUS_KEEP_ACTIONS = ()
    MANAGED_ACTIONS = ("提出异议", "复核确认", "复核拒绝", "重新结案", "补证办理",
                       "复核终结", "凭据补交")
    RELATED_MODULES = (closure.LEASE, closure.DISPUTE)
    DONE_STATUSES = ("已结案", "已驳回", "复核终结", "已撤回")

    def _sheet_for(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        number = str(entry.get("复核单编号") or "")
        if number:
            return closure.sheet_of(number)
        lease = closure.lease_of(str(entry.get("关联租约", "")))
        if lease and lease.get(closure.PENDING_SHEET_FIELD):
            return closure.sheet_of(str(lease[closure.PENDING_SHEET_FIELD]))
        return None

    def _lease_for(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        return closure.lease_of(str(entry.get("关联租约", "")))

    def on_managed_action(
        self, entry: dict[str, Any], action: str, remark: str | None
    ) -> tuple[str | None, str]:
        if action == "凭据补交":
            # 执行端按原回执编号补交凭据，回执必须已关联到租约。
            lease = self._lease_for(entry)
            if lease is None:
                return "回执关联的租约不存在", ""
            if str(entry.get("回执编号")) != closure.original_receipt_no(lease):
                return "只有原结案回执可以补交兑现凭据", ""
            delivered = (remark or "").strip() or "未说明"
            closure.record_evidence(
                entry, delivered=delivered, note=remark or "",
                operator=closure.text(entry.get("负责人")))
            return None, f"回执 {entry.get('回执编号')} 已补交结案兑现凭据"

        lease = self._lease_for(entry)
        if lease is None:
            return "回执关联的租约不存在，无法办理争议复核", ""

        if action == "提出异议":
            reason = (remark or "").strip()
            if not reason:
                return "提出异议必须写明异议理由", ""
            sheet, message = closure.open_dispute(
                lease, entry, operator=closure.text(entry.get("负责人")), reason=reason)
            if sheet is None:
                return message, ""
            return None, message

        if action in ("复核确认", "复核拒绝"):
            if action == "复核拒绝" and not (remark or "").strip():
                return "复核拒绝必须写明拒绝理由", ""
            sheet = self._sheet_for(entry)
            if sheet is None:
                return "找不到该回执对应的争议复核单", ""
            result, message = closure.issue_ruling(
                lease, sheet, entry,
                operator=closure.text(entry.get("负责人")),)
            if result is None:
                return message, ""
            if remark:
                sheet["复核说明"] = remark
            return None, message

        if action == "重新结案":
            if str(lease.get("status")) == "争议复核中":
                return "争议尚在复核中，不能重新结案", ""
            # 重新结案只复述原结案回执，不给迟到回执新的结案资格。
            if (
                closure.original_receipt_no(lease)
                and str(entry.get("回执编号")) != closure.original_receipt_no(lease)
            ):
                return (
                    f"租约原结案回执为 {closure.original_receipt_no(lease)}，"
                    f"{entry.get('回执编号')} 不能作为结案依据"
                ), ""
            receipt, message = closure.close_with_receipt(lease, entry)
            if receipt is None:
                return message, ""
            return None, message

        if action == "补证办理":
            if str(lease.get("status")) == "争议复核中":
                return "争议尚在复核中，不能办理补证", ""
            if str(entry.get("回执编号")) != closure.original_receipt_no(lease):
                return "只能按原结案回执编号办理补证", ""
            retrievable = entry.get("结果可取回") is not False
            if isinstance(remark, str) and "无法取回" in remark:
                retrievable = False
            receipt, message = closure.handle_supplement(
                entry, retrievable=retrievable, note=remark or "",
                operator=closure.text(entry.get("负责人")))
            return None, message

        if action == "复核终结":
            sheet = self._sheet_for(entry)
            if sheet is None:
                return "找不到该回执对应的争议复核单", ""
            if str(sheet.get("status")) not in (closure.REJECTED, "已维持原结案", closure.FINAL):
                return "复核结论签发后才能终结复核单", ""
            closure.finalize_sheet(sheet, reason=remark or "",
                                   operator=closure.text(entry.get("负责人")))
            return None, f"复核单 {sheet.get('复核单编号')} 已复核终结"

        return f"动作「{action}」不属于{self.MODULE}可执行范围", ""
