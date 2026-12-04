"""模块服务基类：共享查询、登记、动作和统计骨架，业务差异留在各模块文件。"""
from __future__ import annotations

from typing import Any

from app.store import store


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    ACTION_HOLD = None
    # 别名只影响动作解析，前端仍展示 ACTION_RULES 的名称。
    ACTION_ALIASES: dict[str, str] = {}
    # 只登记业务痕迹、不改变流转状态的动作（例如执行端补交凭据）。
    STATUS_KEEP_ACTIONS: tuple[str, ...] = ()
    # 由领域服务自行处理的状态动作；基类不做通用状态赋值。
    MANAGED_ACTIONS: tuple[str, ...] = ()
    # 视为已办结、不再进入待办的状态；默认沿用原确认/撤回语义。
    DONE_STATUSES: tuple[str, ...] = ()
    # 回执核验的争议复核要跨回执、租约、争议复核单三个模块写数据。
    RELATED_MODULES: tuple[str, ...] = ()

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, entry_id)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit_many(self.MODULE, *self.RELATED_MODULES):
            return self._create_entry(values)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        blocked = self.validate_create(values)
        if blocked:
            return None, [blocked]
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        self.after_create(entry)
        return entry, []

    def run_action(
        self, entry_id: int, action: str, remark: str | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        with store.edit_many(self.MODULE, *self.RELATED_MODULES):
            return self._run_action(entry_id, action, remark)

    def _run_action(
        self, entry_id: int, action: str, remark: str | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        action = self.ACTION_ALIASES.get(action, action)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action in self.MANAGED_ACTIONS:
            error, message = self.on_managed_action(entry, action, remark)
            if error:
                return None, error
            return entry, message
        if action in self.STATUS_KEEP_ACTIONS:
            target = entry.get("status")
        else:
            target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        hold = self.ACTION_HOLD
        if hold and action == hold['action']:
            field = hold['match_field']
            if not entry.get(field):
                return None, f"缺少{field}，无法核验"
            if any(row.get(field) == entry[field] and row['status'] == hold['source_status']
                   for row in store.rows(hold['source'])):
                return None, hold['message']
        if remark:
            entry["最近操作备注"] = remark
        blocked = self.before_action(entry, action, target)
        if blocked:
            return None, blocked
        entry["status"] = target
        if action in self.STATUS_KEEP_ACTIONS:
            entry.setdefault("pending", False)
            entry.setdefault("abnormal", False)
        else:
            done = self.DONE_STATUSES or ("已确认", self.STATUS_ORDER[-1])
            entry["pending"] = target not in done
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        message = self.after_action(entry, action)
        return entry, message or f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = store.rows(self.MODULE)
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        extra = sorted({
            str(row.get("status"))
            for row in rows
            if row.get("status") not in self.STATUS_ORDER
        })
        by_status.update({
            status: sum(1 for row in rows if row.get("status") == status)
            for status in extra
        })
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }


    def after_create(self, entry):
        pass

    def validate_create(self, values: dict[str, Any]) -> str | None:
        """登记前的领域校验；返回错误文案时拒绝登记。"""
        return None

    def before_action(self, entry, action, target) -> str | None:
        """动作前置校验；返回错误文案时不做任何状态变更。"""
        return None

    def on_managed_action(
        self, entry, action: str, remark: str | None
    ) -> tuple[str | None, str]:
        """处理 MANAGED_ACTIONS 中的动作；返回 (错误文案, 成功文案)。"""
        return f"动作「{action}」未实现", ""

    def after_action(self, entry, action):
        pass