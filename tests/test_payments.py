"""The mock gateway: sandbox cards only, a fixed outcome per card, money that moves at most once
per idempotency key, and a slow processor whose charge completes after the client stops waiting."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from payments.app import create_app
from payments.db import connection
from payments.errors import GatewayError
from payments.models import ChargeRequest, NextChargeOutcome, RefundRequest, TokenRequest


def card(number="4242 4242 4242 4242", exp_month=12, exp_year=2030, cvc="123"):
    return TokenRequest(number=number, exp_month=exp_month, exp_year=exp_year, cvc=cvc)


def charge(gateway, token, key="key-1", amount=43568):
    return gateway.create_charge(ChargeRequest(amount_cents=amount, card_token=token.id, reference="731500"), key)


def test_a_token_keeps_only_the_brand_and_last_four_digits(gateway):
    token = gateway.create_token(card())
    assert (token.brand, token.last4) == ("visa", "4242")
    with connection(gateway.db_path) as conn:
        stored = "\n".join(conn.iterdump())
    assert "4242424242424242" not in stored


@pytest.mark.parametrize(
    ("number", "code"),
    [
        ("4111 1111 1111 1111", "test_cards_only"),  # a well-formed number, but not a sandbox card
        ("4242 4242 4242 4241", "invalid_number"),  # one digit off: fails the Luhn check
        ("4242-4242", "invalid_number"),
    ],
)
def test_refuses_cards_it_cannot_use(gateway, number, code):
    with pytest.raises(GatewayError) as error:
        gateway.create_token(card(number))
    assert error.value.code == code


def test_refuses_expired_cards_and_malformed_codes(gateway):  # the test clock says January 2027
    with pytest.raises(GatewayError) as error:
        gateway.create_token(card(exp_month=12, exp_year=2026))
    assert error.value.code == "invalid_expiry"
    with pytest.raises(GatewayError) as error:
        gateway.create_token(card(cvc="12"))
    assert error.value.code == "invalid_cvc"


@pytest.mark.parametrize(
    ("number", "status", "decline_code"),
    [
        ("4242424242424242", "succeeded", None),
        ("5555555555554444", "succeeded", None),
        ("4000000000000002", "declined", "card_declined"),
        ("4000000000009995", "declined", "insufficient_funds"),
        ("4000000000000069", "declined", "expired_card"),
        ("4000000000000127", "declined", "incorrect_cvc"),
    ],
)
def test_each_sandbox_card_has_a_fixed_outcome(gateway, number, status, decline_code):
    result = charge(gateway, gateway.create_token(card(number)))
    assert (result.status, result.decline_code) == (status, decline_code)
    assert (result.receipt_id is not None) == (status == "succeeded")


def test_a_retry_with_the_same_key_never_charges_twice(gateway):
    token = gateway.create_token(card())
    first = charge(gateway, token, key="call-7:731500:deposit:1")
    assert charge(gateway, token, key="call-7:731500:deposit:1") == first
    with connection(gateway.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM charges").fetchone()[0] == 1

    with pytest.raises(GatewayError) as error:
        charge(gateway, token, key="call-7:731500:deposit:1", amount=100)
    assert error.value.code == "idempotency_conflict"


def test_charges_without_an_idempotency_key_are_refused(gateway):
    with pytest.raises(GatewayError) as error:
        charge(gateway, gateway.create_token(card()), key=None)
    assert error.value.code == "idempotency_key_required"


def test_a_forced_outcome_applies_to_the_next_charge_only(gateway):
    token = gateway.create_token(card())
    gateway.set_next_outcome(NextChargeOutcome(outcome="insufficient_funds"))
    assert charge(gateway, token, key="a").decline_code == "insufficient_funds"
    assert charge(gateway, token, key="b").status == "succeeded"


def test_expired_tokens_are_refused(gateway, clock):
    token = gateway.create_token(card())
    clock.advance(minutes=16)
    with pytest.raises(GatewayError) as error:
        charge(gateway, token)
    assert error.value.code == "token_expired"


def test_a_slow_charge_completes_after_the_client_stops_waiting(gateway, release_slow_charge):
    token = gateway.create_token(card("4000 0000 0000 7775"))
    with ThreadPoolExecutor(1) as pool:
        in_flight = pool.submit(charge, gateway, token, "slow-1")
        looked_up = _wait_for_charge(gateway, "slow-1")  # the client timed out, so it looks the charge up
        assert looked_up.status == "processing"
        assert charge(gateway, token, key="slow-1").status == "processing"  # a replay starts nothing new
        release_slow_charge.set()  # the processor finally answers
        assert in_flight.result(timeout=5).status == "succeeded"
    settled = gateway.find_charge("slow-1")
    assert settled.status == "succeeded" and settled.receipt_id


def test_an_unknown_idempotency_key_means_no_charge_was_made(gateway):
    with pytest.raises(GatewayError) as error:
        gateway.find_charge("never-sent")
    assert (error.value.code, error.value.http_status) == ("no_such_charge", 404)


def test_refunds_can_be_partial_never_exceed_the_charge_and_replay_safely(gateway):
    paid = charge(gateway, gateway.create_token(card()), amount=10_000)
    part = gateway.create_refund(RefundRequest(charge_id=paid.id, amount_cents=4_000), "refund-1")
    rest = gateway.create_refund(RefundRequest(charge_id=paid.id), "refund-2")
    assert (part.amount_cents, rest.amount_cents) == (4_000, 6_000)
    assert gateway.get_charge(paid.id).refunded_cents == 10_000
    assert gateway.create_refund(RefundRequest(charge_id=paid.id, amount_cents=4_000), "refund-1") == part

    with pytest.raises(GatewayError) as error:
        gateway.create_refund(RefundRequest(charge_id=paid.id, amount_cents=1), "refund-3")
    assert error.value.code == "amount_too_large"


def test_declined_charges_cannot_be_refunded(gateway):
    declined = charge(gateway, gateway.create_token(card("4000 0000 0000 0002")))
    with pytest.raises(GatewayError) as error:
        gateway.create_refund(RefundRequest(charge_id=declined.id), "refund-1")
    assert error.value.code == "charge_not_refundable"


def test_http_round_trip_never_echoes_card_numbers(gateway):
    client = TestClient(create_app(gateway))
    details = {"number": "4242 4242 4242 4242", "exp_month": 12, "exp_year": 2030, "cvc": "123"}
    token = client.post("/v1/tokens", json=details)
    assert token.status_code == 201

    body = {"amount_cents": 43568, "card_token": token.json()["id"], "reference": "731500"}
    missing_key = client.post("/v1/charges", json=body)
    assert missing_key.status_code == 400 and missing_key.json()["error"]["code"] == "idempotency_key_required"
    created = client.post("/v1/charges", json=body, headers={"Idempotency-Key": "k-1"})
    assert created.status_code == 201 and created.json()["status"] == "succeeded"
    assert client.get("/v1/charges", params={"idempotency_key": "k-1"}).json()["id"] == created.json()["id"]
    assert client.post("/v1/test/next-charge", json={"outcome": "card_declined"}).status_code == 204

    invalid = client.post("/v1/tokens", json=details | {"exp_month": 13})
    assert invalid.status_code == 422 and "4242" not in invalid.text


def _wait_for_charge(gateway, key, timeout=3.0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return gateway.find_charge(key)
        except GatewayError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.02)
