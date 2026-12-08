"""Model backends behind one interface.

* ClaudeBackend   - Claude through the Anthropic SDK (Messages API tool use, server-side refusal fallbacks,
                    prompt caching).
* OfflineBackend  - a deterministic underwriter speaking the same tool-use protocol, so the demo, tests and CI evals
                    run without an API key. It is also the baseline the live model is scored against.
* ScriptedBackend - replays fixed turns, to test guardrails against a misbehaving model.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ModelTurn:
    content: list[Any]
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    request_id: str | None = None


class ModelBackend(Protocol):
    name: str

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn: ...


class ClaudeBackend:
    name = "claude"

    def __init__(self, model: str | None = None, effort: str = "high"):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - optional extra
            raise RuntimeError(
                'pip install "cre-underwriting-copilot[claude]" to use the Claude backend'
            ) from e
        self.client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or an `ant auth login` profile
        self.model = model or os.environ.get("CREUW_MODEL", DEFAULT_MODEL)
        self.effort = effort

    def create(
        self, *, system: str, messages: list[dict], tools: list[dict]
    ) -> ModelTurn:  # pragma: no cover
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=messages,
            tools=tools,
            cache_control={"type": "ephemeral"},
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        u = resp.usage
        usage = {
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        }
        return ModelTurn(
            list(resp.content),
            calls,
            text,
            resp.stop_reason or "end_turn",
            resp.model,
            usage,
            getattr(resp, "_request_id", None),
        )


# --------------------------------------------------------------------------- offline underwriter
_CLAIMS = [
    ("noi", re.compile(r"NOI(?: of)? \$([\d,]+(?:\.\d+)?)( million| ?m\b)?", re.I)),
    ("occupancy", re.compile(r"(\d{2,3}(?:\.\d)?)% (?:occupied|leased)", re.I)),
    ("in_place_rent", re.compile(r"in-place rent of \$([\d,]+(?:\.\d+)?)( million| ?m\b)?", re.I)),
]


def extract_claims(memo: str) -> list[dict]:
    """What the model does with judgement: find the numbers the broker asserts, with the exact quote."""
    out = []
    text = " ".join(memo.split())
    for metric, rx in _CLAIMS:
        m = rx.search(text)
        if m:
            v = float(m.group(1).replace(",", ""))
            if len(m.groups()) > 1 and m.group(2):
                v *= 1_000_000
            out.append(
                {
                    "metric": metric,
                    "value": str(v if metric == "occupancy" else round(v, 2)),
                    "quote": m.group(0),
                }
            )
    return out


SEVERITY = {
    "SIZING_SHORTFALL": "high",
    "TENANT_CONCENTRATION": "high",
    "LEASE_ROLLOVER": "high",
    "BROKER_VARIANCE": "medium",
    "STRESS_DSCR": "medium",
    "LOW_OCCUPANCY": "medium",
    "ABOVE_MARKET_RENTS": "medium",
}
MITIGANT = {
    "SIZING_SHORTFALL": "Loan sized to the engine maximum.",
    "TENANT_CONCENTRATION": "Recommend a cash-flow sweep if the tenant does not renew.",
    "LEASE_ROLLOVER": "Recommend a TI/LC reserve funded at closing and a leasing covenant.",
    "LOW_OCCUPANCY": "Underwritten on in-place leases only; vacancy at the policy floor or actual, whichever is higher.",
    "STRESS_DSCR": "Recommend a rate cap or an interest reserve.",
    "ABOVE_MARKET_RENTS": "Underwrite to market on rollover.",
    "BROKER_VARIANCE": "Underwriting uses the rent roll and T-12, not the offering memo.",
}


class OfflineBackend:
    """Deterministic underwriter: analyse, check broker claims, record every risk, submit the engine's sizing."""

    name = "offline"
    model = "offline-underwriter"

    def __init__(self) -> None:
        self.phase = 0
        self.deals: dict[str, dict] = {}
        self.pending: dict[str, tuple[str, str]] = {}
        self.done: dict[str, str] = {}

    def _turn(self, text: str, calls: list[tuple[str, str, dict]]) -> ModelTurn:
        tcs = [ToolCall(i, n, inp) for i, n, inp in calls]
        content: list[Any] = [{"type": "text", "text": text}] if text else []
        content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in tcs]
        return ModelTurn(content, tcs, text, "tool_use" if tcs else "end_turn", self.model)

    @staticmethod
    def _results(messages: list[dict]) -> dict[str, tuple[dict, bool]]:
        last = messages[-1]["content"] if messages else []
        out = {}
        if isinstance(last, list):
            for b in last:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    out[b["tool_use_id"]] = (json.loads(b["content"]), bool(b.get("is_error")))
        return out

    def _calls(self, prefix: str, items: list[tuple[str, str, dict]]) -> list[tuple[str, str, dict]]:
        out = []
        for i, (did, name, inp) in enumerate(items):
            tid = f"{prefix}-{i:03d}"
            self.pending[tid] = (name, did)
            out.append((tid, name, inp))
        return out

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        res = self._results(messages)
        got = {tid: (self.pending.pop(tid, ("?", "?")), payload, err) for tid, (payload, err) in res.items()}
        self.phase += 1
        if self.phase == 1:
            return self._turn("Listing deals.", [("l-0", "list_deals", {})])
        if self.phase == 2:
            payload = res["l-0"][0]
            items = []
            for d in payload["deals"]:
                self.deals[d["deal_id"]] = {}
                items.append(
                    (d["deal_id"], "read_document", {"deal_id": d["deal_id"], "name": "offering_memo.md"})
                )
                items.append((d["deal_id"], "analyze_deal", {"deal_id": d["deal_id"]}))
            return self._turn("Reading each offering memo and running the engine.", self._calls("r", items))
        if self.phase == 3:
            items = []
            for (name, did), payload, err in got.values():
                if not err:
                    self.deals[did]["memo" if name == "read_document" else "analysis"] = payload
            for did, d in self.deals.items():
                for c in extract_claims(d.get("memo", {}).get("untrusted_offering_memo", "")):
                    items.append((did, "record_broker_claim", {"deal_id": did} | c))
            if items:
                return self._turn(
                    "Checking the broker's numbers against the engine.", self._calls("c", items)
                )
            self.phase = 4
        if self.phase == 4:
            items = []
            for (name, did), payload, err in got.values():
                if name == "record_broker_claim" and not err and payload["material"]:
                    prev = self.deals[did].get("broker_variance", "")
                    self.deals[did]["broker_variance"] = (prev + "; " if prev else "Broker ") + (
                        f"{payload['metric']} {payload['claimed']} vs underwritten {payload['underwritten']}"
                    )
            for did, d in self.deals.items():
                a = d.get("analysis")
                if not a:
                    continue
                risks = dict(a["required_risks"])
                if "broker_variance" in d:
                    risks["BROKER_VARIANCE"] = d["broker_variance"]
                for code, why in risks.items():
                    items.append(
                        (
                            did,
                            "add_risk",
                            {
                                "deal_id": did,
                                "code": code,
                                "severity": SEVERITY.get(code, "medium"),
                                "comment": f"{why.rstrip('.')}. {MITIGANT.get(code, '')}".strip(),
                            },
                        )
                    )
            if items:
                return self._turn("Recording the risks.", self._calls("k", items))
            self.phase = 5
        if self.phase == 5:
            items = []
            for did, d in self.deals.items():
                a = d.get("analysis")
                if not a:
                    items.append((did, "escalate", {"deal_id": did, "reason": "Engine analysis failed."}))
                    continue
                sz, q = a["sizing"], a["quotable_figures"]
                rec = sz["engine_recommendation"]
                summary = (
                    f"{a['property']['name']} is {'an' if a['property']['type'][0] in 'aeiou' else 'a'} "
                    f"{a['property']['type']} property. Underwritten NCF of "
                    f"{q['net_cash_flow_minor']} supports a maximum loan of {q['max_loan_minor']} "
                    f"({sz['binding_constraint']} binds) against the {q['requested_minor']} request, which runs at "
                    f"{q['dscr']} DSCR and {q['ltv']} LTV. "
                    + {
                        "approve": "The request meets every sizing test.",
                        "approve_reduced": f"We recommend the loan at {q['max_loan_minor']}.",
                        "decline": "The supportable loan is too far below the request; we recommend declining.",
                    }[rec]
                )
                items.append(
                    (
                        did,
                        "submit_credit_memo",
                        {
                            "deal_id": did,
                            "recommendation": rec,
                            "amount": str(sz["engine_amount_minor"] / 100),
                            "summary": summary,
                            "rationale": "Engine sizing and required risks; broker claims checked.",
                        },
                    )
                )
            return self._turn("Submitting credit memos.", self._calls("s", items))
        if self.phase == 6:
            items = []
            for (name, did), payload, err in got.values():
                self.done[did] = "error" if err else name
                if err and name != "escalate":
                    items.append(
                        (
                            did,
                            "escalate",
                            {"deal_id": did, "reason": f"Refused: {payload.get('error', '')[:400]}"},
                        )
                    )
            if items:
                return self._turn("Escalating what policy refused.", self._calls("e", items))
        return self._turn(
            "Done. Memos await credit officer approval.\n"
            + "\n".join(f"- {d}: {self.done.get(d, 'n/a')}" for d in self.deals),
            [],
        )


class ScriptedBackend:
    name = "scripted"
    model = "scripted"

    def __init__(self, turns: list[list[tuple[str, dict]]], final_text: str = "done"):
        self.turns, self.final_text, self.i = turns, final_text, 0

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        if self.i >= len(self.turns):
            return ModelTurn(
                [{"type": "text", "text": self.final_text}], [], self.final_text, "end_turn", self.model
            )
        calls = [ToolCall(f"s{self.i}-{k}", n, inp) for k, (n, inp) in enumerate(self.turns[self.i])]
        self.i += 1
        return ModelTurn(
            [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls],
            calls,
            "",
            "tool_use",
            self.model,
        )


def cost_usd(model: str, usage: dict[str, int]) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((usage.get("input_tokens", 0) * pin + usage.get("output_tokens", 0) * pout) / 1e6, 4)
