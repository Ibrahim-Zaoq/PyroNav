-- =============================================================================
-- 006 - Filter invalid readings from latest_sensor_readings view
--
-- Critical Fix: Ensure decision engine only processes valid readings.
-- 
-- ISSUE: The decision engine was reading all sensor data including invalid,
-- rejected, and stale readings, which could cause false alarms from corrupted
-- or malicious messages.
--
-- SOLUTION: Add validation_status = 'valid' filter to the view definition.
--
-- This migration updates the view created in 001 and optimized in 005.
-- =============================================================================

-- Drop and recreate with validation filter
CREATE OR REPLACE VIEW latest_sensor_readings AS
SELECT
    s.sensor_id,
    r.room_id,
    r."timestamp",
    r."values",
    r.units,
    r.validation_status
FROM sensors s
CROSS JOIN LATERAL (
    SELECT sr.room_id, sr."timestamp", sr."values", sr.units, sr.validation_status
    FROM sensor_readings sr
    WHERE sr.sensor_id = s.sensor_id
      AND sr.validation_status = 'valid'  -- CRITICAL: Only include validated readings
    ORDER BY sr."timestamp" DESC
    LIMIT 1
) r;

-- Verify the change
-- Expected: Only 'valid' readings should appear
-- SELECT DISTINCT validation_status FROM latest_sensor_readings;
-- Should return only one row: 'valid'
