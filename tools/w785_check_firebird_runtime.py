"""W785 P2 runtime probe. Default is read-only; --rollback-test tests all 18
W785 tables in one transaction, never commits probe data. No DDL. Run during maintenance.
"""
import argparse
import importlib
import re
import uuid
from datetime import datetime
from sqlalchemy import MetaData, inspect, text, select, String, DateTime, LargeBinary
SOURCES = {
    'w785_calibration_service': ('calibration_table', 'mode_table'),
    'w785_calculation_service': ('calculation_table', 'calculation_revision_table'),
    'w785_calculation_void_service': ('void_table',),
    'w785_calibration_review_service': ('review_table',),
    'w785_raw_revision_service': ('raw_table',),
    'w785_sample_service': ('batch_table', 'file_table'),
    'w785_result_service': ('result_table',),
    'w785_batch_delete_service': ('delete_audit_table',),
    'w785_report_selection': ('selection_table', 'audit_table'),
    'w785_result_display_preference': ('preferences', 'audit'),
    'w785_bfb_service': ('checks', 'audit'),
    'w785_spike_settings': ('events',),
}


def metadata():
    result = MetaData()
    for module, names in SOURCES.items():
        source = importlib.import_module('services.' + module)
        for name in names:
            table = getattr(source, name)
            if not table.name.startswith('PHYON_W785_') or table.name in result.tables:
                raise RuntimeError('Unexpected table: ' + table.name)
            table.to_metadata(result)
    if len(result.tables) != 18:
        raise RuntimeError('Expected exactly 18 W785 tables')
    return result


def norm(value):
    return str(value).strip().upper()


def signature(columns):
    return tuple(norm(c) for c in columns)


def type_signature(compiled):
    # Only normalize known equivalent Firebird spellings. Keep length, subtype,
    # timezone and other modifiers significant; accept explicit UTF8 for VARCHAR.
    value = re.sub(r'\s+', ' ', compiled.strip().upper())
    match = re.fullmatch(r'VARCHAR\s*\(\s*(\d+)\s*\)(?: CHARACTER SET UTF8)?', value)
    if match:
        return ('VARCHAR', int(match.group(1)))
    # Segment size is a storage hint, not a binary/text subtype or length.
    match = re.fullmatch(r'BLOB(?: SUB_TYPE (?:0|BINARY))?(?: SEGMENT SIZE [1-9]\d*)?', value)
    if match:
        return ('BLOB', 'BINARY')
    if value in ('TIMESTAMP', 'TIMESTAMP WITHOUT TIME ZONE'):
        return ('TIMESTAMP', 'WITHOUT TIME ZONE')
    return (value,)


def verify_table(inspector, table):
    # Use reflected names for catalog access; compare identifiers case-insensitively.
    actual = {norm(c['name']): c for c in inspector.get_columns(table.name)}
    expected = {norm(c.name): c for c in table.columns}
    if set(actual) != set(expected):
        raise RuntimeError(table.name + ': column set mismatch')
    for name, col in expected.items():
        got = actual[name]
        if bool(got['nullable']) != bool(col.nullable):
            raise RuntimeError(table.name + '.' + name + ': nullable mismatch')
        # Firebird dialect may reflect BLOB/TIMESTAMP using dialect-specific types.
        want = col.type.compile(dialect=inspector.bind.dialect).upper()
        have = got['type'].compile(dialect=inspector.bind.dialect).upper()
        if type_signature(want) != type_signature(have):
            raise RuntimeError(table.name + '.' + name + ': type mismatch: ' + want + ' / ' + have)
    pk = inspector.get_pk_constraint(table.name)
    if signature(pk.get('constrained_columns') or []) != signature(c.name for c in table.primary_key.columns):
        raise RuntimeError(table.name + ': primary key mismatch')
    uniques = {signature(u['column_names']) for u in inspector.get_unique_constraints(table.name)}
    indexes = inspector.get_indexes(table.name)
    uniques.update(signature(i['column_names']) for i in indexes if i.get('unique'))
    from sqlalchemy import UniqueConstraint
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint) and signature(c.name for c in constraint.columns) not in uniques:
            raise RuntimeError(table.name + ': missing unique constraint')
    index_columns = {signature(i['column_names']) for i in indexes}
    for idx in table.indexes:
        if signature(c.name for c in idx.columns) not in index_columns:
            raise RuntimeError(table.name + ': missing index')


def probe_values(table, ids):
    values = {}
    for col in table.columns:
        name = col.name
        if name in ids:
            value = ids[name]
        elif isinstance(col.type, LargeBinary):
            # Includes zero bytes and invalid UTF-8; large enough to exercise BLOB materialization.
            value = bytes(range(256)) * 1024
        elif isinstance(col.type, DateTime):
            value = datetime(2026, 1, 2, 3, 4, 5)
        elif isinstance(col.type, String):
            length = col.type.length
            value = ('驗證資料' if length >= 4 else '1')[:length]
        else:
            raise RuntimeError('Unexpected probe type: ' + table.name + '.' + name)
        values[name] = value
    if table.name == 'PHYON_W785_CALIBRATION':
        values['METHOD_CODE'] = 'W785'
        values['STATUS'] = 'IMPORTED_UNVERIFIED'
    elif table.name == 'PHYON_W785_SAMPLE_BATCH':
        values['METHOD_CODE'] = 'W785'
        values['STATUS'] = 'RAW_CAPTURE_UNVERIFIED'
    elif table.name == 'PHYON_W785_SAMPLE_CALC_SNAPSHOT':
        values['STATUS'] = 'SAMPLE_CALCULATED_UNAPPROVED'
    elif table.name == 'PHYON_W785_CALC_SNAPSHOT':
        values['STATUS'] = 'CALCULATED_UNAPPROVED'
    return values


def probe(engine, session_factory, schema, use_firebird=True):
    from services.w785_transaction import lock_write
    ids = {name: str(uuid.uuid4()) for name in ('CALIBRATION_ID', 'BATCH_ID', 'FILE_ID', 'SNAPSHOT_ID', 'RESULT_ID', 'REVISION_ID', 'EVENT_ID')}
    ids.update(CALIBRATION_SNAPSHOT_ID=ids['SNAPSHOT_ID'], MS_FILE_ID=ids['FILE_ID'],
               INSTRUMENT_ID='P2-PROBE-' + str(uuid.uuid4()),
               CREATED_BY='P2-PROBE', ACTOR='P2-PROBE', ACTOR_ID='P2-PROBE',
               ACQUISITION_MODE='SCAN', CALIBRATION_DATE='2026-01-02', PREVIOUS_ID='')
    fixtures = [(table, probe_values(table, ids)) for table in schema.sorted_tables]
    db = session_factory()
    try:
        db.begin()
        for table, values in fixtures:
            db.execute(table.insert().values(**values))
            keys = [col == values[col.name] for col in table.primary_key.columns]
            row = db.execute(select(table).where(*keys)).mappings().one()
            for col in table.columns:
                got = row[col.name]
                if isinstance(col.type, LargeBinary):
                    got = bytes(got)
                if got != values[col.name]:
                    raise RuntimeError('Roundtrip mismatch: ' + table.name + '.' + col.name)
            print('ROUNDTRIP:', table.name)
        if use_firebird:
            # Same parent lock used by the web services. The synthetic row is not committed.
            lock_write(db, calibration_id=ids['CALIBRATION_ID'], batch_id=ids['BATCH_ID'], result_id=ids['RESULT_ID'], actor='P2-PROBE')
            table = schema.tables['PHYON_W785_CALIBRATION']
            status = db.execute(select(table.c.STATUS).where(table.c.CALIBRATION_ID==ids['CALIBRATION_ID'])).scalar_one()
            if status != 'IMPORTED_UNVERIFIED':
                raise RuntimeError('Parent lock changed status')
            print('PARENT LOCK AND UPDATE ROWCOUNT: OK')
        else:
            # SQLite unit-test path only: do not BEGIN IMMEDIATE after inserts.
            pass
    finally:
        db.rollback()
        db.close()
    with engine.connect() as conn:
        for table, values in fixtures:
            keys = [col == values[col.name] for col in table.primary_key.columns]
            if conn.execute(select(*table.primary_key.columns).where(*keys)).first() is not None:
                raise RuntimeError('Unexpected persistent probe row: ' + table.name)
    print('ROLLBACK VERIFIED: 18 probe rows absent')


def run(rollback_test=False):
    from database import DATABASE_TYPE, engine, SessionLocal
    from services.w785_transaction import database_kind
    if str(DATABASE_TYPE).strip().lower() != 'firebird' or database_kind(engine) != 'firebird':
        raise RuntimeError('STOP: Firebird only')
    try:
        schema = metadata()
        with engine.connect() as conn:
            version = conn.execute(text("SELECT RDB$GET_CONTEXT('SYSTEM','ENGINE_VERSION') FROM RDB$DATABASE")).scalar()
            print('Firebird version:', version)
            if not str(version).startswith('5.'):
                raise RuntimeError('STOP: expected Firebird 5.x')
            inspector = inspect(conn)
            existing = {norm(n) for n in inspector.get_table_names()}
            for table in schema.sorted_tables:
                if norm(table.name) not in existing:
                    raise RuntimeError('Missing: ' + table.name)
                verify_table(inspector, table)
                print('VERIFIED:', table.name)
        print('SCHEMA VERIFIED: 18 / 18')
        if rollback_test:
            probe(engine, SessionLocal, schema)
        else:
            print('READ ONLY: no probe writes')
        print('SUCCESS: W785 Firebird runtime probe completed')
    finally:
        engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rollback-test', action='store_true', help='Run temporary inserts and parent lock; rollback, never commit')
    args = parser.parse_args()
    run(args.rollback_test)
