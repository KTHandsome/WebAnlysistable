"""Run only on stopped DEV application after verified database backup."""
import os
import sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
if os.name!='nt' or root!=Path('D:/PhyonWeb').resolve() or not (root/'.git').exists():
    raise SystemExit('STOP: DEV D:\\PhyonWeb only.')
if '--apply' not in sys.argv:
    raise SystemExit('Preview only. Back up DEV SQLite, then run with --apply.')
sys.path.insert(0,str(root))
from services.w785_report_review_service import init_schema
init_schema()
print('W785 report submission and review event tables ready (SQLite).')
