"""作业日志领域服务：日志本身 + 班次交账（无作业交账、回执、结转与更正）。

作业日志的列表除常规字段外，附带每个班次在交账台账里的状态与回执编号，
领班刷新后仍能回到原班次继续办理。
"""
from __future__ import annotations

from typing import Any

from app.services import shift_account
from app.services.base import BaseModuleService
from app.store import store


class DailyLogService(BaseModuleService):
    MODULE = "daily_log"
    # 交账动作会回写班次回执，接续登记还会补一条砼浇筑记录，必须同一事务提交。
    RELATED_MODULES = [shift_account.RECEIPTS_MODULE, "concrete"]
    ENTITY = "日志"
    OPERATION_TERM = "提交日志"
    ACTION_HOLD = None
    LIST_FIELDS = ["施工日期", "施工部位", "作业内容", "施工条件", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["施工日期", "施工部位", "作业内容"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交日志": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    SHIFT_ACTIONS = ["无浇筑声明", "无作业交账", "本班结转", "交账更正", "登记接续"]
    SHIFT_DISPLAY_FIELDS = ["交账状态", "班次回执", "交账依据", "交账方量", "待核量", "交账说明"]

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action in self.SHIFT_ACTIONS:
            return self._run_shift_action(entry, action)

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        with store.edit(shift_account.RECEIPTS_MODULE):
            receipt = shift_account.receipt_for_entry(entry)
            shift_account.refresh(receipt)
        return entry, f"{self.ENTITY}已{action}"

    def _run_shift_action(self, entry: dict[str, Any], action: str) -> tuple[dict[str, Any] | None, str]:
        values = getattr(self, "_action_values", {}) or {}
        with store.edit(shift_account.RECEIPTS_MODULE):
            receipt = shift_account.receipt_for_entry(entry)
            ok, message = shift_account.apply_action(receipt, action, values)
            shift_account.refresh(receipt)
        return (entry if ok else None), message

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        shift_account.sync_receipts()
        receipt = shift_account.find_receipt(shift_key=shift_account.shift_key(entry))
        if receipt is not None:
            shift_account.refresh(receipt)
            self._decorate(entry, shift_account.view(receipt))
        return entry

    def list_entries(self, **kwargs):
        rows, total = super().list_entries(**kwargs)
        if not rows:
            return rows, total
        shift_account.sync_receipts()
        for row in rows:
            receipt = shift_account.find_receipt(shift_key=shift_account.shift_key(row))
            if receipt is None:
                continue
            shift_account.refresh(receipt)
            self._decorate(row, shift_account.view(receipt))
        return rows, total

    def _decorate(self, row: dict[str, Any], view: dict[str, Any]) -> None:
        """把回执状态、交账依据和可执行动作贴到作业日志行上。"""
        status = view.get("status")
        row["交账状态"] = status
        row["班次回执"] = view.get("receipt_id")
        row["待核量"] = view.get("pending_quantity_text") or "—"
        row["可执行动作"] = "、".join(self.allowed_shift_actions(status))
        if status == "未申报":
            row["交账依据"] = "暂无交账依据"
            row["交账说明"] = "暂无交账依据"
            row["交账方量"] = "—"
        elif status == "无作业待确认":
            row["交账依据"] = "无作业声明"
            row["交账说明"] = "已提交无作业声明，但尚无浇筑记录；暂无交账依据，可明确按零方交账"
            row["交账方量"] = "0（待交账）"
        elif status == "待核量":
            row["交账依据"] = f"{len(view.get('basis') or [])} 笔漏报（待核量）"
            row["交账说明"] = view.get("reason")
            row["交账方量"] = "待核量"
            row["待核量"] = f"{view.get('pending_quantity_text') or '—'} 待核"
        elif status == "可交账":
            row["交账依据"] = f"{len(view.get('basis') or [])} 笔已核依据"
            row["交账说明"] = view.get("reason")
            row["交账方量"] = view.get("handover_quantity") or shift_account.format_quantity(
                sum(item.get("raw_quantity") or 0
                    for item in (view.get("basis") or []) if item.get("done"))
            )
        elif status in ("已交账", "交账更正"):
            settlement = view.get("settlement") or {}
            row["交账依据"] = f"{len(settlement.get('basis') or [])} 笔已办依据"
            row["交账说明"] = view.get("reason")
            row["交账方量"] = shift_account.format_quantity(settlement.get("quantity"))
        else:
            row["交账依据"] = "—"
            row["交账说明"] = view.get("reason")
            row["交账方量"] = "—"

    def allowed_shift_actions(self, status: str | None) -> list[str]:
        if status == "未申报":
            return ["无浇筑声明", "提交日志"]
        if status == "无作业待确认":
            return ["无浇筑声明", "无作业交账", "本班结转"]
        if status == "待核量":
            return ["本班结转", "登记接续"]
        if status == "可交账":
            return ["本班结转", "登记接续"]
        if status == "已交账":
            return ["交账更正", "登记接续"]
        if status == "交账更正":
            return ["交账更正", "登记接续"]
        return ["提交日志"]
