"""班次交账（无作业交账 / 回执 / 结转与更正）的后端行为测试。

运行：backend/.venv/bin/python -m unittest discover -s tests -v
测试用独立临时库，不会动 runtime/workbench.sqlite3。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class ShiftAccountTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = tempfile.mktemp(suffix=".sqlite3")
        os.environ["WORKBENCH_DB"] = cls.db
        from app.services import shift_account  # noqa: F401
        from app.store import store

        cls.store = store

    @classmethod
    def tearDownClass(cls):
        if os.path.exists(cls.db):
            os.remove(cls.db)

    def setUp(self):
        # 每个用例一份干净库：重置内存与落盘的模块记录。
        from app.store import RUNTIME_MODULES
        from app.seed import SEED_ROWS

        with self.store.edit(",".join(list(SEED_ROWS) + list(RUNTIME_MODULES))):
            for name, rows in SEED_ROWS.items():
                self.store.rows(name).clear()
                self.store.rows(name).extend(json.loads(json.dumps(rows)))
            for name in RUNTIME_MODULES:
                self.store.rows(name).clear()
        self.client = _Client()

    # ---- 场景 1：未声明 / 无作业 / 已送核量 ---------------------------------
    def test_three_receiving_states(self):
        undeclared = self.client.daily("E1", "E1-1")
        declared = self.client.daily("E2", "E2-1")
        pending = self.client.daily("E3", "E3-1")

        ok, message = self.client.action("daily_log", undeclared["id"], "本班结转")
        self.assertFalse(ok, message)
        self.assertIn("暂无交账依据", message)

        ok, message = self.client.action("daily_log", declared["id"], "无浇筑声明")
        self.assertTrue(ok, message)
        ok, message = self.client.action("daily_log", declared["id"], "无作业交账")
        self.assertTrue(ok, message)
        receipt = self.client.receipt(declared["id"])
        self.assertEqual(receipt["status"], "已交账")
        self.assertEqual(receipt["settlement"]["quantity"], 0)

        ok, message = self.client.action("daily_log", pending["id"], "无浇筑声明")
        self.assertTrue(ok, message)
        missed = self.client.concrete("E3", "E3-MISS", receipt_shift_no="E3-1", missed=True)
        ok, message = self.client.action("concrete", missed["id"], "提交漏报")
        self.assertTrue(ok, message)
        receipt = self.client.receipt(pending["id"])
        self.assertEqual(receipt["status"], "待核量")
        self.assertEqual(receipt["basis"][0]["quantity"], "待核量")
        self.assertIsNone(receipt["basis"][0]["raw_quantity"])
        ok, message = self.client.action("daily_log", pending["id"], "本班结转")
        self.assertFalse(ok, message)
        self.assertIn("不能按零方交账", message)

    # ---- 场景 2：待核量时接班组登记；核定 6 方后原班结转 -------------------
    def test_pending_link_then_settle_six(self):
        night = self.client.daily("E3", "E3-N", shift="E3 夜班")
        self.client.action("daily_log", night["id"], "无浇筑声明")
        missed = self.client.concrete("E3", "E3-MISS-01", receipt_shift_no="E3-N", missed=True,
                                      quantity="6")
        self.client.action("concrete", missed["id"], "提交漏报")

        ok, message = self.client.action(
            "daily_log", night["id"], "登记接续",
            {"接续班次": "E4-D", "接续事项": "接续事项", "实量方量": "1"})
        self.assertTrue(ok, message)
        concrete = self.client.rows("concrete")
        extension = [r for r in concrete if r.get("linked_shift_no") == "E4-D"][0]
        self.assertEqual(extension["shift_no"], "E4-D")
        self.assertEqual(extension["origin_shift_no"], "E3-N")
        # 接续记录仍挂在原回执名下，但实量只算接续班次
        self.assertEqual(extension["receipt_id"], self.client.receipt(night["id"])["receipt_id"])

        # 原班漏报仍只按自己的记录补齐，没有被记进接班组
        self.assertEqual(missed["origin_shift_no"], "E3-N")
        ok, message = self.client.action("concrete", missed["id"], "确认浇筑", {"实量方量": "6"})
        self.assertTrue(ok, message)
        receipt = self.client.receipt(night["id"])
        self.assertEqual(receipt["status"], "可交账")
        self.assertEqual(receipt["basis"][0]["quantity"], "6")
        self.assertEqual(len(receipt["received"]), 1)
        self.assertEqual(receipt["received"][0]["quantity"], "1")

        ok, message = self.client.action("daily_log", night["id"], "本班结转")
        self.assertTrue(ok, message)
        receipt = self.client.receipt(night["id"])
        self.assertEqual(receipt["status"], "已交账")
        self.assertEqual(receipt["settlement"]["quantity"], 6.0)
        self.assertEqual(len(receipt["settlement"]["settled_ids"]), 1)

        # 同一笔漏报重复提交不新增实量
        ok, message = self.client.action("concrete", missed["id"], "提交漏报")
        self.assertTrue(ok, message)
        ok, message = self.client.action("daily_log", night["id"], "本班结转")
        self.assertTrue(ok)
        receipt = self.client.receipt(night["id"])
        self.assertEqual(receipt["settlement"]["quantity"], 6.0)
        self.assertEqual(len(receipt["settlement"]["settled_ids"]), 1)
        self.assertEqual(len(receipt["settlement"]["history"]), 1)

    # ---- 场景 3：E4 的 6 方另记，不进 E3 ---------------------------------
    def test_neighbour_six_stays_separate(self):
        night = self.client.daily("E3", "E3-N")
        self.client.action("daily_log", night["id"], "无浇筑声明")
        missed = self.client.concrete("E3", "E3-MISS", receipt_shift_no="E3-N", missed=True)
        self.client.action("concrete", missed["id"], "提交漏报")

        neighbour = self.client.concrete("E4", "E4-C1", quantity="6")
        ok, message = self.client.action("concrete", neighbour["id"], "确认浇筑", {"实量方量": "6"})
        self.assertTrue(ok, message)
        receipt = self.client.receipt(night["id"])
        self.assertEqual(receipt["status"], "待核量")
        self.assertNotIn(neighbour["id"], [b["concrete_id"] for b in receipt["basis"]])

        row = self.client.entry("daily_log", night["id"])
        self.assertEqual(row["交账方量"], "待核量")

    # ---- 场景 4：声明保留历史、已交账后补漏报走更正 ------------------------
    def test_history_and_correction(self):
        shift = self.client.daily("E5", "E5-1")
        self.client.action("daily_log", shift["id"], "无浇筑声明")
        self.client.action("daily_log", shift["id"], "无浇筑声明")
        receipt = self.client.receipt(shift["id"])
        self.assertEqual(receipt["declaration"]["version"], 2)
        self.assertEqual(len(receipt["declarations"]), 1)

        ok, message = self.client.action("daily_log", shift["id"], "无作业交账")
        self.assertTrue(ok, message)
        late = self.client.concrete("E5", "E5-LATE", receipt_shift_no="E5-1", missed=True)
        self.client.action("concrete", late["id"], "提交漏报")
        receipt = self.client.receipt(shift["id"])
        self.assertEqual(receipt["status"], "待核量")

        ok, message = self.client.action("concrete", late["id"], "确认浇筑", {"实量方量": "3"})
        self.assertTrue(ok, message)
        ok, message = self.client.action("daily_log", shift["id"], "交账更正")
        self.assertTrue(ok, message)
        receipt = self.client.receipt(shift["id"])
        self.assertEqual(receipt["settlement"]["quantity"], 3.0)
        self.assertEqual([h["quantity"] for h in receipt["settlement"]["history"]], [0, 3.0])

    # ---- 场景 5：未声明 / 未申报时接班组不能凭回执接续 --------------------
    def test_link_requires_basis(self):
        shift = self.client.daily("E6", "E6-1")
        ok, message = self.client.action(
            "daily_log", shift["id"], "登记接续", {"接续班次": "E6-N"})
        self.assertFalse(ok, message)
        self.assertIn("尚无已受理的浇筑依据", message)

    def test_undeclared_empty_state(self):
        shift = self.client.daily("E7", "E7-1")
        row = self.client.entry("daily_log", shift["id"])
        self.assertEqual(row["交账状态"], "未申报")
        self.assertEqual(row["交账说明"], "暂无交账依据")


class _Client:
    """直接调用领域服务，避免依赖 httpx 测试客户端。"""

    def __init__(self):
        from app.routers import resource

        self.resource = resource

    def daily(self, part, shift_no, shift=None):
        entry, missing = self.resource.require_service("daily_log").create_entry({
            "施工日期": "2026-12-01",
            "施工部位": part,
            "作业内容": shift or f"{part} 班",
            "登记编号": shift_no,
        })
        assert not missing, missing
        return entry

    def concrete(self, part, number, receipt_shift_no=None, missed=False, quantity="6"):
        values = {
            "浇筑部位": part,
            "浇筑方量": quantity,
            "配合比编号": f"{number}-C",
            "登记编号": number,
            "附注": "夜班漏报" if missed else "",
        }
        if receipt_shift_no:
            values["班次编号"] = receipt_shift_no
        entry, missing = self.resource.require_service("concrete").create_entry(values)
        assert not missing, missing
        return entry

    def action(self, module, entry_id, action, values=None):
        service = self.resource.require_service(module)
        entry, message = service.run_action_with_values(entry_id, action, values or {})
        return entry is not None, message

    def rows(self, module):
        from app.store import store

        return store.rows(module)

    def entry(self, module, entry_id):
        return self.resource.require_service(module).get_entry(entry_id)

    def receipt(self, entry_id):
        from app.services import shift_account

        daily = self.rows("daily_log")
        entry = next(row for row in daily if row["id"] == entry_id)
        return shift_account.view(shift_account.receipt_for_entry(entry))


if __name__ == "__main__":
    unittest.main()
