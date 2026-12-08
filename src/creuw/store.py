"""SQLite store: deals in a run, broker claims checked, risks recorded, credit memo proposals."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS deals (
  id TEXT, run_id TEXT, folder TEXT, inputs_hash TEXT, status TEXT NOT NULL DEFAULT 'open', note TEXT DEFAULT '',
  PRIMARY KEY (id, run_id)
);
CREATE TABLE IF NOT EXISTS claims (run_id TEXT, deal_id TEXT, metric TEXT, data TEXT, PRIMARY KEY (run_id, deal_id, metric));
CREATE TABLE IF NOT EXISTS risks (run_id TEXT, deal_id TEXT, code TEXT, severity TEXT, comment TEXT,
  PRIMARY KEY (run_id, deal_id, code));
CREATE TABLE IF NOT EXISTS proposals (
  id TEXT PRIMARY KEY, run_id TEXT, deal_id TEXT, folder TEXT, recommendation TEXT, amount_minor INTEGER,
  memo TEXT, rationale TEXT, as_of TEXT, inputs_hash TEXT, maker TEXT, content_hash TEXT,
  status TEXT NOT NULL DEFAULT 'pending', checker TEXT, decided_at TEXT, decision_note TEXT, memo_file TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_memo ON proposals(run_id, deal_id) WHERE status IN ('pending','approved');
"""


class Store:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def add_deal(self, run_id: str, deal_id: str, folder: Path, inputs_hash: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO deals (id, run_id, folder, inputs_hash) VALUES (?,?,?,?)",
                (deal_id, run_id, str(folder), inputs_hash),
            )

    def deal(self, run_id: str, deal_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM deals WHERE run_id = ? AND id = ?", (run_id, deal_id)).fetchone()
        return dict(r) if r else None

    def deals(self, run_id: str, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM deals WHERE run_id = ?", [run_id]
        if status:
            sql += " AND status = ?"
            args.append(status)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY id", args)]

    def set_deal(self, run_id: str, deal_id: str, status: str, note: str = "") -> None:
        with self.db:
            self.db.execute(
                "UPDATE deals SET status = ?, note = ? WHERE run_id = ? AND id = ?",
                (status, note, run_id, deal_id),
            )

    def put_claim(self, run_id: str, deal_id: str, data: dict) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO claims VALUES (?,?,?,?)",
                (run_id, deal_id, data["metric"], json.dumps(data)),
            )

    def claims(self, run_id: str, deal_id: str) -> list[dict]:
        return [
            json.loads(r["data"])
            for r in self.db.execute(
                "SELECT data FROM claims WHERE run_id = ? AND deal_id = ? ORDER BY metric", (run_id, deal_id)
            )
        ]

    def put_risk(self, run_id: str, deal_id: str, code: str, severity: str, comment: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO risks VALUES (?,?,?,?,?)", (run_id, deal_id, code, severity, comment)
            )

    def risks(self, run_id: str, deal_id: str) -> list[dict]:
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT code, severity, comment FROM risks WHERE run_id = ? AND deal_id = ? ORDER BY code",
                (run_id, deal_id),
            )
        ]
