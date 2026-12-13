import pytest
from fastapi.testclient import TestClient

from pms.app import create_app
from tests.helpers import day, limit_rooms


@pytest.fixture
def client(pms):
    return TestClient(create_app(pms))


def reservation_body(**overrides):
    body = {
        "room_type_code": "KING",
        "check_in": day(7).isoformat(),
        "check_out": day(9).isoformat(),
        "adults": 2,
        "guest": {"first_name": "Ana", "last_name": "Lima", "phone": "+1 707 555 0101"},
    }
    return body | overrides


def test_booking_round_trip_over_http(client):
    stay = {"check_in": day(7).isoformat(), "check_out": day(9).isoformat(), "adults": 2}
    options = client.get("/availability", params=stay).json()["options"]
    king = next(o for o in options if o["room_type_code"] == "KING")

    created = client.post("/reservations", json=reservation_body(), headers={"Idempotency-Key": "call-1-book"})
    assert created.status_code == 201
    reservation = created.json()
    assert reservation["status"] == "confirmed"
    assert reservation["total_cents"] == king["total_cents"]

    retried = client.post("/reservations", json=reservation_body(), headers={"Idempotency-Key": "call-1-book"})
    assert retried.json()["confirmation_number"] == reservation["confirmation_number"]

    url = f"/reservations/{reservation['confirmation_number']}"
    assert client.get(url).json()["version"] == 1

    quote = client.post(f"{url}/cancel", params={"dry_run": "true"})
    assert quote.status_code == 200 and quote.json()["refund_due_cents"] == 0
    assert client.get(url).json()["status"] == "confirmed"  # the quote changed nothing


def test_errors_share_one_shape(client, pms):
    limit_rooms(pms, "KING", 7, 8, total=0)
    sold_out = client.post("/reservations", json=reservation_body())
    assert sold_out.status_code == 409
    assert sold_out.json()["error"]["code"] == "sold_out"
    assert sold_out.json()["error"]["details"]["unavailable_nights"] == [day(7).isoformat(), day(8).isoformat()]

    invalid = client.post("/reservations", json=reservation_body(adults=0))
    assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "invalid_request"

    missing = client.get("/reservations/999999")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"


def test_consistency_endpoint_checks_every_night(client):
    report = client.get("/admin/consistency").json()
    assert report["ok"] and report["nights_checked"] == 4 * 30
