"""A class to read and store instant glucose data."""
import json
import logging
from datetime import datetime
from typing import List, Optional, Tuple, TypedDict

from flask import Response, abort, request
from redis import WatchError

from .cgm import get_current_cgm_properties
from .config import tz
from .login import (assert_current_request_logged_in,
                    assert_get_current_request_redis_client)
from .redis import bump_revision, queue_bump_revision
from .server import app
from .userdata import set_userdata
from .utils import parse_timestamp
from .webhooks import call_webhooks

_key = "instant_glucose"

""" Two records from the same device less than this duration apart, in seconds, are
the same reading. This is half the one-minute cadence of the fastest sensors."""
same_reading_window = 30

""" The device used when a client does not tell which device it is uploading from."""
unknown_model_name = "Unknown"
unknown_device_id = "00000000-0000-0000-0000-000000000000"


class InstantGlucoseRecord(TypedDict):
    """An instantglucose record."""

    timestamp: str
    mgDl: int
    model_name: str
    device_id: str


def _find_same_reading(
    members: List[Tuple[bytes, float]], *, ts: float, model_name: str, device_id: str
) -> List[bytes]:
    """Find the members that hold the same reading, from the same device.

    Args:
        members: the (member, score) candidates around the timestamp
        ts: the timestamp of the reading
        model_name: the model name of the device
        device_id: the id of the device
    Returns:
        the members closest to the timestamp: there can be more than one at the
        same timestamp, as concurrent uploads used to be able to insert duplicates
    """
    candidates = []
    for member, score in members:
        record = json.loads(member.decode("utf-8"))
        if score != ts and device_id == unknown_device_id:
            # these could be distinct devices, only match the exact timestamp
            continue
        if record["model_name"] == model_name and record["device_id"] == device_id:
            candidates.append((abs(score - ts), score, member))
    if not candidates:
        return []
    closest_score = min(candidates)[1]
    return [member for _, score, member in candidates if score == closest_score]


def record_instant_glucose_data(
    timestamp: datetime,
    mgDl: int,
    model_name: str,
    device_id: str,
) -> None:
    """Record a new instant glucose reading.

    The same reading can be uploaded more than once for a given device, possibly
    with timestamps a few seconds apart (e.g. when both a phone and a watch read
    the same sensor). In this case the last upload replaces the previous one.
    Records from other devices are always kept.

    The instant-glucose:new webhook is called for every upload, even when the
    value did not change, as consumers can rely on being called repeatedly.
    """
    redis_client = assert_get_current_request_redis_client()
    ts = str(timestamp.timestamp())
    member = json.dumps(
        {
            "ts": ts,
            "mgDl": mgDl,
            "model_name": model_name,
            "device_id": device_id,
        }
    )

    while True:
        try:
            with redis_client.pipeline() as p:
                p.watch(_key)
                previous = _find_same_reading(
                    redis_client.zrangebyscore(
                        _key,
                        f"({float(ts) - same_reading_window}",
                        f"({float(ts) + same_reading_window}",
                        withscores=True,
                    ),
                    ts=float(ts),
                    model_name=model_name,
                    device_id=device_id,
                )
                logging.info(f"Recording instant glucose data, ts={ts}, mgDl={mgDl}")
                p.multi()
                if previous:
                    logging.debug(
                        f"Replacing record for {model_name} {device_id}: {previous}"
                    )
                    p.zrem(_key, *previous)
                p.zadd(_key, {member: ts})
                if previous == [member.encode("utf-8")]:
                    logging.info(
                        "Duplicate instant glucose record, not bumping revision"
                    )
                else:
                    # in the same transaction, so that a retry can't find the
                    # record already updated with the revision left unchanged
                    queue_bump_revision(p)
                p.execute()
            break
        except WatchError:
            logging.debug("WatchError, will retry")

    call_webhooks(
        "instant-glucose:new",
        {
            "timestamp": timestamp.isoformat(),
            "mgDl": mgDl,
            "model_name": model_name,
            "device_id": device_id,
        },
    )


def _member_to_instant_glucose_record(member: bytes) -> InstantGlucoseRecord:
    record = json.loads(member.decode("utf-8"))
    return InstantGlucoseRecord(
        timestamp=datetime.fromtimestamp(float(record["ts"]), tz=tz).isoformat(),
        mgDl=record["mgDl"],
        model_name=record["model_name"],
        device_id=record["device_id"],
    )


def get_current_instant_glucose_record() -> Optional[InstantGlucoseRecord]:
    """Gets the current glucose record."""
    records = get_latest_instant_glucose_records(last_n=1)
    if len(records) == 0:
        return None
    return records[0]


def just_updated_instant_glucose(
    *,
    previous: Optional[InstantGlucoseRecord],
    current_instant_glucose_record: InstantGlucoseRecord,
) -> None:
    """Notifies that instant glucose records have been updated.

    This is used to run the instant_glucose:changed webhook, providing both previous
    and current records.
    """
    set_userdata(
        "last_just_updated_instant_glucose_at",
        current_instant_glucose_record["timestamp"],
    )
    call_webhooks(
        "instant-glucose:changed",
        {
            "previous": previous,
            "new": current_instant_glucose_record,
            "cgm-properties": get_current_cgm_properties(),
        },
    )


def get_latest_instant_glucose_records(
    last_n: int = 24 * 60,
) -> List[InstantGlucoseRecord]:
    """Gets the latest last_n instant glucose record."""
    redis_client = assert_get_current_request_redis_client()
    records = []
    # use zrange to return the last last_n entries ranked by score
    res = redis_client.zrange(_key, -last_n, -1)
    for member in res:
        records.append(_member_to_instant_glucose_record(member))
    records.reverse()
    return records


def find_instant_glucose_records(from_date: datetime, to_date: datetime):
    """Find the instance glucose records in the given time range."""
    redis_client = assert_get_current_request_redis_client()
    from_ts = from_date.timestamp()
    to_ts = to_date.timestamp()
    result = []
    logging.debug(f"Finding instant glucose records between {from_ts} and {to_ts}")
    for member in redis_client.zrangebyscore(_key, from_ts, to_ts):
        result.append(_member_to_instant_glucose_record(member))
    logging.debug(f"Found {len(result)} record(s)")
    return result


class InsertInstantGlucoseRecordsStatus(TypedDict):
    """The response to a glucoses upload."""

    success: bool
    status: str


def insert_instant_glucose_records(
    instant_glucose_records: List[dict],
) -> InsertInstantGlucoseRecordsStatus:
    """Insert instant glucose records at once.

    Args:
        instant_glucose_records: the instant glucose records to insert
    Returns:
        the response
    """
    instant_glucose_records = sorted(
        instant_glucose_records, key=lambda record: record["timestamp"], reverse=False
    )
    for record in instant_glucose_records:
        record_instant_glucose_data(
            parse_timestamp(record["timestamp"]),
            record["mgDl"],
            record["model_name"],
            record["device_id"],
        )
    return InsertInstantGlucoseRecordsStatus(
        success=True, status=f"added {len(instant_glucose_records)} record(s)"
    )


@app.route("/opengluck/instant-glucose", methods=["DELETE"])
def _clear_all_instant_glucose_records():
    """Delete all instant glucose records."""
    redis_client = assert_get_current_request_redis_client()
    redis_client.delete(_key)
    bump_revision(redis_client)
    return Response(status=204)


@app.route("/opengluck/instant-glucose/last")
def _get_latest_instant_glucose_data():
    assert_current_request_logged_in()
    last_n = int(request.args.get("last_n", "288"))
    records = get_latest_instant_glucose_records(last_n=last_n)
    return Response(json.dumps(records), content_type="application/json")


@app.route("/opengluck/instant-glucose/upload", methods=["GET", "POST"])
def _upload_instant_glucose_data():
    # decode the POST payload as an array of glucose records
    logging.info("Uploading instant glucose data")
    assert_current_request_logged_in()
    body = request.get_json()
    if not body:
        abort(400)
    previous_current_instant_glucose_record = get_current_instant_glucose_record()
    records = body.get("instant-glucose-records", [])
    status = insert_instant_glucose_records(records)
    current_instant_glucose_record = get_current_instant_glucose_record()
    assert current_instant_glucose_record is not None
    if (
        previous_current_instant_glucose_record is None
        or previous_current_instant_glucose_record["mgDl"]
        != current_instant_glucose_record["mgDl"]
    ):
        just_updated_instant_glucose(
            previous=previous_current_instant_glucose_record,
            current_instant_glucose_record=current_instant_glucose_record,
        )
    return Response(
        json.dumps({"success": True, "status": status["status"]}),
        content_type="application/json",
    )


@app.route("/opengluck/instant-glucose/download")
def _download_instant_glucose_data():
    assert_current_request_logged_in()
    last_n = int(request.args.get("last_n", "288"))
    rows = []
    records = get_latest_instant_glucose_records(last_n=last_n)
    if not records:
        logging.info("No instant glucose records found, not augmenting")
    else:
        for record in records:
            rows.append(
                f"{record['timestamp']},{record['model_name']},"
                + f"{record['device_id']},{record['mgDl']},"
            )
        min_timestamp: datetime = min(
            [parse_timestamp(record["timestamp"]) for record in records]
        )
        max_timestamp: datetime = max(
            [parse_timestamp(record["timestamp"]) for record in records]
        )
        # remove 5m from min_timestamp and add 5m to max_timestamp
        min_timestamp = datetime.fromtimestamp(min_timestamp.timestamp() - 300, tz=tz)
        max_timestamp = datetime.fromtimestamp(max_timestamp.timestamp() + 300, tz=tz)
        logging.info(
            f"Augmenting with glucose records between {min_timestamp} "
            + f"and {max_timestamp}"
        )
        from .glucose import GlucoseRecordType, find_glucose_records

        historic_records = find_glucose_records(
            GlucoseRecordType.historic, min_timestamp, max_timestamp
        )
        for historic_record in historic_records:
            rows.append(f"{historic_record['timestamp']},,,,{historic_record['mgDl']},")

    rows.sort(key=lambda row: row.split(",")[0])
    rows = ["timestamp,model_name,device_id,instant,historic"] + rows
    return Response("\n".join(rows), content_type="text/csv; charset=utf-8")


@app.route("/opengluck/instant-glucose/find")
def _find_instant_glucose_data():
    assert_current_request_logged_in()
    from_date = request.args.get("from")
    to_date = request.args.get("to")
    if from_date is None or to_date is None:
        return abort(400)
    records = find_instant_glucose_records(
        parse_timestamp(from_date), parse_timestamp(to_date)
    )
    return Response(json.dumps(records), content_type="application/json")
