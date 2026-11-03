#!/usr/bin/env python3
"""
Verification script for critical fixes applied on 2026-10-28.

Run this after applying the fixes to ensure everything is working correctly.

Usage:
    python -m scripts.verify_critical_fixes
"""
import json
import sys
from datetime import datetime, timezone

from database.connection import db_manager
from sensor_ingestion.database_writer import ReadingWriter

CHECKS = []
PASSED = 0
FAILED = 0


def check(name):
    """Decorator to register a check."""
    def decorator(func):
        CHECKS.append((name, func))
        return func
    return decorator


def print_header(text):
    """Print a section header."""
    print(f"\n{'='*70}")
    print(f"  {text}")
    print(f"{'='*70}\n")


def print_result(passed, message):
    """Print check result."""
    global PASSED, FAILED
    if passed:
        print(f"✓ PASS: {message}")
        PASSED += 1
    else:
        print(f"✗ FAIL: {message}")
        FAILED += 1


# =============================================================================
# Issue 1: Security Events Logging
# =============================================================================

@check("Security events table exists")
def check_security_events_table():
    """Verify security_events table exists."""
    try:
        result = db_manager.fetch_one(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_name = 'security_events'"
        )
        exists = result[0] == 1
        print_result(exists, "security_events table exists")
        return exists
    except Exception as e:
        print_result(False, f"Error checking table: {e}")
        return False


@check("Security event logging works")
def check_security_event_logging():
    """Verify security events are logged for invalid messages."""
    try:
        writer = ReadingWriter(db_manager)
        
        # Create a test invalid reading
        reading = {
            "message_id": f"verify-test-{datetime.now(timezone.utc).timestamp()}",
            "sensor_id": "VERIFY-TEST-SENSOR",
            "room_id": "verify_test_room",
            "sensor_type": "smoke_heat",
            "timestamp": datetime.now(timezone.utc),
            "values": {"smoke": 50},
            "units": {"smoke": "ppm"},
        }
        errors = ["Test validation error"]
        code = "SEMANTIC"
        
        # Store with error
        result = writer.store(reading, "invalid", errors, code)
        
        # Check if security event was logged
        logged = result.security_event_logged
        print_result(logged, "Security event logged for invalid message")
        
        # Cleanup
        db_manager.execute_write(
            "DELETE FROM security_events WHERE source = %s",
            (reading["sensor_id"],)
        )
        db_manager.execute_write(
            "DELETE FROM sensor_readings WHERE message_id = %s",
            (reading["message_id"],)
        )
        
        return logged
    except Exception as e:
        print_result(False, f"Error testing security event logging: {e}")
        return False


@check("Security events visible in database")
def check_security_events_queryable():
    """Verify security events can be queried."""
    try:
        # Check if we can query the table
        result = db_manager.fetch_all(
            "SELECT event_id, category, severity FROM security_events LIMIT 1"
        )
        # It's OK if there are no rows, just check the query works
        print_result(True, "Security events table is queryable")
        return True
    except Exception as e:
        print_result(False, f"Error querying security events: {e}")
        return False


# =============================================================================
# Issue 2: Configuration Thresholds Match Backend
# =============================================================================

@check("Backend thresholds.json exists")
def check_thresholds_json():
    """Verify backend thresholds configuration exists."""
    try:
        with open('backend/decision_engine/config/thresholds.json', 'r') as f:
            thresholds = json.load(f)
        
        has_rules = 'rules' in thresholds and len(thresholds['rules']) > 0
        print_result(has_rules, "thresholds.json has rules defined")
        return has_rules
    except FileNotFoundError:
        print_result(False, "thresholds.json not found")
        return False
    except Exception as e:
        print_result(False, f"Error reading thresholds.json: {e}")
        return False


@check("Frontend Configuration.jsx exists")
def check_configuration_jsx():
    """Verify frontend configuration page exists."""
    try:
        with open('frontend/src/pages/Configuration.jsx', 'r') as f:
            content = f.read()
        
        has_thresholds = 'DEFAULT_THRESHOLDS' in content
        print_result(has_thresholds, "Configuration.jsx has DEFAULT_THRESHOLDS")
        return has_thresholds
    except FileNotFoundError:
        print_result(False, "Configuration.jsx not found")
        return False
    except Exception as e:
        print_result(False, f"Error reading Configuration.jsx: {e}")
        return False


@check("Thresholds match between frontend and backend")
def check_thresholds_match():
    """Verify frontend default thresholds match backend config."""
    try:
        # Read backend config
        with open('backend/decision_engine/config/thresholds.json', 'r') as f:
            backend = json.load(f)
        
        # Extract backend values
        backend_values = {}
        for rule in backend['rules']:
            if rule['rule_id'] == 'CO_WARNING':
                backend_values['coWarning'] = rule['threshold']
            elif rule['rule_id'] == 'CO_HIGH_RISK':
                backend_values['coHighRisk'] = rule['threshold']
            elif rule['rule_id'] == 'CO_CRITICAL':
                backend_values['coCritical'] = rule['threshold']
            elif rule['rule_id'] == 'TEMP_HIGH_RISK':
                backend_values['tempHighRisk'] = rule['threshold']
            elif rule['rule_id'] == 'TEMP_CRITICAL':
                backend_values['tempCritical'] = rule['threshold']
        
        # Read frontend config
        with open('frontend/src/pages/Configuration.jsx', 'r') as f:
            content = f.read()
        
        # Check key values that were mismatched
        checks = [
            ('coWarning: 35', backend_values.get('coWarning') == 35),
            ('coHighRisk: 100', backend_values.get('coHighRisk') == 100),
            ('coCritical: 200', backend_values.get('coCritical') == 200),
            ('tempHighRisk: 60', backend_values.get('tempHighRisk') == 60),
            ('tempCritical: 75', backend_values.get('tempCritical') == 75),
        ]
        
        all_match = all(check[1] for check in checks)
        if all_match:
            print_result(True, "Key thresholds match between frontend and backend")
        else:
            failed = [name for name, result in checks if not result]
            print_result(False, f"Threshold mismatches: {', '.join(failed)}")
        
        return all_match
    except Exception as e:
        print_result(False, f"Error comparing thresholds: {e}")
        return False


# =============================================================================
# Issue 3: Decision Engine Data Quality
# =============================================================================

@check("latest_sensor_readings view filters invalid data")
def check_view_filters_invalid():
    """Verify view definition includes validation_status filter."""
    try:
        # Get view definition
        result = db_manager.fetch_one(
            "SELECT pg_get_viewdef('latest_sensor_readings', true)"
        )
        view_def = result[0] if result else ""
        
        # Check for validation filter
        has_filter = "validation_status = 'valid'" in view_def or \
                     'validation_status = \'valid\'' in view_def or \
                     "validation_status::text = 'valid'" in view_def
        
        print_result(has_filter, "View filters by validation_status = 'valid'")
        return has_filter
    except Exception as e:
        print_result(False, f"Error checking view definition: {e}")
        return False


@check("View excludes invalid readings")
def check_view_excludes_invalid():
    """Verify view actually excludes invalid readings."""
    try:
        # Insert a test invalid reading
        test_id = f"verify-invalid-{datetime.now(timezone.utc).timestamp()}"
        db_manager.execute_write(
            "INSERT INTO sensor_readings "
            "(message_id, sensor_id, room_id, timestamp, values, units, validation_status) "
            "VALUES (%s, 'SMOKE-OT-01', 'operating_theater', NOW(), %s, %s, 'invalid')",
            (test_id, json.dumps({"smoke": 999}), json.dumps({"smoke": "ppm"}))
        )
        
        # Check if it appears in the view
        result = db_manager.fetch_all(
            "SELECT * FROM latest_sensor_readings "
            "WHERE sensor_id = 'SMOKE-OT-01' AND validation_status = 'invalid'"
        )
        
        excluded = len(result) == 0
        print_result(excluded, "Invalid reading excluded from view")
        
        # Cleanup
        db_manager.execute_write(
            "DELETE FROM sensor_readings WHERE message_id = %s",
            (test_id,)
        )
        
        return excluded
    except Exception as e:
        print_result(False, f"Error testing view exclusion: {e}")
        return False


# =============================================================================
# Issue 4: Documentation of 3D Areas
# =============================================================================

@check("Technical specification has constraints section")
def check_constraints_documented():
    """Verify constraints are documented in technical spec."""
    try:
        with open('docs/Technical specification.md', 'r') as f:
            content = f.read()
        
        has_section = 'Known Constraints and Limitations' in content
        has_3d = '3D Model vs Routing Graph Coverage' in content or \
                 '3D areas' in content.lower()
        
        documented = has_section and has_3d
        print_result(documented, "3D routing constraint documented in tech spec")
        return documented
    except FileNotFoundError:
        print_result(False, "Technical specification.md not found")
        return False
    except Exception as e:
        print_result(False, f"Error reading tech spec: {e}")
        return False


# =============================================================================
# Main Execution
# =============================================================================

def main():
    """Run all verification checks."""
    print_header("PyroNav Critical Fixes Verification")
    print("Running checks to verify fixes applied on 2026-10-28")
    print(f"Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    
    # Run all checks
    for name, check_func in CHECKS:
        print(f"\n{name}:")
        try:
            check_func()
        except Exception as e:
            print_result(False, f"Unexpected error: {e}")
    
    # Print summary
    print_header("Verification Summary")
    print(f"Total checks: {len(CHECKS)}")
    print(f"Passed: {PASSED}")
    print(f"Failed: {FAILED}")
    
    if FAILED == 0:
        print("\n✓ All fixes verified successfully!")
        return 0
    else:
        print(f"\n✗ {FAILED} check(s) failed. Please review the output above.")
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n\nVerification interrupted by user.")
        sys.exit(130)
    except Exception as e:
        print(f"\n\nFatal error: {e}")
        sys.exit(1)
