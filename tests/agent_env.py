"""Builds a complete agent environment on in-process services: the real PMS and gateway apps,
the real hotel config and knowledge base, a fake clock, and a recording phone line."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fastapi.testclient import TestClient

from agent.clients import PaymentsClient, PMSClient
from agent.config import PropertyConfig, load_property
from agent.deposits import PaymentDesk
from agent.handoff import Handoff
from agent.kb import KnowledgeBase
from agent.session import CallSession
from agent.tools import Toolbox
from payments.app import create_app as create_payments_app
from pms.app import create_app as create_pms_app
from tests.fakes import RecordingChannel


@dataclass
class AgentEnv:
    config: PropertyConfig
    kb: KnowledgeBase
    pms_client: PMSClient
    payments_client: PaymentsClient
    channel: RecordingChannel
    handoff: Handoff
    session: CallSession
    toolbox: Toolbox

    def run(self, tool: str, **tool_input) -> dict:
        return self.toolbox.run(tool, tool_input)[0]


def build_env(
    pms, gateway, clock, tmp_path: Path, *, caller: str = "+1 707 555 0199", payments_client=None
) -> AgentEnv:
    config = load_property("juniper-house")
    kb = KnowledgeBase.load(config.kb_dir)
    pms_client = PMSClient("pms", TestClient(create_pms_app(pms)))
    payments_client = payments_client or PaymentsClient("payments", TestClient(create_payments_app(gateway)))
    channel = RecordingChannel()
    channel.payments = payments_client
    session = CallSession.start(caller_number=caller, now=clock.now)
    handoff = Handoff(config, channel, tickets_path=tmp_path / "tickets.jsonl", clock=clock)
    desk = PaymentDesk(
        config=config,
        pms=pms_client,
        payments=payments_client,
        channel=channel,
        handoff=handoff,
        session=session,
        sleep=lambda _seconds: None,
    )
    toolbox = Toolbox(
        config=config,
        kb=kb,
        pms=pms_client,
        payments=payments_client,
        channel=channel,
        handoff=handoff,
        session=session,
        clock=clock,
        desk=desk,
    )
    return AgentEnv(config, kb, pms_client, payments_client, channel, handoff, session, toolbox)
