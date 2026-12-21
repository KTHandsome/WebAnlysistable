"""Explicit DEV SQLite migration; backup before creating the append-only event table."""
from pathlib import Path
from datetime import datetime
import sys, sqlite3, hashlib
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from database import DATABASE_TYPE, SessionLocal
from services.w785_rt_technical_service import events

def main():
    db=SessionLocal()
    try:
        engine=db.get_bind()
        path=Path(engine.url.database).resolve() if engine.url.database else None
        if DATABASE_TYPE!='sqlite' or engine.dialect.name!='sqlite' or ROOT not in (Path('C:/PhyonWeb').resolve(),Path('D:/PhyonWeb').resolve()) or Path.cwd().resolve()!=ROOT or path!=ROOT/'instance'/'phyon.db' or not path.is_file():
            raise RuntimeError('Only local C/D PhyonWeb DEV SQLite database is supported.')
        folder=ROOT/'backups'; folder.mkdir(exist_ok=True)
        target=folder/('W785_RT_Review_before_'+datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')+'.sqlite3')
        src=sqlite3.connect(str(path)); dst=sqlite3.connect(str(target))
        try: src.backup(dst)
        finally: dst.close(); src.close()
        print('BACKUP:',target,hashlib.sha256(target.read_bytes()).hexdigest())
        with engine.begin() as conn:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            events.create(conn,checkfirst=True)
            from sqlalchemy import inspect
            inspector=inspect(conn)
            actual={c['name'].upper() for c in inspector.get_columns(events.name)}
            if actual!={c.name.upper() for c in events.c} or {x.upper() for x in inspector.get_pk_constraint(events.name)['constrained_columns']}!={'EVENT_ID'}:
                raise RuntimeError('RT technical review table structure does not match this release.')
        print('SUCCESS: W785 RT technical review event table ready.')
    finally: db.close()

if __name__=='__main__': main()
