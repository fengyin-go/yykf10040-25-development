"""班次交账台账：作业日志、砼浇筑和接班组共用的回执与交账依据。

设计要点：

- 一个班次（施工日期 + 施工部位 + 班次编号）只有一份回执、一份声明和一份交账记录。
  声明的新版本进入声明历史；交账的历次依据进入交账历史，首次办理的内容不会被覆盖。
- 一笔漏报以砼浇筑记录 id 认账。同一笔记录无论提交几次、由谁补齐，只占一份依据、
  只计一次实量，并且只记在「首次交班」的那份回执上。
- 漏报已受理但实量未核定时，班次处于「待核量」：不能视为未申报，也不能按零方结账；
  接班组可以凭回执登记接续事项，原班仍可继续按原记录补齐。
"""
from __future__ import annotations

import copy
from datetime import datetime
from typing import Any

from app.store import store

RECEIPTS_MODULE = "shift_receipts"

STATUS_ORDER = [
    "未申报",      # 没有声明，也没有任何浇筑申报
    "无作业待确认",  # 已提交无作业声明，尚无浇筑依据
    "待核量",      # 有漏报依据，但实量尚未核定
    "可交账",      # 依据齐全，实量已核，可办理本班结转
    "已交账",      # 本班已结清
    "交账更正",    # 已交账后原班依据发生变化，需接续更正
]
OPEN_STATUSES = {"未申报", "无作业待确认", "待核量", "可交账", "交账更正"}
CONCRETE_DONE_STATUSES = {"已确认"}
RECEIPT_READY_FOR_LINK = {"待核量", "可交账", "已交账", "交账更正"}


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def as_number(value: Any) -> float | None:
    """读数字；读不出来返回 None，绝不把「待核量」当成 0。"""
    if isinstance(value, bool):
        return None
    try:
        text = str(value).strip()
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def format_quantity(value: Any) -> str:
    number = as_number(value)
    if number is None:
        return "—"
    return str(int(number)) if number.is_integer() else f"{number:g}"


def is_true(value: Any) -> bool:
    return value in (True, 1, "1", "是", "true", "True", "yes", "Y")


DATE_FIELDS = ("施工日期", "交接日期", "日期", "值班日期", "date")
SHIFT_FIELD_NAMES = ("班次编号", "交接班次", "shift_no", "班次", "shift")
def pick(entry: dict[str, Any], names: tuple[str, ...]) -> str:
    for name in names:
        value = entry.get(name)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def shift_key(entry: dict[str, Any]) -> str:
    """一个班次的认账键：优先登记编号；没有编号时用日期+日期部位+班次。"""
    number = pick(entry, tuple(SHIFT_FIELD_NAMES) + ("登记编号", "编号"))
    if number:
        return f"#{number}"
    return "|".join([
        pick(entry, DATE_FIELDS),
        str(entry.get("施工部位") or entry.get("部位") or "").strip(),
        pick(entry, SHIFT_FIELD_NAMES),
    ])


def shift_no_of(entry: dict[str, Any]) -> str:
    return pick(entry, tuple(SHIFT_FIELD_NAMES) + ("登记编号",)) or f"班次-{entry.get('id')}"


# ---- 回执存储 --------------------------------------------------------------
def _ensure() -> None:
    if store.active.get():
        # 已在写事务内：启动时已建好运行期台账，不再另开连接。
        return
    store.ensure(RECEIPTS_MODULE)


def receipts() -> list[dict[str, Any]]:
    _ensure()
    return store.rows(RECEIPTS_MODULE)


def find_receipt(**match: Any) -> dict[str, Any] | None:
    return next(
        (row for row in receipts() if all(row.get(k) == v for k, v in match.items())),
        None,
    )


def _new_receipt(entry: dict[str, Any]) -> dict[str, Any]:
    rows = receipts()
    number = max((int(row.get("id", 0)) for row in rows), default=0) + 1
    return {
        "id": number,
        "receipt_id": f"SR-{number:04d}",
        "shift_key": shift_key(entry),
        "shift_no": shift_no_of(entry),
        "entry_id": entry.get("id"),
        "date": entry.get("施工日期") or "",
        "part": entry.get("施工部位") or "",
        "shift": entry.get("作业内容") or "",
        "declaration": None,
        "declarations": [],
        "settlement": None,
        "status": "未申报",
        "reason": "暂无交账依据：尚未提交任何声明，也没有浇筑记录",
        "basis": [],
        "received": [],
        "linked_ids": [],
        "extensions": [],
        "updated_at": now_text(),
    }


def receipt_for_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """取得或补充一个作业日志班次的回执（调用方需持有 shift_receipts 写事务）。"""
    _ensure()
    receipt = find_receipt(shift_key=shift_key(entry))
    if receipt is None:
        receipt = _new_receipt(entry)
        receipts().append(receipt)
    else:
        receipt["date"] = entry.get("施工日期") or receipt.get("date")
        receipt["part"] = entry.get("施工部位") or receipt.get("part")
        receipt["shift"] = entry.get("作业内容") or receipt.get("shift")
        receipt["shift_no"] = shift_no_of(entry) or receipt.get("shift_no")
        receipt["entry_id"] = receipt.get("entry_id") or entry.get("id")
    return receipt


def sync_receipts() -> None:
    """把作业日志里的班次补成回执并刷新，保证刷新页面后仍从原班次继续办理。"""
    _ensure()
    with store.edit(RECEIPTS_MODULE):
        for entry in store.rows("daily_log"):
            receipt = receipt_for_entry(entry)
            refresh(receipt)


# ---- 依据 ------------------------------------------------------------------
def _quantity_is_final(row: dict[str, Any]) -> bool:
    return (
        row.get("status") in CONCRETE_DONE_STATUSES
        and as_number(row.get("实量方量")) is not None
        and not row.get("quantity_pending")
    )


def live_basis(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    """原班依据：只取首次归到本回执、且不是接班组接续的记录。"""
    basis = []
    for row in store.rows("concrete"):
        if row.get("receipt_id") != receipt.get("receipt_id"):
            continue
        if row.get("linked_shift_no"):
            continue
        final = _quantity_is_final(row)
        basis.append({
            "concrete_id": row.get("id"),
            "shift_no": row.get("shift_no") or row.get("origin_shift_no") or "",
            "part": row.get("浇筑部位") or "",
            "quantity": format_quantity(row.get("实量方量")) if final else "待核量",
            "raw_quantity": as_number(row.get("实量方量")) if final else None,
            "status": row.get("status") or "草稿",
            "done": final,
            "source": row.get("source") or "原班漏报",
            "registered": row.get("登记编号") or "",
        })
    return basis


def live_linked(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    """接班组凭回执登记的接续事项，单独列出，不计入原班实量。"""
    linked = []
    for row in store.rows("concrete"):
        if row.get("receipt_id") != receipt.get("receipt_id"):
            continue
        if not row.get("linked_shift_no"):
            continue
        final = _quantity_is_final(row)
        linked.append({
            "concrete_id": row.get("id"),
            "shift_no": row.get("linked_shift_no") or "",
            "part": row.get("浇筑部位") or "",
            "quantity": format_quantity(row.get("实量方量")) if final else "待核量",
            "status": row.get("status") or "草稿",
            "done": final,
        })
    return linked


def summarize(basis: list[dict[str, Any]]) -> dict[str, Any]:
    pending = [item for item in basis if not item["done"]]
    done = [item for item in basis if item["done"]]
    quantity = sum(item["raw_quantity"] or 0 for item in done)
    return {
        "pending_count": len(pending),
        "done_count": len(done),
        "quantity": quantity,
        "quantity_text": format_quantity(quantity),
        "complete": bool(basis) and not pending,
        "ids": [item["concrete_id"] for item in done],
    }


def derive_status(receipt: dict[str, Any], basis: list[dict[str, Any]]) -> tuple[str, str]:
    settled = receipt.get("settlement")
    summary = summarize(basis)

    if settled and settled.get("no_work") and not basis:
        return "已交账", (
            "无作业零方交账已完成：0 方，无浇筑记录；"
            "若后续补登漏报，沿原回执办理交账更正"
        )
    if settled and settled.get("superseded"):
        settled = None

    if settled:
        if summary["pending_count"]:
            return "交账更正", (
                f"已交账 {format_quantity(settled.get('quantity'))} 方；"
                f"{summary['pending_count']} 笔原班漏报已送核量，待核定后沿原回执更正"
            )
        if summary["done_count"] and summary["quantity"] != as_number(settled.get("quantity")):
            return "交账更正", (
                f"已交账 {format_quantity(settled.get('quantity'))} 方；"
                f"核量结果 {summary['quantity_text']} 方，需按原回执办理交账更正"
            )
        return "已交账", (
            f"已交账 {format_quantity(settled.get('quantity'))} 方；"
            f"{summary['done_count']} 笔依据已核，接班组可凭回执登记接续"
        )

    if summary["pending_count"]:
        return "待核量", (
            f"已收班次依据 {len(basis)} 笔，其中 {summary['pending_count']} 笔已送核量、"
            "实量未核定；本班可先交班，但不能按零方结账，核定后沿原回执办理结转"
        )
    if summary["done_count"]:
        return "可交账", (
            f"交账依据 {summary['done_count']} 笔、实量 {summary['quantity_text']} 方；"
            "可办理本班结转"
        )
    declaration = receipt.get("declaration")
    if declaration and declaration.get("no_work"):
        return "无作业待确认", (
            "已提交无作业声明，但尚无浇筑记录；暂无交账依据，可明确按零方交账"
        )
    if declaration:
        return "无作业待确认", "已有班次声明，但尚无浇筑记录；暂无交账依据，可明确按零方交账"
    return "未申报", "暂无交账依据：尚未提交任何声明，也没有浇筑记录"


def refresh(receipt: dict[str, Any]) -> dict[str, Any]:
    """按砼浇筑最新记录刷新回执；不改变声明和交账历史。"""
    basis = live_basis(receipt)
    linked = live_linked(receipt)
    # 无作业已交账的班次后来若补了漏报，零方交账即作废，回到依据判断，避免以 0 方收尾。
    if (receipt.get("settlement") or {}).get("no_work") and basis:
        settlement = receipt.setdefault("settlement", {})
        settlement["no_work"] = False
        settlement["superseded"] = True
        settlement["latest_at"] = now_text()
    status, reason = derive_status(receipt, basis)
    settled = receipt.get("settlement") or {}

    receipt["basis"] = basis
    receipt["received"] = linked
    receipt["linked_ids"] = [item["concrete_id"] for item in linked]
    receipt["extensions"] = receipt.get("extensions") or []
    declaration = receipt.get("declaration") or {}
    receipt["declared_quantity"] = (
        format_quantity(declaration.get("declared_quantity")) if declaration else None
    )
    receipt["handover_quantity"] = (
        format_quantity(settled.get("quantity")) if receipt.get("settlement") else None
    )
    receipt["pending_quantity_text"] = (
        f"{summarize(basis)['pending_count']} 笔" if summarize(basis)["pending_count"] else "—"
    )
    receipt["status"] = status
    receipt["reason"] = reason
    receipt["pending"] = status in OPEN_STATUSES
    receipt["updated_at"] = now_text()
    return receipt


def default_declaration(values: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "version": 1,
        "at": now_text(),
        "no_work": True,
        "declared_quantity": "0",
        "note": str((values or {}).get("附注") or (values or {}).get("声明说明") or "").strip(),
    }


def declare_no_work(receipt: dict[str, Any], values: dict[str, Any] | None = None) -> str:
    """提交无浇筑声明；旧声明作为历史保留。已交账或已有申报的班次不被覆盖。"""
    if receipt.get("settlement"):
        return "该班次已交账，无需重作班次声明；待核量结果到齐可直接办理交账更正"
    basis = live_basis(receipt)
    summary = summarize(basis)
    if summary["pending_count"] or summary["done_count"]:
        return (
            "该班次已有浇筑申报（含待核量漏报），不能按无浇筑申报办理；"
            "请沿原回执继续结转，或登记更正事项"
        )
    old = receipt.get("declaration")
    if old:
        receipt.setdefault("declarations", []).append(copy.deepcopy(old))
        version = int(old.get("version", 0)) + 1
    else:
        version = 1
    declaration = default_declaration(values)
    declaration["version"] = version
    receipt["declaration"] = declaration
    receipt.setdefault("declarations", [])
    refresh(receipt)
    return f"班次无浇筑声明已提交（第 {version} 版），回执 {receipt.get('receipt_id')} 可查"


def settle(receipt: dict[str, Any]) -> tuple[bool, str]:
    """办理本班结转；只要有待核量依据就拒绝把零方当成最终实量。"""
    basis = live_basis(receipt)
    summary = summarize(basis)

    if summary["pending_count"]:
        return False, (
            f"有 {summary['pending_count']} 笔原班漏报已送核量、实量未核定，"
            "不能按零方交账；请先在砼浇筑核定方量，再沿原回执办理"
        )
    settled = receipt.get("settlement")
    if not basis and not receipt.get("declaration") and not settled:
        return False, "暂无交账依据：既没有浇筑记录，也没有无作业声明，无法办理交账"
    if settled and settled.get("no_work"):
        return True, (
            f"该班次已按无作业零方交账，结账 0 方，回执 {receipt.get('receipt_id')} 可查"
        )

    quantity = summary["quantity"] if basis else 0
    existing = receipt.get("settlement")
    if existing:
        if (summary["done_count"] and summary["quantity"] == as_number(existing.get("quantity"))
                and summary["ids"] == existing.get("settled_ids")):
            refresh(receipt)
            return True, (
                f"该班次已交账且依据未变化，仍为 {format_quantity(existing.get('quantity'))} 方"
            )
        # 首次办理的依据作为快照保留，更正结果写入下一版历史。
        history = existing.setdefault("history", [])
        history.append({
            "version": len(history) + 1,
            "at": now_text(),
            "quantity": quantity,
            "basis": copy.deepcopy(basis),
            "settled_ids": summary["ids"],
            "reason": "交账更正",
        })
        existing["quantity"] = quantity
        existing["settled_ids"] = summary["ids"]
        existing["latest_at"] = now_text()
        existing["updated"] = True
        refresh(receipt)
        return True, (
            f"交账更正已完成：按核量结果结账 {format_quantity(quantity)} 方，"
            f"第 {len(history)} 版依据留档可查"
        )

    receipt["settlement"] = {
        "version": 1,
        "at": now_text(),
        "latest_at": now_text(),
        "quantity": quantity,
        "settled_ids": summary["ids"],
        "basis": copy.deepcopy(basis),
        "no_work": False,
        "history": [{
            "version": 1,
            "at": now_text(),
            "quantity": quantity,
            "basis": copy.deepcopy(basis),
            "settled_ids": summary["ids"],
            "reason": "零方无作业交账" if not basis else "本班交账",
        }],
    }
    refresh(receipt)
    return True, (
        f"班次交账已完成：结账 {format_quantity(quantity)} 方，"
        f"{len(basis)} 笔依据入账，回执 {receipt.get('receipt_id')} 已生成"
    )


# ---- 回执查找 --------------------------------------------------------------
def resolve_receipt(value: Any = None, shift_no_value: Any = None,
                    entry_id: Any = None) -> dict[str, Any] | None:
    _ensure()
    text = str(value or "").strip()
    shift_text = str(shift_no_value or "").strip()
    for receipt in receipts():
        if text and text in {
            str(receipt.get("receipt_id")), str(receipt.get("id")), str(receipt.get("shift_no")),
        }:
            return receipt
        if shift_text and shift_text == receipt.get("shift_no"):
            return receipt
        if entry_id not in (None, "") and str(entry_id) == str(receipt.get("entry_id")):
            return receipt
    return None


def receipt_for_shift_no(shift_no_value: str) -> dict[str, Any] | None:
    """按班次编号找已有回执；若作业日志里已有该班次而回执尚未生成，则补建。"""
    found = resolve_receipt(shift_no_value=shift_no_value)
    if found:
        return found
    entry = next(
        (row for row in store.rows("daily_log")
         if str(row.get("登记编号") or "").strip() == str(shift_no_value or "").strip()),
        None,
    )
    if entry is None:
        return None
    target = find_receipt(shift_key=shift_key(entry))
    if target is None:
        _ensure()
        target = receipt_for_entry(entry)
        refresh(target)
    return target


# ---- 交账动作 --------------------------------------------------------------
def apply_action(receipt: dict[str, Any], action: str,
                 values: dict[str, Any] | None = None) -> tuple[bool, str]:
    """作业日志的交账动作：无作业声明、本班结转、交账更正、接续登记。"""
    values = values or {}
    # 已交账后又有新的待核量依据：状态派生为「交账更正」，本班结转与交账更正都按更正办理。
    if action == "无浇筑声明":
        return True, declare_no_work(receipt, values)
    if action == "无作业交账":
        if receipt.get("settlement") and not receipt["settlement"].get("superseded"):
            return True, "该班次已交账，无需重复办理无作业交账"
        if live_basis(receipt):
            return False, "该班次已有浇筑申报（含待核量漏报），不能按无作业零方交账"
        declaration = receipt.get("declaration")
        if declaration is None:
            declaration = default_declaration({**values, "附注": values.get("附注") or "零方无作业交账"})
            receipt["declaration"] = {**declaration, "no_work": True}
        else:
            declaration = {**declaration, "no_work": True}
            receipt["declaration"] = declaration
        receipt["settlement"] = {
            "version": 1,
            "at": now_text(),
            "latest_at": now_text(),
            "quantity": 0,
            "settled_ids": [],
            "basis": [],
            "no_work": True,
            "history": [{
                "version": 1, "at": now_text(), "quantity": 0, "basis": [],
                "settled_ids": [], "reason": "无作业零方交账",
            }],
        }
        refresh(receipt)
        return True, f"无作业交账已完成：按零方结账，回执 {receipt.get('receipt_id')} 已生成"
    if action in ("本班结转", "交账更正"):
        return settle(receipt)
    if action == "登记接续":
        return register_extension(receipt, values)
    return False, f"动作「{action}」不属于班次交账可执行范围"


def register_extension(receipt: dict[str, Any],
                       values: dict[str, Any]) -> tuple[bool, str]:
    """接班组凭回执登记接续事项；原班依据保持原记录、不被记进接班组。"""
    linked_shift = str(
        values.get("linked_shift_no") or values.get("接续班次") or values.get("接续班次编号") or ""
    ).strip()
    if not linked_shift:
        return False, "请在接续班次中填写本班组班次编号，回执才能区分原班与接续记录"
    existing = next(
        (item for item in live_linked(receipt) if item["shift_no"] == linked_shift),
        None,
    )
    if existing is not None:
        return True, (
            f"接续事项已登记在接续班次 {linked_shift}（砼浇筑 #{existing['concrete_id']}），"
            "同一班次只登记一次，原班依据保持原记录"
        )
    if receipt.get("status") not in RECEIPT_READY_FOR_LINK:
        return False, (
            f"回执 {receipt.get('receipt_id')} 当前为「{receipt.get('status')}」，"
            "尚无已受理的浇筑依据，接班组暂不能凭回执接续登记"
        )
    quantity = as_number(values.get("实量方量") or values.get("浇筑方量"))
    # 接续事项先登记、方量后核定，不能把未填方量当零方。
    quantity_pending = quantity is None
    quantity = 0 if quantity is None else quantity
    rows = store.rows("concrete")
    number = max((int(row.get("id", 0)) for row in rows), default=0) + 1
    part = str(values.get("接续事项") or values.get("浇筑部位") or receipt.get("part") or "")
    entry = {
        "id": number,
        "status": "已确认" if not quantity_pending else "待确认",
        "pending": bool(quantity_pending),
        "abnormal": False,
        "浇筑部位": part,
        "浇筑方量": quantity if not quantity_pending else "",
        "实量方量": quantity if not quantity_pending else None,
        "数量状态": "已核定" if not quantity_pending else "待核量",
        "quantity_pending": quantity_pending,
        "配合比编号": str(values.get("配合比编号") or f"EXT-{number:04d}"),
        "养护方式": str(values.get("养护方式") or ""),
        "登记编号": str(values.get("登记编号") or f"EXT-{number:04d}"),
        "负责人": str(values.get("负责人") or ""),
        "附注": f"凭班次交账回执 {receipt.get('receipt_id')} 登记接续",
        "receipt_id": receipt.get("receipt_id"),
        "receipt_shift_no": receipt.get("shift_no"),
        "linked_shift_no": linked_shift,
        "origin_shift_no": receipt.get("shift_no") or "",
        "is_extension": True,
        "is_missed": False,
        "source": "接续登记",
        "shift_no": linked_shift,
    }
    rows.append(entry)
    extension = receipt.setdefault("extensions", [])
    extension = [item for item in extension if item.get("concrete_id") != number]
    extension.append({
        "concrete_id": number,
        "linked_shift_no": linked_shift,
        "at": now_text(),
        "quantity": quantity if not quantity_pending else None,
    })
    receipt["extensions"] = extension
    refresh(receipt)
    return True, (
        f"接续事项已登记：接续班次 {linked_shift}，登记编号 {entry['登记编号']}；"
        f"原班 {receipt.get('shift_no')} 的漏报仍按原记录补齐，不计入接续班次"
    )


def view(receipt: dict[str, Any]) -> dict[str, Any]:
    settlement = receipt.get("settlement") or {}
    return {
        "receipt_id": receipt.get("receipt_id"),
        "entry_id": receipt.get("entry_id"),
        "shift_no": receipt.get("shift_no"),
        "date": receipt.get("date"),
        "part": receipt.get("part"),
        "shift": receipt.get("shift"),
        "status": receipt.get("status"),
        "reason": receipt.get("reason"),
        "declaration": receipt.get("declaration"),
        "declarations": receipt.get("declarations") or [],
        "settlement": receipt.get("settlement"),
        "no_work": bool(settlement.get("no_work")),
        "basis": receipt.get("basis") or [],
        "received": receipt.get("received") or [],
        "extensions": receipt.get("extensions") or [],
        "pending_quantity_text": receipt.get("pending_quantity_text"),
        "handover_quantity": receipt.get("handover_quantity"),
    }
