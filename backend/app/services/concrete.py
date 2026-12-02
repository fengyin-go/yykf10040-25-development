"""砼浇筑记录领域服务：浇筑方量、班次交账回执与待核量漏报。

- 登记接线：填了班次交账回执 / 班次编号时，先把记录挂到原班回执名下再定归属。
- 「提交漏报」：原班已交班后补登的漏报，仍按原记录补齐、只计一次实量。
- 「确认浇筑」：核定实量并同步作业日志的交账依据；作业日志据此可办本班结转。
- 接续登记：接班组凭回执登记的事项记在接续班次名下，原班漏报不会被记进接班组。
"""
from __future__ import annotations

from typing import Any

from app.services import shift_account
from app.services.base import BaseModuleService
from app.store import store


class ConcreteService(BaseModuleService):
    MODULE = "concrete"
    RELATED_MODULES = [shift_account.RECEIPTS_MODULE]
    ENTITY = "砼浇筑"
    OPERATION_TERM = "确认浇筑"
    ACTION_HOLD = None
    LIST_FIELDS = ["浇筑部位", "浇筑方量", "配合比编号", "养护方式", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["浇筑部位", "浇筑方量", "配合比编号"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认浇筑": "已确认", "提交确认": "待确认", "撤回记录": "已撤回",
                    "提交漏报": "待确认"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    # 登记表单里可填的班次接线字段：凭回执补齐漏报，或凭回执做接续登记。
    CREATE_FIELDS = ["班次交账回执", "班次编号", "接续班次", "漏报"]
    # 列表里补充的班次回执字段（登记表单仍只用 LIST_FIELDS）。
    DISPLAY_FIELDS = ["班次编号", "交账回执", "交账状态", "漏报核量", "同步作业日志",
                      "原班次编号", "接续班次"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.edit_scope()):
            return self._create_entry(values)

    # ---- 登记 --------------------------------------------------------------
    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        for field in self.LIST_FIELDS:
            if values.get(field) not in (None, ""):
                entry[field] = values.get(field)
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False

        declared = shift_account.as_number(values.get("浇筑方量"))
        entry["实量方量"] = int(declared) if declared is not None and declared.is_integer() else declared
        entry["数量状态"] = "待核量" if declared is None else "申报方量"
        # 登记时申报方量只是待核量，不能直接当成最终实量。
        entry["quantity_pending"] = True

        entry["is_missed"] = (
            shift_account.is_true(values.get("漏报"))
            or "漏报" in str(values.get("附注") or "")
            or "漏报" in str(values.get("登记编号") or "")
            or "漏报" in str(values.get("班次编号") or "")
        )
        entry["linked_shift_no"] = str(
            values.get("linked_shift_no") or values.get("接续班次")
            or values.get("接续班次编号") or ""
        ).strip()
        entry["origin_shift_no"] = str(
            values.get("origin_shift_no") or values.get("原班次编号") or ""
        ).strip()

        receipt = self._attach_receipt(values)
        if receipt is not None:
            entry["receipt_id"] = receipt.get("receipt_id")
            entry["receipt_shift_no"] = receipt.get("shift_no")
            entry["shift_no"] = str(values.get("班次编号") or "").strip() or receipt.get("shift_no") or ""
            if entry["is_missed"]:
                entry["origin_shift_no"] = entry["origin_shift_no"] or receipt.get("shift_no") or ""
                entry["linked_shift_no"] = ""
                entry["source"] = "原班漏报"
                entry["is_extension"] = False
            elif entry["linked_shift_no"] and entry["linked_shift_no"] != receipt.get("shift_no"):
                entry["source"] = "接续登记"
                entry["is_extension"] = True
            else:
                entry["linked_shift_no"] = ""
                entry["source"] = "原班申报"
                entry["is_extension"] = False
        else:
            entry["shift_no"] = entry["origin_shift_no"] or str(values.get("班次编号") or "").strip()
            entry["is_extension"] = bool(entry["linked_shift_no"])
            entry["source"] = (
                "接续登记" if entry["is_extension"]
                else "原班漏报" if entry["is_missed"] else "直接登记"
            )
        if not entry.get("shift_no"):
            entry["shift_no"] = entry.get("登记编号") or ""
        if entry["is_missed"]:
            entry["abnormal"] = True

        rows.append(entry)
        if receipt is not None:
            shift_account.refresh(receipt)
        return entry, []

    def _attach_receipt(self, values: dict[str, Any]) -> dict[str, Any] | None:
        """凭回执编号、班次编号或原班次编号找原班回执。"""
        candidate = (
            values.get("班次交账回执") or values.get("回执编号")
            or values.get("班次编号") or values.get("原班次编号")
            or values.get("origin_shift_no")
        )
        receipt = shift_account.resolve_receipt(
            value=values.get("班次交账回执") or values.get("回执编号"),
            shift_no_value=(values.get("班次编号") or values.get("原班次编号")
                            or values.get("origin_shift_no")),
            entry_id=values.get("作业日志id"),
        )
        if receipt is None and candidate:
            receipt = shift_account.receipt_for_shift_no(str(candidate))
        return receipt

    # ---- 动作 --------------------------------------------------------------
    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        values = getattr(self, "_action_values", {}) or {}

        if action == "确认浇筑":
            return self._confirm(entry, values)
        if action == "提交漏报":
            return self._submit_missed(entry, values)

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        if target == "已确认":
            self._refresh_origin(entry)
        return entry, f"{self.ENTITY}已{action}"

    def _confirm(self, entry: dict[str, Any], values: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """确认方量后同步作业日志：原漏报的核量结果进入原班交账依据。"""
        provided = values.get("实量方量") or values.get("核定方量")
        if provided in (None, "") and entry.get("quantity_pending"):
            return None, "缺少核定方量，无法确认浇筑；请填写实量方量（不能把申报方量或零方当成最终实量）"
        measured = shift_account.as_number(provided if provided not in (None, "") else entry.get("实量方量"))
        if measured is None:
            return None, "缺少核定方量，无法确认浇筑；请填写实量方量（不能默认为零）"
        if measured < 0:
            return None, "实量方量不能为负数"
        entry["实量方量"] = int(measured) if measured.is_integer() else measured
        entry["数量状态"] = "已核定"
        entry["quantity_pending"] = False
        entry["status"] = "已确认"
        entry["pending"] = False
        message = f"{self.ENTITY}已确认浇筑，实量 {shift_account.format_quantity(measured)} 方"

        receipt = shift_account.resolve_receipt(value=entry.get("receipt_id"))
        if receipt is None and entry.get("origin_shift_no"):
            receipt = shift_account.receipt_for_shift_no(entry.get("origin_shift_no"))
            if receipt is not None:
                entry["receipt_id"] = receipt.get("receipt_id")
        if receipt is not None:
            shift_account.refresh(receipt)
            if entry.get("linked_shift_no"):
                message += (
                    f"；接续事项已登记在 {entry['linked_shift_no']}，"
                    f"原班回执 {receipt.get('receipt_id')} 保留原记录"
                )
            elif entry.get("is_missed"):
                message += (
                    f"；已同步作业日志交账依据（回执 {receipt.get('receipt_id')}："
                    f"{receipt.get('status')}）"
                )
        return entry, message

    def _submit_missed(self, entry: dict[str, Any], values: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """漏报送核量；同一笔重复提交只刷新原记录，不新增实量。"""
        receipt = shift_account.resolve_receipt(value=entry.get("receipt_id"))
        if receipt is None:
            receipt = shift_account.resolve_receipt(
                value=values.get("班次交账回执") or values.get("回执编号"),
                shift_no_value=entry.get("origin_shift_no") or entry.get("shift_no"),
            )
        if receipt is None:
            return None, "未找到该漏报对应的原班回执；请填写原班次编号或班次交账回执"

        entry["receipt_id"] = receipt.get("receipt_id")
        entry["receipt_shift_no"] = receipt.get("shift_no")
        entry["shift_no"] = receipt.get("shift_no") or entry.get("shift_no")
        entry["origin_shift_no"] = entry.get("origin_shift_no") or receipt.get("shift_no")
        entry["is_missed"] = True
        entry["is_extension"] = False
        entry["linked_shift_no"] = ""
        entry["source"] = "原班漏报"
        entry["abnormal"] = True

        already_final = (
            entry.get("status") == "已确认"
            and shift_account.as_number(entry.get("实量方量")) is not None
            and not entry.get("quantity_pending")
        )
        if already_final:
            shift_account.refresh(receipt)
            return entry, (
                f"该漏报已按原记录计入 {receipt.get('shift_no')} 的交账依据，"
                "同一笔只记一次实量，不重复计入"
            )
        entry["status"] = "待确认"
        entry["pending"] = True
        entry["数量状态"] = "待核量"
        shift_account.refresh(receipt)
        return entry, (
            f"漏报已受理，实量待核；已计入原班 {receipt.get('shift_no')} 交账依据（一次），"
            "不能按零方结账，核定后方量才计为最终实量"
        )

    def _refresh_origin(self, entry: dict[str, Any]) -> None:
        receipt = shift_account.resolve_receipt(value=entry.get("receipt_id"))
        if receipt is None and entry.get("origin_shift_no"):
            receipt = shift_account.receipt_for_shift_no(entry.get("origin_shift_no"))
        if receipt is not None:
            shift_account.refresh(receipt)
            entry["receipt_id"] = receipt.get("receipt_id")

    # ---- 展示 --------------------------------------------------------------
    def list_entries(self, **kwargs):
        rows, total = super().list_entries(**kwargs)
        if not rows:
            return rows, total
        shift_account.sync_receipts()
        views = {
            receipt.get("receipt_id"): shift_account.view(receipt)
            for receipt in shift_account.receipts()
        }
        for row in rows:
            view = views.get(row.get("receipt_id")) or {}
            final = (
                row.get("status") in shift_account.CONCRETE_DONE_STATUSES
                and shift_account.as_number(row.get("实量方量")) is not None
                and not row.get("quantity_pending")
            )
            row["班次编号"] = row.get("origin_shift_no") or view.get("shift_no") or ""
            row["交账回执"] = view.get("receipt_id") or ""
            row["交账状态"] = view.get("status") or ""
            row["漏报核量"] = (
                shift_account.format_quantity(row.get("实量方量")) if final else "待核量"
            )
            row["原班次编号"] = row.get("origin_shift_no") or ""
            row["接续班次"] = row.get("linked_shift_no") or ""
            if row.get("linked_shift_no"):
                row["同步作业日志"] = "不并入接续班次"
            elif not view:
                row["同步作业日志"] = "未关联班次回执"
            elif final and view.get("status") == "已交账":
                row["同步作业日志"] = "已同步原班交账"
            elif final and view.get("status") == "交账更正":
                row["同步作业日志"] = "原班待交账更正"
            elif final:
                row["同步作业日志"] = "可办本班结转"
            else:
                row["同步作业日志"] = "待核量，暂不结账"
        return rows, total
