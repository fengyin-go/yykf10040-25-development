"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS

# 运行期台账（不写进示例数据），启动时就建好，避免写事务里再开连接。
RUNTIME_MODULES = ("shift_receipts",)


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ] + [
                    (name, json.dumps([], ensure_ascii=False))
                    for name in RUNTIME_MODULES
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        active = self.active.get()
        if active:
            # 嵌套写入沿用外层事务：外层负责一次性提交，避免 SQLite 重复加锁。
            yield
            return
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            modules = [name.strip() for name in module.split(",") if name.strip()]
            records = {name: self.read(db, name) for name in modules}
            token = self.active.set((db, modules, records))
            try:
                yield
                db.executemany(
                    "UPDATE modules SET records=? WHERE name=?",
                    [
                        (json.dumps(records[name], ensure_ascii=False), name)
                        for name in modules
                    ],
                )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def ensure(self, module):
        """业务运行期新增的台账（例如班次回执）按需建表，不写进示例数据。"""
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                (module, json.dumps([], ensure_ascii=False)),
            )

    def rows(self, module):
        active = self.active.get()
        if active:
            db, modules, records = active
            return records[module] if module in modules else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
