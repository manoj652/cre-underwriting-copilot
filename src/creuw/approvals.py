"""Maker-checker for credit memos. Only a credit officer's approval finalises a memo.

* checker != maker, and never a machine identity; optional allow-list in CREUW_CHECKERS;
* a memo is content-hashed when submitted and verified at approval;
* the deal package is hashed too: if the rent roll, T-12, request or memo changed, approval is refused;
* the engine re-sizes the loan at approval and refuses an amount above the maximum loan.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path

from .audit import AuditLog
from .deal import inputs_hash, load
from .engine import Standards, analyze
from .store import Store

_MACHINE = re.compile(
    r"(^|[^a-z])(agent|bot|system|service|svc|auto|automation|robot|ai|copilot)([^a-z]|$)", re.I
)


class ApprovalError(ValueError):
    pass


def check_checker(checker: str, maker: str) -> None:
    name = (checker or "").strip()
    if not name or name.lower() == maker.lower() or _MACHINE.search(name):
        raise ApprovalError("the checker must be a named credit officer other than the maker (four-eyes)")
    allowed = {c.strip().lower() for c in os.environ.get("CREUW_CHECKERS", "").split(",") if c.strip()}
    if allowed and name.lower() not in allowed:
        raise ApprovalError(f"{name} is not an authorised credit officer")


_KEYS = ("deal_id", "recommendation", "amount_minor", "memo", "rationale", "as_of", "inputs_hash")


def _hash(p: dict) -> str:
    body = json.dumps({k: p[k] for k in _KEYS}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def create(store: Store, run_id: str, maker: str, folder: str, **p) -> str:
    n = store.db.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] + 1
    pid = f"CM-{n:05d}"
    with store.db:
        store.db.execute(
            "INSERT INTO proposals (id, run_id, deal_id, folder, recommendation, amount_minor, memo, rationale, as_of, "
            "inputs_hash, maker, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pid,
                run_id,
                p["deal_id"],
                folder,
                p["recommendation"],
                p["amount_minor"],
                p["memo"],
                p["rationale"],
                p["as_of"],
                p["inputs_hash"],
                maker,
                _hash(p),
            ),
        )
    store.set_deal(run_id, p["deal_id"], "submitted", pid)
    return pid


def get(store: Store, pid: str) -> dict | None:
    r = store.db.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
    return dict(r) if r else None


def list_(store: Store, status: str | None = None, run_id: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM proposals WHERE 1=1", []
    if status:
        sql += " AND status = ?"
        args.append(status)
    if run_id:
        sql += " AND run_id = ?"
        args.append(run_id)
    return [dict(r) for r in store.db.execute(sql + " ORDER BY id", args)]


def approve(
    store: Store,
    pid: str,
    checker: str,
    audit: AuditLog,
    outbox: Path,
    note: str = "",
    std: Standards | None = None,
) -> Path:
    p = get(store, pid)
    if p is None:
        raise ApprovalError(f"unknown memo {pid}")
    if p["status"] != "pending":
        raise ApprovalError(f"{pid} is {p['status']}")
    check_checker(checker, p["maker"])
    if _hash(p) != p["content_hash"]:
        raise ApprovalError(f"{pid} was modified after submission; it cannot be approved")
    folder = Path(p["folder"])
    if inputs_hash(folder) != p["inputs_hash"]:
        raise ApprovalError("the deal package changed after the memo was written; underwrite it again")
    sz = analyze(load(folder), date.fromisoformat(p["as_of"]), std)["sizing"]
    if p["amount_minor"] > sz["max_loan_minor"]:
        raise ApprovalError("the recommended amount exceeds the engine's maximum loan")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    outbox.mkdir(parents=True, exist_ok=True)
    path = outbox / f"{pid}-{p['deal_id']}.md"
    path.write_text(
        p["memo"] + f"\nApproved by {checker} on {now}. Memo hash {p['content_hash']}.\n", encoding="utf-8"
    )
    with store.db:
        store.db.execute(
            "UPDATE proposals SET status='approved', checker=?, decided_at=?, decision_note=?, memo_file=? "
            "WHERE id=?",
            (checker, now, note, path.name, pid),
        )
    store.set_deal(p["run_id"], p["deal_id"], "approved", pid)
    audit.write(
        "approval",
        p["run_id"],
        memo=pid,
        deal=p["deal_id"],
        checker=checker,
        decision="approved",
        recommendation=p["recommendation"],
        amount_minor=p["amount_minor"],
        content_hash=p["content_hash"],
    )
    return path


def reject(store: Store, pid: str, checker: str, audit: AuditLog, note: str) -> None:
    p = get(store, pid)
    if p is None or p["status"] != "pending":
        raise ApprovalError(f"{pid} is not pending")
    check_checker(checker, p["maker"])
    if not note.strip():
        raise ApprovalError("a rejection needs a reason")
    with store.db:
        store.db.execute(
            "UPDATE proposals SET status='rejected', checker=?, decided_at=?, decision_note=? WHERE id=?",
            (checker, datetime.now(timezone.utc).isoformat(timespec="seconds"), note, pid),
        )
    store.set_deal(p["run_id"], p["deal_id"], "returned", f"{pid}: {note}")
    audit.write(
        "approval", p["run_id"], memo=pid, deal=p["deal_id"], checker=checker, decision="rejected", note=note
    )
