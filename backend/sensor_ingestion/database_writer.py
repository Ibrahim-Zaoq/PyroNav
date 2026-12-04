"""
Writes validated readings to sensor_readings and keeps sensors.last_seen_at /
sensors.status current — one transaction per reading.

Duplicate message_ids (QoS 1 redelivery, a publisher retrying) are detected by
the UNIQUE constraint and reported as duplicate instead of raising.

Rejected and invalid messages also produce a row in security_events, which the
Network Security page (IDS) reads:

- rejected (unknown sensor, not JSON, schema violation): the message is never
  written to sensor_readings (its sensor may not exist, and 'rejected' is not a
  validation_status), only the security event is recorded.
- invalid: the reading is kept for the audit trail AND a security event is
  recorded inside a savepoint, so a failing event never loses the reading.
"""
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from database.connection import db_manager

logger = logging.getLogger("pyronav.sensor_ingestion")

INSERT_READING = """
    INSERT INTO sensor_readings
        (message_id, sensor_id, room_id, timestamp, values, units, validation_status)
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (message_id) DO NOTHING
    RETURNING received_at
"""

# Lock the row, remember the previous status, mark the sensor active.
# last_seen_at never moves backwards when readings arrive out of order.
TOUCH_SENSOR = """
    UPDATE sensors AS s
       SET last_seen_at = GREATEST(COALESCE(s.last_seen_at, %s), %s),
           status = 'active'
      FROM (SELECT sensor_id, status::text AS previous_status
              FROM sensors WHERE sensor_id = %s FOR UPDATE) AS prev
     WHERE s.sensor_id = prev.sensor_id
 RETURNING prev.previous_status
"""

INSERT_SECURITY_EVENT = """
    INSERT INTO security_events
        (category, source, severity, description, metadata)
    VALUES (%s, %s, %s, %s, %s)
"""

# Statuses that are written to sensor_readings (validation_status_enum)
STORABLE_STATUSES = {"valid", "invalid", "stale"}
# Statuses that are reported to the IDS
SECURITY_STATUSES = {"invalid", "rejected"}

CATEGORY_BY_CODE = {
    "UNKNOWN_SENSOR": "UNKNOWN_SENSOR",
    "SCHEMA": "INVALID_MESSAGE",
    "NOT_JSON": "INVALID_MESSAGE",
    "SEMANTIC": "INVALID_MESSAGE",
}
DESCRIPTION_MAX = 500


@dataclass
class StoreResult:
    stored: bool
    duplicate: bool = False
    received_at: Optional[datetime] = None
    previous_status: Optional[str] = None
    security_event_logged: bool = False


def security_event_row(reading: dict, status: str, errors: Optional[list], code: Optional[str]) -> tuple:
    """(category, source, severity, description, metadata) for one bad message."""
    reading = reading or {}
    errors = list(errors or [])
    if code == "UNKNOWN_SENSOR":
        severity = "HIGH"
    elif status == "rejected":
        severity = "MEDIUM"
    else:
        severity = "LOW"
    sensor_id = reading.get("sensor_id") or "unknown"
    summary = "; ".join(str(e) for e in errors[:3]) or "Validation failed"
    description = f"Sensor {sensor_id}: {summary}"[:DESCRIPTION_MAX]
    metadata = {
        "sensor_id": reading.get("sensor_id"),
        "room_id": reading.get("room_id"),
        "validation_status": status,
        "validation_code": code,
        "errors": errors,
        "message_id": reading.get("message_id"),
    }
    return (CATEGORY_BY_CODE.get(code, "INVALID_MESSAGE"), str(sensor_id)[:100], severity, description, metadata)


class ReadingWriter:
    def __init__(self, db=db_manager):
        self.db = db

    def store(self, reading: dict, validation_status: str,
              validation_errors: Optional[list] = None, validation_code: Optional[str] = None) -> StoreResult:
        """Raises DatabaseUnavailableError when PostgreSQL is unreachable."""
        wants_event = validation_status in SECURITY_STATUSES and validation_code is not None

        if validation_status not in STORABLE_STATUSES:
            logged = wants_event and self.log_security_event(
                reading, validation_status, validation_errors, validation_code)
            return StoreResult(stored=False, security_event_logged=bool(logged))

        ts = reading["timestamp"]
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(INSERT_READING, (
                    reading["message_id"], reading["sensor_id"], reading["room_id"], ts,
                    reading["values"], reading["units"], validation_status,
                ))
                row = cur.fetchone()
                if row is None:
                    return StoreResult(stored=False, duplicate=True)

                logged = False
                if wants_event:
                    logged = self._log_in_savepoint(cur, reading, validation_status,
                                                    validation_errors, validation_code)

                previous = None
                if validation_status == "valid":
                    cur.execute(TOUCH_SENSOR, (ts, ts, reading["sensor_id"]))
                    touched = cur.fetchone()
                    previous = touched[0] if touched else None

                return StoreResult(stored=True, received_at=row[0], previous_status=previous,
                                   security_event_logged=logged)

    def log_security_event(self, reading: dict, status: str, errors: Optional[list], code: Optional[str]) -> bool:
        """Record one IDS event in its own transaction. Never raises."""
        try:
            with self.db.get_connection() as conn:
                with conn.cursor() as cur:
                    self._log_security_event(cur, reading, status, errors, code)
            return True
        except Exception as exc:
            logger.warning("Failed to log security event for %s: %s", (reading or {}).get("sensor_id"), exc)
            return False

    def _log_in_savepoint(self, cur, reading, status, errors, code) -> bool:
        cur.execute("SAVEPOINT security_event")
        try:
            self._log_security_event(cur, reading, status, errors, code)
            cur.execute("RELEASE SAVEPOINT security_event")
            return True
        except Exception as exc:
            cur.execute("ROLLBACK TO SAVEPOINT security_event")
            logger.warning("Failed to log security event for %s: %s", reading.get("sensor_id"), exc)
            return False

    def _log_security_event(self, cursor, reading: dict, status: str, errors: Optional[list], code: Optional[str]) -> None:
        cursor.execute(INSERT_SECURITY_EVENT, security_event_row(reading, status, errors, code))
