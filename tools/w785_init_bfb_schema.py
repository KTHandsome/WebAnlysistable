"""Explicit local SQLite migration, backup before transactional DDL."""
from pathlib import Path
from datetime import datetime
import sqlite3, hashlib
from database import DATABASE_TYPE, SessionLocal
from services.w785_bfb_service import checks, audit

def main():
    db=SessionLocal()
    try:
        engine=db.get_bind()
        if DATABASE_TYPE!='sqlite' or engine.dialect.name!='sqlite':
            raise RuntimeError('SQLite only')
        path=Path(engine.url.database).resolve()
        if path!=Path('instance/phyon.db').resolve() or not path.is_file() or Path.cwd().resolve() not in (Path('C:/PhyonWeb').resolve(),Path('D:/PhyonWeb').resolve()):
            raise RuntimeError('Unexpected DEV path')
        folder=Path('backups'); folder.mkdir(exist_ok=True)
        target=folder/('W785_BFB_before_'+datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')+'.sqlite3')
        src=sqlite3.connect(str(path)); dst=sqlite3.connect(str(target))
        try: src.backup(dst)
        finally: dst.close(); src.close()
        print('BACKUP:',target.resolve(),hashlib.sha256(target.read_bytes()).hexdigest())
        with engine.begin() as conn:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            checks.create(conn,checkfirst=True); audit.create(conn,checkfirst=True)
        print('SUCCESS: BFB tables ready')
    finally: db.close()
if __name__=='__main__': main()
