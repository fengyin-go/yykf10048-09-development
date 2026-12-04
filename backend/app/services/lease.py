"""租约分配领域服务：结案终态的唯一办理方。

租约按回执办结、按争议复核单受理结案请求，并把结果回写回执清单：
- 用成功回执办理结案后，租约固定记下原先采用的回执编号，历史结案可追溯；
- 同一租约的同一轮复核只签发一份结论；
- 复核拒绝不会动摇原结案回执，也不会让被拒回执重新获得结案资格。
"""
from __future__ import annotations

from typing import Any

from app.services import closure
from app.services.base import BaseModuleService


class LeaseService(BaseModuleService):
    def after_create(self, entry):
        from app.store import store
        ttype = entry.get("任务类型", "")
        for row in store.rows("quota"):
            if row.get("配额名称", "") == ttype:
                rem = int(row.get("剩余额度", 0))
                if rem <= 0:
                    entry["abnormal"] = True
                    entry["附注"] = "配额已用完"
                else:
                    row["剩余额度"] = str(rem - 1)
                break

    def after_action(self, entry, action):
        from app.store import store
        if action == "回收确认" or entry.get("status") == "已撤回":
            dr = store.rows("deadletter")
            did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
            dr.append({"id": did, "死信编号": f"DL-{entry['id']}",
                "原始队列": entry.get("任务类型", ""), "失败原因": "租约超时未确认",
                "重投次数": 0, "负责人": entry.get("负责人", ""), "附注": "",
                "status": "草稿", "pending": True, "abnormal": True})

    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["租约编号", "任务类型", "分配时间", "过期时间", "结案回执编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回", "已结案", "争议复核中"]
    ACTION_RULES = {
        "租约确认": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "按回执结案": "已结案",
        "受理结案请求": "争议复核中",
        "签发复核结论": "已结案",
        "重新结案": "已结案",
    }
    ACTION_ALIASES = {
        "结案": "按回执结案",
        "受理争议复核": "受理结案请求",
        "复核": "签发复核结论",
        "复核确认": "签发复核结论",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]
    STATUS_KEEP_ACTIONS = ()
    MANAGED_ACTIONS = ("按回执结案", "受理结案请求", "签发复核结论", "重新结案")
    DONE_STATUSES = ("已结案", "已撤回")
    RELATED_MODULES = (closure.CALLBACK, closure.DISPUTE, "deadletter", "quota")

    def _receipt(self, lease: dict[str, Any], value: str | None) -> dict[str, Any] | None:
        number = (value or "").strip()
        if number:
            receipt = closure.receipt_of(number)
            if receipt:
                return receipt
        return None

    def _sheet(self, lease: dict[str, Any], value: str | None) -> dict[str, Any] | None:
        number = (value or "").strip()
        if number:
            return closure.sheet_of(number)
        pending = str(lease.get(closure.PENDING_SHEET_FIELD) or "")
        return closure.sheet_of(pending) if pending else None

    def on_managed_action(
        self, entry: dict[str, Any], action: str, remark: str | None
    ) -> tuple[str | None, str]:
        text = (remark or "").strip()

        if action == "按回执结案":
            number = self._first_token(text) or closure.original_receipt_no(entry)
            receipt = self._receipt(entry, number)
            if receipt is None:
                return "缺少回执编号，无法办理结案", ""
            result, message = closure.close_with_receipt(entry, receipt)
            if result is None:
                return message, ""
            return None, message

        if action == "受理结案请求":
            sheet = self._sheet(entry, self._first_token(text))
            if sheet is None:
                return "缺少争议复核单编号，无法受理结案请求", ""
            receipt = closure.receipt_of(str(sheet.get("争议回执", "")))
            if receipt is None:
                return "复核单的争议回执不存在，无法受理", ""
            if str(sheet.get("status")) not in (closure.OPEN, closure.REVIEWING):
                return f"复核单当前为{sheet.get('status')}，不能受理结案请求", ""
            sheet["结案请求受理人"] = closure.text(entry.get("负责人"))
            sheet["结案请求受理时间"] = closure.now_text()
            receipt["结案请求受理"] = closure.now_text()
            if str(entry.get("status")) == closure.CLOSED:
                # 复核进行中，租约仍保留原结案依据，只把复核单挂到本轮。
                entry[closure.PENDING_SHEET_FIELD] = str(sheet.get("复核单编号"))
                entry["status"] = "争议复核中"
                entry["pending"] = True
                entry["abnormal"] = True
                return None, f"租约 {entry.get('租约编号')} 已受理复核单 {sheet.get('复核单编号')}"
            return None, f"租约 {entry.get('租约编号')} 已按复核单 {sheet.get('复核单编号')} 受理结案请求"

        if action == "签发复核结论":
            sheet = self._sheet(entry, self._first_token(text))
            if sheet is None:
                return "缺少争议复核单编号，无法签发复核结论", ""
            receipt = closure.receipt_of(str(sheet.get("争议回执", "")))
            if receipt is None:
                return "复核单的争议回执不存在，无法签发结论", ""
            result, message = closure.issue_ruling(
                entry, sheet, receipt, operator=closure.text(entry.get("负责人")))
            if result is None:
                return message, ""
            return None, message

        if action == "重新结案":
            sheet = self._sheet(entry, self._first_token(text))
            if sheet is None:
                return "缺少争议复核单，无法重新结案", ""
            if str(sheet.get("status")) not in ("已维持原结案", closure.REJECTED, closure.FINAL):
                return "复核结论尚未签发，不能重新结案", ""
            original_no = str(sheet.get("原结案回执") or closure.original_receipt_no(entry))
            original = closure.receipt_of(original_no)
            if original is None:
                return f"原结案回执 {original_no} 不存在，无法重新结案", ""
            result, message = closure.close_with_receipt(entry, original)
            if result is None:
                return message, ""
            sheet["重新结案时间"] = closure.now_text()
            return None, message

        return f"动作「{action}」不属于{self.MODULE}可执行范围", ""

    @staticmethod
    def _first_token(text: str) -> str:
        for token in text.replace(",", " ").replace("，", " ").split():
            return token
        return ""
