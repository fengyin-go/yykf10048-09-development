"""回执争议复核的端到端场景，按业务叙述逐步验证。

覆盖：
1. 成功回执 C1 为 L88 办结，历史结案仍取得到 C1；
2. 两人并发确认 C1 与 C2 的争议，只产生一份有效结论；
3. C1 删除临时结果后断线，再改判 C1，C2 不会被当成原轮完整交付；
4. 其他租约的新回执仍可受理；
5. 执行端重新接入后补交兑现凭据，值班员按原号继续补办或核对终结原因。
"""
import threading

import pytest

from app.services import SERVICES, closure
from app.store import store


@pytest.fixture()
def fresh(tmp_path, monkeypatch):
    """每个用例一份独立数据库，避免用例间共享内存仓库。"""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "workbench.sqlite3"))
    import app.store as store_module
    store_module.store.path = tmp_path / "workbench.sqlite3"
    store_module.store.path.parent.mkdir(parents=True, exist_ok=True)
    import sqlite3
    from contextlib import closing
    from app.seed import SEED_ROWS
    import json
    with closing(sqlite3.connect(store_module.store.path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
        db.executemany(
            "INSERT OR IGNORE INTO modules VALUES (?,?)",
            [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
        )
    return store_module.store


def make_lease(no="L88"):
    entry, missing = SERVICES["lease"].create_entry({
        "租约编号": no, "任务类型": "L88", "分配时间": "2026-12-04", "负责人": "值班员"})
    assert entry is not None, missing
    return entry


def make_receipt(no, lease_no, result, note=""):
    entry, missing = SERVICES["callback"].create_entry({
        "回执编号": no, "关联租约": lease_no, "回执状态": result,
        "回执结果": result, "回执时间": "2026-12-04", "负责人": "值班员", "附注": note})
    assert entry is not None, missing
    return entry


def by_field(module, field, value):
    return next(row for row in store.rows(module) if row.get(field) == value)


class TestDisputeReview:
    def test_close_with_c1_keeps_history(self, fresh):
        lease = make_lease()
        c1 = make_receipt("C1", "L88", "成功")
        result, message = SERVICES["lease"].run_action(lease["id"], "按回执结案", "C1")
        assert result is not None, message
        assert result["status"] == "已结案"
        assert result["原结案回执编号"] == "C1"
        assert result["结案回执编号"] == "C1"
        history = result["结案历史"]
        assert [item["回执编号"] for item in history] == ["C1"]
        closed = by_field("callback", "回执编号", "C1")
        assert closed["status"] == "已结案"

    def test_late_failed_receipt_cannot_replace_c1(self, fresh):
        lease = make_lease()
        make_receipt("C1", "L88", "成功")
        make_receipt("C2", "L88", "失败")
        SERVICES["lease"].run_action(lease["id"], "按回执结案", "C1")
        result, message = SERVICES["lease"].run_action(lease["id"], "按回执结案", "C2")
        assert result is None, message
        stored = by_field("lease", "租约编号", "L88")
        assert stored["原结案回执编号"] == "C1"
        assert stored["结案回执编号"] == "C1"

    def test_concurrent_confirm_only_one_ruling(self, fresh):
        lease = make_lease()
        make_receipt("C1", "L88", "成功")
        make_receipt("C2", "L88", "失败")
        SERVICES["lease"].run_action(lease["id"], "按回执结案", "C1")
        # 两人并发确认 C1 与 C2 的争议：拒绝 C2 / 维持 C1 各执一端。
        c1 = by_field("callback", "回执编号", "C1")
        c2 = by_field("callback", "回执编号", "C2")
        sheet, message = SERVICES["callback"].run_action(c2["id"], "提出异议", "C2 迟到，主张以 C2 复核")
        assert sheet is not None, message

        results = []

        def confirm(receipt):
            row, message = SERVICES["callback"].run_action(receipt["id"], "复核确认", "提交本轮结论")
            results.append((row, message))

        threads = [
            threading.Thread(target=confirm, args=(c1,)),
            threading.Thread(target=confirm, args=(c2,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        stored_lease = by_field("lease", "租约编号", "L88")
        # 并发时谁先拿到写事务谁签发；关键是本轮只签发一份结论。
        assert stored_lease["复核结论"] in ("复核拒绝", "维持原结案")
        assert stored_lease["复核结论轮次"] == stored_lease["复核轮次"]
        sheet_rows = store.rows("dispute")
        issued = [row for row in sheet_rows if row.get("复核结论")]
        assert len(issued) == 1
        assert issued[0]["复核结论"] == stored_lease["复核结论"]
        assert issued[0]["复核轮次"] == stored_lease["复核轮次"]
        # 原结案回执始终是 C1，被拒回执不得顶替。
        assert stored_lease["结案回执编号"] == "C1"
        assert stored_lease["原结案回执编号"] == "C1"

    def test_rejected_c2_never_regains_closed_qualification(self, fresh):
        lease = make_lease()
        make_receipt("C1", "L88", "成功")
        make_receipt("C2", "L88", "失败")
        SERVICES["lease"].run_action(lease["id"], "按回执结案", "C1")
        c2 = by_field("callback", "回执编号", "C2")
        SERVICES["callback"].run_action(c2["id"], "提出异议", "主张以 C2 结案")
        _, message = SERVICES["callback"].run_action(c2["id"], "复核确认", "拒绝替代")
        assert "拒绝" in message
        assert by_field("callback", "回执编号", "C2")["status"] == "已驳回"
        assert by_field("callback", "回执编号", "C2")["复核拒绝"] is True
        result, message = SERVICES["lease"].run_action(lease["id"], "按回执结案", "C2")
        assert result is None, message
        result, message = SERVICES["callback"].run_action(c2["id"], "重新结案")
        assert result is None, message
        stored = by_field("lease", "租约编号", "L88")
        assert stored["原结案回执编号"] == "C1"

    def test_rejudge_c1_after_c2_rejected_keeps_c1(self, fresh):
        lease = make_lease()
        make_receipt("C1", "L88", "成功")
        make_receipt("C2", "L88", "失败")
        SERVICES["lease"].run_action(lease["id"], "按回执结案", "C1")
        c2 = by_field("callback", "回执编号", "C2")
        SERVICES["callback"].run_action(c2["id"], "提出异议", "迟到失败回执主张复核")
        SERVICES["callback"].run_action(c2["id"], "复核确认", "拒绝替代原结案")
        # 执行器按 C1 删除临时结果后断线，值班员再改判 C1：异议改判为不成立，
        # 但 C2 仍不能成为原轮完整交付，租约仍以 C1 结案。
        c1 = by_field("callback", "回执编号", "C1")
        sheet, message = SERVICES["callback"].run_action(c1["id"], "提出异议", "改判 C1 是否仍可兑现")
        assert sheet is not None, message
        _, message = SERVICES["callback"].run_action(c1["id"], "复核确认", "复核 C1 兑现情况")
        assert "维持原结案" in message
        stored = by_field("lease", "租约编号", "L88")
        assert stored["结案回执编号"] == "C1"
        assert stored["复核结论"] == "维持原结案"
        assert by_field("callback", "回执编号", "C2")["复核拒绝"] is True
        assert by_field("callback", "回执编号", "C1")["status"] == "已结案"

    def test_other_lease_receipts_still_accepted(self, fresh):
        make_lease("L88")
        make_receipt("C1", "L88", "成功")
        make_receipt("C2", "L88", "失败")
        lease = by_field("lease", "租约编号", "L88")
        SERVICES["lease"].run_action(lease["id"], "按回执结案", "C1")
        c2 = by_field("callback", "回执编号", "C2")
        SERVICES["callback"].run_action(c2["id"], "提出异议", "迟到回执")
        # L88 处于复核中，但不阻塞其他租约结案。
        other = make_lease("L99")
        make_receipt("C9", "L99", "成功")
        result, message = SERVICES["lease"].run_action(other["id"], "按回执结案", "C9")
        assert result is not None, message
        assert result["status"] == "已结案"
        assert by_field("lease", "租约编号", "L88")["status"] == "争议复核中"

    def test_evidence_resupply_and_supplement(self, fresh):
        lease = make_lease()
        make_receipt("C1", "L88", "成功")
        make_receipt("C2", "L88", "失败")
        SERVICES["lease"].run_action(lease["id"], "按回执结案", "C1")
        c2 = by_field("callback", "回执编号", "C2")
        SERVICES["callback"].run_action(c2["id"], "提出异议", "迟到回执")
        SERVICES["callback"].run_action(c2["id"], "复核确认", "拒绝替代")
        # 执行端重新接入，按原回执编号补交结案是否真正兑现的凭据。
        c1 = by_field("callback", "回执编号", "C1")
        row, message = SERVICES["callback"].run_action(c1["id"], "凭据补交", "已兑现：结果已归档")
        assert row is not None, message
        assert row["凭据送达"] == "已兑现：结果已归档"
        # 值班员按原编号继续补办；若临时结果无法取回，只保留原结案依据与当前结论。
        row, message = SERVICES["callback"].run_action(c1["id"], "补证办理", "临时结果无法取回")
        assert row is not None, message
        assert row["补证结果"] == "无法取回"
        assert row["保留原结案依据"] is True
        stored = by_field("lease", "租约编号", "L88")
        assert stored["结案回执编号"] == "C1"
        assert stored["复核结论"] == "复核拒绝"

    def test_sheet_lifecycle_survives_termination(self, fresh):
        lease = make_lease()
        make_receipt("C1", "L88", "成功")
        make_receipt("C2", "L88", "失败")
        SERVICES["lease"].run_action(lease["id"], "按回执结案", "C1")
        c2 = by_field("callback", "回执编号", "C2")
        SERVICES["callback"].run_action(c2["id"], "提出异议", "迟到回执")
        SERVICES["callback"].run_action(c2["id"], "复核确认", "拒绝替代")
        sheet = store.rows("dispute")[0]
        row, message = SERVICES["dispute"].run_action(sheet["id"], "复核终结", "已核对终结原因")
        assert row is not None, message
        assert row["status"] == "复核终结"
        assert row["终结原因"] == "已核对终结原因"
        assert row["pending"] is False
