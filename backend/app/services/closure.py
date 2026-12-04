"""回执争议复核的共享领域逻辑。

回执、租约和争议复核单分属三个模块，但一次争议复核要同时改这三份数据。
调用方必须已经通过 ``store.edit_many`` 打开这三个模块的写事务；本文件只读写
事务快照，不自己开启事务，避免 SQLite 事务嵌套。

关键约束：
- 同一租约的同一轮复核只签发一份结论；
- 原结案回执不会被迟到的失败回执替换；
- 复核被拒绝的回执永远不能回到原结案资格。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.store import store

CALLBACK = "callback"
LEASE = "lease"
DISPUTE = "dispute"

CLOSED = "已结案"
OPEN = "争议待复核"
REVIEWING = "复核中"
UPHOLD = "维持原结案"
REJECT = "复核拒绝"
REJECTED = "已驳回"
FINAL = "复核终结"

RULING_FIELD = "复核结论"
ROUND_FIELD = "复核轮次"
RULED_ROUND_FIELD = "复核结论轮次"
ORIGINAL_FIELD = "原结案回执编号"
CURRENT_FIELD = "结案回执编号"
HISTORY_FIELD = "结案历史"
PENDING_SHEET_FIELD = "当前复核单"
REJECT_MARK = "复核拒绝"


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def text(value: Any) -> str:
    """业务字段转字符串；None 一律视为空，避免写进 "None"。"""
    return "" if value is None else str(value).strip()


def module_rows(module: str) -> list[dict[str, Any]]:
    return store.rows(module)


def find_by(module: str, field: str, value: Any) -> dict[str, Any] | None:
    for row in module_rows(module):
        if str(row.get(field, "")) == str(value):
            return row
    return None


def lease_of(lease_no: str) -> dict[str, Any] | None:
    return find_by(LEASE, "租约编号", lease_no)


def receipt_of(receipt_no: str) -> dict[str, Any] | None:
    return find_by(CALLBACK, "回执编号", receipt_no)


def sheet_of(sheet_no: str) -> dict[str, Any] | None:
    return find_by(DISPUTE, "复核单编号", sheet_no)


def receipt_marks(receipt: dict[str, Any]) -> str:
    """判定成功/失败只看回执业务字段，不依赖流程状态。"""
    return " ".join(
        str(receipt.get(field) or "")
        for field in ("回执状态", "回执结果", "附注")
    )


def is_success_receipt(receipt: dict[str, Any]) -> bool:
    return "失败" not in receipt_marks(receipt)


def is_rejected(receipt: dict[str, Any]) -> bool:
    return bool(receipt.get(REJECT_MARK))


def original_receipt_no(lease: dict[str, Any]) -> str:
    return str(lease.get(ORIGINAL_FIELD) or lease.get(CURRENT_FIELD) or "")


def round_no(lease: dict[str, Any]) -> int:
    return int(lease.get(ROUND_FIELD) or 0)


def ruling_issued(lease: dict[str, Any]) -> bool:
    """本轮是否已经签发过复核结论。"""
    issued = lease.get(RULED_ROUND_FIELD)
    return issued is not None and int(issued) == round_no(lease)


def pending_sheet_of(lease: dict[str, Any]) -> dict[str, Any] | None:
    number = text(lease.get(PENDING_SHEET_FIELD))
    if not number:
        return None
    sheet = sheet_of(number)
    if sheet is None or str(sheet.get("status")) not in (OPEN, REVIEWING):
        return None
    return sheet


def disputed_sheet_of(lease: dict[str, Any], receipt_no: str) -> dict[str, Any] | None:
    """租约本轮里以该回执为争议对象的未决复核单。"""
    return next(
        (
            row for row in module_rows(DISPUTE)
            if str(row.get("关联租约", "")) == str(lease.get("租约编号", ""))
            and str(row.get("争议回执", "")) == str(receipt_no)
            and str(row.get("复核轮次")) == str(round_no(lease))
            and str(row.get("status")) in (OPEN, REVIEWING)
        ),
        None,
    )


def _append_history(lease: dict[str, Any], item: dict[str, Any]) -> None:
    history = lease.get(HISTORY_FIELD)
    if not isinstance(history, list):
        history = []
    history.append(item)
    lease[HISTORY_FIELD] = history


def close_with_receipt(
    lease: dict[str, Any], receipt: dict[str, Any]
) -> tuple[dict[str, Any] | None, str]:
    """用成功回执给租约办结。

    已受理的结案只能沿用原先采用的回执；迟到的失败回执即使先到，也不能
    顶替原结案回执。复核被拒绝的回执永久失去结案资格。
    """
    if is_rejected(receipt):
        return None, "该回执已被复核拒绝，不能回到原结案资格"
    lease_no = str(lease.get("租约编号", ""))
    receipt_no = str(receipt.get("回执编号", ""))
    if str(receipt.get("关联租约", "")) != lease_no:
        return None, "回执关联租约与结案租约不一致"
    if pending_sheet_of(lease) is not None:
        return None, "租约争议尚在复核中，不能直接结案"

    locked = original_receipt_no(lease)
    if locked and receipt_no != locked:
        return None, f"租约已按 {locked} 结案，{receipt_no} 不能替代原结案回执"
    if not is_success_receipt(receipt):
        return None, "失败回执不能办理结案"

    _append_history(lease, {
        "回执编号": receipt_no,
        "结案时间": now_text(),
        "复核轮次": round_no(lease),
        "结论": str(lease.get(RULING_FIELD) or "初次结案"),
    })
    if not locked:
        lease[ORIGINAL_FIELD] = receipt_no
    lease[CURRENT_FIELD] = receipt_no
    lease["结案时间"] = now_text()
    lease["status"] = CLOSED
    lease["pending"] = False
    lease["abnormal"] = False
    lease.pop("异常原因", None)

    receipt["结案轮次"] = round_no(lease)
    receipt["status"] = CLOSED
    receipt["pending"] = False
    receipt["abnormal"] = False
    receipt["结案时间"] = lease["结案时间"]
    return receipt, f"租约 {lease_no} 已按回执 {receipt_no} 结案"


def open_dispute(
    lease: dict[str, Any],
    receipt: dict[str, Any],
    *,
    sheet_no: str = "",
    operator: str = "",
    reason: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """提出异议：为原结案回执与迟到回执建立争议复核单。"""
    lease_no = str(lease.get("租约编号", ""))
    if str(receipt.get("关联租约", "")) != lease_no:
        return None, "争议回执关联租约与租约不一致"
    original = original_receipt_no(lease)
    if not original:
        return None, "租约尚无已受理的结案，不能提出争议复核"
    if is_rejected(receipt):
        return None, "该回执已被复核拒绝，不能再次作为争议回执"
    if original == text(receipt.get("回执编号")):
        current = receipt_of(original)
        if current is not None and str(current.get("status")) != CLOSED:
            return None, "原结案回执不在结案状态，不能对同一份结案重复提出异议"

    # 同一回执同时只挂一张未决复核单；并发提出异议时后来者直接复用已有单据。
    existing = disputed_sheet_of(lease, text(receipt.get("回执编号")))
    if existing is not None:
        return existing, f"该回执已有待复核的争议复核单 {existing.get('复核单编号')}"
    open_sheet = pending_sheet_of(lease)
    if open_sheet is not None:
        return None, f"租约 {lease_no} 已有待复核的争议复核单 {open_sheet.get('复核单编号')}"

    # 上一轮结论已签发后再提出异议，开启新一轮；轮次是并发唯一性的依据。
    next_round = round_no(lease)
    if ruling_issued(lease):
        next_round += 1
    lease[ROUND_FIELD] = next_round

    if not sheet_no:
        prefix = f"DS-{lease_no}"
        taken = {str(row.get("复核单编号", "")) for row in module_rows(DISPUTE)}
        index = 1
        while f"{prefix}-{index:02d}" in taken:
            index += 1
        sheet_no = f"{prefix}-{index:02d}"

    sheet = {
        "id": max((int(row.get("id", 0)) for row in module_rows(DISPUTE)), default=0) + 1,
        "复核单编号": sheet_no,
        "关联租约": lease_no,
        "原结案回执": original,
        "争议回执": str(receipt.get("回执编号", "")),
        "复核结论": "",
        "复核轮次": next_round,
        "负责人": operator or text(receipt.get("负责人")) or text(lease.get("负责人")),
        "附注": reason,
        "status": OPEN,
        "pending": True,
        "abnormal": True,
        "提出时间": now_text(),
    }
    module_rows(DISPUTE).append(sheet)

    receipt["status"] = OPEN
    receipt["pending"] = True
    receipt["abnormal"] = True
    receipt["复核单编号"] = sheet_no

    lease["status"] = "争议复核中"
    lease["pending"] = True
    lease["abnormal"] = True
    lease[PENDING_SHEET_FIELD] = sheet_no
    return sheet, f"已就租约 {lease_no} 的回执 {receipt.get('回执编号')} 提出异议"


def issue_ruling(
    lease: dict[str, Any],
    sheet: dict[str, Any],
    receipt: dict[str, Any],
    *,
    operator: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """签发本轮复核结论。

    并发确认相互冲突的回执时，只有第一个拿到写事务的请求能签发；后到的
    请求看到本轮结论已签发，直接被拒绝，不会产生第二份有效结论。
    """
    lease_no = str(lease.get("租约编号", ""))
    if str(sheet.get("关联租约", "")) != lease_no:
        return None, "复核单与租约不一致"
    if str(sheet.get("复核轮次")) != str(round_no(lease)):
        return None, "复核单属于上一轮结案，不能在本轮签发"
    if str(sheet.get("status")) not in (OPEN, REVIEWING):
        return None, f"复核单 {sheet.get('复核单编号')} 当前为{sheet.get('status')}，不能签发结论"
    if ruling_issued(lease):
        return None, "本轮复核结论已签发，不再重复签发"
    if str(receipt.get("关联租约", "")) != lease_no:
        return None, "争议回执关联租约与租约不一致"

    original = original_receipt_no(lease)
    disputed = str(receipt.get("回执编号", ""))
    if not original:
        return None, "原结案回执缺失，无法签发复核结论"
    if disputed not in (original, str(sheet.get("争议回执", ""))):
        return None, "复核单与争议回执不一致"

    if disputed == original:
        conclusion = UPHOLD
        receipt["status"] = CLOSED
        receipt["pending"] = False
        receipt["abnormal"] = False
        receipt[RULING_FIELD] = conclusion
        late = receipt_of(str(sheet.get("争议回执", "")))
        if late is not None and str(late.get("回执编号")) != original:
            # 维持原结案意味着迟到回执的争议不成立；它从未获得结案资格，
            # 也不曾被本轮拒绝，因此只终结它的争议，不损坏已有凭据。
            late["status"] = "复核终结"
            late["pending"] = False
            late["复核结论"] = "异议不成立"
            late.pop(REJECT_MARK, None)
        message = f"复核维持原结案，仍以 {original} 为结案依据"
    else:
        conclusion = REJECT
        receipt["status"] = REJECTED
        receipt["pending"] = False
        receipt["abnormal"] = True
        receipt[REJECT_MARK] = True
        receipt[RULING_FIELD] = conclusion
        message = f"复核拒绝以 {disputed} 替代原结案回执 {original}"

    round_value = round_no(lease)
    lease[RULING_FIELD] = conclusion
    lease[RULED_ROUND_FIELD] = round_value
    lease["本轮复核回执"] = disputed
    lease["复核结论时间"] = now_text()
    lease["status"] = CLOSED
    lease["pending"] = False
    lease["abnormal"] = False
    lease.pop("异常原因", None)
    if text(lease.get(PENDING_SHEET_FIELD)) == text(sheet.get("复核单编号")):
        lease.pop(PENDING_SHEET_FIELD, None)

    sheet["status"] = REJECTED if conclusion == REJECT else "已维持原结案"
    sheet[RULING_FIELD] = conclusion
    sheet["复核轮次"] = round_value
    sheet["pending"] = False
    sheet["abnormal"] = conclusion == REJECT
    sheet["结论签发时间"] = now_text()
    sheet["承办人"] = operator or text(sheet.get("负责人"))
    return sheet, message


def record_evidence(
    receipt: dict[str, Any],
    *,
    delivered: str,
    note: str = "",
    operator: str = "",
) -> tuple[dict[str, Any], str]:
    """执行端重新接入后按原回执编号补交结案兑现凭据。"""
    number = str(receipt.get("回执编号", ""))
    receipt["凭据送达"] = delivered
    receipt["凭据说明"] = note
    receipt["凭据时间"] = now_text()
    if operator:
        receipt["凭据提交人"] = operator
    receipt["凭据状态"] = "已补交"
    return receipt, f"回执 {number} 已补交结案兑现凭据：{delivered or '未说明'}"


def handle_supplement(
    receipt: dict[str, Any],
    *,
    retrievable: bool,
    note: str = "",
    operator: str = "",
) -> tuple[dict[str, Any], str]:
    """值班员按原回执编号办理补证。

    结果已被清理、无法取回时不伪造新依据：保留原结案依据和当前复核结论，
    只把补证结果记为无法取回，并写明终结原因。
    """
    number = str(receipt.get("回执编号", ""))
    receipt["补证办理人"] = operator or text(receipt.get("负责人"))
    receipt["补证时间"] = now_text()
    receipt["补证说明"] = note
    if retrievable:
        receipt["补证结果"] = "已补办"
        receipt["终结原因"] = ""
        return receipt, f"回执 {number} 已按原编号补办"
    receipt["补证结果"] = "无法取回"
    receipt["保留原结案依据"] = True
    receipt["终结原因"] = note or "临时结果已清理且无法取回"
    return receipt, f"回执 {number} 的临时结果无法取回，保留原结案依据与当前复核结论"


def finalize_sheet(
    sheet: dict[str, Any], *, reason: str = "", operator: str = ""
) -> tuple[dict[str, Any], str]:
    """复核终结：记录终结原因，复核单不再待办。"""
    sheet["status"] = FINAL
    sheet["pending"] = False
    sheet["终结时间"] = now_text()
    sheet["终结原因"] = reason or sheet.get("终结原因") or "复核已终结"
    if operator:
        sheet["终结办理人"] = operator
    return sheet, f"复核单 {sheet.get('复核单编号')} 已复核终结"
