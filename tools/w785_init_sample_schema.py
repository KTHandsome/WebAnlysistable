"""Explicitly create W785 Stage04 sample batch tables (SQLite / Firebird)."""
from services.w785_sample_service import ensure_schema

if __name__ == '__main__':
    ensure_schema()
    print('PHYON_W785_SAMPLE_BATCH and PHYON_W785_SAMPLE_FILE schema ready')
