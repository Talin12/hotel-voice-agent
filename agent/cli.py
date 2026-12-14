"""A phone call in the terminal: the same call flow a phone line would run, as text.

    python -m agent.cli [--property juniper-house] [--caller "+1 707 555 0199"] [--quiet]

Type what the caller says. Start a line with ~ to mark it as a low-confidence transcript, as
speech recognition would on a bad line. /silence is the caller saying nothing; /hangup ends the
call. When the agent takes a deposit, a secure keypad prompt appears that the agent can't see.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import textwrap
from pathlib import Path

import httpx

from .channel import CapturedCard
from .clients import PaymentsClient, ServiceError, connect_services
from .config import load_property
from .engine import Agent
from .handoff import Handoff
from .kb import KnowledgeBase
from .llm import LLMError, build_llm
from .prompt import render_system_prompt
from .session import CallSession
from .tools import Toolbox

_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
DIM, CYAN, GREEN, YELLOW, RESET = (
    ("\033[2m", "\033[36m", "\033[32m", "\033[33m", "\033[0m") if _COLOR else ("", "", "", "", "")
)
TEST_CARDS = "4242 4242 4242 4242 approves, 4000 0000 0000 0002 declines, 4000 0000 0000 7775 is slow"


class TerminalChannel:
    def __init__(self, payments: PaymentsClient, agent_name: str, show_trace: bool) -> None:
        self.payments = payments
        self.agent_name = agent_name
        self.show_trace = show_trace

    def say(self, text: str) -> None:
        prefix = f"{self.agent_name}: "
        wrapped = textwrap.fill(text, width=100, initial_indent=prefix, subsequent_indent=" " * len(prefix))
        print(f"{CYAN}{prefix}{RESET}{wrapped[len(prefix) :]}")

    def show(self, event: str) -> None:
        if self.show_trace:
            print(f"{DIM}   · {event}{RESET}")

    def transfer(self, department: str, number: str, summary: str) -> None:
        print(f"{YELLOW}[Call transferred to {department} at {number}. Note for staff: {summary}]{RESET}")

    def capture_card(self, amount: str) -> CapturedCard | None:
        print(f"{YELLOW}[Secure keypad for the {amount} deposit. The agent can't see what is typed here.")
        print(f" Test cards: {TEST_CARDS}.]{RESET}")
        for _ in range(3):
            number = _secret("   Card number (hidden; blank to cancel): ")
            if not number:
                return None
            expiry = input("   Expiry MM/YY [12/30]: ").strip() or "12/30"
            code = _secret("   Security code (hidden) [123]: ") or "123"
            try:
                month, year = (int(part) for part in expiry.split("/"))
                token = self.payments.tokenize(number, month, 2000 + year % 100, code)
            except ValueError:
                print("   That expiry doesn't look right.")
                continue
            except ServiceError as exc:
                print(f"   {exc.message}")
                continue
            print(f"{YELLOW}[{token['brand'].title()} ending {token['last4']} sent for payment]{RESET}")
            return CapturedCard(token=token["id"], brand=token["brand"], last4=token["last4"])
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Call the hotel's voice agent, as text.")
    parser.add_argument("--property", default="juniper-house")
    parser.add_argument("--caller", default="+1 707 555 0199", help="the caller ID the agent sees")
    parser.add_argument("--quiet", action="store_true", help="hide tool calls and timings")
    args = parser.parse_args()

    _load_dotenv(Path(".env"))
    config = load_property(args.property, llm_profile=os.environ.get("LLM_PROFILE"))
    kb = KnowledgeBase.load(config.kb_dir)
    pms, payments = connect_services(config.services)
    _require_services(config.services.pms_url, config.services.payments_url)

    session = CallSession.start(caller_number=args.caller, log_dir=Path("var/calls"))
    channel = TerminalChannel(payments, config.agent.name, show_trace=not args.quiet)
    handoff = Handoff(config, channel, tickets_path=Path("var/tickets.jsonl"))
    toolbox = Toolbox(
        config=config, kb=kb, pms=pms, payments=payments, channel=channel, handoff=handoff, session=session
    )
    try:
        llm = build_llm(config.llm)
        llm.check()
    except LLMError as exc:
        sys.exit(_model_help(config.llm, exc))
    agent = Agent(
        config=config,
        llm=llm,
        toolbox=toolbox,
        session=session,
        channel=channel,
        handoff=handoff,
        static_prompt=render_system_prompt(config, kb),
    )

    print(f"{DIM}Incoming call to {config.property.name} from {args.caller} (model: {config.llm.model}).")
    print("Type as the caller. ~ marks a hard-to-hear line, /silence says nothing, /hangup ends the call.")
    print(RESET)

    agent.greet()
    while not session.ended:
        try:
            line = input(f"{GREEN}Caller:{RESET} ").strip()
        except (EOFError, KeyboardInterrupt):
            session.end("caller hung up")
            break
        if not line:
            continue
        if line in ("/hangup", "/quit", "/exit"):
            session.end("caller hung up")
        elif line == "/silence":
            agent.caller_silent()
        elif line.startswith("~"):
            agent.caller_said(line[1:].strip(), confidence=0.35)
        else:
            agent.caller_said(line)
    print(f"{DIM}Call ended ({session.end_reason}). Full log: {session.log_path}{RESET}")


def _model_help(settings, exc: LLMError) -> str:
    if exc.kind == "billing":
        hint = "Activate a plan for the key in the provider's console (on Mistral: the free Experiment plan)."
    elif settings.provider == "anthropic":
        hint = "Add ANTHROPIC_API_KEY to .env (or run `ant auth login`), or use a free profile: LLM_PROFILE=mistral."
    elif settings.api_key_env:
        hint = f"Check {settings.api_key_env} in .env."
    else:
        hint = f"Is the local model server running at {settings.base_url}?"
    return f"Can't reach the {settings.profile!r} model ({exc}). {hint}"


def _secret(prompt: str) -> str:
    return (getpass.getpass(prompt) if sys.stdin.isatty() else input(prompt)).strip()


def _require_services(*urls: str) -> None:
    for url in urls:
        try:
            httpx.get(f"{url}/health", timeout=2).raise_for_status()
        except httpx.HTTPError:
            sys.exit(f"Nothing is answering at {url}. Start the services first: make seed && make up")


def _load_dotenv(path: Path) -> None:
    """KEY=value lines from .env into the environment, without overriding what is already set."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        key, sep, value = line.strip().partition("=")
        value = value.strip().strip("'\"")
        if sep and key and value and not key.startswith("#"):  # an empty key would hide an `ant` sign-in
            os.environ.setdefault(key.strip(), value)


if __name__ == "__main__":
    main()
