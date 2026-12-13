"""The knowledge base loads cleanly, can be looked up by id, and agrees with the PMS.

The PMS enforces the rules (check-in time, cancellation window, deposits, tax, stay limits) and
the knowledge base explains them to callers. They are two sources of truth, so the last tests
check that they still say the same thing.
"""

from pathlib import Path

import pytest

from agent.kb import KnowledgeBase, KnowledgeBaseError

KB_DIR = Path(__file__).parent.parent / "properties" / "juniper-house" / "kb"


@pytest.fixture(scope="module")
def kb():
    return KnowledgeBase.load(KB_DIR)


def test_every_section_has_an_id_a_topic_line_and_content(kb):
    assert len(kb.ids) >= 30
    for section in kb.lookup(kb.ids):
        assert section.id and section.covers and section.text


def test_the_table_of_contents_lists_topics_without_facts(kb):
    contents = kb.table_of_contents()
    assert contents.count("\n") == len(kb.ids) - 1
    assert "- pets: dogs, cats and other pets" in contents
    assert "$75" not in contents and "3:00 PM" not in contents  # facts come only from a lookup


def test_lookup_returns_sections_in_the_order_asked_once_each(kb):
    sections = kb.lookup(["parking", "pets", "parking"])
    assert [s.id for s in sections] == ["parking", "pets"]
    assert "$20 per night" in sections[0].text
    with pytest.raises(KeyError):
        kb.lookup(["rooftop-pool"])


REQUIRED_TOPICS = [
    "check-in-and-check-out",
    "cancellations-and-changes",
    "pets",
    "parking",
    "smoking",
    "breakfast",
    "front-desk-and-office-hours",
    "places-to-eat-nearby",
    "rates-and-discounts",
]


def test_the_required_topics_are_covered(kb):
    assert set(REQUIRED_TOPICS) <= set(kb.ids)


def test_a_malformed_section_fails_at_load_time(tmp_path):
    (tmp_path / "broken.md").write_text("# Broken\n\n## Parking\n- $20 per night\n")
    with pytest.raises(KnowledgeBaseError, match="Covers:"):
        KnowledgeBase.load(tmp_path)


def _clock(t):
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def test_the_knowledge_base_agrees_with_the_pms_rules(kb, hotel):
    rules = hotel.rules

    def section(section_id):
        return kb.lookup([section_id])[0].text

    assert f"Check-in is from {_clock(rules.check_in_time)}" in section("check-in-and-check-out")
    assert f"Check-out is by {_clock(rules.check_out_time)}" in section("check-in-and-check-out")
    assert f"until {rules.free_cancellation_hours} hours before check-in" in section("cancellations-and-changes")
    assert f"{rules.tax_percent}% occupancy tax" in section("deposits-and-payment")
    assert f"any stay of {rules.deposit.min_nights} or more nights" in section("deposits-and-payment")
    suites = [spec.name for spec in hotel.room_types if spec.code in rules.deposit.room_types]
    assert all(f"any booking of the {name}" in section("deposits-and-payment") for name in suites)
    stay_limits = section("booking-window-and-length-of-stay")
    assert f"up to {rules.max_nights} nights" in stay_limits
    assert f"up to {rules.booking_horizon_days} days ahead" in stay_limits


def test_room_descriptions_agree_with_the_pms_room_types(kb, hotel):
    occupancy = kb.lookup(["children-and-room-occupancy"])[0].text
    rooms = kb.lookup(["room-types"])[0].text
    for spec in hotel.room_types:
        assert f"{spec.name}: " in rooms
        assert f"Sleeps {spec.max_occupancy}" in rooms.split(f"{spec.name}: ")[1].split("\n")[0]
        assert spec.name in occupancy
