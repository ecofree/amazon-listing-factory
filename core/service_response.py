"""Durable single-request storage for existing fetch/copy/OCR owners; no retries or scheduler."""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from datetime import datetime,timezone,timedelta
import hashlib,io,json,os,re,socket,threading,time,urllib.error,uuid
from typing import Callable
import psutil
from .io import read_json,write_json,write_bytes_atomic,file_sha256
from .process_lock import process_file_lock

SCHEMA='service-response-v1'
FUNDING_RECOVERY_ACTIONS = {
    'funding_temporarily_unavailable': 'check_funding_after_cooldown',
    'funding_outcome_unknown': 'reconcile_original_payment',
}
_LOCKS={}
_LOCKS_GUARD=threading.Lock()
_REQUEST_ADMISSION = ContextVar('service_request_admission', default=None)


def provider_request_id(value, message=''):
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,160}', value):
        return value
    match = re.search(r'(?i)\brequest[ _-]+id\s*[:：=]\s*([A-Za-z0-9_.-]{1,160})', str(message))
    return match[1] if match else ''


def current_request_admission():
    """The currently owned physical request; not a second receipt or scheduler."""
    return _REQUEST_ADMISSION.get()


def request_key(identity):
    return hashlib.sha256(json.dumps(identity,sort_keys=True,separators=(',',':'),default=str).encode()).hexdigest()


def replacement_response():
    """Read the exact replaced reply inside an already authorized request scope."""
    admission=current_request_admission()
    if not admission:return None
    receipt=Path(admission['receipt_path']);row=read_json(receipt)
    if not row.get('replaces'):return None
    previous=receipt.parent/(row['replaces']+'.json');saved=read_json(previous)
    body=previous.with_suffix('.response')
    if saved['owners']!=row['owners']:raise ServiceOutcomeUnknown('Replacement owner changed')
    if not body.is_file():return None
    if file_sha256(body)!=saved.get('response_sha256'):raise ServiceOutcomeUnknown('Replaced reply changed')
    return {'receipt':previous.name,'sha256':saved['response_sha256'],'body':body.read_bytes()}


class ServiceOutcomeUnknown(RuntimeError):
    def __init__(self, message, receipt=None, *, expected_key=''):
        super().__init__(message)
        self.receipt_id = Path(receipt).stem if receipt else ''
        self.expected_key = expected_key


class LocalResponseUnavailable(RuntimeError):
    """This exact request has no eligible complete saved body."""


class RequestNotSent(RuntimeError):
    """An owned transport checkpoint, not a guess from error text or token usage."""
    def __init__(self, request_id, stage, error):
        super().__init__(f'{stage}: {type(error).__name__}: {error}')
        self.request_id,self.stage=request_id,stage


class RequestRejected(urllib.error.HTTPError):
    """Complete provider refusal bound to one submitted request, never a timeout guess."""
    def __init__(self,request_id,body,*,retry_at=0,exhausted=False,http_status=402):
        super().__init__('',http_status,'Provider rejected the request',{},io.BytesIO(body))
        self.request_id,self.body,self.retry_at,self.exhausted=request_id,body,retry_at,exhausted
        self.receipt_id=Path(request_id).stem


def rejected_submission(token,body,*,http_status=402,retry_at=None):
    context=current_request_admission()
    if (context and token and token['request_id']==context['id'] and not token['previous_submission']
            and token['sequence']==context.get('submission_sequence')):
        if retry_at is None:
            retry_at = 0 if http_status in {401, 403} else time.time() + 180
        return RequestRejected(context['id'], body, retry_at=retry_at, http_status=http_status)
    return None


def request_rejection(error):
    seen=set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error,RequestRejected):return error
        error=getattr(error,'__cause__',None)
    return None


@contextmanager
def prepare_request():
    """Only local preparation belongs here; transports mark entry before HTTP."""
    try:yield
    except Exception as exc:
        context=current_request_admission()
        if isinstance(exc,RequestNotSent):raise
        if context and not context.get('submission_started'):
            raise RequestNotSent(context['id'],'local_preparation',exc) from exc
        raise


def start_submission():
    """Persist a conservative call boundary before entering the HTTP library."""
    context=current_request_admission()
    if context is None:return None
    token={'request_id':context['id'],'previous_submission':context['submission_started'],
           'sequence':context.get('submission_sequence',0)+1}
    with prepare_request():
        observer=context.get('submission_observer')
        if observer:observer()
    context.update(submission_started=True,submission_sequence=token['sequence'])
    return token


def connection_not_sent(token, error):
    """Called only on an actual connect-failed trace with no headers-started event."""
    context=current_request_admission()
    if (context and token and token['request_id']==context['id'] and not token['previous_submission']
            and token['sequence']==context.get('submission_sequence')):
        context['submission_started']=False
        return RequestNotSent(context['id'],'connect_failed_before_headers',error)
    return error


def _bound_unsent(error):
    context=current_request_admission();seen=set()
    if not context or context.get('submission_started'):return False
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error,RequestNotSent) and error.request_id==context['id']:return True
        error=getattr(error,'__cause__',None)
    return False


@contextmanager
def request_admission_scope(receipt_path, request_id=None, *, submission_observer=None,
                            transport_observer=None, planning_lease=None):
    """Bind transport admission to its existing service or planning authority."""
    from .batch_ledger import AdmissionDenied
    if current_request_admission() is not None:
        raise AdmissionDenied('Nested physical request scopes cannot create new spending permission')
    path=str(Path(receipt_path).resolve())
    token=_REQUEST_ADMISSION.set({'id':path if request_id is None else path+'#'+str(request_id),
                                 'receipt_path':path,'admitted':False,'submission_started':False,
                                 'submission_observer':submission_observer,'transport_observer':transport_observer,
                                 'planning_lease':planning_lease})
    try:yield
    finally:_REQUEST_ADMISSION.reset(token)


@contextmanager
def _locked(root):
    root.mkdir(parents=True,exist_ok=True)
    with _LOCKS_GUARD:lock=_LOCKS.setdefault(os.path.normcase(str(root)),threading.RLock())
    with lock,process_file_lock(root/'.requests.lock'):yield


def _records(root,verify_owners, *, recover=True,read_key=None,unattributed=None):
    rows=[]
    for path in root.glob('*.json'):
        try:
            row=read_json(path)
            if (not isinstance(row,dict) or row.get('schema')!=SCHEMA or row.get('id')!=path.stem
                    or not isinstance(row.get('owners'),list) or not row['owners']
                    or not all(isinstance(owner,str) and owner for owner in row['owners'])):
                raise ValueError('Unknown service receipt owner')
        except ValueError as exc:
            if unattributed is None:
                raise ServiceOutcomeUnknown(f'Original service receipt is unreadable: {path}',path) from exc
            unattributed.append(path)
            continue
        if verify_owners and set(row['owners']).isdisjoint(verify_owners):
            continue
        if (not isinstance(row.get('sequence'),int) or not row.get('key') or
                row.get('status') not in {'submitted','unknown','received','known_failure','retry_authorized','object_verified'}
                or row['status']=='object_verified' and row.get('operation')!='storage_put'):
            raise ServiceOutcomeUnknown(f'Invalid service receipt: {path}',path)
        body=path.with_suffix('.response')
        relevant=bool(set(row['owners']) & set(verify_owners)) and (read_key is None or row['key']==read_key)
        if relevant and row.get('rejection_sha256'):
            refusal=path.with_suffix('.rejection')
            if not refusal.is_file() or file_sha256(refusal)!=row['rejection_sha256']:
                raise ServiceOutcomeUnknown('Original refusal evidence missing/changed; no new POST: '+str(path))
        if relevant and row.get('response_sha256') and (not body.is_file() or file_sha256(body)!=row['response_sha256']):
            raise ServiceOutcomeUnknown(f'Saved service response changed; no replacement authorized: {path}')
        # A receipt is created before request registration and before the transport
        # checkpoint. If its owner process died while it still says "preparation",
        # no HTTP call was entered; safely return this exact owner to retryable.
        if (recover and relevant and row['status']=='submitted' and not body.is_file()
                and row.get('submission_stage')=='preparation'
                and isinstance(row.get('pid'),int) and row.get('process_start') is not None
                and not _alive(row)):
            row.update(status='known_failure',known_not_executed=True,
                       submission_stage='not_sent',error_type='WorkerInterruptedBeforeSubmission')
            write_json(path,row)
        awaiting_body = row['status'] in {'submitted','unknown','object_verified'} or (
            row['status']=='retry_authorized' and (row.get('resolution') or {}).get('action')=='approve_one_retry')
        if recover and relevant and awaiting_body and body.is_file():
            size = body.stat().st_size
            if size>16*1024*1024:raise ValueError(f'Saved service response exceeds limit: {path}')
            if size:
                row.update(status='received',response_sha256=file_sha256(body),response_bytes=size)
                if 'put_response_outcome' in row:row['put_response_outcome']='received'
                write_json(path,row)
        rows.append((path,row))
    consumed={r.get('replaces') for _,r in rows if r.get('replaces') and
              (not r.get('known_not_executed') or r.get('rejection_sha256'))}
    return sorted(rows,key=lambda p:int(p[1]['sequence'])),consumed


def _alive(row):
    try:return psutil.Process(row['pid']).create_time()==row['process_start']
    except (psutil.Error,KeyError):return False


def known_unsent(error):
    """Only transport proof of no send, not an arbitrary timeout or HTTP 5xx."""
    import requests
    from .batch_ledger import AdmissionDenied
    seen=set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error,(socket.gaierror,requests.ConnectTimeout,AdmissionDenied)):return True
        error=getattr(error,'reason',None) if isinstance(getattr(error,'reason',None),BaseException) else error.__cause__
    return False


def _authorization_current(row):
    grant=row.get('resolution') or {}
    try:
        expires=datetime.fromisoformat(grant['expires_at'])
        return bool(grant.get('authorization_id') and grant.get('binding')=={'id':row['id'],'key':row['key'],'owners':row['owners']}
                    and expires.tzinfo is not None and expires>datetime.now(timezone.utc))
    except (KeyError,TypeError,ValueError):return False


def retry_authorized(root: Path, owners: list[str], *, include_known_unsent: bool = False) -> bool:
    """Original unissued work or one valid grant; never spending admission.
    perform_request alone reserves/replaces, and transport still enforces the ledger.
    """
    owners = sorted(set(owners))
    # Reconcile only provably orphaned pre-submission receipts before deciding
    # whether this logical owner has safe retry permission.
    rows, consumed = _records(Path(root), owners, recover=True)
    relevant = [row for _, row in rows if row['id'] not in consumed and set(row['owners']) & set(owners)]
    if any(row['status'] in {'submitted','unknown','object_verified'} for row in relevant):return False
    grants = [row for row in relevant if row['status']=='retry_authorized']
    if len(grants)==1 and grants[0]['owners']==owners and _authorization_current(grants[0]):return True
    return include_known_unsent and bool(relevant) and all(row['status']=='known_failure' and row.get('known_not_executed') is True for row in relevant)


def saved_request_key(root: Path, owners: list[str], keys: set[str]) -> str:
    """Find an existing exact wire request among equivalent inputs supplied by its owner."""
    owners=sorted(set(owners))
    with _locked(root):
        rows,consumed=_records(root,owners,recover=False,unattributed=[])
        exact=[(path,row) for path,row in rows if row['owners']==owners and row['key'] in keys and row['id'] not in consumed]
        if not exact:return ''
        priority={'retry_authorized':2,'received':1}
        return max(exact,key=lambda item:(priority.get(item[1]['status'],0),item[0].with_suffix('.response').is_file(),item[1]['sequence']))[1]['key']


def perform_request(root: Path,owners:list[str],identity:dict,send:Callable[[],bytes] | None,*,
                    known_not_executed:Callable[[Exception],bool]=known_unsent,
                    retry_received:bool=False,max_bytes:int=16*1024*1024,receipt_observer=None,connection_revision='',
                    before_reserve=None,retryable_refusal=None)->bytes:
    """Read the exact saved body, or reserve once if a transport was supplied."""
    root=Path(root).resolve();owners=sorted(set(str(v) for v in owners if str(v)))
    if not owners:raise ValueError('Service request needs stable logical owners')
    key=request_key(identity)
    recovery_get=identity.get('verified_recovery') if identity.get('operation')=='storage_put' else None
    with _locked(root):
        unreadable=[]
        rows,consumed=_records(root,owners,read_key=None if retry_received or recovery_get else key,unattributed=unreadable)
        relevant=[(p,r) for p,r in rows if set(r['owners']) & set(owners) and r['id'] not in consumed]
        grants=[(p,r) for p,r in relevant if r['status']=='retry_authorized']
        if recovery_get and len(grants)==1:
            # A new GET receipt describes the current absence; the one PUT grant
            # remains bound to the original address, object, bytes and destination.
            granted=grants[0][1]
            original={**identity,'verified_recovery':granted.get('verified_recovery','')}
            if request_key(original)==granted['key']:
                identity,key=original,granted['key']
        exact=[(p,r) for p,r in relevant if r['key']==key and r['owners']==owners]
        received=[(p,r) for p,r in exact if r['status']=='received']
        replacing_result=any(r['key']==key and r['owners']==owners and
                             (r.get('resolution') or {}).get('action')=='approve_received_retry' for _,r in grants)
        if received and not retry_received and not replacing_result:
            path,row=received[-1];body=path.with_suffix('.response')
            if not body.is_file() or body.stat().st_size>max_bytes or file_sha256(body)!=row['response_sha256']:
                raise ServiceOutcomeUnknown(f'Saved service result is missing/changed; reconcile without another POST: {path}')
            if receipt_observer:receipt_observer({'receipt':str(path),'key':key,'submitted_at':row['submitted_at'],'reused':True})
            return body.read_bytes()
        if unreadable:
            raise ServiceOutcomeUnknown(f'Original service receipt has no verifiable owner: {unreadable[0]}',unreadable[0])
        if send is None:
            raise LocalResponseUnavailable('No eligible complete response for the original request')
        if not retry_received and any(r['key']!=key for _,r in relevant):
            rows,consumed=_records(root,owners)
            relevant=[(p,r) for p,r in rows if set(r['owners']) & set(owners) and r['id'] not in consumed]
        pending=[(p,r) for p,r in relevant if r['status'] in {'submitted','unknown','object_verified'}]
        previous_get=''
        if pending and identity.get('operation')=='storage_get' and all(
                r['key']==key and r['owners']==owners and r.get('operation')=='storage_get'
                and (r['status']=='unknown' or r['status']=='submitted' and not _alive(r)) for _,r in pending):
            previous_get=pending[-1][1]['id']
            pending=[]
        if pending:
            path=pending[0][0]
            raise ServiceOutcomeUnknown(f'Original service request pending/unknown; recover its receipt: {path}',path,expected_key=key)
        if len(grants)>1 or any(r['owners']!=owners or r['key']!=key or not _authorization_current(r) for _,r in grants):
            raise ServiceOutcomeUnknown('Retry authorization does not match the exact logical-owner set')
        last_success=max((r['sequence'] for _,r in rows if r['owners']==owners and r['key']==key
                          and r.get('connection_revision','')==connection_revision and r['status']=='received'),default=0)
        refusals=[(p,r) for p,r in exact if r['sequence']>last_success and r.get('rejection_sha256')
                  and r.get('connection_revision','')==connection_revision]
        if refusals and not grants:
            old,saved=refusals[-1]
            body=old.with_suffix('.rejection').read_bytes()
            exhausted=len(refusals)>=3 and not (retryable_refusal and retryable_refusal(saved['http_status'],body))
            if saved['http_status'] in {401,403} or exhausted or time.time()<saved['retry_at']:
                raise RequestRejected(saved['id'],body,retry_at=saved['retry_at'],exhausted=exhausted,http_status=saved['http_status'])
        if before_reserve:before_reserve()
        sequence=max((int(p.stem.split('-',1)[0]) for p in root.glob('*.json') if p.stem.split('-',1)[0].isdigit()),default=0)+1
        identity_id=f'{sequence:06d}-{uuid.uuid4().hex}';path=root/(identity_id+'.json');process=psutil.Process()
        row={'schema':SCHEMA,'id':identity_id,'sequence':sequence,'key':key,'owners':owners,'status':'submitted',
             'pid':os.getpid(),'process_start':process.create_time(),'submitted_at':datetime.now(timezone.utc).isoformat(),
             'replaces':grants[0][1]['id'] if grants else previous_get, 'operation':str(identity.get('operation') or ''),
             'submission_stage':'preparation','connection_revision':connection_revision}
        if row['operation']=='storage_put':
            row['verified_recovery']=identity.get('verified_recovery','')
            if recovery_get and recovery_get!=row['verified_recovery']:
                row['replacement_verification_sha256']=recovery_get
        write_json(path,row)
    response_received=False
    def submitting():
        row.update(submission_stage='submission_call_started',request_registered=current_request_admission()['admitted'])
        with _locked(root):write_json(path,row)
    with request_admission_scope(path,submission_observer=submitting):
        try:
            data=send()
            response_received=True
            row['submission_stage']='result_returned'
            if not isinstance(data,bytes) or len(data)>max_bytes:raise ValueError('Service response exceeds the bounded byte contract')
            write_bytes_atomic(path.with_suffix('.response'),data)
            with _locked(root):write_json(path,{**row,'status':'received','response_sha256':hashlib.sha256(data).hexdigest(),'response_bytes':len(data)})
            if receipt_observer:receipt_observer({'receipt':str(path),'key':key,'submitted_at':row['submitted_at'],'reused':False})
            return data
        except Exception as exc:
            rejected=request_rejection(exc)
            if rejected is not None and rejected.request_id==current_request_admission()['id']:
                write_bytes_atomic(path.with_suffix('.rejection'),rejected.body)
                with _locked(root):write_json(path,{**row,'status':'known_failure','known_not_executed':True,
                    'submission_stage':'rejected','request_registered':current_request_admission()['admitted'],
                    'http_status':rejected.code,'rejection_sha256':hashlib.sha256(rejected.body).hexdigest(),
                    'retry_at':rejected.retry_at,'error_type':'RequestRejected'})
                rejected.exhausted=len(refusals)+1>=3 and not grants and not (retryable_refusal and retryable_refusal(rejected.code,rejected.body))
                raise
            # A fully written response remains recoverable even if metadata settlement failed.
            body=path.with_suffix('.response')
            if body.is_file():raise ServiceOutcomeUnknown(f'Service response bytes saved; local reconciliation required: {path}',path,expected_key=key) from exc
            # A paid reservation is not proof of HTTP submission. Only a bound
            # checkpoint can override it; any earlier submission stays unknown.
            safe=not response_received and (_bound_unsent(exc) or
                (not current_request_admission()['admitted'] and not current_request_admission()['submission_started'] and known_not_executed(exc)))
            with _locked(root):write_json(path,{**row,'status':'known_failure' if safe else 'unknown','known_not_executed':safe,
                'submission_stage':'not_sent' if safe else row['submission_stage'],
                'request_registered':current_request_admission()['admitted'],
                'error_type':type(exc).__name__,'http_status':getattr(exc,'code',None) or getattr(getattr(exc,'response',None),'status_code',None)})
            if safe:
                if row['operation'] in {'storage_get','storage_put'}:
                    exc.receipt_id=identity_id
                    exc.storage_phase='GET' if row['operation']=='storage_get' else 'PUT'
                raise
            if row['operation']=='storage_get':
                error=ServiceOutcomeUnknown(f'Storage GET interrupted at {row["submission_stage"]}, receipt {path.name}, {type(exc).__name__}',path,expected_key=key)
                error.status='retryable'
                error.details={'reason_code':'publication_verification_pending','request_outcome':'read_interrupted','next_action':'verify_existing_remote_object','remote_request_allowed':True,'resume_condition':'bounded_backoff'}
                raise error from exc
            raise ServiceOutcomeUnknown(f'Service POST outcome unknown; no automatic resend: {path}',path,expected_key=key) from exc


def record_verified_put_object(root, owner, put_identity, proof):
    """Attach independent GET evidence without inventing a PUT response or retry grant."""
    with _locked(root):
        rows, consumed = _records(root, [owner])
        for path, row in rows:
            if (row['id'] in consumed or row['owners'] != [owner] or row.get('operation') != 'storage_put'
                    or row['status'] not in {'submitted', 'unknown'}
                    or row['status']=='submitted' and _alive(row)):
                continue
            expected = {**put_identity, 'verified_recovery': row.get('verified_recovery', '')}
            if row['key'] == request_key(expected):
                write_json(path, {**row, 'status':'object_verified', 'object_verification':proof,
                                  'put_response_outcome':'unknown'})


def resolve_service_response(receipt:Path,*,action:str,reason:str,preview=False)->dict:
    """An explicit maintenance action; no HTTP call and no candidate authority."""
    path=Path(receipt).resolve();root=path.parent
    if path.suffix!='.json' or action not in {'confirmed_not_executed','approve_one_retry','approve_received_retry','recover_saved_response'} or not reason.strip():
        raise ValueError('Service resolution requires a receipt, explicit action and evidence/reason')
    with _locked(root):
        requested=read_json(path)
        rows,consumed=_records(root,requested.get('owners') or [],recover=not preview);row=next((r for p,r in rows if p==path),None)
        if not row or row['id'] in consumed:raise ValueError('Service receipt is missing or its retry authorization was consumed')
        body=path.with_suffix('.response')
        size=body.stat().st_size if body.is_file() else 0
        if row['status']=='retry_authorized':
            recovering=action=='recover_saved_response' and size>0
            if row.get('resolution',{}).get('action')!=action and not recovering:raise ValueError('Existing authorization has another purpose')
            if _authorization_current(row) and not recovering:
                return {'receipt':str(path),'status':row['status'],'owners':row['owners'],'requests_sent':0}
            row.setdefault('resolution_history',[]).append(row['resolution'])
            row['status']='received' if size else 'unknown'
        elif action=='recover_saved_response' and (row.get('resolution') or {}).get('action')=='approve_one_retry':
            row.setdefault('resolution_history',[]).append(row['resolution'])
        if action in {'approve_one_retry','approve_received_retry'}:
            chain=set();cursor=row
            while cursor.get('replaces'):
                old=next((r for _,r in rows if r['id']==cursor['replaces']),None)
                if old is None or old['id'] in chain:raise ValueError('Service replacement chain is invalid')
                chain.add(old['id']);cursor=old
        if size:
            if action not in {'recover_saved_response','approve_received_retry'}:raise ValueError('Saved service bytes must be recovered locally; a new known-result attempt needs approve_received_retry')
            if row.get('response_sha256') and file_sha256(body)!=row['response_sha256']:raise ValueError('Saved service bytes changed')
            if size>16*1024*1024:raise ValueError('Saved service response exceeds byte limit')
            row.update(status='retry_authorized' if action=='approve_received_retry' else 'received',response_sha256=file_sha256(body),response_bytes=size)
        else:
            if action in {'recover_saved_response','approve_received_retry'}:raise ValueError('No saved service response to recover/inspect')
            if (row['status'] not in {'unknown','submitted','object_verified'} and not
                    (action=='approve_one_retry' and row['status']=='known_failure' and row.get('rejection_sha256'))) or (row['status']=='submitted' and _alive(row)):
                raise ValueError('Only a failed/unknown or orphaned submitted service request can be resolved')
            row['status']='retry_authorized' if action=='approve_one_retry' else 'known_failure'
            if action=='confirmed_not_executed':
                row['known_not_executed']=True
                if 'put_response_outcome' in row:row['put_response_outcome']='operator_confirmed_not_executed'
        row['resolution']={'action':action,'reason':reason.strip(),'at':datetime.now(timezone.utc).isoformat(),
                           'duplicate_operation_risk_accepted':action in {'approve_one_retry','approve_received_retry'}}
        if row['status']=='retry_authorized':
            row['resolution'].update(authorization_id=uuid.uuid4().hex,
                binding={'id':row['id'],'key':row['key'],'owners':row['owners']},
                expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())
        if not preview:write_json(path,row)
        return {'receipt':str(path),'status':row['status'],'owners':row['owners'],'requests_sent':0}
