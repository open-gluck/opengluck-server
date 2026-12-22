from datetime import datetime, timedelta

import pytest

from .config import tz
from .server import app

_headers = {"Authorization": "Bearer dev-token"}
_base = datetime(2026, 12, 22, 8, 0, 0)


def _record(seconds: float, mgDl: int, device_id: str = "phone") -> dict:
    return {
        "mgDl": mgDl,
        "timestamp": tz.localize(_base + timedelta(seconds=seconds)).isoformat(),
        "model_name": "test-model",
        "device_id": device_id,
    }


@pytest.fixture
def client():
    with app.test_client() as test_client:
        for path in [
            "/opengluck/instant-glucose",
            "/opengluck/glucose",
            "/opengluck/webhooks/instant-glucose:new",
        ]:
            assert test_client.delete(path, headers=_headers).status_code == 204
        yield test_client


def _upload(client, *records: dict) -> None:
    response = client.post(
        "/opengluck/instant-glucose/upload",
        headers=_headers,
        json={"instant-glucose-records": list(records)},
    )
    assert response.status_code == 200


def _records(client) -> list:
    return client.get("/opengluck/instant-glucose/last", headers=_headers).json


def _webhook_count(client) -> int:
    return len(
        client.get(
            "/opengluck/webhooks/instant-glucose:new/last", headers=_headers
        ).json
    )


def test_same_upload_keeps_one_record_but_calls_webhook(client):
    _upload(client, _record(0, 100))
    _upload(client, _record(0, 100))
    assert _records(client) == [_record(0, 100)]
    assert _webhook_count(client) == 2


def test_steady_glucose_calls_webhook_for_each_reading(client):
    for minute in range(5):
        _upload(client, _record(minute * 60, 65))
    assert len(_records(client)) == 5
    assert _webhook_count(client) == 5


def test_same_timestamp_updates_value(client):
    _upload(client, _record(0, 100))
    _upload(client, _record(0, 105))
    assert _records(client) == [_record(0, 105)]
    assert _webhook_count(client) == 2


@pytest.mark.parametrize("offset", [-29, -5, 5, 29])
def test_near_timestamp_replaces_record(client, offset):
    _upload(client, _record(0, 100))
    _upload(client, _record(offset, 100))
    assert _records(client) == [_record(offset, 100)]
    assert _webhook_count(client) == 2


def test_near_timestamp_with_new_value_calls_webhook(client):
    _upload(client, _record(0, 100))
    _upload(client, _record(5, 102))
    assert _records(client) == [_record(5, 102)]
    assert _webhook_count(client) == 2


def test_one_minute_cadence_is_kept(client):
    # including some jitter, and the exact limit of the window
    records = [_record(0, 100), _record(57, 100), _record(120, 100), _record(150, 100)]
    _upload(client, *records)
    assert _records(client) == records[::-1]
    assert _webhook_count(client) == 4


def test_only_closest_record_is_replaced(client):
    _upload(client, _record(0, 100), _record(50, 110))
    _upload(client, _record(28, 108))
    assert _records(client) == [_record(28, 108), _record(0, 100)]


def test_other_devices_are_kept(client):
    _upload(client, _record(0, 100, "phone"), _record(0, 200, "other"))
    # this used to delete all records at this timestamp
    _upload(client, _record(0, 101, "phone"))
    records = _records(client)
    assert len(records) == 2
    assert _record(0, 101, "phone") in records
    assert _record(0, 200, "other") in records


def test_watch_scans_are_superseded_by_phone_historic(client):
    def upload(record_type: str, *readings) -> None:
        response = client.post(
            "/opengluck/upload",
            headers=_headers,
            json={
                "device": {"model_name": "test-model", "device_id": "phone"},
                "glucose-records": [
                    {**_record(seconds, mgDl), "record_type": record_type}
                    for seconds, mgDl in readings
                ],
            },
        )
        assert response.status_code == 200

    def merged() -> list:
        response = client.get(
            "/opengluck/glucose/last?max_duration=99999999999", headers=_headers
        )
        return [(record["record_type"], record["mgDl"]) for record in response.json]

    # the watch uploads scans while the phone is away
    upload("scan", (0, 100), (300, 110), (600, 120))
    assert merged() == [("scan", 120), ("scan", 110), ("scan", 100)]
    # later the phone uploads its own records, a few seconds apart
    upload("historic", (4, 101), (304, 111))
    assert merged() == [("scan", 120), ("historic", 111), ("historic", 101)]
    # a late retry from the watch does not change past records
    upload("scan", (0, 100), (300, 110))
    assert merged() == [("scan", 120), ("historic", 111), ("historic", 101)]
