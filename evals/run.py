"""Run the scenarios against the real model, with simulated callers.

    python -m evals.run                  # every scenario
    python -m evals.run hotel_questions  # just these
    python -m evals.run --show           # print each transcript

Each scenario gets fresh demo data and in-process services, so nothing needs to be running.
Needs Claude credentials (ANTHROPIC_API_KEY or `ant auth login`). A full run is roughly a few
hundred short model calls on Claude Haiku: a few cents.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from agent.channel import CapturedCard
from agent.cli import _load_dotenv
from agent.clients import PaymentsClient, PMSClient
from agent.config import load_property
from agent.engine import Agent
from agent.handoff import Handoff
from agent.kb import KnowledgeBase
from agent.llm import AnthropicLLM, LLMError
from agent.prompt import render_system_prompt
from agent.session import CallSession
from agent.tools import Toolbox
from evals.caller import SimulatedCaller
from evals.scenarios import CallRecord, Scenario, build_scenarios
from payments.app import create_app as create_payments_app
from payments.db import init_schema as init_payments
from payments.service import Gateway
from pms.app import create_app as create_pms_app
from pms.seed import create_inventory, seed_demo_data
from pms.service import PMS
from pms.settings import load_hotel

CALLER_ID = "+1 707 555 0199"


class EvalChannel:
    """A phone line between the agent and the simulated caller."""

    def __init__(self, cards: list[str], payments: PaymentsClient) -> None:
        self.cards = list(cards)
        self.payments = payments
        self.transcript: list[tuple[str, str]] = []
        self._unheard: list[str] = []

    def say(self, text: str) -> None:
        self.transcript.append(("agent", text))
        self._unheard.append(text)

    def show(self, event: str) -> None:
        self.transcript.append(("trace", event))

    def transfer(self, department: str, number: str, summary: str) -> None:
        self.transcript.append(("system", f"[transferred to {department}: {summary}]"))

    def capture_card(self, amount: str) -> CapturedCard | None:
        self.transcript.append(("system", f"[secure keypad for {amount}]"))
        if not self.cards:
            return None
        token = self.payments.tokenize(self.cards.pop(0), 12, 2030, "123")
        return CapturedCard(token=token["id"], brand=token["brand"], last4=token["last4"])

    def heard(self) -> str:
        text, self._unheard = " ".join(self._unheard), []
        return text


def run_scenario(
    scenario: Scenario, model: str | None, workdir: Path, make_llm=AnthropicLLM, make_caller=SimulatedCaller
) -> dict:
    hotel = load_hotel()
    today = datetime.now(hotel.rules.tz).date()
    pms = PMS(workdir / "pms.db", hotel)
    create_inventory(pms.db_path, hotel, today)
    seed_demo_data(pms, hotel, today, random.Random(7))
    init_payments(workdir / "payments.db")
    gateway = Gateway(workdir / "payments.db", slow_seconds=2)

    config = load_property("juniper-house")
    if model:
        config.llm.model = model
    kb = KnowledgeBase.load(config.kb_dir)
    pms_client = PMSClient("pms", TestClient(create_pms_app(pms)))
    payments_client = PaymentsClient("payments", TestClient(create_payments_app(gateway)))
    channel = EvalChannel(scenario.cards, payments_client)
    session = CallSession.start(caller_number=CALLER_ID, log_dir=Path("var/evals/calls"))
    handoff = Handoff(config, channel, tickets_path=workdir / "tickets.jsonl")
    toolbox = Toolbox(
        config=config, kb=kb, pms=pms_client, payments=payments_client, channel=channel, handoff=handoff,
        session=session,
    )  # fmt: skip
    if scenario.on_tool:
        run_tool, state = toolbox.run, {}

        def run_with_hook(name, tool_input):
            result, failed = run_tool(name, tool_input)
            scenario.on_tool(name, tool_input, result, pms, state)
            return result, failed

        toolbox.run = run_with_hook

    agent = Agent(
        config=config, llm=make_llm(config.llm), toolbox=toolbox, session=session, channel=channel,
        handoff=handoff, static_prompt=render_system_prompt(config, kb),
    )  # fmt: skip
    caller = make_caller(scenario.persona, model=config.llm.model)

    agent.greet()
    for _ in range(scenario.max_turns):
        line, caller_done = caller.reply(channel.heard())
        channel.transcript.append(("caller", line))
        agent.caller_said(line, confidence=scenario.confidence)
        if session.ended or caller_done:
            break

    record = CallRecord(session=session, said=[t for who, t in channel.transcript if who == "agent"], pms=pms)
    checks = [{"check": c.description, "passed": bool(c.passed(record))} for c in scenario.checks]
    usage = [e["usage"] for e in session.events if e["event"] == "llm_reply"]
    return {
        "scenario": scenario.name,
        "covers": scenario.covers,
        "passed": all(c["passed"] for c in checks),
        "checks": checks,
        "transcript": channel.transcript,
        "model_calls": len(usage),
        "input_tokens": sum(u.get("input_tokens", 0) for u in usage),
        "cache_read_tokens": sum(u.get("cache_read_input_tokens", 0) for u in usage),
        "output_tokens": sum(u.get("output_tokens", 0) for u in usage),
        "call_log": str(session.log_path),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the agent's scenario evals against the real model.")
    parser.add_argument("names", nargs="*", help="scenario names (default: all)")
    parser.add_argument("--model", help="override the model in property.yaml")
    parser.add_argument("--show", action="store_true", help="print each transcript")
    args = parser.parse_args()
    _load_dotenv(Path(".env"))

    hotel = load_hotel()
    scenarios = build_scenarios(datetime.now(hotel.rules.tz).date())
    if args.names:
        scenarios = [s for s in scenarios if s.name in args.names]
        if not scenarios:
            sys.exit(
                f"No such scenario. Choose from: {', '.join(s.name for s in build_scenarios(datetime.now().date()))}"
            )
    try:
        AnthropicLLM(load_property("juniper-house").llm).check()
    except LLMError as exc:
        sys.exit(f"Can't reach Claude ({exc}).")

    results = []
    for scenario in scenarios:
        with tempfile.TemporaryDirectory() as workdir:
            result = run_scenario(scenario, args.model, Path(workdir))
        results.append(result)
        print(f"{'PASS' if result['passed'] else 'FAIL'}  {scenario.name:<28} {scenario.covers}")
        for check in result["checks"]:
            if not check["passed"]:
                print(f"        x {check['check']}")
        if args.show or not result["passed"]:
            for who, text in result["transcript"]:
                if who != "trace":
                    print(f"        {who:>6}: {text}")

    passed = sum(r["passed"] for r in results)
    tokens = sum(r["input_tokens"] + r["cache_read_tokens"] for r in results)
    cached = sum(r["cache_read_tokens"] for r in results)
    share = cached / max(tokens, 1)
    print(f"\n{passed}/{len(results)} scenarios passed. Agent prompt tokens: {tokens:,} ({share:.0%} from cache).")
    out = Path("var/evals") / f"report-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2, default=str))
    print(f"Report: {out}")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
