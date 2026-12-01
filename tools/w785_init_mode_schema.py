"""Explicit SQLite-only W785 mode registry initialization."""
from services.w785_calibration_service import ensure_mode_schema

if __name__ == '__main__':
    ensure_mode_schema()
    print('OK: W785 SCAN/SIM uniqueness registry initialized (SQLite only).')
