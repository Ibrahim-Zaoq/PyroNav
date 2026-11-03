"""
Writes validated readings to sensor_readings and keeps sensors.last_seen_at /
sensors.status current — one transaction per reading.

Duplicate message_ids (QoS 1 redelivery, a publisher retrying) are detected by
the UNIQUE constraint and reported as duplicate instead of raising.

When messages are rejected or invalid, logs security events to support IDS monitoring.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from database.connection import db_manager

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


@dataclass
class StoreResult:
    stored: bool
    duplicate: bool = False
    received_at: Optional[datetime] = None
    previous_status: Optional[str] = None
    security_event_logged: bool = False


class ReadingWriter:
    def __init__(self, db=db_manager):
        self.db = db

    def store(self, reading: dict, validation_status: str, validation_errors: list = None, validation_code: str = None) -> StoreResult:
        """
        Raises DatabaseUnavailableError when PostgreSQL is unreachable.
        Logs security events for rejected/invalid messages.
        """
        ts = reading["timestamp"]
        security_event_logged = False
        
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                # Store the reading
                cur.execute(INSERT_READING, (
                    reading["message_id"], reading["sensor_id"], reading["room_id"], ts,
                    reading["values"], reading["units"], validation_status,
                ))
                row = cur.fetchone()
                if row is None:
                    return StoreResult(stored=False, duplicate=True)
                
                # Log security events for problematic messages
                if validation_status in ('invalid', 'rejected') and validation_code:
                    security_event_logged = self._log_security_event(
                        cur, reading, validation_status, validation_errors, validation_code
                    )
                
                # Update sensor status for valid readings
                previous = None
                if validation_status == "valid":
                    cur.execute(TOUCH_SENSOR, (ts, ts, reading["sensor_id"]))
                    touched = cur.fetchone()
                    previous = touched[0] if touched else None
                
                return StoreResult(
                    stored=True, 
                    received_at=row[0], 
                    previous_status=previous,
                    security_event_logged=security_event_logged
                )

    def _log_security_event(self, cursor, reading: dict, status: str, errors: list, code: str) -> bool:
        """Log IDS security event for rejected/invalid sensor messages."""
        try:
            category_map = {
                'UNKNOWN_SENSOR': 'UNKNOWN_SENSOR',
                'SCHEMA': 'INVALID_MESSAGE',
                'NOT_JSON': 'INVALID_MESSAGE',
                'SEMANTIC': 'INVALID_MESSAGE',
            }
            
            category = category_map.get(code, 'INVALID_MESSAGE')
            
            # Determine severity
            if code == 'UNKNOWN_SENSOR':
                severity = 'HIGH'
            elif status == 'rejected':
                severity = 'MEDIUM'
            else:
                severity = 'LOW'
            
            # Build description
            error_summary = '; '.join(errors[:3]) if errors else 'Validation failed'
            description = f"Sensor {reading.get('sensor_id', 'unknown')}: {error_summary}"
            
            metadata = {
                'sensor_id': reading.get('sensor_id'),
                'room_id': reading.get('room_id'),
                'validation_status': status,
                'validation_code': code,
                'errors': errors,
                'message_id': reading.get('message_id')
            }
            
            cursor.execute(INSERT_SECURITY_EVENT, (
                category,
                reading.get('sensor_id', 'unknown'),
                severity,
                description[:500],  # Limit description length
                metadata
            ))
            return True
        except Exception as e:
            # Don't fail the entire store operation if security logging fails
            print(f"Warning: Failed to log security event: {e}")
            return False
