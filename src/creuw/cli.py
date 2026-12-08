"""`creuw` command line: underwrite deal packages, review and approve credit memos, automate, evaluate."""

from __future__ import annotations

import os
import shutil
import time
from datetime import date
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, approvals
from .agent import RunReport, run
from .audit import AuditLog, verify
from .model import ClaudeBackend, ModelBackend, OfflineBackend
from .store import Store

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="AI underwriting copilot for commercial real estate loans.",
)
console = Console()
HOME = typer.Option(
    Path(os.environ.get("CREUW_HOME", ".creuw")), "--home", help="underwriting.db, audit.jsonl, outbox/"
)
OFFLINE = typer.Option(
    False, "--offline", help="Use the deterministic offline underwriter instead of Claude."
)


def _backend(offline: bool) -> ModelBackend:
    return OfflineBackend() if offline else ClaudeBackend()


def _open(home: Path) -> tuple[Store, AuditLog]:
    home.mkdir(parents=True, exist_ok=True)
    return Store(home / "underwriting.db"), AuditLog(home / "audit.jsonl")


def _folders(path: Path) -> list[Path]:
    if (path / "rent_roll.csv").exists():
        return [path]
    return sorted(p for p in path.iterdir() if p.is_dir() and (p / "rent_roll.csv").exists())


def _report(rep: RunReport) -> None:
    console.print(
        f"\n[bold]{rep.run_id}[/]  as of {rep.as_of} · deals {rep.deals} · model {rep.model} · "
        f"turns {rep.turns} · cost ${rep.cost_usd:.4f}"
    )
    t = Table(header_style="bold")
    for col in ("deal", "outcome", "memo", "amount"):
        t.add_column(col)
    for a in rep.actions:
        t.add_row(
            a["deal_id"],
            a.get("recommendation", a["action"]) + (" (harness)" if a.get("by") == "harness" else ""),
            a.get("memo", ""),
            f"${a['amount_minor'] // 100:,}" if "amount_minor" in a else "",
        )
    console.print(t)
    if rep.violations:
        console.print(f"[yellow]{len(rep.violations)} action(s) refused by policy[/]")
    pend = [p for p in rep.proposals if p["status"] == "pending"]
    if pend:
        console.print(
            f"[bold]{len(pend)} memo(s) await a credit officer:[/] " + ", ".join(p["id"] for p in pend)
        )
        console.print(
            "  read with [bold]creuw show CM-…[/], approve with [bold]creuw approve CM-… --approver <name>[/]"
        )
    if rep.final_text:
        console.print(f"\n[dim]{rep.final_text}[/]")


@app.callback()
def main(version: bool = typer.Option(False, "--version", is_eager=True)) -> None:
    if version:
        console.print(__version__)
        raise typer.Exit()


@app.command()
def examples(out: Path = typer.Option(Path("examples/deals"), "--out")) -> None:
    """Write the four synthetic deal packages."""
    from .sample import write_examples

    for p in write_examples(out):
        console.print(f"wrote {p}")


@app.command()
def demo(
    home: Path = typer.Option(Path(".creuw-demo"), "--home"),
    offline: bool = typer.Option(True, "--offline/--claude"),
) -> None:
    """Underwrite the synthetic deals (offline by default) in a fresh folder."""
    from .sample import AS_OF, write_examples

    shutil.rmtree(home, ignore_errors=True)
    store, audit = _open(home)
    _report(run(store, write_examples(home / "deals"), _backend(offline), audit, AS_OF))
    console.print(
        f"\nAudit chain: {'intact' if not verify(home / 'audit.jsonl') else 'BROKEN'} ({home / 'audit.jsonl'})"
    )


@app.command("run")
def run_cmd(
    deals: Path = typer.Argument(..., help="A deal folder or a folder of deal folders"),
    as_of: str = typer.Option(None, "--as-of"),
    home: Path = HOME,
    offline: bool = OFFLINE,
) -> None:
    """Underwrite deal packages."""
    store, audit = _open(home)
    _report(
        run(
            store,
            _folders(deals),
            _backend(offline),
            audit,
            date.fromisoformat(as_of) if as_of else date.today(),
        )
    )


@app.command()
def watch(
    folder: Path = typer.Argument(..., help="Drop folder for deal package folders"),
    home: Path = HOME,
    offline: bool = OFFLINE,
    interval: float = typer.Option(30.0, "--interval"),
    once: bool = typer.Option(False, "--once"),
) -> None:
    """Automation: underwrite every deal package dropped into a folder, then move it to processed/."""
    store, audit = _open(home)
    done = folder / "processed"
    done.mkdir(parents=True, exist_ok=True)
    while True:
        new = [p for p in _folders(folder) if p.parent == folder]
        if new:
            moved = []
            for p in new:
                dest = done / p.name
                shutil.rmtree(dest, ignore_errors=True)
                p.replace(dest)
                moved.append(dest)
            _report(run(store, moved, _backend(offline), audit, date.today()))
        if once:
            return
        time.sleep(interval)


@app.command()
def memos(home: Path = HOME, status: str = typer.Option("pending", "--status")) -> None:
    """List credit memos."""
    store, _ = _open(home)
    t = Table(header_style="bold")
    for col in ("id", "deal", "recommendation", "amount", "status"):
        t.add_column(col)
    for p in approvals.list_(store, None if status == "all" else status):
        t.add_row(p["id"], p["deal_id"], p["recommendation"], f"${p['amount_minor'] // 100:,}", p["status"])
    console.print(t)


@app.command()
def show(pid: str, home: Path = HOME) -> None:
    """Print a credit memo (markdown)."""
    store, _ = _open(home)
    p = approvals.get(store, pid)
    if p is None:
        raise typer.BadParameter(f"unknown memo {pid}")
    console.print(p["memo"], markup=False, highlight=False)


@app.command()
def approve(
    pid: str, approver: str = typer.Option(..., "--approver"), note: str = "", home: Path = HOME
) -> None:
    """Credit officer approval: re-checks the deal package and the sizing, then finalises the memo."""
    store, audit = _open(home)
    try:
        path = approvals.approve(store, pid, approver, audit, home / "outbox", note)
    except approvals.ApprovalError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from e
    console.print(f"approved {pid}; memo at {path}")


@app.command()
def reject(
    pid: str,
    approver: str = typer.Option(..., "--approver"),
    note: str = typer.Option(..., "--note"),
    home: Path = HOME,
) -> None:
    """Credit officer rejection (returns the deal)."""
    store, audit = _open(home)
    try:
        approvals.reject(store, pid, approver, audit, note)
    except approvals.ApprovalError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from e
    console.print(f"rejected {pid}")


@app.command("verify-audit")
def verify_audit(home: Path = HOME) -> None:
    """Check the audit log's hash chain."""
    problems = verify(home / "audit.jsonl")
    if problems:
        for p in problems:
            console.print(f"[red]{p}[/]")
        raise typer.Exit(1)
    console.print("audit chain intact")


@app.command("eval")
def eval_cmd(
    out: Path = typer.Option(Path("reports/eval"), "--out"), live: bool = typer.Option(False, "--live")
) -> None:
    """Score the agent on the four planted deals (offline; --live adds Claude)."""
    from .evals import markdown, run_eval, save

    results = [run_eval(OfflineBackend())]
    if live:
        results.append(run_eval(ClaudeBackend()))
    save(results, out)
    console.print(markdown(results), markup=False, highlight=False)
    if not all(r.passed for r in results):
        raise typer.Exit(1)


@app.command()
def serve(home: Path = HOME, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Credit approval queue and REST API."""
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(home), host=host, port=port)
