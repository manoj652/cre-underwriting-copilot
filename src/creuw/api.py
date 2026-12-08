"""REST API and a minimal approval queue. The API can approve or reject proposals; it cannot write or change a memo."""

from __future__ import annotations

from html import escape
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import approvals
from .audit import AuditLog, verify
from .store import Store


class Decision(BaseModel):
    approver: str = Field(min_length=2, max_length=80)
    note: str = Field("", max_length=500)


def create_app(home: str | Path) -> FastAPI:
    h = Path(home)
    store, audit = Store(h / "underwriting.db"), AuditLog(h / "audit.jsonl")
    app = FastAPI(title="cre-underwriting-copilot", version="0.1.0")

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "audit_chain_intact": not verify(h / "audit.jsonl")}

    @app.get("/proposals")
    def proposals(status: str | None = "pending") -> list[dict]:
        return approvals.list_(store, status)

    @app.post("/proposals/{pid}/approve")
    def approve(pid: str, d: Decision) -> dict:
        try:
            path = approvals.approve(store, pid, d.approver, audit, h / "outbox", d.note)
        except approvals.ApprovalError as e:
            raise HTTPException(409, str(e)) from e
        return {"memo": path.name}

    @app.post("/proposals/{pid}/reject")
    def reject(pid: str, d: Decision) -> dict:
        try:
            approvals.reject(store, pid, d.approver, audit, d.note)
        except approvals.ApprovalError as e:
            raise HTTPException(409, str(e)) from e
        return {"status": "rejected"}

    @app.get("/audit")
    def audit_log(run_id: str | None = None) -> list[dict]:
        return audit.records(run_id)

    @app.get("/", response_class=HTMLResponse)
    def queue() -> str:
        rows = "".join(
            f"<tr><td>{escape(p['id'])}</td><td>{escape(p['deal_id'])}</td><td>{escape(p['recommendation'])}</td>"
            f"<td class=n>${p['amount_minor'] // 100:,}</td><td><pre>{escape(p['memo'])}</pre></td></tr>"
            for p in approvals.list_(store, "pending")
        )
        return _PAGE.replace("{rows}", rows or "<tr><td colspan=5>Nothing waiting.</td></tr>")

    return app


_PAGE = """<!doctype html><html><head><meta charset=utf-8><title>Credit approvals</title>
<style>body{font:14px system-ui;margin:32px;color:#14171c}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #e3e6eb;padding:8px;text-align:left;vertical-align:top}pre{margin:0;font-size:12px;white-space:pre-wrap}.n{text-align:right}</style>
</head><body><h1>Credit memos awaiting a credit officer</h1>
<p>Approve with <code>POST /proposals/{id}/approve</code> or <code>creuw approve</code>. Approval re-checks the
deal package and the sizing.</p>
<table><tr><th>Id</th><th>Deal</th><th>Recommendation</th><th class=n>Amount</th><th>Memo</th></tr>{rows}</table>
</body></html>"""
