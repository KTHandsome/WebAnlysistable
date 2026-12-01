"""Explicit SQLite-only W785 display preference migration with backup."""
import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path
from database import DATABASE_TYPE, SessionLocal
from services.w785_result_display_preference import ensure_schema


def main():
    if str(DATABASE_TYPE).strip().lower() != 'sqlite':
        raise RuntimeError('STOP: W785 development migration is SQLite-only.')
    db = SessionLocal()
    try:
        engine = db.get_bind()
        if engine.dialect.name != 'sqlite':
            raise RuntimeError('STOP: database dialect is not SQLite.')
        database_path = engine.url.database
        if not database_path or database_path == ':memory:':
            raise RuntimeError('STOP: expected on-disk SQLite DB.')
        source = Path(database_path).resolve()
    finally:
        db.close()
    if not source.is_file():
        raise RuntimeError('STOP: SQLite DB file does not exist: ' + str(source))
    backup_dir = source.parent.parent / 'backups'
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / ('W785_G9L_BeforeMigration_' + datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f') + '.sqlite3')
    with sqlite3.connect(str(source)) as src:
        with sqlite3.connect(str(target)) as dst:
            src.backup(dst)
    sha = hashlib.sha256(target.read_bytes()).hexdigest()
    print('DB:', source)
    print('BACKUP:', target)
    print('BACKUP SHA256:', sha)
    ensure_schema()
    print('SUCCESS: PHYON_W785_RESULT_DISPLAY_PREF and AUDIT ready (SQLite).')

if __name__ == '__main__':
    main()
