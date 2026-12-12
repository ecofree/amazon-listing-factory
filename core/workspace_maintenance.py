"""Explicit, offline maintenance of the original ledger and registered artifacts."""
from contextlib import ExitStack, closing
from pathlib import Path
import json, os, shutil, sqlite3
from .io import file_sha256, read_json, write_json
from .process_lock import process_file_lock
from .batch_ledger import BatchLedger, SCHEMA, request_operation


def _idle(db):
    settings=db.execute('SELECT * FROM batch WHERE id=1').fetchone()
    if not settings['paused'] or db.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():
        raise ValueError('Maintenance requires paused workspace and no running worker')
    if db.execute("SELECT 1 FROM decisions WHERE status='pending'").fetchone():
        raise ValueError('Reconcile pending human actions before snapshot')
    return settings


def pause_for_maintenance(ledger,*,decision_id,reason):
    """Explicit entry for schema 3 as well as 4; never a dispatch compatibility path."""
    with process_file_lock(ledger.path.with_suffix('.maintenance.lock')):
        with closing(sqlite3.connect(ledger.path)) as db,db:
            db.row_factory=sqlite3.Row;db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT schema FROM batch WHERE id=1').fetchone()[0] not in {3,SCHEMA}:
                raise ValueError('Unsupported maintenance schema')
            if db.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():
                raise ValueError('Stop the old service and settle its registered workers before maintenance')
            BatchLedger._decision(db,decision_id,'workspace','maintenance_pause',{'reason':reason})
            db.execute('UPDATE batch SET paused=1')
    return {'paused':True,'requests_sent':0}


def backup_workspace(ledger,destination,*,decision_id,reason):
    """Enumerate only the explicitly registered job roots, with every writer excluded."""
    if not decision_id or not reason:raise ValueError('Maintenance decision and reason required')
    destination=Path(destination).resolve()
    if destination.exists():raise FileExistsError('Never overwrite an existing snapshot')
    with process_file_lock(ledger.path.with_suffix('.maintenance.lock')), ExitStack() as locks:
        db=locks.enter_context(closing(sqlite3.connect(ledger.path)));db.row_factory=sqlite3.Row
        settings=_idle(db);jobs=db.execute('SELECT id,path FROM jobs').fetchall();missing={}
        from .status import job_run_lock
        for row in jobs:
            if destination.is_relative_to(Path(row['path']).resolve()):raise ValueError('Snapshot cannot be inside an enrolled job')
            root=Path(row['path'])
            if not root.exists():
                missing[row['id']]=row['path'];continue
            if not root.is_dir() or root.is_symlink():raise ValueError('Registered root is not an ordinary directory')
            locks.enter_context(job_run_lock(row['path']))
        destination.mkdir(parents=True)
        with closing(sqlite3.connect(destination/'ledger.sqlite')) as target:db.backup(target)
        with (destination/'ledger.sqlite').open('r+b') as handle:os.fsync(handle.fileno())
        files={};roots={r['id']:r['path'] for r in jobs}
        for row in jobs:
            if row['id'] in missing:continue
            root=Path(row['path']).resolve()
            if not root.is_dir():raise ValueError('Registered root is missing; snapshot incomplete')
            for source in root.rglob('*'):
                if source.is_symlink():raise ValueError('Symlink is outside the snapshot identity contract')
                if not source.is_file() or source.name.endswith('.lock') or source.name.startswith('.') and source.name.endswith('.tmp'):continue
                relative=Path('orders')/row['id']/source.relative_to(root)
                target=destination/relative;target.parent.mkdir(parents=True,exist_ok=True)
                before=file_sha256(source);shutil.copyfile(source,target)
                with target.open('r+b') as handle:os.fsync(handle.fileno())
                if file_sha256(target)!=before or file_sha256(source)!=before:raise ValueError('Snapshot source changed')
                files[relative.as_posix()]=before
        files['ledger.sqlite']=file_sha256(destination/'ledger.sqlite')
        if any(Path(path).exists() for path in missing.values()):raise ValueError('Missing root appeared during snapshot; repeat maintenance')
        record={'schema':'workspace-consistent-snapshot-v2','ledger':str(ledger.path),'ledger_schema':settings['schema'],
                'decision_id':decision_id,'reason':reason,'roots':roots,'files':files,'committed':True,
                'complete':not missing,'missing_roots':missing}
        write_json(destination/'commit.json',record)
        return verify_backup(destination)


def verify_backup(directory):
    root=Path(directory).resolve();record=read_json(root/'commit.json')
    if record.get('schema')!='workspace-consistent-snapshot-v2' or record.get('committed') is not True:
        raise ValueError('Uncommitted snapshot')
    missing=record.get('missing_roots')
    if not isinstance(missing,dict) or record.get('complete') is not (not missing):raise ValueError('Invalid snapshot completeness')
    if any(record['roots'].get(key)!=path or (root/'orders'/key).exists() for key,path in missing.items()):
        raise ValueError('Snapshot absence evidence changed')
    for name,digest in record['files'].items():
        path=(root/name).resolve()
        if not path.is_relative_to(root) or not path.is_file() or file_sha256(path)!=digest:
            raise ValueError('Snapshot member missing/changed: '+name)
    with closing(sqlite3.connect(root/'ledger.sqlite')) as db:
        if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Snapshot ledger integrity failed')
        if dict(db.execute('SELECT id,path FROM jobs'))!=record['roots']:raise ValueError('Snapshot roots differ from original ledger')
    return record


def restore_isolated(snapshot,destination):
    """Materialize an inactive disaster-recovery rehearsal, retaining all logical identities."""
    snapshot=Path(snapshot).resolve();record=verify_backup(snapshot);destination=Path(destination).resolve()
    if destination.exists():raise FileExistsError('Recovery never overwrites the original workspace')
    shutil.copytree(snapshot,destination)
    with closing(sqlite3.connect(destination/'ledger.sqlite')) as db, db:
        db.row_factory=sqlite3.Row
        # Paths alone are relocated. Orders, admissions, decisions, policy and unknowns remain unchanged.
        for key,old in record['roots'].items():
            new=destination/'orders'/key
            db.execute('UPDATE jobs SET path=? WHERE id=?',(str(new),key))
            for row in db.execute('SELECT id,receipt FROM admissions WHERE job=?',(key,)).fetchall():
                path=Path(row['receipt']).resolve()
                if path.is_relative_to(Path(old).resolve()):
                    db.execute('UPDATE admissions SET receipt=? WHERE id=?',(str(new/path.relative_to(Path(old).resolve())),row['id']))
        db.execute('UPDATE batch SET paused=1')
    # The relocated database has a new hash. Keep the immutable source record separately;
    # do not falsely advertise its original commit marker as valid for a changed database.
    (destination/'commit.json').rename(destination/'source_commit.json')
    write_json(destination/'recovery.json',{'status':'isolated_inactive','source_commit_sha256':file_sha256(snapshot/'commit.json'),
               'restored_ledger_sha256':file_sha256(destination/'ledger.sqlite'),
               'identity_preserved':True,'original_ledger_untouched':True,'missing_roots':record['missing_roots']})
    return {'status':'isolated_inactive','path':str(destination),'requests_sent':0,'complete':record['complete'],
            'missing_roots':record['missing_roots']}


def migrate_ledger(ledger,*,snapshot,decision_id,reason):
    """Explicit schema 3 -> 4 maintenance; never invoked by worker startup."""
    record=verify_backup(snapshot)
    if not decision_id or not reason or Path(record['ledger'])!=ledger.path:raise ValueError('Snapshot/decision must bind the original ledger')
    with process_file_lock(ledger.path.with_suffix('.maintenance.lock')):
        with closing(sqlite3.connect(ledger.path)) as db, db:
            db.row_factory=sqlite3.Row;db.execute('BEGIN IMMEDIATE');settings=_idle(db)
            if settings['schema']!=3 or SCHEMA!=4:raise ValueError('Only explicit schema 3 to 4 conversion is supported')
            with closing(sqlite3.connect(Path(snapshot)/'ledger.sqlite')) as original:
                names="SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                tables={r[0] for r in db.execute(names)}
                if tables!={r[0] for r in original.execute(names)}:raise ValueError('Original ledger tables changed since snapshot')
                for table in sorted(tables):
                    query='SELECT * FROM "'+table.replace('"','""')+'" ORDER BY rowid'
                    if [tuple(r) for r in db.execute(query)]!=original.execute(query).fetchall():
                        raise ValueError('Original ledger changed since snapshot')
            db.execute('ALTER TABLE admissions ADD COLUMN operation TEXT')
            db.execute('ALTER TABLE alerts ADD COLUMN delivery TEXT')
            db.execute('ALTER TABLE jobs ADD COLUMN execution_seconds REAL NOT NULL DEFAULT 0')
            db.execute('ALTER TABLE jobs ADD COLUMN execution_end REAL')
            unresolved=[]
            for row in db.execute('SELECT * FROM admissions').fetchall():
                try:binding=request_operation(row['receipt'],row['id'],read_json(row['receipt']))
                except (ValueError,OSError,KeyError,TypeError):unresolved.append(row['id']);continue
                db.execute('UPDATE admissions SET operation=? WHERE id=?',(json.dumps(binding),row['id']))
            db.execute('UPDATE batch SET schema=?',(SCHEMA,))
            BatchLedger._decision(db,decision_id,'workspace','schema_maintenance',{'reason':reason,'snapshot':file_sha256(Path(snapshot)/'commit.json')})
            for key in record['missing_roots']:
                db.execute("UPDATE jobs SET state='exception',reason='Original job directory missing; recover original evidence' WHERE id=? AND state NOT IN ('completed','cancelled','superseded')",(key,))
                BatchLedger._alert(db,key,'original_artifacts_missing','Original directory was already absent at maintenance; no artifacts recreated')
            if unresolved:BatchLedger._alert(db,'workspace','admission_binding_unresolved',f'{len(unresolved)} prior admissions need original evidence; affected order/service remains fenced')
        return {'schema':SCHEMA,'unresolved_admissions':unresolved,'missing_roots':record['missing_roots'],'paused':True,'requests_sent':0}


def recover_service_sidecar(ledger,admission_id,*,reason):
    """Restore only the original metadata from its admission; status starts unknown."""
    if not reason.strip():raise ValueError('Recovery evidence/reason required')
    with ledger.transaction() as db:
        _idle(db)
        row=db.execute('SELECT * FROM admissions WHERE id=?',(admission_id,)).fetchone()
        if not row or not row['operation']:raise ValueError('Admission has no recoverable binding')
        binding=json.loads(row['operation'])
        if binding['kind']!='service-response-v1':raise ValueError('Use the original authority for this receipt kind')
        path=Path(row['receipt'])
        if path.exists():raise ValueError('Existing receipt must be reconciled, never overwritten')
        body=path.with_suffix('.response')
        if not body.is_file():raise ValueError('No saved original response; retain unknown without spending')
        recovered={**binding['receipt_snapshot'],'status':'unknown','submission_stage':'submission_call_started',
                   'request_registered':True,'sidecar_recovery_reason':reason}
        write_json(path,recovered)
    from .service_response import resolve_service_response
    return resolve_service_response(path,action='recover_saved_response',reason=reason)
