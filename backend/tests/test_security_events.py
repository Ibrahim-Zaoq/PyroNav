"""
Test that security events are logged for invalid/rejected sensor messages.

This test suite verifies the fix for Issue #1: Security events not being logged.
"""
import json
from datetime import datetime, timezone

import pytest

from database.connection import db_manager
from sensor_ingestion.database_writer import ReadingWriter
from sensor_ingestion.message_validator import INVALID, REJECTED, VALID, validate_message
from sensor_ingestion.pipeline import IngestionPipeline


@pytest.fixture
def db():
    """Database connection for tests."""
    yield db_manager
    # Cleanup after each test
    db_manager.execute_write("DELETE FROM security_events WHERE source LIKE 'TEST-%'")
    db_manager.execute_write("DELETE FROM sensor_readings WHERE sensor_id LIKE 'TEST-%'")


@pytest.fixture
def writer(db):
    """Database writer instance."""
    return ReadingWriter(db)


class TestSecurityEventLogging:
    """Test suite for security event logging on invalid/rejected messages."""

    def test_unknown_sensor_logs_security_event(self, writer, db):
        """Unknown sensor should create HIGH severity security event."""
        # Arrange
        reading = {
            "message_id": "test-unknown-1",
            "sensor_id": "TEST-UNKNOWN-01",
            "room_id": "test_room",
            "sensor_type": "smoke_heat",
            "timestamp": datetime.now(timezone.utc),
            "values": {"smoke": 50, "temperature": 25},
            "units": {"smoke": "ppm", "temperature": "degC"},
        }
        errors = ["sensor 'TEST-UNKNOWN-01' is not registered"]
        code = "UNKNOWN_SENSOR"

        # Act
        result = writer.store(reading, REJECTED, errors, code)

        # Assert
        assert result.stored is True or result.duplicate is False
        assert result.security_event_logged is True

        # Verify event was created
        events = db.fetch_all(
            "SELECT * FROM security_events WHERE source = %s ORDER BY detected_at DESC LIMIT 1",
            (reading["sensor_id"],)
        )
        assert len(events) == 1
        event = events[0]
        assert event["category"] == "UNKNOWN_SENSOR"
        assert event["severity"] == "HIGH"
        assert "not registered" in event["description"]

    def test_schema_violation_logs_security_event(self, writer, db):
        """Schema violation should create MEDIUM severity security event."""
        # Arrange
        reading = {
            "message_id": "test-schema-1",
            "sensor_id": "TEST-SCHEMA-01",
            "room_id": "test_room",
            "sensor_type": "smoke_heat",
            "timestamp": datetime.now(timezone.utc),
            "values": {"smoke": 50},
            "units": {"smoke": "ppm"},
        }
        errors = ["payload: required field missing"]
        code = "SCHEMA"

        # Act
        result = writer.store(reading, REJECTED, errors, code)

        # Assert
        assert result.security_event_logged is True

        # Verify event
        events = db.fetch_all(
            "SELECT * FROM security_events WHERE source = %s",
            (reading["sensor_id"],)
        )
        assert len(events) >= 1
        event = events[0]
        assert event["category"] == "INVALID_MESSAGE"
        assert event["severity"] == "MEDIUM"

    def test_topic_mismatch_logs_security_event(self, writer, db):
        """Topic mismatch should create LOW severity security event."""
        # Arrange
        reading = {
            "message_id": "test-topic-1",
            "sensor_id": "TEST-TOPIC-01",
            "room_id": "wrong_room",
            "sensor_type": "smoke_heat",
            "timestamp": datetime.now(timezone.utc),
            "values": {"smoke": 50, "temperature": 25},
            "units": {"smoke": "ppm", "temperature": "degC"},
        }
        errors = ["topic pyronav/v1/sensors/correct_room/TEST-TOPIC-01/reading does not match room_id in payload"]
        code = "SEMANTIC"

        # Act
        result = writer.store(reading, INVALID, errors, code)

        # Assert
        assert result.security_event_logged is True

        # Verify event
        events = db.fetch_all(
            "SELECT * FROM security_events WHERE source = %s",
            (reading["sensor_id"],)
        )
        assert len(events) >= 1
        event = events[0]
        assert event["category"] == "INVALID_MESSAGE"
        assert event["severity"] == "LOW"

    def test_valid_message_no_security_event(self, writer, db):
        """Valid messages should NOT create security events."""
        # Arrange
        reading = {
            "message_id": "test-valid-1",
            "sensor_id": "SMOKE-OT-01",  # Real sensor
            "room_id": "operating_theater",
            "sensor_type": "smoke_heat",
            "timestamp": datetime.now(timezone.utc),
            "values": {"smoke": 50, "temperature": 25},
            "units": {"smoke": "ppm", "temperature": "degC"},
        }

        # Act
        result = writer.store(reading, VALID, [], None)

        # Assert
        assert result.stored is True
        assert result.security_event_logged is False

        # Verify NO event was created
        events = db.fetch_all(
            "SELECT * FROM security_events WHERE source = %s AND detected_at > NOW() - INTERVAL '5 seconds'",
            (reading["sensor_id"],)
        )
        assert len(events) == 0

    def test_security_event_metadata_structure(self, writer, db):
        """Security events should have proper metadata structure."""
        # Arrange
        reading = {
            "message_id": "test-metadata-1",
            "sensor_id": "TEST-META-01",
            "room_id": "test_room",
            "sensor_type": "smoke_heat",
            "timestamp": datetime.now(timezone.utc),
            "values": {"smoke": 50},
            "units": {"smoke": "ppm"},
        }
        errors = ["Some validation error"]
        code = "SEMANTIC"

        # Act
        writer.store(reading, INVALID, errors, code)

        # Assert
        events = db.fetch_all(
            "SELECT * FROM security_events WHERE source = %s ORDER BY detected_at DESC LIMIT 1",
            (reading["sensor_id"],)
        )
        assert len(events) == 1
        event = events[0]
        
        # Check metadata structure
        metadata = event["metadata"]
        assert isinstance(metadata, dict)
        assert "sensor_id" in metadata
        assert "room_id" in metadata
        assert "validation_status" in metadata
        assert "validation_code" in metadata
        assert "errors" in metadata
        assert "message_id" in metadata
        
        # Verify values
        assert metadata["sensor_id"] == reading["sensor_id"]
        assert metadata["validation_status"] == INVALID
        assert metadata["validation_code"] == code
        assert metadata["errors"] == errors

    def test_multiple_errors_truncated_in_description(self, writer, db):
        """Security event descriptions should be truncated to 500 chars."""
        # Arrange
        reading = {
            "message_id": "test-long-1",
            "sensor_id": "TEST-LONG-01",
            "room_id": "test_room",
            "sensor_type": "smoke_heat",
            "timestamp": datetime.now(timezone.utc),
            "values": {"smoke": 50},
            "units": {"smoke": "ppm"},
        }
        # Create a very long error message
        long_error = "Error: " + "x" * 600
        errors = [long_error]
        code = "SEMANTIC"

        # Act
        writer.store(reading, INVALID, errors, code)

        # Assert
        events = db.fetch_all(
            "SELECT * FROM security_events WHERE source = %s ORDER BY detected_at DESC LIMIT 1",
            (reading["sensor_id"],)
        )
        assert len(events) == 1
        event = events[0]
        
        # Description should be truncated
        assert len(event["description"]) <= 500

    def test_security_event_logging_failure_doesnt_break_storage(self, writer, db, monkeypatch):
        """If security event logging fails, reading should still be stored."""
        # Arrange
        reading = {
            "message_id": "test-fail-1",
            "sensor_id": "TEST-FAIL-01",
            "room_id": "test_room",
            "sensor_type": "smoke_heat",
            "timestamp": datetime.now(timezone.utc),
            "values": {"smoke": 50},
            "units": {"smoke": "ppm"},
        }
        errors = ["test error"]
        code = "SEMANTIC"

        # Mock the security event insert to fail
        original_method = writer._log_security_event
        def failing_log(*args, **kwargs):
            raise Exception("Simulated security log failure")
        
        monkeypatch.setattr(writer, "_log_security_event", failing_log)

        # Act - should not raise
        result = writer.store(reading, INVALID, errors, code)

        # Assert - reading was still stored even though security event failed
        assert result.stored is True
        assert result.security_event_logged is False

        # Verify reading exists
        readings = db.fetch_all(
            "SELECT * FROM sensor_readings WHERE message_id = %s",
            (reading["message_id"],)
        )
        assert len(readings) == 1


class TestSecurityEventIntegration:
    """Integration tests with full pipeline."""

    def test_pipeline_logs_security_events_for_unknown_sensor(self, db):
        """Pipeline should log security events when processing unknown sensors."""
        # Arrange
        pipeline = IngestionPipeline(db=db)
        topic = "pyronav/v1/sensors/test_room/TEST-PIPELINE-01/reading"
        payload = {
            "sensor_id": "TEST-PIPELINE-01",
            "room_id": "test_room",
            "sensor_type": "smoke_heat",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "values": {"smoke": 50, "temperature": 25},
            "units": {"smoke": "ppm", "temperature": "degC"}
        }

        # Act
        status = pipeline.process(topic, json.dumps(payload))

        # Assert
        assert status == REJECTED
        
        # Verify security event
        events = db.fetch_all(
            "SELECT * FROM security_events WHERE source = %s",
            ("TEST-PIPELINE-01",)
        )
        assert len(events) >= 1
        assert events[0]["category"] == "UNKNOWN_SENSOR"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
