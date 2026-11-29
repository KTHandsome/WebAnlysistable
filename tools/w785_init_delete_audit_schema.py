"""Explicitly create audited soft-delete table for W785 sample drafts."""
from services.w785_batch_delete_service import ensure_schema

if __name__ == '__main__':
    ensure_schema()
    print('PHYON_W785_BATCH_DELETE_AUDIT schema ready')
