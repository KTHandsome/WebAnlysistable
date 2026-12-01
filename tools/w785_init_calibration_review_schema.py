"""Explicit Stage05H1 migration for SQLite development only, with database backup."""
import hashlib
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from database import SessionLocal
from services.w785_calibration_review_service import initialize_schema


def main():
    session = SessionLocal()
    try:
        engine = session.get_bind()
        if engine.dialect.name != 'sqlite':
            raise RuntimeError('STOP: W785 Stage05H1 migration is SQLite-only.')
        path = engine.url.database
    finally:
        session.close()
    if not path or path == ':memory:':
        raise RuntimeError('STOP: persistent SQLite DB file not found.')
    dbpath = Path(path).resolve()
    if not dbpath.is_file():
        raise RuntimeError('STOP: SQLite file does not exist: ' + str(dbpath))
    # Stop Flask before schema migration, avoid concurrent writes.
    backup_dir = dbpath.parent.parent / 'backups'
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / ('W785_Stage05H1_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '.sqlite3')
    source = sqlite3.connect(str(dbpath))
    target = sqlite3.connect(str(backup_path))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    digest = hashlib.sha256(backup_path.read_bytes()).hexdigest()
    print('SQLITE:', dbpath)
    print('BACKUP:', backup_path)
    print('BACKUP SHA256:', digest)
    initialize_schema()
    print('SUCCESS: PHYON_W785_CAL_REVIEW_HISTORY initialized; no existing data changed.')


if __name__ == '__main__':
    main()
