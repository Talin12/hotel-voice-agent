"""The conversation loop, driven by a scripted model: no API key needed."""

import copy
import json
import shutil
from datetime import datetime

import pytest
from pydantic import ValidationError

from agent.config import load_property
from agent.engine import Agent
from agent.llm import LLMError, Reply
from agent.prompt import render_system_prompt
from tests.fakes import RecordingChannel, ScriptedLLM, StreamingLLM, calls, says


def make_agent(env, llm, clock):
    return Agent(
        config=env.config,
        llm=llm,
        toolbox=env.toolbox,
        session=env.session,
        channel=env.channel,
        handoff=env.handoff,
        static_prompt=render_system_prompt(env.config, env.kb),
        now=clock.now,
    )


def test_a_tool_round_trip(env, clock):
    llm = ScriptedLLM(
        calls("lookup_hotel_info", text="Let me check.", section_ids=["pets"]),
        says("Yes, dogs are welcome for a $75 cleaning fee per stay."),
    )
    make_agent(env, llm, clock).caller_said("Can I bring my dog?")

    assert env.channel.said == ["Let me check.", "Yes, dogs are welcome for a $75 cleaning fee per stay."]
    second_request = llm.requests[1]["messages"]
    assert [m["role"] for m in second_request] == ["user", "assistant", "user"]
    [result] = second_request[2]["content"]
    assert result["tool_use_id"] == "toolu_1" and "$75" in result["content"] and "is_error" not in result


def test_the_cached_prompt_holds_nothing_specific_to_this_call(env, clock):
    llm = ScriptedLLM(says("Hello!"))
    make_agent(env, llm, clock).caller_said("Hi")
    static, call_context = llm.requests[0]["system"]
    assert static["cache_control"] == {"type": "ephemeral"} and "cache_control" not in call_context
    assert "2027" not in static["text"] and "+1 707" not in static["text"]
    assert "Monday, January 4, 2027" in call_context["text"] and "+1 707 555 0199" in call_context["text"]
    assert static["text"] == render_system_prompt(env.config, env.kb)  # byte-identical for every call


def test_thinking_blocks_are_sent_back_unchanged(env, clock):
    thinking = {"type": "thinking", "thinking": "", "signature": "sig-123"}
    llm = ScriptedLLM(Reply(content=[thinking, {"type": "text", "text": "Sure."}], stop_reason="end_turn"), says("Ok."))
    agent = make_agent(env, llm, clock)
    agent.caller_said("Hi")
    agent.caller_said("Thanks")
    assert llm.requests[1]["messages"][1]["content"][0] == thinking


def test_unclear_turns_get_operator_notes_and_then_a_transfer_offer(env, clock):
    llm = ScriptedLLM(*[says("Sorry, which date was that?") for _ in range(3)])
    agent = make_agent(env, llm, clock)
    for _ in range(3):
        agent.caller_said("I want the uh [inaudible] of the month", confidence=0.3)

    assert [m["role"] for m in llm.requests[0]["messages"]] == ["user", "system"]  # a note, not the caller's words
    notes = [m["content"] for m in llm.requests[2]["messages"] if m["role"] == "system"]
    assert len(notes) == 3
    assert "offer to connect them with the front desk" in notes[-1] and "offer to connect" not in notes[0]


def test_a_model_outage_hands_the_caller_to_staff(env, clock):
    make_agent(env, ScriptedLLM(LLMError("unreachable", "connection refused")), clock).caller_said("I need a room")
    assert env.channel.said == [env.config.agent.fallback_line]
    assert env.channel.transfers[0][0] == "the front desk" and env.session.ended


def test_a_runaway_tool_loop_is_cut_off(env, clock):
    rounds = env.config.llm.max_tool_rounds + 1
    llm = ScriptedLLM(*[calls("lookup_hotel_info", tool_id=f"t{i}", section_ids=["pets"]) for i in range(rounds)])
    make_agent(env, llm, clock).caller_said("Tell me everything")
    assert len(llm.requests) == rounds
    assert env.channel.said[-1] == env.config.agent.fallback_line and env.session.ended


def test_a_transfer_ends_the_turn(env, clock):
    llm = ScriptedLLM(
        calls(
            "hand_off_to_staff",
            text="I'll connect you with the front desk now.",
            department="front_desk",
            reason="asked for a person",
            summary="Caller asked to speak to a manager.",
        )
    )
    make_agent(env, llm, clock).caller_said("Let me talk to a human.")
    assert env.session.ended and len(llm.requests) == 1 and env.channel.transfers


def test_nothing_more_is_sent_after_the_call_ends(env, clock):
    llm = ScriptedLLM(calls("end_call", text="Thanks for calling, goodbye!", reason="caller_done"))
    agent = make_agent(env, llm, clock)
    agent.caller_said("That's all, bye")
    agent.caller_said("hello?")
    assert len(llm.requests) == 1


def test_tool_definitions_are_stable_and_list_the_valid_choices(env):
    definitions = env.toolbox.definitions()
    assert [d["name"] for d in definitions] == [
        "lookup_hotel_info",
        "check_availability",
        "create_booking",
        "collect_deposit",
        "find_reservation",
        "change_reservation",
        "cancel_reservation",
        "hand_off_to_staff",
        "end_call",
    ]
    assert definitions[0]["input_schema"]["properties"]["section_ids"]["items"]["enum"] == env.kb.ids
    assert definitions[7]["input_schema"]["properties"]["department"]["enum"] == ["front_desk", "reservations_office"]
    assert json.dumps(definitions) == json.dumps(env.toolbox.definitions())  # same bytes every time: cacheable
    assert '"title"' not in json.dumps(definitions)


def test_opening_hours_drive_the_hand_off_decision():
    config = load_property("juniper-house")
    desk, office = config.handoff.departments["front_desk"], config.handoff.departments["reservations_office"]
    tz = config.property.tz
    monday_8am = datetime(2027, 1, 4, 8, 0, tzinfo=tz)
    assert desk.is_open(monday_8am) and not office.is_open(monday_8am)
    assert office.next_opening(monday_8am) == datetime(2027, 1, 4, 9, 0, tzinfo=tz)
    assert office.next_opening(datetime(2027, 1, 8, 18, 0, tzinfo=tz)) == datetime(2027, 1, 11, 9, 0, tzinfo=tz)
    assert not desk.is_open(datetime(2027, 1, 4, 23, 30, tzinfo=tz))


@pytest.mark.parametrize(
    ("path", "bad_value"),
    [
        (("property", "timezone"), "Mars/Olympus_Mons"),
        (("llm", "profiles", "claude", "effort"), "maximum"),
        (("handoff", "departments", "front_desk", "hours"), {"daily": "23:00-07:00"}),
    ],
)
def test_a_bad_property_config_fails_at_startup(tmp_path, path, bad_value):
    import yaml

    source = load_property.__defaults__[0] / "juniper-house"
    target = tmp_path / "juniper-house"
    shutil.copytree(source, target)
    raw = yaml.safe_load((target / "property.yaml").read_text())
    node = raw
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = copy.deepcopy(bad_value)
    (target / "property.yaml").write_text(yaml.safe_dump(raw))
    with pytest.raises(ValidationError):
        load_property("juniper-house", properties_dir=tmp_path)


def test_a_caller_who_stays_unclear_is_handed_to_staff_without_the_model(env, clock):
    limit = env.config.handoff.hand_off_after_unclear_turns
    llm = ScriptedLLM(*[says("Sorry, which day was that?") for _ in range(limit - 1)])  # no reply for the last
    agent = make_agent(env, llm, clock)
    for _ in range(limit):
        agent.caller_said("i need the [inaudible] for", confidence=0.3)

    assert len(llm.requests) == limit - 1
    assert env.channel.said[-1] == env.config.handoff.unclear_line
    assert env.channel.transfers[0][0] == "the front desk" and env.session.ended


def test_when_the_caller_cuts_in_the_model_is_told_what_they_did_and_didnt_hear(env, clock):
    llm = ScriptedLLM(says("Of course, two rooms."))
    agent = make_agent(env, llm, clock)
    agent.caller_said("Actually, two rooms", 0.93, heard="The suite is", unheard="free that weekend.")

    note = llm.requests[0]["messages"][-1]
    assert note["role"] == "system"
    assert 'They heard you say: "The suite is".' in note["content"]
    assert 'They did NOT hear: "free that weekend.".' in note["content"]
    assert [e["event"] for e in env.session.events if e["event"] == "caller_cut_in"] == ["caller_cut_in"]


class StreamingChannel(RecordingChannel):
    """A channel that can take a line sentence by sentence, like the browser console."""

    def __init__(self):
        super().__init__()
        self.lines: list[list[str]] = []

    def stream_line(self):
        channel = self

        class Line:
            def __init__(self):
                self.parts = []

            def send(self, text):
                self.parts.append(text)

            def close(self):
                channel.lines.append(self.parts)

        return Line()


def test_a_streamed_reply_reaches_the_voice_a_whole_sentence_at_a_time(env, clock):
    env.channel = StreamingChannel()
    reply = "Sure. The Garden King is $490.56 for both nights, with Mr. Reyes as the guest. Shall I book it?"
    llm = StreamingLLM(says(reply))
    agent = make_agent(env, llm, clock)
    agent.caller_said("Is the Garden King free?", 0.95)

    assert env.channel.lines == [["Sure. ", "The Garden King is $490.56 for both nights, with Mr. Reyes as the guest. ",
                                  "Shall I book it?"]]  # fmt: skip
    assert env.channel.said == []  # streamed, so never said a second time as a whole line
    assert [e["text"] for e in env.session.events if e["event"] == "agent_said"] == [reply]


def test_a_reply_with_only_a_tool_call_streams_nothing(env, clock):
    env.channel = StreamingChannel()
    llm = StreamingLLM(calls("lookup_hotel_info", section_ids=["pets"]), says("Dogs are welcome."))
    agent = make_agent(env, llm, clock)
    agent.caller_said("Can I bring my dog?", 0.95)
    assert env.channel.lines == [[], ["Dogs are welcome."]]
