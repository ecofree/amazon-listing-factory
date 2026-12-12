"""One workspace transaction domain for orders, leases, decisions and spending.
Stage/receipt authorities remain external; this ledger never declares remote success.
"""
from __future__ import annotations
from contextlib import contextmanager, nullcontext
import hashlib, json, os, sqlite3, time, uuid
from pathlib import Path
from contextvars import ContextVar
from .job import listing_identity_fields

_ACTION_AUTHORITY=ContextVar('ledger_action_authority',default=None)
_LEDGER_TRANSACTION=ContextVar('ledger_transaction',default=None)
IMAGE_TEST = 'image_test'
LISTING_TASKS = frozenset({'selected_production', 'family_production'})
BATCH_TASKS = LISTING_TASKS | {IMAGE_TEST}
IMAGE_TEST_STAGES = ('fetch', 'download', 'classify', 'brief', 'generate')


@contextmanager
def action_authority(ledger,decision_id):
    token=_ACTION_AUTHORITY.set((str(ledger.path),decision_id))
    try:yield
    finally:_ACTION_AUTHORITY.reset(token)


@contextmanager
def activation_guard(target, *, activation=True):
    """Exclude maintenance from commits; only activation requires a current lease."""
    from .paths import FACTORY_ROOT
    configured=FACTORY_ROOT/'configs/production_workspace.json'
    path=os.environ.get('FACTORY_BATCH_DB')
    if not path and configured.is_file():path=str(workspace_ledger_path())
    if not path or not Path(path).is_file():
        yield;return  # Unenrolled isolated artifacts carry no production permission.
    ledger=BatchLedger(path);target=Path(target).resolve()
    parents=[str(p) for p in target.parents]
    if not activation:
        current=_LEDGER_TRANSACTION.get()
        if current==str(ledger.path):
            yield;return  # The original transaction already excludes maintenance.
        from contextlib import closing
        try:
            with closing(sqlite3.connect(ledger.path.as_uri()+'?mode=ro',uri=True)) as db:
                enrolled=db.execute('SELECT 1 FROM jobs WHERE path COLLATE NOCASE IN ('+','.join('?' for _ in parents)+')',parents).fetchone()
        except sqlite3.Error:enrolled=True  # Retain raw evidence even if ledger metadata needs repair.
        if enrolled:
            from .process_lock import process_file_lock
            with process_file_lock(ledger.path.with_suffix('.maintenance.lock')):yield
        else:yield
        return
    with ledger.transaction() as db:
        row=db.execute('SELECT * FROM jobs WHERE path COLLATE NOCASE IN ('+','.join('?' for _ in parents)+')',parents).fetchone()
        if not row and any(target.is_relative_to(FACTORY_ROOT/name) for name in ('Fianl_pics','Final_templates')):
            row=db.execute('SELECT * FROM jobs WHERE id=?',(os.environ.get('FACTORY_BATCH_JOB'),)).fetchone()
            if not row:raise AdmissionDenied('Delivery export requires its enrolled order identity')
        if not row:
            yield;return
        ledger.require_workspace()
        if row['state']=='superseded':raise AdmissionDenied('Superseded production evidence is archived')
        human=_ACTION_AUTHORITY.get()
        if human and human[0]==str(ledger.path):
            action=db.execute('SELECT * FROM decisions WHERE id=? AND job=?',(human[1],row['id'])).fetchone()
            if not action or action['kind']!='console_action' or action['status']!='pending':
                raise AdmissionDenied('Current action journal does not authorize this activation')
        elif row['state']!='initializing':
            current=ledger._leased_job(db,os.environ.get('FACTORY_BATCH_JOB'),os.environ.get('FACTORY_BATCH_LEASE'),time.time())
            import psutil
            process=psutil.Process()
            owned=process.pid==current['pid'] and process.create_time()==current['process_start']
            # The registered worker needs no ancestry walk. For its local child,
            # stop at that exact parent instead of enumerating the whole OS tree.
            while not owned and current['pid'] is not None:
                process=process.parent()
                if process is None:break
                owned=process.pid==current['pid'] and process.create_time()==current['process_start']
            if current['id']!=row['id'] or not owned:
                raise AdmissionDenied('Activation requires the registered worker or its live owned child, not environment variables alone')
        yield

SCHEMA = 4
REVIEW_PREFIX = 'job-evidence-v5:'

class AdmissionDenied(RuntimeError):
    """No permission to submit; this exception alone never proves an earlier POST unsent."""
    def __init__(self,message,reason_code='admission_denied'):
        super().__init__(message)
        self.reason_code=reason_code



def identity(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def workspace_config():
    from .paths import FACTORY_ROOT
    from .io import read_json
    value=read_json(FACTORY_ROOT/'configs/production_workspace.json')
    if value.get('schema')!='listing-workspace-v1' or value.get('ledger')!='runtime/production.sqlite':
        raise AdmissionDenied('Invalid fixed workspace configuration')
    return value


def initialize_fresh_workspace(*,decision_id,reason,fresh=False):
    """Configure a genuinely new installation; never activate spending or erase history."""
    from .paths import FACTORY_ROOT
    from .io import read_json,write_json
    from .process_lock import process_file_lock
    if fresh is not True or not isinstance(decision_id,str) or not decision_id.strip() or not isinstance(reason,str) or not reason.strip():
        raise ValueError('Explicit fresh-installation declaration, decision ID and reason required')
    root=FACTORY_ROOT.resolve();config_path=root/'configs/production_workspace.json'
    intent=root/'configs/workspace_setup'/identity(decision_id)/'intent.json'
    request={'decision_id':decision_id,'reason':reason,'declaration':'new_installation_no_prior_work'}
    with process_file_lock(root/'configs/.workspace-setup.lock'):
        if intent.is_file():
            record=read_json(intent)
            if record.get('request')!=request:raise ValueError('Workspace setup decision ID reused')
        else:
            if config_path.exists() or (root/'runtime/production.sqlite').exists():
                raise ValueError('Existing financial configuration/ledger is protected; no fresh reset')
            for name in ('jobs','runtime','Fianl_pics','Final_templates'):
                anchor=root/name
                if anchor.exists() and any(p.name!='.gitkeep' for p in anchor.iterdir()):
                    raise ValueError('Existing history anchor prevents a fresh declaration: '+name)
            config={'schema':'listing-workspace-v1','ledger':'runtime/production.sqlite',
                'installation':request}
            record={'schema':'workspace-bootstrap-v1','status':'prepared','request':request,'configuration':config}
            write_json(intent,record)
        expected=record['configuration']
        if not config_path.exists() and (root/'runtime/production.sqlite').exists():
            raise ValueError('A ledger appeared before configuration commit; preserve it for reconciliation')
        if config_path.exists():
            if read_json(config_path)!=expected:raise ValueError('Workspace configuration has unrelated later writes')
        else:write_json(config_path,expected)
        if record['status']!='completed':write_json(intent,{**record,'status':'completed'})
        return {'status':'configured_not_activated','ledger':str(root/'runtime/production.sqlite'),
                'requests_sent':0,'decision_id':decision_id}


def workspace_ledger_path():
    from .paths import FACTORY_ROOT
    return (FACTORY_ROOT/workspace_config()['ledger']).resolve()


def order_type(spec):
    purpose = spec.get('purpose', 'production')
    if purpose != 'production':
        return purpose if isinstance(purpose, str) else ''
    # Orders already on the ledger keep their original IDs and frozen child lists.
    if spec.get('production', True) is False:
        return 'legacy_image_test'
    return 'selected_production' if spec.get('child_ids') else 'family_production'


def order_stages(spec, *, resume_stages=None):
    from .production import ProductionPipelineError, _selected_stages

    stages = spec.get('stages') if resume_stages is None else resume_stages
    image_test = order_type(spec) == IMAGE_TEST
    if stages is None:
        return list(IMAGE_TEST_STAGES) if image_test else None
    if not isinstance(stages, list) or not stages or any(not isinstance(s, str) or not s.strip() for s in stages):
        raise ValueError('stages must be a nonempty list of canonical stage names')
    try:
        selected = _selected_stages(stages)
    except ProductionPipelineError as exc:
        raise ValueError(str(exc)) from exc
    if image_test and any(stage not in IMAGE_TEST_STAGES for stage in selected):
        raise ValueError('图片测试只运行 fetch、download、classify、brief、generate')
    return selected


def order_identity(spec):
    purpose = order_type(spec)
    listing = listing_identity_fields(spec)
    if purpose in LISTING_TASKS:
        if spec.get('image_roles'):listing['image_roles']=sorted(spec['image_roles'])
        if spec.get('reproduce_from'):
            listing['reproduce_from'] = spec['reproduce_from']
        return identity({'purpose': 'listing', **listing})
    if purpose == IMAGE_TEST:
        return identity({'purpose': purpose, 'seed_asin': listing['seed_asin'], 'marketplace': listing['marketplace'],
                         'children': sorted(spec['child_ids']),
                         **({'freeze_id':spec['freeze_id']} if spec.get('freeze_id') else {}),
                         **({'image_roles':sorted(spec['image_roles'])} if spec.get('image_roles') else {})})
    return identity({'purpose': purpose, 'diagnostic_id': spec.get('diagnostic_id') or spec.get('seed_asin')})


def execution_policy(policy):
    """Only dispatch settings and optional accounting metadata belong to a workspace."""
    if not isinstance(policy,dict):raise ValueError('Expected a workspace policy object')
    return {k:policy[k] for k in ('workers','job_timeout_seconds','max_attempts','unknown_sla_seconds',
            'recovery_authorization','currency','request_upper_bounds','fee_mode','price_evidence') if k in policy}


def _validate_policy(policy):
    recovery=policy.get('recovery_authorization')
    if recovery:
        if (not isinstance(recovery,dict) or not recovery.get('id') or
                not isinstance(recovery.get('jobs'),list) or not recovery['jobs'] or
                any(not isinstance(key,str) or not key for key in recovery['jobs']) or
                type(recovery.get('max_actions_per_order')) is not int or not 1<=recovery['max_actions_per_order']<=100 or
                type(recovery.get('backoff_seconds')) is not int or not 5<=recovery['backoff_seconds']<=3600 or
                type(recovery.get('expires_at')) not in (int,float) or
                recovery.get('duplicate_cost_risk_accepted') is not True):
            raise ValueError('Recovery authorization requires scoped orders, expiry, bounded attempts/backoff and accepted duplicate-cost risk')
    for key,default,minimum in (('workers',1,1),('job_timeout_seconds',7200,1),('max_attempts',1,1)):
        value=policy.get(key,default)
        if type(value) is not int or value<minimum:raise ValueError(key+' must be an explicit nonnegative/positive integer')
    for key,default,maximum in (('workers',1,8),('job_timeout_seconds',7200,7200),('max_attempts',1,5)):
        if policy.get(key,default)>maximum:raise ValueError(key+' exceeds its supported execution bound')


class BatchLedger:
    def __init__(self,path):self.path=Path(path).resolve()

    @contextmanager
    def transaction(self, *, initialize=False, _database=None):
        if _database is not None and not initialize:raise ValueError('Alternate database is only for unpublished schema construction')
        path=self.path if _database is None else Path(_database)
        if not path.is_file():raise FileNotFoundError(f'No initialized workspace ledger: {path}')
        from .process_lock import process_file_lock
        with process_file_lock(self.path.with_suffix('.maintenance.lock')):
            db=sqlite3.connect(path,timeout=10,isolation_level=None);db.row_factory=sqlite3.Row
            token=_LEDGER_TRANSACTION.set(str(self.path))
            try:
                db.execute('PRAGMA foreign_keys=ON');db.execute('BEGIN IMMEDIATE')
                if not initialize:
                    row=db.execute('SELECT schema FROM batch WHERE id=1').fetchone()
                    if not row or row[0]!=SCHEMA:raise ValueError('Retired ledger schema; explicit backed-up maintenance required, never migrate in dispatch')
                yield db;db.commit()
            except BaseException:db.rollback();raise
            finally:_LEDGER_TRANSACTION.reset(token);db.close()

    def create(self, *, policy, source_revision):
        policy=execution_policy(policy)
        _validate_policy(policy)
        import tempfile
        if self.path.exists():raise FileExistsError('Existing ledger cannot be reinitialized: '+str(self.path))
        self.path.parent.mkdir(parents=True,exist_ok=True)
        fd,name=tempfile.mkstemp(prefix='.'+self.path.name+'.initialize-',suffix='.sqlite',dir=self.path.parent);os.close(fd)
        temporary=Path(name)
        try:
            with self.transaction(initialize=True,_database=temporary) as db:self._create_schema(db,policy,source_revision)
            from .io import install_file_exclusively
            install_file_exclusively(temporary, self.path)
        finally:temporary.unlink(missing_ok=True)

    @staticmethod
    def _create_schema(db,policy,source_revision):
            db.execute('CREATE TABLE batch(id INTEGER PRIMARY KEY CHECK(id=1),schema INTEGER,policy TEXT,source_revision TEXT,paused INTEGER,cutover TEXT,heartbeat REAL,dispatcher TEXT)')
            db.execute('CREATE TABLE jobs(id TEXT PRIMARY KEY,spec TEXT NOT NULL,path TEXT UNIQUE NOT NULL,state TEXT NOT NULL,attempt INTEGER NOT NULL DEFAULT 0,automatic_retries INTEGER NOT NULL DEFAULT 0,elapsed REAL NOT NULL DEFAULT 0,started REAL,due REAL NOT NULL DEFAULT 0,lease TEXT,lease_until REAL,pid INTEGER,process_start REAL,reason TEXT,review_revision TEXT,package TEXT,resume_stages TEXT,execution_seconds REAL NOT NULL DEFAULT 0,execution_end REAL)')
            db.execute('CREATE TABLE admissions(id TEXT PRIMARY KEY,job TEXT REFERENCES jobs(id),service TEXT NOT NULL,reserved INTEGER,created REAL NOT NULL,receipt TEXT NOT NULL,origin TEXT,operation TEXT)')
            db.execute('CREATE TABLE groups(name TEXT NOT NULL,job TEXT NOT NULL REFERENCES jobs(id),PRIMARY KEY(name,job))')
            db.execute('CREATE TABLE claims(kind TEXT,tenant TEXT,market TEXT,code TEXT,intent TEXT,owner TEXT NOT NULL,PRIMARY KEY(kind,tenant,market,code,intent))')
            db.execute("CREATE TABLE decisions(id TEXT PRIMARY KEY,job TEXT,kind TEXT,request TEXT NOT NULL,created REAL NOT NULL,status TEXT NOT NULL DEFAULT 'completed',result TEXT)")
            db.execute('CREATE TABLE wakes(job TEXT,revision TEXT,created REAL NOT NULL,PRIMARY KEY(job,revision))')
            db.execute('CREATE TABLE prior_orders(ref TEXT PRIMARY KEY,seller TEXT NOT NULL,spec TEXT NOT NULL,path TEXT NOT NULL,adopted TEXT)')
            db.execute('CREATE TABLE alerts(id TEXT PRIMARY KEY,job TEXT,code TEXT,message TEXT,created REAL,ack TEXT,delivery TEXT)')
            db.execute('INSERT INTO batch VALUES(1,?,?,?,?,NULL,NULL,NULL)',(SCHEMA,json.dumps(policy),source_revision,0))

    def settings(self):
        with self.transaction() as db:
            row=dict(db.execute('SELECT * FROM batch WHERE id=1').fetchone());row['policy']=json.loads(row['policy']);return row

    def require_workspace(self):
        if self.path!=workspace_ledger_path():raise AdmissionDenied('Independent batch files cannot authorize spending; use the fixed workspace ledger')

    @staticmethod
    def _claim(db,kind,spec,code,key, *, enrolling=False):
        fields=listing_identity_fields(spec)
        code_value=str(code).strip().upper() if kind=='asin' else str(code)
        params=(kind,fields['seller_id'],fields['marketplace'],code_value,'' if kind=='sku' else fields['listing_intent'])
        matches = ("kind=? AND trim(tenant)=? AND upper(trim(market))=? "
                   "AND (CASE WHEN kind='asin' THEN upper(trim(code)) ELSE code END)=? AND trim(intent)=?")
        owners = {}
        prior_claims = db.execute('SELECT DISTINCT owner,spec,state,package FROM claims LEFT JOIN jobs ON jobs.id=claims.owner WHERE '+matches, params).fetchall()
        for prior in prior_claims:
            prior_spec = json.loads(prior['spec']) if prior['spec'] else None
            if (prior_spec and order_type(prior_spec) == 'legacy_image_test' and prior_spec.get('upload') is False
                    and prior['state'] != 'running' and not prior['package']):
                # Older image trials reserved the seed ASIN without any public listing.
                db.execute('DELETE FROM claims WHERE '+matches+' AND owner=?', (*params, prior['owner']))
            else:
                owners[prior['owner']] = prior_spec
        if owners and set(owners) != {key}:
            # A single original order keeps its immutable ID, receipts and directory.
            if enrolling and len(owners)==1:
                owner, prior = next(iter(owners.items()))
                if (prior and order_type(prior) in LISTING_TASKS
                        and listing_identity_fields(prior) == listing_identity_fields(spec)):
                    return owner
            raise ValueError(f'{kind} already belongs to another order or unreconciled prior work: {code}')
        if owners:return key
        db.execute('INSERT OR IGNORE INTO claims VALUES(?,?,?,?,?,?)',(*params,key))
        return key

    def enqueue(self,spec,job_path, *, group='default'):
        return self.enqueue_many([(spec,job_path)],group=group)[0]

    def _supersede_listing(self, db, spec, key):
        previous_key = spec['reproduce_from']
        previous = db.execute('SELECT spec,state,lease FROM jobs WHERE id=?', (previous_key,)).fetchone()
        if not previous or previous['state'] in {'initializing', 'running', 'superseded'} or previous['lease']:
            raise ValueError('重新生产需要尚未被替代且没有运行中派工的正式订单')
        old_spec = json.loads(previous['spec'])
        if order_type(old_spec) not in LISTING_TASKS or listing_identity_fields(old_spec) != listing_identity_fields(spec):
            raise ValueError('重新生产须使用原正式订单的商家、站点、来源 ASIN 和上架意图')
        if not db.execute('UPDATE claims SET owner=? WHERE owner=?', (key, previous_key)).rowcount:
            raise ValueError('原单已不持有上架登记，请使用当前正式订单')
        self._claim(db, 'asin', spec, listing_identity_fields(spec)['seed_asin'], key)
        db.execute("UPDATE jobs SET state='superseded',reason=? WHERE id=?", ('已另建正式生产任务 '+key, previous_key))

    def enqueue_many(self,entries, *, group='default',fresh_freeze=False):
        rows=[]
        with self.transaction() as db:
            if fresh_freeze:
                def members(spec):
                    return {str(c).strip().upper() for c in [spec.get('seed_asin'),*spec.get('child_ids',[])] if c}
                occupied={}
                for prior in db.execute('SELECT spec FROM jobs'):
                    old=json.loads(prior['spec'])
                    if order_type(old) in {IMAGE_TEST,'legacy_image_test'} and 'generate' in (old.get('stages') or ['generate']):
                        occupied.update(dict.fromkeys(members(old),'既有图片测试'))
                for index,(spec,_) in enumerate(entries,1):
                    selected=members(spec)
                    conflicts=sorted(selected & occupied.keys())
                    if conflicts:
                        raise ValueError(f'冻结清单第 {index} 行与{occupied[conflicts[0]]}重合：'+', '.join(conflicts))
                    occupied.update(dict.fromkeys(selected,f'本次第 {index} 行'))
            for spec,job_path in entries:
                spec=dict(spec)
                # Frozen older order inputs may include retired spending settings.
                spec.pop('max_paid_calls',None)
                spec.pop('budget_microunits',None)
                key=order_identity(spec)
                kind = order_type(spec)
                production = kind in LISTING_TASKS
                predecessor = spec.get('reproduce_from')
                if predecessor and not production:
                    raise ValueError('重新生产只适用于正式生产')
                if production and not predecessor:
                    key=self._claim(db,'asin',spec,listing_identity_fields(spec)['seed_asin'],key,enrolling=True)
                prior=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
                previous = json.loads(prior['spec']) if prior else None
                if predecessor and not prior:
                    self._supersede_listing(db, spec, key)
                def execution_spec(value):
                    value={k:v for k,v in value.items() if k not in {'max_paid_calls','budget_microunits'}}
                    if not production:
                        return value
                    return {**{k:v for k,v in value.items() if k not in {'purpose','production','limit','reproduce_from'}},
                            **listing_identity_fields(value), 'child_ids':value.get('child_ids') or [],
                            'upload':value.get('upload', True), 'stages':value.get('stages')}
                if prior:
                    if order_type(previous) != kind or (previous.get('child_ids') or []) != (spec.get('child_ids') or []):
                        raise ValueError('该来源已有正式订单，登记的任务类型和子体范围固定。原单号：'+key)
                    if execution_spec(previous) != execution_spec(spec):
                        raise ValueError('Order already exists with another execution revision; explicitly reconcile the original order')
                db.execute('INSERT OR IGNORE INTO jobs(id,spec,path,state,reason) VALUES(?,?,?,?,?)',
                    (key,json.dumps(spec,sort_keys=True),str(Path(job_path).resolve()),'initializing','Initialization needs reconciliation'))
                db.execute('INSERT OR IGNORE INTO groups VALUES(?,?)',(group,key))
                rows.append(dict(db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()))
        return rows

    def bind_listings(self,key,lease, *, asins,skus):
        with self.transaction() as db:
            row=self._leased_job(db,key,lease,time.time());spec=json.loads(row['spec'])
            if order_type(spec) not in LISTING_TASKS:
                raise AdmissionDenied('Only a production order can claim a listing')
            for kind,values in (('asin',asins),('sku',skus)):
                for value in set(values):
                    if not value:raise ValueError('Empty listing claim')
                    self._claim(db,kind,spec,value,key)

    def initialized(self,key):
        with self.transaction() as db:db.execute("UPDATE jobs SET state='queued',reason='' WHERE id=? AND state='initializing'",(key,))

    def claim(self, *, ttl,key=None,keys=(), first_pass=False):
        now=time.time()
        with self.transaction() as db:
            settings=db.execute('SELECT * FROM batch WHERE id=1').fetchone();policy=json.loads(settings['policy'])
            if settings['paused'] or db.execute("SELECT COUNT(*) FROM jobs WHERE state='running'").fetchone()[0]>=policy.get('workers',1):return None
            # Due time controls eligibility; admission order controls fairness.
            # Ordering by due first lets an endless stream of new (due=0) orders
            # starve an older retry as soon as that retry becomes eligible.
            rows=db.execute("SELECT * FROM jobs WHERE state IN ('queued','retry') AND due<=? ORDER BY rowid",(now,)).fetchall()
            for row in rows:
                if first_pass and (row['id'] not in keys or row['attempt']):continue
                spec=json.loads(row['spec'])
                kind=order_type(spec)
                if keys and row['id'] not in keys:continue
                if key is not None and row['id']!=key:continue
                if kind not in BATCH_TASKS and (key is None or kind not in {'provider_diagnostic','source_discovery'}):continue
                if kind in BATCH_TASKS:
                    from .production_batch import order_configuration_hold
                    if order_configuration_hold(spec,row['path']):continue
                if kind in LISTING_TASKS:
                    try:
                        # Earlier workspaces could assign case variants to two owners.
                        for claim in db.execute('SELECT kind,code FROM claims WHERE owner=?',(row['id'],)):
                            self._claim(db,claim['kind'],spec,claim['code'],row['id'])
                    except ValueError as exc:
                        db.execute("UPDATE jobs SET state='exception',reason=? WHERE id=?",(str(exc),row['id']))
                        self._alert(db,row['id'],'listing_identity_conflict',str(exc))
                        continue
                lease=uuid.uuid4().hex;seconds=min(ttl,policy.get('job_timeout_seconds',7200))
                db.execute("UPDATE jobs SET state='running',lease=?,lease_until=?,started=?,attempt=attempt+1,pid=NULL,process_start=NULL,execution_seconds=0,execution_end=NULL WHERE id=?",(lease,now+seconds,now,row['id']))
                return dict(db.execute('SELECT * FROM jobs WHERE id=?',(row['id'],)).fetchone())
        return None

    def attach_process(self,row,pid,process_start):
        with self.transaction() as db:
            current=self._leased_job(db,row['id'],row['lease'],time.time())
            if current['pid'] is not None and (current['pid'],current['process_start'])!=(pid,process_start):
                raise AdmissionDenied('Lease already registered to another process')
            db.execute('UPDATE jobs SET pid=?,process_start=? WHERE id=?',(pid,process_start,row['id']))

    def record_execution(self,row,seconds,*,finished=False):
        """Monotonic worker measurements, retained even after deadline expiry."""
        with self.transaction() as db:
            db.execute("UPDATE jobs SET execution_seconds=MAX(execution_seconds,?),execution_end=COALESCE(?,execution_end) WHERE id=? AND lease=? AND state='running'",
                       (max(0,seconds),time.time() if finished else None,row['id'],row['lease']))

    def complete(self,row, *, state,reason='',due=0,review_revision='',package='',count_retry=True,alert_subject=None):
        if state not in {'completed','draft_ready','delivered','exception','retry','cancelled','diagnosed'}:raise ValueError('Invalid terminal/wait state')
        with self.transaction() as db:
            current=db.execute('SELECT * FROM jobs WHERE id=?',(row['id'],)).fetchone()
            if not current or current['lease']!=row['lease'] or current['state']!='running':raise AdmissionDenied('Stale worker cannot settle another lease')
            elapsed=current['execution_seconds']
            if current['pid'] and current['execution_end'] is None:
                # The lease bounds the unobserved tail, not the dispatcher's offline interval.
                # Retain a conservative reservation until an operator reconciles the original run.
                elapsed=max(elapsed,max(0,current['lease_until']-current['started']))
                self._alert(db,row['id'],'execution_tail_unobserved','Worker ended without final duration; lease duration conservatively reserved, not offline wall time')
            policy=json.loads(db.execute('SELECT policy FROM batch WHERE id=1').fetchone()[0])
            if state=='retry' and count_retry and current['automatic_retries']>=policy.get('max_attempts',1)-1:state='exception'
            db.execute('UPDATE jobs SET state=?,reason=?,due=?,review_revision=?,package=?,elapsed=elapsed+?,automatic_retries=automatic_retries+?,lease=NULL,lease_until=NULL WHERE id=?',
                (state,reason[:2000],due,review_revision,package or current['package'] or '',elapsed,int(count_retry and state=='retry'),row['id']))
            if state=='exception':self._alert(db,row['id'],'order_exception',reason,subject=alert_subject)

    def requeue(self,key, *, review_revision,explicit=False,source_review=False):
        with self.transaction() as db:
            row=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
            if not row or not review_revision or row['review_revision']==review_revision:return False
            queued_revision=explicit and row['state']=='queued' and row['reason']=='Explicit single revision queued'
            reviewed_freeze = (source_review and explicit and row['state']=='completed'
                               and order_type(json.loads(row['spec']))==IMAGE_TEST)
            if not (queued_revision or reviewed_freeze) and row['state'] not in {'exception','draft_ready'}:return False
            # A changed fingerprint implementation is not new evidence or retry permission.
            if not explicit and not str(row['review_revision'] or '').startswith(REVIEW_PREFIX):
                if str(row['review_revision'] or '').startswith('job-evidence-') and review_revision.startswith(REVIEW_PREFIX):
                    db.execute('UPDATE jobs SET review_revision=? WHERE id=?',(review_revision,key))
                return False
            if not explicit and not review_revision.startswith(REVIEW_PREFIX):return False
            if db.execute('SELECT 1 FROM wakes WHERE job=? AND revision=?',(key,review_revision)).fetchone():return False
            db.execute('INSERT INTO wakes VALUES(?,?,?)',(key,review_revision,time.time()))
            if queued_revision:
                intent=db.execute("SELECT id,result FROM decisions WHERE job=? AND status='revision_queued' ORDER BY created LIMIT 1",(key,)).fetchone()
                if intent:db.execute('UPDATE decisions SET result=? WHERE id=?',(json.dumps({**json.loads(intent['result']),'continue_queued_order':True}),intent['id']))
            db.execute("UPDATE jobs SET state='queued',due=0,automatic_retries=0,reason='',review_revision=? WHERE id=?",(review_revision,key));return True

    @staticmethod
    def _decision(db,decision_id,key,kind,request):
        if not decision_id or not request.get('reason'):raise ValueError('Explicit decision ID and reason required')
        digest=identity(request);old=db.execute('SELECT * FROM decisions WHERE id=?',(decision_id,)).fetchone()
        if old:
            if (old['job'],old['kind'],old['request'])!=(key,kind,digest):raise ValueError('Decision ID conflicts with its original action')
            return False
        db.execute('INSERT INTO decisions(id,job,kind,request,created) VALUES(?,?,?,?,?)',(decision_id,key,kind,digest,time.time()));return True

    def revise_order(self,key, *, spec,expected_spec,decision_id,reason):
        purpose = spec.get('purpose')
        if isinstance(purpose, str) and purpose in BATCH_TASKS and {'production','upload','limit'} & spec.keys():
            raise ValueError('任务类型决定生产及发布范围，修订只接受该类型的现行字段')
        order_stages(spec)
        with self.transaction() as db:
            request={'spec':spec,'expected_spec':expected_spec,'reason':reason}
            if not self._decision(db,decision_id,key,'execution_revision',request):return
            row=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
            if not row or row['state'] in {'running','delivered','cancelled','superseded'} or identity(json.loads(row['spec']))!=expected_spec:raise ValueError('Stale or inactive order revision')
            original = json.loads(row['spec'])
            if (order_type(spec) not in BATCH_TASKS or order_type(spec) != order_type(original)
                    or (spec.get('child_ids') or []) != (original.get('child_ids') or [])):
                raise ValueError('原订单的任务类型和登记子体固定，执行修订只能调整原范围内的工作')
            if order_identity(spec)!=order_identity(original):
                raise ValueError('Execution revision cannot change business identity')
            db.execute('UPDATE decisions SET result=? WHERE id=?',(json.dumps({'previous_spec':original},sort_keys=True),decision_id))
            from .production_batch import order_configuration_hold
            if hold:=order_configuration_hold(spec,row['path']):raise ValueError(hold['reason'])
            marker='execution:'+decision_id
            db.execute('INSERT OR IGNORE INTO wakes VALUES(?,?,?)',(key,marker,time.time()))
            db.execute("UPDATE jobs SET spec=?,state='queued',automatic_retries=0,reason='Execution revision explicitly reconciled',review_revision=?,due=0 WHERE id=?",(json.dumps(spec,sort_keys=True),marker,key))

    def rebind_source(self, *, expected,revision,decision_id,reason):
        with self.transaction() as db:
            if not self._decision(db,decision_id,'workspace','source_revision',{'expected':expected,'revision':revision,'reason':reason}):return
            row=db.execute('SELECT * FROM batch WHERE id=1').fetchone()
            if not row['paused'] or row['source_revision']!=expected or db.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():raise ValueError('Pause and settle workers before explicit source revision')
            # Retire pre-change holds and wake only work that waited exclusively for a quota.
            db.execute('DROP TABLE IF EXISTS completion_holds')
            db.execute("""UPDATE jobs SET spec=json_remove(spec,'$.max_paid_calls','$.budget_microunits')
                          WHERE state IN ('queued','retry','waiting_budget','draft_ready','exception')
                          AND (json_type(spec,'$.max_paid_calls') IS NOT NULL OR json_type(spec,'$.budget_microunits') IS NOT NULL)""")
            db.execute("""UPDATE jobs SET state='queued',due=0,review_revision='',reason=''
                          WHERE state='waiting_budget' OR (state='exception' AND reason='Cumulative order time exhausted')""")
            db.execute('UPDATE batch SET source_revision=?,policy=? WHERE id=1',(revision,json.dumps(execution_policy(json.loads(row['policy'])))))

    def configure_dispatch(self,changes,*,expected_revision,decision_id,reason):
        allowed={'workers','job_timeout_seconds','max_attempts','unknown_sla_seconds','recovery_authorization'}
        if not isinstance(changes,dict) or not changes or set(changes)-allowed:
            raise ValueError('Provide supported worker or recovery settings')
        with self.transaction() as db:
            row=db.execute('SELECT * FROM batch WHERE id=1').fetchone()
            if not self._decision(db,decision_id,'workspace','dispatch_settings',{'changes':changes,'expected':expected_revision,'reason':reason}):return
            prior=json.loads(row['policy'])
            if identity(prior)!=expected_revision or not row['paused'] or db.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():
                raise ValueError('Dispatch configuration requires the current paused workspace')
            policy={**execution_policy(prior),**changes}
            _validate_policy(policy)
            db.execute('UPDATE batch SET policy=? WHERE id=1',(json.dumps(policy),))

    def pause(self,paused=True,*,source_revision=None):
        with self.transaction() as db:
            return bool(db.execute('UPDATE batch SET paused=? WHERE id=1 AND (? IS NULL OR source_revision=?)',
                                   (int(paused),source_revision,source_revision)).rowcount)

    def rows(self):
        with self.transaction() as db:return [dict(row) for row in db.execute('SELECT * FROM jobs ORDER BY id')]

    @staticmethod
    def _leased_job(db,key,lease,now):
        row=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
        if not row or row['state']!='running' or row['lease']!=lease or row['lease_until']<=now:raise AdmissionDenied('No current worker lease; no request sent')
        return row

    def worker(self,key,lease, *, job_path=None):
        with self.transaction() as db:
            row=self._leased_job(db,key,lease,time.time())
            if job_path is not None and Path(row['path']).resolve()!=Path(job_path).resolve():raise AdmissionDenied('Worker lease belongs to another job')
            return dict(row)

    def reserve(self, *, key,lease,service,request_id,receipt='',operation=None):
        from .process_lock import process_file_lock
        image_request = bool(service == 'image' and operation and operation.get('kind') == 'image-response-v1')
        lock = nullcontext()
        if image_request:
            image_root = (Path(self.worker(key, lease)['path']) / 'reports/image_responses').resolve()
            image_path = Path(receipt).resolve()
            if (image_path.parent.parent != image_root or image_path.suffix != '.json' or image_path.stem != request_id
                    or image_path.parent.name != operation['revision']):
                raise AdmissionDenied('Image admission must bind this job and physical attempt', 'receipt_invalid')
            lock = process_file_lock(image_root / '.receipt.lock')
        with lock, self.transaction() as db:
            now = time.time()
            settings=db.execute('SELECT * FROM batch WHERE id=1').fetchone();row=self._leased_job(db,key,lease,now)
            if settings['paused']:raise AdmissionDenied('Workspace paused; no paid request sent')
            transfer = None
            if operation:
                from .io import read_json
                from .service_response import ServiceOutcomeUnknown
                for previous in db.execute('SELECT * FROM admissions WHERE job=? AND service=?',(key,service)):
                    if not previous['operation']:
                        raise ServiceOutcomeUnknown('Prior admission lacks logical binding; explicit reconciliation required')
                    original=json.loads(previous['operation'])
                    if not any(a==b or (a.endswith(':plan') and b.startswith(a[:-4])) or
                               (b.endswith(':plan') and a.startswith(b[:-4]))
                               for a in original['owners'] for b in operation['owners']):continue
                    try:
                        saved=read_json(previous['receipt'])
                        bound=request_operation(previous['receipt'],previous['id'],saved)
                    except (OSError,ValueError,KeyError,TypeError) as exc:
                        raise ServiceOutcomeUnknown('Admitted operation receipt missing/corrupt; no replacement POST: '+previous['id']) from exc
                    if any(bound[k]!=original[k] for k in ('kind','owners','revision','attempt')):
                        raise ServiceOutcomeUnknown('Admitted operation binding changed; reconcile original receipt')
                    if original['kind']=='service-response-v1':
                        settled=saved['status'] in {'received','known_failure','retry_authorized'}
                        if service=='storage_get' and saved.get('operation')=='storage_get' and original['revision']==operation['revision']:
                            from .service_response import _alive
                            settled=settled or saved['status']=='unknown' or (saved['status']=='submitted' and not _alive(saved))
                    elif original['kind']=='image-response-v1':
                        unused = saved.get('unused_admission') == previous['id']
                        prior_lease = original.get('worker_lease')
                        retired = prior_lease != lease if prior_lease else previous['created'] < row['started']
                        fenced = saved['status'] == 'known_failure' and saved.get('known_not_executed')
                        if image_request and ((retired and saved['status'] == 'prepared') or fenced):
                            from .image_response import unused_admission_matches
                            prior_path = Path(previous['receipt'])
                            # The same image mutex fences an old sender before its POST.
                            if unused_admission_matches(prior_path, saved, original, previous['id'], Path(receipt), operation) and not transfer:
                                transfer = (previous['id'], prior_path, saved, original)
                                continue
                            if not fenced or unused or transfer:
                                raise ServiceOutcomeUnknown('Prior image admission requires its original inputs and unsent evidence')
                        from .image_response import image_receipt_status,confirmed_provider_failure
                        settled=bool(confirmed_provider_failure(Path(previous['receipt']),saved)) or image_receipt_status(saved) in {'finalized','known_failure','resend_authorized','superseded','rejected_content'} and not unused
                    else:
                        saved=saved['requests'][original['attempt']]
                        settled=saved['status'] in {'received','rejected','not_sent','retry_authorized','closed'}
                    if not settled:
                        raise ServiceOutcomeUnknown('Prior overlapping operation is unresolved; recover it before another POST')
                if image_request:
                    operation = {**operation, 'worker_lease': lease}
                if transfer:
                    from .io import write_json
                    admission, prior_path, saved, original = transfer
                    # Persist the no-send fence before rebinding the existing admission row. If
                    # SQL rolls back the same evidence can finish the transfer next time.
                    write_json(prior_path, {**saved, 'status':'known_failure', 'known_not_executed':True,
                                            'unused_admission':admission})
                    operation['unsubmitted_attempts'] = [*original.get('unsubmitted_attempts', []), str(prior_path)]
                    db.execute('UPDATE admissions SET receipt=?,operation=? WHERE id=? AND job=?',
                               (str(receipt), json.dumps(operation), admission, key))
                    return admission
            # A missing unit price makes the estimate unknown. Receipt identity still owns the POST.
            policy=json.loads(settings['policy'])
            prices=policy.get('request_upper_bounds')
            price=prices.get(service) if isinstance(prices,dict) and policy.get('currency') else None
            if type(price) is not int or price<0:price=None
            try:db.execute('INSERT INTO admissions VALUES(?,?,?,?,?,?,NULL,?)',
                           (request_id,key,service,price,now,receipt or request_id,json.dumps(operation) if operation else None))
            except sqlite3.IntegrityError as exc:raise AdmissionDenied('Request already reserved; recover its original receipt') from exc
    def cost(self):
        with self.transaction() as db:
            policy=json.loads(db.execute('SELECT policy FROM batch WHERE id=1').fetchone()[0])
            count,amount,unknown=db.execute('SELECT COUNT(*),COALESCE(SUM(reserved),0),SUM(reserved IS NULL) FROM admissions').fetchone()
            return {'admitted_requests':count,'reserved_microunits':amount,'unpriced_requests':unknown or 0,
                    'actual_cost':None,'settlement':'provider_invoice_not_reconciled',
                    'cost_basis':'estimate','currency':policy.get('currency')}

    @staticmethod
    def _alert(db,key,code,message,*,subject=None):
        message=str(message)[:2000]
        episode=[key,code,subject if subject is not None else message]
        db.execute('INSERT INTO alerts VALUES(?,?,?,?,?,NULL,NULL) ON CONFLICT(id) DO UPDATE SET message=excluded.message',
                   (identity(episode),key,code,message,time.time()))

    def begin_action(self,key,decision_id,request):
        if not decision_id or not request.get('reason'):raise ValueError('Decision ID and reason required')
        with self.transaction() as db:
            prior=db.execute('SELECT * FROM decisions WHERE id=?',(decision_id,)).fetchone()
            digest=identity(request)
            if prior:
                if prior['job']!=key or prior['request']!=digest or prior['kind']!='console_action':raise ValueError('Decision ID reused with another action')
                return json.loads(prior['result']) if prior['result'] else {'status':'pending_reconciliation','requests_sent':0}
            db.execute("INSERT INTO decisions(id,job,kind,request,created,status) VALUES(?,?,'console_action',?,?,'pending')",(decision_id,key,digest,time.time()))
        return None

    def finish_action(self,decision_id,result):
        with self.transaction() as db:
            db.execute("UPDATE decisions SET status='completed',result=? WHERE id=? AND status='pending'",(json.dumps(result),decision_id))

    def queue_revision(self,key,decision_id,intent,*,explicit=False,worker_lease=None):
        """One durable decision in the original action journal, consumed by its worker."""
        with self.transaction() as db:
            row=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
            authority=intent.get('authority');event=authority in {'receipt','ocr','planning_receipt'}
            states={'exception','draft_ready','queued','delivered'} if event else {'exception','draft_ready','queued'}
            if worker_lease is not None:
                self._leased_job(db,key,worker_lease,time.time())
                if authority!='ocr':raise ValueError('Only a settled source can register image work from its read worker')
                states.add('running')
            explicit_plan = authority == 'planning_receipt' and explicit
            if row and (not event or explicit_plan or authority=='ocr') and order_type(json.loads(row['spec']))==IMAGE_TEST:
                states.add('completed')
            if event:
                if authority!='receipt' and not explicit_plan and db.execute('SELECT paused FROM batch WHERE id=1').fetchone()[0]:
                    raise ValueError('Order paused; original receipt remains available')
                if not row or row['state'] not in states or authority=='receipt' and not row['package'] and not intent.get('receipt_evidence'):
                    if authority!='receipt':raise ValueError('Original order is busy; defer receipt reconciliation')
                    return False
                if not self._decision(db,decision_id,key,authority+'_arrival',intent):return False
            action=db.execute('SELECT * FROM decisions WHERE id=?',(decision_id,)).fetchone()
            if not row or row['state'] not in states or not action or action['job']!=key or (not event and action['status']!='pending'):
                raise ValueError('Revision requires an idle production order and its original pending decision')
            continue_order=row['state']=='queued' and row['reason']!='Explicit single revision queued'
            for previous in db.execute("SELECT id,status,result FROM decisions WHERE job=? AND status LIKE 'revision_%'",(key,)).fetchall():
                other=json.loads(previous['result'])
                outcome=previous['status'].removeprefix('revision_')
                if event and other.get('authority')==authority:
                    if authority=='planning_receipt' and other.get('request_id')!=intent['request_id']:continue
                    if authority=='ocr' and (other.get('source_index'),other.get('source_sha256'),other.get('action'))!=(
                            intent.get('source_index'),intent.get('source_sha256'),intent.get('action')):
                        continue  # Different originals can temporarily project to the same gallery slot.
                    if (other['child'],other['role'])==(intent['child'],intent['role']) and outcome not in {'completed','superseded'}:
                        continue_order=continue_order or other.get('continue_queued_order',False)
                        db.execute("UPDATE decisions SET status='revision_superseded',result=? WHERE id=?",
                                   (json.dumps({**other,'outcome':'superseded','successor':decision_id}),previous['id']))
                    continue
                same_slot=(other.get('authority','generation'),other['child'],other['role'])==(intent.get('authority','generation'),intent['child'],intent['role'])
                if (same_slot and outcome=='queued' and not other.get('execution_lease') and intent.get('original_candidate')
                        and intent.get('revision_mode')==other.get('revision_mode')=='full_redraw'
                        and intent.get('candidate_sha256')==other.get('candidate_sha256') and intent['task_fingerprint']!=other['task_fingerprint']):
                    continue_order=continue_order or other.get('continue_queued_order',False)
                    db.execute("UPDATE decisions SET status='revision_superseded',result=? WHERE id=?",
                               (json.dumps({**other,'outcome':'superseded','successor':decision_id}),previous['id']))
                    continue
                if same_slot and outcome!='superseded' and (
                        other.get('candidate_sha256',other.get('visual_design_kit_id'))==intent.get('candidate_sha256',intent.get('visual_design_kit_id')) or outcome!='completed'):
                    raise ValueError('This candidate already has a revision decision; recover the original intent')
            intent={**intent,'continue_queued_order':continue_order}
            db.execute("UPDATE decisions SET status='revision_queued',result=? WHERE id=?",(json.dumps(intent),decision_id))
            if worker_lease is None:
                db.execute("UPDATE jobs SET state='queued',due=0,automatic_retries=0,resume_stages=NULL,reason='Explicit single revision queued' WHERE id=?",(key,))
            return True

    def resume_receipt_wait(self,key,*,decision_id=None,arrival=None):
        with self.transaction() as db:
            if decision_id:
                queued=db.execute("UPDATE jobs SET state='queued',due=0,resume_stages=NULL,reason='Explicit single revision queued' "
                    "WHERE id=? AND (state='completed' OR (state='queued' AND reason='Explicit single revision queued')) AND lease IS NULL AND json_extract(spec,'$.purpose')=? "
                    "AND (SELECT paused FROM batch WHERE id=1)=0 AND EXISTS(SELECT 1 FROM decisions "
                    "WHERE id=? AND job=jobs.id AND status='revision_waiting' AND json_extract(result,'$.authority')='planning')",
                    (key,IMAGE_TEST,decision_id)).rowcount
                if queued:
                    db.execute("UPDATE decisions SET status='revision_queued',result=json_set(json_remove(result,'$.wait','$.execution_lease'),"
                               "'$.outcome','queued','$.original_arrival',json(?)) WHERE id=?",(json.dumps(arrival),decision_id))
                return bool(queued)
            return bool(db.execute("UPDATE jobs SET state='queued',due=0,resume_stages=NULL,reason='Explicit single revision queued' WHERE id=? AND state='delivered' AND package!=''",(key,)).rowcount)

    def revision_intents(self,key,*,lease=None):
        with self.transaction() as db:
            statuses="status LIKE 'revision_%'" if lease else "status IN ('revision_queued','revision_running','revision_waiting')"
            rows=db.execute(f"SELECT id,result FROM decisions WHERE job=? AND {statuses} ORDER BY created",(key,))
            return [{'decision_id':r['id'],**intent} for r in rows for intent in [json.loads(r['result'])]
                    if not lease or intent.get('execution_lease')==lease]

    def revision_execution(self,key,lease,decision_id,*,completed=False,waiting=None):
        with self.transaction() as db:
            self._leased_job(db,key,lease,time.time())
            row=db.execute("SELECT * FROM decisions WHERE id=? AND job=? AND status IN ('revision_queued','revision_running','revision_waiting')",(decision_id,key)).fetchone()
            if not row:raise AdmissionDenied('Revision permission is not pending in this order')
            intent=json.loads(row['result'])
            intent.update(execution_lease=lease,outcome='completed' if completed else 'waiting' if waiting else 'running')
            if waiting:intent['wait']=waiting
            else:intent.pop('wait',None)
            db.execute('UPDATE decisions SET status=?,result=? WHERE id=?',
                       ('revision_'+intent['outcome'],json.dumps(intent),decision_id))

    def cancel_order(self,key, *, decision_id,reason):
        with self.transaction() as db:
            if not self._decision(db,decision_id,key,'cancel',{'reason':reason}):return
            row=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
            if not row or row['state'] in {'running','delivered','superseded'}:raise ValueError('Only an idle order eligible for cancellation can be cancelled')
            db.execute("UPDATE jobs SET state='cancelled',reason=? WHERE id=?",(reason,key))

    def resume_cancelled_order(self,key, *, decision_id,reason):
        """Resume an explicitly selected cancelled order with its original request history."""
        with self.transaction() as db:
            if not self._decision(db,decision_id,key,'resume_cancelled',{'reason':reason}):return
            row=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
            if not row or row['state']!='cancelled':raise ValueError('Only a cancelled order can be resumed')
            db.execute("UPDATE jobs SET state='queued',due=0,reason=? WHERE id=?",(reason,key))

    def publication_refresh(self,key, *, decision_id,reason,verified_since=None):
        with self.transaction() as db:
            if verified_since is not None:
                previous = db.execute("SELECT MAX(created) FROM decisions WHERE job=? AND kind='publication_refresh'", (key,)).fetchone()[0]
                if previous is not None and verified_since <= previous:
                    return False
            if not self._decision(db,decision_id,key,'publication_refresh',{'reason':reason}):return False
            row=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
            if (not row or order_type(json.loads(row['spec'])) not in LISTING_TASKS
                    or row['state'] in {'running','cancelled','initializing','superseded'} or not row['package']):
                raise ValueError('Only an idle previously delivered order can refresh publication')
            marker='publication:'+decision_id
            db.execute('INSERT OR IGNORE INTO wakes VALUES(?,?,?)',(key,marker,time.time()))
            db.execute("UPDATE jobs SET state='queued',due=0,automatic_retries=0,review_revision=?,resume_stages=?,reason='Publication-only refresh authorized; no image regeneration' WHERE id=?",
                (marker,json.dumps(['publish','template']),key))
            return True

    def record_alert(self,key,code,message):
        with self.transaction() as db:self._alert(db,key,code,message)

    def heartbeat(self,dispatcher):
        with self.transaction() as db:db.execute('UPDATE batch SET heartbeat=?,dispatcher=? WHERE id=1',(time.time(),dispatcher))

    def alerts(self):
        with self.transaction() as db:return [dict(r) for r in db.execute('SELECT * FROM alerts ORDER BY created DESC')]

    def claim_notice(self,*,channel_revision='',recovering_jobs=()):
        with self.transaction() as db:
            for row in db.execute('SELECT * FROM alerts WHERE ack IS NULL ORDER BY created'):
                if row['code']=='order_exception':
                    order=db.execute('SELECT state,reason FROM jobs WHERE id=?',(row['job'],)).fetchone()
                    if (not order or order['state']!='exception' or order['reason']!=row['message']
                            or row['job'] in recovering_jobs):continue
                delivery=json.loads(row['delivery'] or '{}');attempt=delivery.get('attempt',0)
                if delivery.get('status')=='delivered':continue
                if delivery.get('channel_revision','')!=channel_revision:attempt=0;delivery={}
                if delivery.get('status')=='delivered' or delivery.get('due',0)>time.time():continue
                delivery={'status':'sending','attempt':attempt+1,'due':time.time()+30,'token':uuid.uuid4().hex,'channel_revision':channel_revision}
                db.execute('UPDATE alerts SET delivery=? WHERE id=?',(json.dumps(delivery),row['id']))
                return {**dict(row),'delivery':delivery}

    def settle_notice(self,row,*,delivered):
        with self.transaction() as db:
            current=db.execute('SELECT delivery FROM alerts WHERE id=?',(row['id'],)).fetchone()
            delivery=json.loads(current[0] or '{}')
            if delivery.get('token')!=row['delivery']['token']:return
            delivery.update(status='delivered' if delivered else 'channel_degraded' if delivery['attempt']>=5 else 'retry',
                            due=time.time()+min(3600,30*2**min(delivery['attempt'],7)))
            if delivered:delivery['delivered_at']=time.time()
            db.execute('UPDATE alerts SET delivery=? WHERE id=?',(json.dumps(delivery),row['id']))

    def acknowledge(self,alert_id, *, decision_id,reason):
        with self.transaction() as db:
            if not self._decision(db,decision_id,alert_id,'acknowledge',{'reason':reason}):return
            if db.execute('UPDATE alerts SET ack=? WHERE id=?',(decision_id,alert_id)).rowcount!=1:raise ValueError('Unknown alert')


def request_operation(receipt, request_id, saved):
    """Bind admissions to their existing owner, independently of sidecar survival."""
    kind=saved.get('schema');attempt=str(request_id).rsplit('#',1)[-1]
    if kind=='service-response-v1':
        owners=saved['owners']
        revision=saved['key'];attempt=saved['id']
    elif kind=='image-response-v1':
        owners=[saved['request_audit']['logical_task_id']];revision=saved['binding'];attempt=Path(receipt).stem
    elif kind=='planning-journal-v1':
        request=saved['requests'][attempt]
        owners=[saved['child']+':'+role for role in request['context'].get('roles',[])]
        if not owners:owners=[saved['child']+':plan']
        revision=identity(request['context'])
    else:raise ValueError('Unknown paid receipt authority')
    if not owners or any(not isinstance(v,str) or not v for v in owners):raise ValueError('Missing logical request owners')
    snapshot=(dict(saved) if kind!='planning-journal-v1' else
              {k:saved[k] for k in ('schema','child','scope_key')})
    if kind=='planning-journal-v1':snapshot['request']=saved['requests'][attempt]
    return {'kind':kind,'owners':sorted(set(owners)),'revision':revision,'attempt':attempt,'receipt_snapshot':snapshot}


def admit_paid_request(service,request_id=None, *, receipt_path=None,image_contract=None):
    from .service_response import current_request_admission,ServiceOutcomeUnknown
    context=current_request_admission()
    if context and context['admitted']:raise ServiceOutcomeUnknown('Original physical request already admitted; never submit twice')
    attempt=context['id'] if context else request_id
    path,key,lease=(os.environ.get(k) for k in ('FACTORY_BATCH_DB','FACTORY_BATCH_JOB','FACTORY_BATCH_LEASE'))
    if not path or not key or not lease or not attempt:raise AdmissionDenied('Paid request requires an enrolled worker and durable receipt')
    ledger=BatchLedger(path)
    phase='workspace_or_lease'
    try:
        ledger.require_workspace();worker=ledger.worker(key,lease)
        from .production_batch import production_revision
        from .io import assert_execution_environment, ExecutionEnvironmentError
        phase='execution_environment'
        try:assert_execution_environment()
        except ExecutionEnvironmentError as exc:raise AdmissionDenied(str(exc),'configuration_failure') from exc
        phase='source_revision'
        if ledger.settings()['source_revision']!=production_revision():
            raise AdmissionDenied('Execution source changed before paid admission; reconcile the original workspace revision','execution_source_changed')
        phase='receipt_ownership'
        owned=context['receipt_path'] if context else receipt_path
        if not owned:raise AdmissionDenied('Detached request ID has no durable receipt','receipt_invalid')
        receipt=Path(owned).resolve()
        if not receipt.is_file() or not receipt.is_relative_to(Path(worker['path']).resolve()):raise AdmissionDenied('Receipt does not belong to enrolled job','receipt_invalid')
        from .io import read_json
        phase='receipt_binding'
        operation=request_operation(receipt,attempt,read_json(receipt))
        if image_contract is not None:
            operation['image_contract'] = image_contract
        phase='request_registration'
        admission=ledger.reserve(key=key,lease=lease,service=service,request_id=attempt,receipt=str(receipt),operation=operation)
    except AdmissionDenied as exc:
        exc.service=service
        try:
            if ledger.path==workspace_ledger_path():ledger.record_alert(key,exc.reason_code,str(exc))
        except (OSError,ValueError,sqlite3.Error):pass
        raise
    except (OSError,sqlite3.Error,KeyError,ValueError) as exc:
        reason='receipt_invalid' if phase in {'receipt_binding','receipt_ownership'} else 'workspace_unavailable'
        raise AdmissionDenied(f'Workspace unavailable before submission ({phase}): {type(exc).__name__}',reason) from exc
    if context:context['admitted']=True
    return admission or attempt
