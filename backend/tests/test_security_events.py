"""
Security events (IDS) for invalid and rejected sensor messages.

Runs against the throw-away test schema (the `database` fixture), never the
development database.
"""
import json
from datetime import datetime, timezone

import pytest

from sensor_ingestion.config import IngestionSettings
from sensor_ingestion.database_writer import DESCRIPTION_MAX, ReadingWriter
from sensor_ingestion.message_validator import INVALID, REJECTED, STALE, VALID
from sensor_ingestion.pipeline import IngestionPipeline

KNOWN_SENSOR = "SMOKE-REC-01"   # registered in tests/fixture_building.py
KNOWN_ROOM = "reception"


def _reading(message_id, sensor_id=KNOWN_SENSOR, room_id=KNOWN_ROOM):
    return {
        "message_id": message_id,
        "sensor_id": sensor_id,
        "room_id": room_id,
        "sensor_type": "smoke_heat",
        "timestamp": datetime.now(timezone.utc),
        "values": {"smoke": 50, "temperature": 25},
        "units": {"smoke": "ppm", "temperature": "degC"},
    }


def _events(db, source):
    return db.fetch_all(
        "SELECT * FROM security_events WHERE source = %s ORDER BY detected_at DESC", (source,))


def _readings(db, message_id):
    return db.fetch_all("SELECT * FROM sensor_readings WHERE message_id = %s", (message_id,))


@pytest.fixture
def writer(database):
    return ReadingWriter(database)


def test_unknown_sensor_is_logged_but_never_stored(writer, database):
    reading = _reading("sec-unknown-1", sensor_id="TEST-UNKNOWN-01", room_id="nowhere")

    result = writer.store(reading, REJECTED, ["sensor 'TEST-UNKNOWN-01' is not registered"], "UNKNOWN_SENSOR")

    assert result.stored is False and result.duplicate is False
    assert result.security_event_logged is True
    assert _readings(database, "sec-unknown-1") == []
    [event] = _events(database, "TEST-UNKNOWN-01")
    assert event["category"] == "UNKNOWN_SENSOR"
    assert event["severity"] == "HIGH"
    assert "not registered" in event["description"]


def test_schema_violation_is_medium_severity(writer, database):
    result = writer.store(_reading("sec-schema-1"), REJECTED, ["payload: required field missing"], "SCHEMA")

    assert result.security_event_logged is True
    [event] = _events(database, KNOWN_SENSOR)
    assert event["category"] == "INVALID_MESSAGE"
    assert event["severity"] == "MEDIUM"


def test_invalid_reading_is_stored_and_logged_low_severity(writer, database):
    errors = ["topic does not match room_id in payload"]
    result = writer.store(_reading("sec-topic-1"), INVALID, errors, "SEMANTIC")

    assert result.stored is True
    assert result.security_event_logged is True
    assert _readings(database, "sec-topic-1")[0]["validation_status"] == INVALID
    [event] = _events(database, KNOWN_SENSOR)
    assert event["category"] == "INVALID_MESSAGE"
    assert event["severity"] == "LOW"


def test_valid_and_stale_readings_create_no_security_event(writer, database):
    assert writer.store(_reading("sec-valid-1"), VALID).security_event_logged is False
    assert writer.store(_reading("sec-stale-1"), STALE).security_event_logged is False
    assert _events(database, KNOWN_SENSOR) == []


def test_security_event_metadata_structure(writer, database):
    errors = ["Some validation error"]
    writer.store(_reading("sec-meta-1"), INVALID, errors, "SEMANTIC")

    [event] = _events(database, KNOWN_SENSOR)
    assert event["metadata"] == {
        "sensor_id": KNOWN_SENSOR,
        "room_id": KNOWN_ROOM,
        "validation_status": INVALID,
        "validation_code": "SEMANTIC",
        "errors": errors,
        "message_id": "sec-meta-1",
    }


def test_long_errors_are_truncated_in_description(writer, database):
    writer.store(_reading("sec-long-1"), INVALID, ["Error: " + "x" * 600], "SEMANTIC")

    [event] = _events(database, KNOWN_SENSOR)
    assert len(event["description"]) <= DESCRIPTION_MAX


def test_failing_security_log_does_not_lose_the_reading(writer, database, monkeypatch):
    def failing_log(*args, **kwargs):
        raise RuntimeError("Simulated security log failure")
    monkeypatch.setattr(writer, "_log_security_event", failing_log)

    result = writer.store(_reading("sec-fail-1"), INVALID, ["test error"], "SEMANTIC")

    assert result.stored is True
    assert result.security_event_logged is False
    assert len(_readings(database, "sec-fail-1")) == 1


def _pipeline(database):
    return IngestionPipeline(writer=ReadingWriter(database), db=database,
                             settings=IngestionSettings(ingestion_auto_register=False),
                             publish=lambda event: None)


def test_pipeline_logs_unknown_sensor(database):
    payload = _reading("sec-pipe-1", sensor_id="TEST-PIPELINE-01", room_id="test_room")
    payload["timestamp"] = payload["timestamp"].isoformat()

    status = _pipeline(database).process(
        "pyronav/v1/sensors/test_room/TEST-PIPELINE-01/reading", json.dumps(payload))

    assert status == REJECTED
    [event] = _events(database, "TEST-PIPELINE-01")
    assert event["category"] == "UNKNOWN_SENSOR"


def test_pipeline_logs_unparseable_message_by_topic(database):
    status = _pipeline(database).process(
        "pyronav/v1/sensors/reception/SMOKE-REC-01/reading", b"not json")

    assert status == REJECTED
    [event] = _events(database, KNOWN_SENSOR)
    assert event["category"] == "INVALID_MESSAGE"
    assert event["metadata"]["room_id"] == KNOWN_ROOM
