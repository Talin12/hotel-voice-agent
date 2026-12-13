"""The eval harness itself, run with a scripted agent and caller: seeding, the mid-call hook,
checks and the report all work before any money is spent on real model calls."""

import json
from datetime import datetime

from agent.llm import Reply
from evals.run import run_scenario
from evals.scenarios import build_scenarios
from pms.seed import race_weekend
from pms.settings import load_hotel


def text(t):
    return {"type": "text", "text": t}


def tool(name, tool_id, **tool_input):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}


class RaceAgent:
    """Quotes the last suite, loses it to the other caller, then books a Garden King instead."""

    def __init__(self, settings):
        today = datetime.now(load_hotel().rules.tz).date()
        self.stay = dict(zip(("check_in", "check_out"), (d.isoformat() for d in race_weekend(today)), strict=True))
        self.step = 0

    def check(self):
        pass

    def complete(self, *, system, messages, tools):
        self.step += 1
        last = messages[-1]["content"]
        result = json.loads(last[0]["content"]) if isinstance(last, list) else {}
        guest = {"adults": 2, "first_name": "Priya", "last_name": "Nair"}
        script = {
            1: lambda: Reply([tool("check_availability", "t1", adults=2, room_type="SUITE", **self.stay)], "tool_use"),
            2: lambda: Reply([text("The Juniper Suite is available. Shall I book it?")], "end_turn"),
            3: lambda: Reply([tool("create_booking", "t2", room_type="SUITE", **guest, **self.stay)], "tool_use"),
            4: lambda: Reply([text("I'm so sorry, someone just booked it. A Garden King is free.")], "end_turn"),
            5: lambda: Reply([tool("create_booking", "t3", room_type="KING", **guest, **self.stay)], "tool_use"),
            6: lambda: Reply([text(f"Booked. Confirmation {result['say_confirmation_number']}.")], "end_turn"),
            7: lambda: Reply([text("Thanks for calling, goodbye!"), tool("end_call", "t4", reason="done")], "tool_use"),
        }
        return script[self.step]()


class ScriptedCaller:
    lines = iter([("Is the suite free?", False), ("Yes, book it.", False), ("Then the king please.", False),
                  ("Thanks, bye.", True)])  # fmt: skip

    def __init__(self, persona, model):
        pass

    def reply(self, agent_said):
        return next(self.lines)


def test_the_race_scenario_runs_end_to_end(tmp_path):
    scenario = next(
        s for s in build_scenarios(datetime.now(load_hotel().rules.tz).date()) if s.name == "last_room_race"
    )
    result = run_scenario(scenario, None, tmp_path, make_llm=RaceAgent, make_caller=ScriptedCaller)
    assert result["passed"], result["checks"]
    assert [c["check"] for c in result["checks"]][0] == "create_booking returned error=sold_out"
    assert ("caller", "Then the king please.") in result["transcript"]
