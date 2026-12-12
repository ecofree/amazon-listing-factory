"""Durable visual-planning requests, receipts and role decisions."""
from __future__ import annotations
from copy import deepcopy
from contextlib import nullcontext
import csv
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import time
import uuid
from .io import file_sha256,read_json,write_bytes_atomic,write_json,utc_now
from .status import input_revision_id
from .process_lock import process_file_lock

SCHEMA = 'planning-journal-v1'
REQUEST_KINDS = ('plan','tool_calls')
_HTTP_RECEIPTS = ('/http_response.receipt','/stored_response.receipt')
_AUTOMATIC_UNKNOWN_REASONS = {
    'Railway timed out; original checked, one official replacement',
    'Bounded recovery of the retained unavailable planning result',
    'Planning attempt failed; continue on a different route',
}


class PlanningJournalError(ValueError):
    pass


class PlanningRecoveryExhausted(PlanningJournalError):
    reason_code = 'planning_recovery_exhausted'
    request_outcome = 'unknown'


class PlanningResponsePending(PlanningJournalError):
    reason_code = 'planning_response_pending'
    request_outcome = 'unknown'

    def __init__(self, message, response_error=None):
        self.response_error = response_error or {}
        super().__init__(message)


class PlanningJournal:
    def __init__(self, path: Path, *, child: str, scope_key: str, initialize=True):
        self.path,self.child,self.scope_key=Path(path),child,scope_key
        if not initialize:
            if not self.path.is_file():raise PlanningJournalError('Missing original planning request journal')
            self._validate(read_json(self.path));return
        with process_file_lock(self.path.with_suffix('.lock')):
            if self.path.is_file():
                self._validate(read_json(self.path))
            else:
                if any(self.path.parent.rglob('attempt_budget.json')) or any(self.path.parent.glob('*/request.txt')):
                    raise PlanningJournalError('Previous planning work exists without its request journal')
                write_json(self.path,dict(schema=SCHEMA,child=child,scope_key=scope_key,
                    roles={},requests={},tool_records=[]))

    def _validate(self,value):
        if (not isinstance(value,dict) or value.get('schema')!=SCHEMA or value.get('child')!=self.child
                or value.get('scope_key')!=self.scope_key):
            raise PlanningJournalError('Planning request journal identity changed')
        if not all(isinstance(value.get(k),dict) for k in ('roles','requests')) or not isinstance(value.get('tool_records'),list):
            raise PlanningJournalError('Invalid planning journal')
        restorations=value.get('restorations',{})
        if not isinstance(restorations,dict) or any(not isinstance(r,dict) or r.get('status') not in {'prepared','completed','cancelled'} for r in restorations.values()):
            raise PlanningJournalError('Invalid local restoration journal')
        for record in restorations.values():
            proof=record.get('proof') or {};request=proof.get('request') or {}
            if (record.get('proposal_sha256')!=input_revision_id(proof) or request.get('child')!=self.child
                    or request.get('role')!=record.get('role') or record.get('request_fingerprint')!=input_revision_id({
                        'request':request,'proposal':record.get('proposal_sha256'),'reason':record.get('reason')})):
                raise PlanningJournalError('Local restoration proof identity changed')
        return value

    def read(self):
        return self._validate(read_json(self.path))

    def save_roles(self,roles,records):
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();incoming=deepcopy(roles)
            if value['roles']==incoming and value['tool_records']==records:return
            for role,prior in value['roles'].items():
                after=incoming.get(role,{})
                if (after.get('dispatch_context') and prior.get('dispatch_context')==after['dispatch_context']
                        and prior.get('dispatch_trace')):
                    after['dispatch_trace']=prior['dispatch_trace']
                if (prior.get('phase')=='ready' and prior.get('origin') and
                        (after.get('phase')!='ready' or after.get('origin')!=prior['origin'] or after.get('draft')!=prior.get('draft'))):
                    history=value.setdefault('design_history',[])
                    if not any((h.get('roles',{}).get(role) or {}).get('origin')==prior['origin']
                               and (h.get('roles',{}).get(role) or {}).get('draft')==prior.get('draft') for h in history):
                        history.append({'context_id':value.get('design_context_id'),'roles':{role:deepcopy(prior)},'at':utc_now()})
            value['roles']=incoming;value['tool_records']=deepcopy(records)
            write_json(self.path,value)

    def authorized_action(self, role, pending):
        expected = {'id':pending.get('authorization_id'),'role':role,'operation_id':pending['operation_id'],
                    'before_content':pending['before_content'],
                    **{k:pending['packet'][k] for k in ('key','response_path','response_sha256')}}
        return bool(expected['id']) and any(all(event.get(k)==v for k,v in expected.items())
                                             for event in self.read().get('operation_authorizations', []))
    def adopt_action(self,role,action,*,authorization_id,reason):
        """Queue one explicitly selected saved proposal; send no request or tool call."""
        if not authorization_id or not isinstance(reason,str) or not reason.strip():raise ValueError('Explicit adoption needs ID and reason')
        event={'id':authorization_id,'role':role,'operation_id':action['operation_id'],
            'before_content':action['before_content'],'key':action['packet']['key'],'response_path':action['packet']['response_path'],
            'response_sha256':action['packet']['response_sha256'],'reason':reason}
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();events=value.setdefault('operation_authorizations',[])
            prior=next((r for r in events if r['id']==authorization_id),None)
            if prior:
                if any(prior[k]!=v for k,v in event.items()):raise PlanningJournalError('Adoption ID reused for another proposal')
                return value
            slot=value['roles'][role]
            if slot['phase']=='ready':raise PlanningJournalError('Cannot replace an accepted role through adoption')
            pending=slot.get('pending_action')
            if pending and pending['operation_id']!=action['operation_id']:raise PlanningJournalError('Another pending operation needs disposition first')
            slot.update(phase='pending_execution',pending_action={**deepcopy(action),'authorization_id':authorization_id})
            events.append({**event,'at':utc_now()});write_json(self.path,value);return value

    def bind_design(self,context_id):
        """A fresh received design can replace role drafts while retaining their history."""
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read()
            if value.get('design_context_id')==context_id:return
            if value['roles']:
                value.setdefault('design_history',[]).append({'context_id':value.get('design_context_id'),
                    'roles':deepcopy(value['roles']),'at':utc_now()})
                value['roles']={role:{'phase':'needs_draft',
                    'protocol_failures':deepcopy(slot.get('protocol_failures',{}))} for role,slot in value['roles'].items()}
            value['design_context_id']=context_id
            write_json(self.path,value)

    @staticmethod
    def restoration_basis(value):
        return input_revision_id({k:v for k,v in value.items() if k!='restorations'})

    def prepare_restoration(self,decision_id,event,*,expected_basis):
        """Record a local intent; no request disposition, counter reset or model approval."""
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();records=value.setdefault('restorations',{})
            if decision_id in records:
                if records[decision_id]['request_fingerprint']!=event['request_fingerprint']:
                    raise PlanningJournalError('Restoration decision ID reused for another request')
                return records[decision_id]
            if any(r.get('status')=='prepared' for r in records.values()):raise PlanningJournalError('Another local restoration needs reconciliation')
            if self.restoration_basis(value)!=expected_basis:raise PlanningJournalError('Planning state changed before restoration')
            records[decision_id]={**deepcopy(event),'status':'prepared','journal_basis':expected_basis,'at':utc_now()}
            write_json(self.path,value);return records[decision_id]

    def finish_restoration(self,decision_id,slot):
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();record=value['restorations'][decision_id]
            if record['status']=='completed':return record
            if self.restoration_basis(value)!=record['journal_basis']:raise PlanningJournalError('Planning state changed during restoration')
            record['prior_slot']=deepcopy(value['roles'].get(record['role'],{}))
            value['roles'][record['role']]=deepcopy(slot)
            record.update(status='completed',completed_at=utc_now());write_json(self.path,value);return record

    def cancel_restoration(self,decision_id,*,reason):
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();record=value.get('restorations',{}).get(decision_id)
            if not record or record['status']!='prepared':raise PlanningJournalError('Only a prepared local restoration may be cancelled')
            record.update(status='cancelled',cancellation_reason=reason,cancelled_at=utc_now());write_json(self.path,value)

    def blocking_requests(self,context=None,*,value=None):
        """Initial/shared plans own the child; tool decisions own only their stated roles."""
        return self.pending_request_ids(self.read() if value is None else value, (context or {}).get('roles') or [])

    @staticmethod
    def pending_request_ids(value,roles=(),*,kind=None):
        """The same read-only scope predicate used by admission and diagnostics."""
        selected = set(roles)
        return [key for key,row in value.get('requests',{}).items()
            if (kind is None or row['kind']==kind)
            and (row.get('recovery_issue') or (row.get('provider_result') or {}).get('outcome')=='completed'
                and not row.get('result_path') and not (row.get('resolution') or {}).get('consumed_by')
                or row['status'] in {'reserved','submitted','unknown'} or row['status']=='retry_authorized'
                and not (row.get('resolution') or {}).get('consumed_by')
                and (row.get('resolution') or {}).get('reason') in _AUTOMATIC_UNKNOWN_REASONS
                and (row.get('resolution') or {}).get('original_outcome')=='unknown')
            and (row['kind'] != 'tool_calls' or not selected
                 or not row.get('context',{}).get('roles')
                 or selected.intersection(row['context']['roles']))]

    @staticmethod
    def authorization_issues(value,roles=(),*,kind=None):
        selected=set(roles)
        return [key for key,row in value.get('requests',{}).items() if (kind is None or row['kind']==kind)
            and (row['status']=='closed' or
            row['status']=='retry_authorized' and not row.get('resolution',{}).get('consumed_by')
            and not PlanningJournal._authorization_current(value,key))
            and (row['kind']!='tool_calls' or not selected or not row.get('context',{}).get('roles')
                 or selected.intersection(row['context']['roles']))]

    @staticmethod
    def _authorization_current(value,key):
        row=value['requests'][key];grant=row.get('resolution') or {}
        if row['status']!='retry_authorized':return False
        return bool(grant.get('authorization_id') and grant.get('request_id')==key
            and grant.get('scope_key')==value['scope_key'] and not grant.get('consumed_by')
            and not ((row.get('provider_result') or {}).get('outcome')=='completed' and not row.get('result_path'))
            and not (grant.get('original_outcome')=='unknown' and grant.get('reason') in _AUTOMATIC_UNKNOWN_REASONS))

    @staticmethod
    def replacement_roles(row):
        corrected=(row.get('resolution') or {}).get('corrected_output')
        return [corrected['role']] if corrected else (row.get('context') or {}).get('roles') or []

    @staticmethod
    def _remaining_scope(value,row,selected):
        original=set(PlanningJournal.replacement_roles(row))
        return original==selected or bool(selected and selected<original and
            all(value['roles'].get(role,{}).get('phase')=='ready' for role in original-selected))

    def reserve(self,kind,*,request_id=None,context=None,roles=None,records=None,expected_grant=None):
        if kind not in REQUEST_KINDS:raise ValueError('Unknown planning request kind')
        identity=request_id or uuid.uuid4().hex
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read()
            if identity in value['requests']:
                raise PlanningJournalError('Request already reserved; recover its existing response, never resubmit')
            selected=set((context or {}).get('roles') or [])
            scope='plan' if kind=='plan' else None
            pending=self.pending_request_ids(value,selected,kind=scope)
            if pending:raise PlanningResponsePending(f'Original planning request is pending/unknown: {pending[0]}')
            if self.authorization_issues(value,selected,kind=scope):raise PlanningRecoveryExhausted('Planning recovery is closed for this scope; inspect its original disposition')
            for row in value['requests'].values():
                correction=(row.get('resolution') or {}).get('corrected_output')
                if (correction and correction['source_sha256']==(context or {}).get('edit_source_sha256') and
                        selected.intersection(row['context'].get('roles') or []) and correction['role'] not in selected):
                    raise PlanningRecoveryExhausted('This photograph was reassigned to its corrected planning role')
            grants=[key for key,row in value['requests'].items() if row['kind']==kind and self._authorization_current(value,key)
                and (kind=='plan' or not selected or selected.intersection(self.replacement_roles(row)))]
            if expected_grant and grants!=[expected_grant]:
                raise PlanningResponsePending('The original planning disposition changed before dispatch')
            for key in grants:
                bound=value['requests'][key]['resolution'].get('corrected_output')
                if bound and (bound['role'] not in selected or (context or {}).get('edit_source_sha256')!=bound['source_sha256']):
                    raise PlanningResponsePending('Corrected planning output requires its original photograph')
            if len(grants)>1 or any(not self._remaining_scope(value,value['requests'][key],selected) for key in grants):
                raise PlanningJournalError('Replacement must match one exact authorized request scope')
            if roles is not None:value['roles'].update(deepcopy(roles))
            if records is not None:value['tool_records']=deepcopy(records)
            value['requests'][identity]=dict(kind=kind,status='reserved',count=1,physical_count=None,
                created_at=utc_now(),context=context or {},replaces=grants)
            write_json(self.path,value)
        return identity

    def physical(self,identity,count):
        if type(count) is not int or count<0:raise ValueError('Invalid physical request count')
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();row=value['requests'][identity]
            count=max(row.get('physical_count') or 0,count)
            for prior in row.get('replaces',[]):
                grant=value['requests'][prior].get('resolution') or {}
                if count and grant.get('consumed_by')!=identity:
                    if not self._authorization_current(value,prior):raise PlanningJournalError('Authorization consumed before physical submission')
                    grant['consumed_by']=identity
            # Preserve the observed physical count unless transport proves no submission.
            if count>row['count']:
                row['count']=count
            row['physical_count']=count
            if count:row['status']='submitted'
            write_json(self.path,value)

    def settle(self,identity,*,known_unsent=False,result_path='',rejected=False,result_sha256='',unsent_trace=None):
        if rejected and (known_unsent or not result_path):raise PlanningJournalError('Rejection needs a received, bound response')
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();row=value['requests'][identity]
            if not known_unsent and row['status'] in {'received','rejected','retry_authorized','closed'} and not result_path:return
            if known_unsent:
                proven = False
                if unsent_trace is not None:
                    saved = self._verified_transport(identity,unsent_trace,body_required=False)
                    proven = bool(saved and saved[1].get('stage')=='not_sent'
                                  and saved[1].get('submission_proof')=='connect_failed_before_headers'
                                  and row.get('physical_count') in (None,0,1) and row['count'] <= 1)
                if (row['status'] not in {'reserved','unknown','not_sent','submitted'}
                        or not proven and (row.get('physical_count') not in (None,0) or row['status']=='submitted')):
                    raise PlanningJournalError('A submitted/received request cannot be refunded')
                row.update(status='not_sent', count=0, physical_count=0)
                if proven:row['submission_proof']='connect_failed_before_headers'
                row.pop('recovery_issue',None)
                for previous in row.get('replaces', ()):
                    grant = value['requests'][previous].get('resolution', {})
                    if grant.get('consumed_by') == identity:grant.pop('consumed_by')
            else:
                if row.get('result_path','').endswith(_HTTP_RECEIPTS) and result_path and not result_path.endswith(_HTTP_RECEIPTS):
                    return
                prior=row.get('resolution') or {}
                if result_path and prior.get('original_outcome')=='unknown' and not prior.get('consumed_by'):
                    row.setdefault('resolution_history',[]).append(row.pop('resolution'))
                status='rejected' if rejected else 'received' if result_path else 'unknown'
                if status=='unknown' and row['status']==status and row.get('awaiting_original'):return
                if status=='unknown':row['awaiting_original']=True
                row['status']=status
                if result_path:
                    row['result_path']=result_path
                    row.pop('result_sha256',None)
                    if result_sha256:row['result_sha256']=result_sha256
                    row.pop('recovery_issue',None)
            write_json(self.path,value)

    def save_transport(self, identity, trace, stage, evidence, body):
        """Checkpoint received HTTP bytes before parsing them or touching model health."""
        row = self.read()['requests'][identity]
        proof = {**evidence, 'local_request_id': identity, 'child': self.child, 'scope_key': self.scope_key,
                 'context_id': input_revision_id(row['context']), 'prompt_sha256': file_sha256(trace/'request.txt'),
                 'stage': stage, 'observed_at': utc_now()}
        if stage=='submission_started':
            with process_file_lock(self.path.with_suffix('.lock')):
                value=self.read();current=value['requests'][identity]
                if current.get('submission') or current['status'] not in {'reserved','submitted'}:
                    raise PlanningJournalError('This original planning POST already crossed its send boundary')
                current['submission']=proof
                write_json(self.path,value)
            return
        if body is None:
            write_json(trace/'http_transport.json', proof)
            return
        if proof.get('response_complete') is not True or proof.get('response_bytes') != len(body):
            raise PlanningJournalError('Only a complete HTTP body can settle this planning attempt')
        proof['body_sha256'] = hashlib.sha256(body).hexdigest()
        receipt = trace/'http_response.receipt'
        with process_file_lock(self.path.with_suffix('.lock')):
            if receipt.is_file() and proof.get('response_source')=='authenticated_stored_completion':
                saved=self._verified_transport(identity,trace,body_required=True)
                if saved and self._received_status(saved[1]['http_status'],saved[2])!='unknown':
                    if saved[2]==body:return
                    raise PlanningJournalError('Original request already has a different completed body')
                receipt=trace/'stored_response.receipt'
            if receipt.exists():raise PlanningJournalError('The original physical response is already sealed')
            write_bytes_atomic(receipt, json.dumps(proof,sort_keys=True).encode()+b'\n'+body)

    def _verified_transport(self, identity, trace, *, body_required):
        from .vision_gemini_client import request_key_for_planning
        row = self.read()['requests'][identity]
        path = (trace/('stored_response.receipt' if (trace/'stored_response.receipt').is_file() else 'http_response.receipt')
                if body_required else trace/'http_transport.json')
        submission=row.get('submission') if not body_required else None
        if not path.is_file() and not submission:
            return None
        if body_required:
            if path.stat().st_size > 32*1024*1024:
                raise PlanningJournalError('Saved planning response is outside its byte bound')
            head, sep, body = path.read_bytes().partition(b'\n')
            proof = json.loads(head)
            if (not sep or proof.get('response_complete') is not True or proof.get('response_bytes') != len(body)
                    or proof.get('body_sha256') != hashlib.sha256(body).hexdigest() or proof.get('stage')!='body_received'):
                raise PlanningJournalError('Saved planning response is partial or changed')
            if row.get('result_path','').endswith('/'+path.name) and row.get('result_sha256')!=file_sha256(path):
                raise PlanningJournalError('Sealed planning response fingerprint changed')
        else:
            try:proof=read_json(path) if path.is_file() else submission
            except (OSError,ValueError):
                if not submission:raise
                proof=submission
            body=None
            if submission and proof.get('stage')=='prepared':proof=submission
        if (proof.get('local_request_id') != identity or proof.get('child') != self.child
                or proof.get('scope_key') != self.scope_key or proof.get('context_id') != input_revision_id(row['context'])
                or proof.get('client_request_id') != request_key_for_planning(identity)
                or proof.get('prompt_sha256') != file_sha256(trace/'request.txt')
                or row['context'].get('provider') and proof.get('provider') != row['context']['provider']):
            raise PlanningJournalError('Saved HTTP evidence does not belong to this planning request')
        return path, proof, body

    @staticmethod
    def _received_status(status, body):
        try:
            payload=json.loads(body);error=payload.get('error',payload) if isinstance(payload,dict) else {}
            if (200<=status<300 and isinstance(payload,dict) and payload.get('object')=='response'
                    and payload.get('status') in {'failed','cancelled'}):
                return 'rejected'
            codes={str(error[k]) for k in ('type','code') if error.get(k)} if isinstance(error,dict) else set()
        except (ValueError, UnicodeError):
            codes=set()
        rejected = (status in {401,403,404,429} and bool(codes) or status==402 and 'insufficient_balance' in codes
                    or status==503 and 'model_not_found' in codes)
        return 'rejected' if rejected else 'received' if 200<=status<300 else 'unknown'

    def settle_attempt(self,identity,*,job,trace,known_unsent=False):
        """Keep complete rejected/truncated replies distinct from lost replies; never refund a sent call."""
        from .paths import resolve_job_owned_path
        job=Path(job).resolve()
        trace=resolve_job_owned_path(job,trace)
        request=self.read()['requests'][identity]
        if request['context'].get('trace') != trace.relative_to(job).as_posix():
            raise PlanningJournalError('Planning trace does not belong to this request')
        saved=self._verified_transport(identity,trace,body_required=True)
        if saved:
            path, proof, body = saved
            status = self._received_status(proof['http_status'],body)
            if status=='unknown':
                from .service_response import FUNDING_RECOVERY_ACTIONS,provider_request_id
                try:payload=json.loads(body)
                except (ValueError,UnicodeError):payload=None
                error=payload.get('error') if isinstance(payload,dict) else None
                code=error.get('code') if isinstance(error,dict) else None
                if isinstance(code,str) and code in FUNDING_RECOVERY_ACTIONS and 400<=proof['http_status']<600:
                    headers=proof.get('response_headers') or {}
                    detail={'http_status':proof['http_status'],'error_code':code,'next_action':FUNDING_RECOVERY_ACTIONS[code],
                            'supplier_request_id':provider_request_id(headers.get('x-request-id') or headers.get('request-id')
                                                                      or error.get('request_id'),error.get('message','')),
                            'receipt_path':path.relative_to(job).as_posix(),'receipt_sha256':file_sha256(path)}
                    with process_file_lock(self.path.with_suffix('.lock')):
                        value=self.read();row=value['requests'][identity]
                        if row['status'] in {'reserved','submitted','unknown'} and not self._confirmed_failure(row):
                            if row.get('response_error')!=detail or row['status']!='unknown':
                                row.update(response_error=detail,status='unknown')
                                write_json(self.path,value)
                    return True
            if status=='received':
                events_path=trace/'attempts.json'
                events=read_json(events_path) if events_path.is_file() else []
                if not any(event.get('status') in {'success','validation_failure','json_syntax','output_limit'} for event in events):
                    from .vision_gemini_client import saved_vision_attempt
                    from .visual_semantics import _attempt_trace
                    _,record=_attempt_trace(events_path)
                    record(saved_vision_attempt(body,proof))
            if status!='unknown':
                self.settle(identity,result_path=path.relative_to(job).as_posix(),rejected=status=='rejected',
                            result_sha256=file_sha256(path))
                return True
        if not saved:
            transport=self._verified_transport(identity,trace,body_required=False)
            if transport and transport[1].get('stage')=='not_sent' and transport[1].get('submission_proof')=='connect_failed_before_headers':
                if request['status'] in {'reserved','submitted','unknown','not_sent'}:
                    self.settle(identity,known_unsent=True,unsent_trace=trace)
                return True
            before_post=not request.get('submission') and (not transport or transport[1]['stage']=='prepared')
            if before_post and (known_unsent or request['context'].get('durable_send') and request.get('physical_count') in (None,0)):
                self.settle(identity,known_unsent=True);return True
        attempts=trace/'attempts.json'
        events=read_json(attempts) if attempts.is_file() else []
        last=events[-1] if events else {}
        transport=last.get('transport') or {}
        complete=transport.get('response_complete',last.get('status') in {'success','validation_failure','json_syntax','output_limit'}) is True
        raw=resolve_job_owned_path(job,attempts.parent/last['raw_response_path']) if last.get('raw_response_path') else None
        if complete and raw and raw.is_file():
            body=raw.read_bytes();digest=hashlib.sha256(body).hexdigest()
            if digest!=last.get('response_body_sha256'):raise PlanningJournalError('Planning response trace changed')
            status=self._received_status(transport.get('http_status',200),body)
            if status!='unknown':
                self.settle(identity,result_path=raw.relative_to(job).as_posix(),rejected=status=='rejected',result_sha256=digest);return True
        # No known outcome may be inferred from diagnostic prose, lack of log rows, or a 5xx body.
        self.settle(identity);return False

    def recover_received_attempts(self,job,*,roles=None):
        for identity,row in self.read()['requests'].items():
            owned=set(row.get('context',{}).get('roles') or [])
            if roles is not None and owned and not owned.intersection(roles):continue
            trace=row.get('context',{}).get('trace')
            if (trace and (row['status'] in {'reserved','submitted','unknown','retry_authorized','closed'}
                           or row['status']=='not_sent' and row['count'] and row.get('submission_proof')=='connect_failed_before_headers'
                           or row.get('result_path','').endswith(_HTTP_RECEIPTS))
                    and not (row.get('resolution') or {}).get('consumed_by')
                    and (row.get('resolution') or {}).get('original_outcome','unknown')=='unknown'):
                try:
                    self.settle_attempt(identity,job=Path(job).resolve(),trace=trace,known_unsent=row.get('physical_count')==0)
                except (OSError, ValueError, PlanningJournalError) as exc:
                    self.record_recovery_issue(identity,str(exc))

    def record_recovery_issue(self,identity,message):
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();row=value['requests'][identity]
            if row.get('recovery_issue')==message:return
            row['recovery_issue']=message
            write_json(self.path,value)

    @staticmethod
    def idle_originals(job,snapshot,*,only=None):
        from .paths import resolve_job_owned_path
        for key,row in snapshot['requests'].items():
            if only and key!=only:continue
            if (row.get('resolution') or {}).get('consumed_by') or row.get('arrival_dispatched'):continue
            status=row['status']
            if (status not in {'reserved','submitted','unknown','closed','retry_authorized'} and not row.get('awaiting_original')
                    and not (key==only and status in {'received','rejected','not_sent'})):continue
            if not row.get('context',{}).get('trace'):continue
            trace=resolve_job_owned_path(job,row['context']['trace'])
            late=(row['status'] in {'retry_authorized','closed'} and (row.get('resolution') or {}).get('original_outcome')=='unknown'
                  and (trace/'http_response.receipt').is_file())
            if status in {'closed','retry_authorized'} and not late and not (row.get('resolution') or {}).get('official_model'):continue
            yield key,trace,late

    def recover_idle_requests(self,job,*,queue,now,active=lambda:True,only=None,settings=None,lock=nullcontext):
        """On the idle original order, recover bytes first and wake only their bound scope."""
        from .planning_lookup import retrieve
        due=[]
        for key,trace,late in self.idle_originals(job,self.read(),only=only):
            if not active():break
            try:
                with lock():
                    row=self.read()['requests'][key]
                    if not active() or row.get('arrival_dispatched') or (row.get('resolution') or {}).get('consumed_by'):continue
                    if late or row['status'] in {'reserved','submitted','unknown'}:
                        if not row.get('awaiting_original'):
                            with process_file_lock(self.path.with_suffix('.lock')):
                                value=self.read();value['requests'][key]['awaiting_original']=True;write_json(self.path,value)
                        self.settle_attempt(key,job=job,trace=trace,known_unsent=row.get('physical_count')==0)
                        row=self.read()['requests'][key]
                grant=row.get('resolution') or {}
                waiting_original=(row['status']=='unknown' or row['status']=='retry_authorized'
                                  and grant.get('original_outcome')=='unknown' and not grant.get('consumed_by'))
                if waiting_original and self._railway_timeout(key,trace,row):
                    when=self._check_railway_original(key,job,trace,now,settings=settings)
                    if when:due.append(when)
                    row=self.read()['requests'][key]
                elif row['status']=='unknown' and not (trace/'http_response.receipt').exists():
                    transport=self._verified_transport(key,trace,body_required=False)
                    if transport and active():
                        when=retrieve(self,key,trace,transport[1],now=now,settings=settings)
                        if when:due.append(when)
                        if (trace/'http_response.receipt').is_file():
                            with lock():
                                row=self.read()['requests'][key]
                                if not active() or (row.get('resolution') or {}).get('consumed_by'):continue
                                self.settle_attempt(key,job=job,trace=trace)
                                row=self.read()['requests'][key]
                replacement=(row['status']=='retry_authorized' and (row.get('resolution') or {}).get('official_model')
                             and self._authorization_current(self.read(),key))
                if (not replacement and (row['status'] not in {'received','rejected','not_sent'} or row.get('resolution'))
                        or not active() or not queue):continue
                queue(self.work_intent(self.child, key, row))
            except (OSError,ValueError,KeyError) as exc:
                self.record_recovery_issue(key,str(exc)[:350])
        return min(due,default=None)

    def dispatched_arrival(self,key,evidence):
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();row=value['requests'][key]
            if self.arrival_evidence(row)==evidence and row.get('arrival_dispatched')!=evidence:
                row['arrival_dispatched']=evidence;write_json(self.path,value)

    @staticmethod
    def recovery_status(job,identity,row):
        from .paths import resolve_job_owned_path
        proof=row.get('submission') or {}
        checked=None
        if row['context'].get('trace'):
            path=resolve_job_owned_path(job,Path(row['context']['trace'])/'result_lookup.json')
            if path.is_file():
                try:state=read_json(path)
                except (OSError,ValueError):state={}
                if not isinstance(state,dict):state={}
                if state.get('local_request_id')==identity:
                    checked={k:state[k] for k in ('result','attempt','next_at','http_status') if k in state}
        return {'lookup':proof.get('result_lookup') or 'supplier_export','last_lookup':checked,
                'supplier_outcome':(row.get('provider_result') or {}).get('outcome'),
                'has_original_body':bool(row.get('result_path')),'arrival_dispatched':bool(row.get('arrival_dispatched'))}

    @staticmethod
    def arrival_evidence(row):
        outcome=(row.get('resolution') or {}).get('original_outcome',row['status'])
        return input_revision_id([outcome,row.get('result_sha256'),row.get('result_path'),row.get('provider_result')])

    @classmethod
    def work_intent(cls, child, key, row):
        roles = sorted(set(cls.replacement_roles(row) if row['status']=='retry_authorized' else row['context'].get('roles') or []))
        intent = dict(authority='planning_receipt', child=child, role=roles[0] if roles else '',
                      roles=roles, request_id=key, evidence=cls.arrival_evidence(row), reason='Original planning request reconciled')
        if row['status'] == 'retry_authorized':
            intent.update(authorization_id=row['resolution']['authorization_id'], reason='One replacement of the original planning request')
        return intent

    def _original_wire_match(self,job,identity,detail,model):
        """Older gateways may identify an exact POST by wire digest and their own ingress timestamp."""
        from datetime import datetime
        from .paths import resolve_job_owned_path
        digest=detail.get('request_body_sha256')
        if not isinstance(digest,str) or len(digest)!=64 or not detail.get('request_received_at'):return False
        stamp=datetime.fromisoformat(detail['request_received_at'])
        if stamp.tzinfo is None:return False
        owners=[]
        for journal in self.path.parent.parent.glob('*/attempt_budget.json'):
            for key,row in read_json(journal)['requests'].items():
                if row.get('physical_count')==0 or not row.get('created_at') or not row['context'].get('trace'):continue
                delta=(stamp-datetime.fromisoformat(row['created_at'])).total_seconds()
                if delta<0:continue
                path=resolve_job_owned_path(job,Path(row['context']['trace'])/'attempts.json')
                for event in read_json(path) if path.is_file() else []:
                    wire=event.get('transport') or {}
                    if (event.get('model')==model and wire.get('request_body_sha256')==digest and wire.get('endpoint_path',detail['request_path'])==detail['request_path']
                            and wire.get('request_body_sent_ms') is not None and isinstance(event.get('elapsed_ms'),(int,float))
                            and delta*1000<=event['elapsed_ms']):
                        owners.append((journal,key))
        return owners==[(self.path,identity)]

    def import_provider_export(self, job, identity, export, *, response_body=None, source_provider='',settings=None):
        """Match a supplier record to one original POST before using its outcome or bytes."""
        from .paths import resolve_job_owned_path
        row = self.read()['requests'][identity]
        provider=row['context'].get('provider')
        if source_provider and source_provider!=provider:return None
        trace = resolve_job_owned_path(job, row['context']['trace'])
        saved = self._verified_transport(identity,trace,body_required=True) or self._verified_transport(identity,trace,body_required=False)
        path = trace/'attempts.json'
        events = read_json(path) if path.is_file() else []
        checkpoints = ([saved[1]] if saved else []) + [
            {**(event.get('transport') or {}), 'model': event.get('model')}
            for event in events if not (event.get('transport') or {}).get('durable_checkpoint')]
        legacy={}
        if (not checkpoints and source_provider and row.get('physical_count') and (trace/'request.txt').is_file()
                and row['status']!='not_sent'):
            from .planning_lookup import original_route
            from .vision_gemini_client import request_key_for_planning, _client_token_limit
            from urllib.parse import urlsplit
            bound=original_route(source_provider,settings)
            if bound:
                client,url=bound
                legacy=dict(provider=source_provider,model=client['model'],protocol=client['protocol'],
                            endpoint_path=urlsplit(url).path,client_request_id=request_key_for_planning(identity),
                            max_output_tokens=_client_token_limit(client),response_source='supplier_export_with_echo')
                checkpoints.append(legacy)
        matches = {}
        with Path(export).open(encoding='utf-8-sig',newline='') as handle:
            for entry in csv.DictReader(handle):
                try:
                    detail=json.loads(entry.get('详情') or '{}')
                    request_id=entry['Request ID'].strip()
                    upstream_id=entry.get('上游请求 ID','').strip()
                    explicit_client_id=detail.get('client_request_id')
                    model=entry['模型']
                    route=detail.get('request_path','')
                    if not request_id or not model or not route:continue
                    for proof in checkpoints:
                        headers=proof.get('response_headers') or {}
                        if proof.get('model')!=model or proof.get('endpoint_path',route)!=route:continue
                        response_ids={headers.get('x-request-id'),headers.get('request-id')}
                        if (request_id in response_ids or upstream_id and upstream_id in response_ids|{headers.get('x-upstream-request-id')}
                                or explicit_client_id and explicit_client_id==proof.get('client_request_id') and not proof.get('client_id_derived_locally')
                                or proof.get('request_body_sha256') and proof['request_body_sha256']==detail.get('request_body_sha256')
                                and self._original_wire_match(job,identity,detail,model)):
                            break
                    else:
                        continue
                    charge=Decimal(entry['额度'])
                    tokens=[int(entry[key]) for key in ('输入 Tokens','输出 Tokens')]
                    if not charge.is_finite() or charge<0 or min(tokens)<0:continue
                    status=int(detail.get('status_code',200 if entry['日志类型']=='消费' else 0))
                    kind=entry['日志类型']
                    if kind=='消费' and 200<=status<300:
                        outcome='completed'
                    elif kind=='错误' and 400<=status<600:
                        outcome='failed'
                    else:
                        continue
                    fact={'request_id':request_id,'upstream_request_id':upstream_id,'model':model,'route':route,
                          'outcome':outcome,'status':status,'charge':format(charge.normalize(),'f'),'tokens':tokens,
                          'error_code':str(detail.get('error_code') or ''),
                          'provider_owned_failure':detail.get('provider_owned_failure') is True}
                    if detail.get('response_body_sha256'):fact['response_body_sha256']=detail['response_body_sha256']
                    matches[input_revision_id(fact)]=fact
                except (ValueError, TypeError, KeyError, InvalidOperation, AttributeError):
                    continue
        if not matches:return None
        if len(matches)!=1:raise PlanningJournalError('Provider export has conflicting terminal evidence for this request')
        proof=next(iter(matches.values()))
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();row=value['requests'][identity]
            prior=row.get('provider_result')
            if (prior and any(proof.get(k)!=v for k,v in prior.items()) or row['status']=='not_sent'
                    or row['status']=='received' and proof['outcome']=='failed'):
                raise PlanningJournalError('Provider export contradicts the retained request outcome')
            if row['status'] in {'reserved','submitted','unknown'}:row['awaiting_original']=True
            row['provider_result']=proof
            if prior!=proof and self._confirmed_failure(row) and row['status'] in {'reserved','submitted','unknown','retry_authorized','closed'}:
                old=row.get('resolution') or {}
                if not old.get('consumed_by'):
                    if old:row.setdefault('resolution_history',[]).append(old)
                    row.pop('resolution',None)
                    row['status']='rejected'
                    row.pop('recovery_issue',None)
            if prior!=proof:write_json(self.path,value)
        if response_body:
            if proof['outcome']!='completed' or not proof.get('response_body_sha256'):
                raise PlanningJournalError('Returned bytes require a completed supplier record with its response body SHA-256')
            if Path(response_body).stat().st_size>31*1024*1024:raise PlanningJournalError('Returned planning body exceeds its byte bound')
            body=Path(response_body).read_bytes()
            if hashlib.sha256(body).hexdigest()!=proof['response_body_sha256']:raise PlanningJournalError('Returned bytes differ from the original supplier digest')
            if saved and saved[2] is not None:
                if saved[2]!=body:raise PlanningJournalError('The local and supplier response bodies differ')
            else:
                from .vision_gemini_client import request_key_for_planning
                event=next((e for e in reversed(events) if e.get('model')==proof['model']),{})
                route={**legacy,**(event.get('transport') or {}),**(saved[1] if saved else {})}
                if not route.get('client_request_id'):route['client_id_derived_locally']=True
                route.update(provider=row['context'].get('provider') or event.get('provider'),model=proof['model'],
                    protocol=route.get('protocol') or event['protocol'],endpoint_path=proof['route'],http_status=proof['status'],
                    response_headers={'x-request-id':proof['request_id']},response_complete=True,response_bytes=len(body),
                    elapsed_ms=route.get('elapsed_ms',event.get('elapsed_ms')),max_output_tokens=route.get('max_output_tokens',event.get('max_output_tokens')),
                    client_request_id=request_key_for_planning(identity))
                self.save_transport(identity,trace,'body_received',route,body)
            if not (row.get('resolution') or {}).get('consumed_by'):
                self.settle_attempt(identity,job=job,trace=trace)
        return proof

    @staticmethod
    def _confirmed_failure(row):
        proof=row.get('provider_result') or {}
        return proof.get('outcome')=='failed' and proof.get('provider_owned_failure') is True

    def corrected_output(self,job,request,role):
        from .job import load_job
        from .paths import resolve_job_owned_path
        from .plugin import load_plugin
        from .production_batch import _current_ocr_inventory
        context=request['context']
        original_roles=context.get('roles') or []
        if request['kind']!='tool_calls' or len(original_roles)!=1 or original_roles==[role]:
            raise ValueError('A corrected output requires one prior role with a changed purpose')
        packet=read_json(resolve_job_owned_path(job,Path(context['trace'])/'request_context.json'))
        bound=next((c for c in packet['contexts'] if c['role']==original_roles[0] and c['key'] in context['work_keys']),{})
        source=next((s for s in packet['basis']['sources'] if s['source_id']==(bound.get('draft') or {}).get('source_id')),None)
        if source:
            plugin=load_plugin(load_job(job)['category_id'])
            allocations=_current_ocr_inventory(job,plugin,self.child)
            if any(sha==source['source_sha256'] and role in roles and original_roles[0] not in roles
                   for (_,sha,_),roles in allocations.items()):
                return {'role':role,'source_sha256':source['source_sha256']}
        raise ValueError('The requested output must replace the obsolete role on the same child photograph')

    def resolve_request(self,identity,*,reason,replacement=True,preview=False,allow_same_provider=False,corrected_output=None):
        """Close a provider attempt, retaining its outcome, charge and bounded continuation."""
        if not isinstance(reason,str) or not reason.strip():raise ValueError('Planning resolution needs an explicit reason')
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();row=value['requests'][identity]
            if replacement and (row.get('provider_result') or {}).get('outcome')=='completed' and not row.get('result_path'):
                raise PlanningResponsePending('Supplier completed the original request; recover its body')
            if row['status']=='closed' and not replacement:return row
            outcome=(row.get('resolution') or {}).get('original_outcome',row['status'])
            if row['status'] in {'retry_authorized','closed'}:
                old=row.get('resolution') or {}
                if old.get('consumed_by'):raise PlanningJournalError('Authorization already consumed; resolve the replacement request instead')
                if not old.get('authorization_id'):raise PlanningJournalError('Old authorization consumption is unbound; explicit reconciliation required')
                if replacement and self._authorization_current(value,identity):
                    if old.get('corrected_output')!=corrected_output:
                        raise PlanningJournalError('The existing planning grant already binds its output')
                    return row
                row.setdefault('resolution_history',[]).append(old)
            elif row['status'] not in {'unknown','received','rejected'}:raise PlanningJournalError('Only a settled provider attempt may be resolved')
            ancestors=set();cursor=row
            while cursor.get('replaces'):
                prior=cursor['replaces'][0]
                if prior in ancestors or prior not in value['requests']:raise PlanningJournalError('Invalid replacement chain')
                ancestors.add(prior);cursor=value['requests'][prior]
            row['resolution']={'action':'retry_once' if replacement else 'close','reason':reason.strip(),'at':utc_now(),
                'authorization_id':uuid.uuid4().hex,'request_id':identity,'scope_key':value['scope_key'],
                'original_outcome':outcome,'duplicate_cost_risk_accepted':outcome=='unknown',
                'allow_same_provider':allow_same_provider is True}
            proof=row.get('submission') or {}
            if corrected_output:row['resolution']['corrected_output']=deepcopy(corrected_output)
            if replacement and str(proof.get('endpoint_host') or '').lower().endswith('.up.railway.app') and proof.get('model'):
                row['resolution']['official_model']=proof['model']
            row['status']='retry_authorized' if replacement else 'closed'
            if not preview:write_json(self.path,value)
            return row

    def _railway_timeout(self,key,trace,row):
        if row.get('physical_count')!=1 or row.get('recovery_issue') or row.get('response_error'):return False
        proof=row.get('submission') or {}
        if not str(proof.get('endpoint_host') or '').lower().endswith('.up.railway.app'):return False
        original=self._verified_transport(key,trace,body_required=False)
        if not original:return False
        sealed=self._verified_transport(key,trace,body_required=True)
        if sealed:return sealed[1].get('http_status') in {408,504,524}
        path=trace/'attempts.json'
        return path.is_file() and any(e.get('status')=='timeout_failure' and e.get('provider')==proof['provider']
            and (e.get('transport') or {}).get('admission_id')==proof.get('admission_id') and proof.get('admission_id')
            for e in read_json(path))

    def _check_railway_original(self,key,job,trace,now,*,settings=None):
        from .planning_lookup import retrieve
        proof=self._verified_transport(key,trace,body_required=False)[1]
        due=retrieve(self,key,trace,proof,now=now,settings=settings)
        self.settle_attempt(key,job=job,trace=trace)
        # An older explicit grant may predate route binding. A GET alone grants nothing.
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read()
            if self._authorization_current(value,key) and not value['requests'][key]['resolution'].get('official_model'):
                value['requests'][key]['resolution']['official_model']=proof['model']
                write_json(self.path,value)
        return due

    def reconcile_requests(self,job,*,roles=None):
        """Consume original receipts before releasing a scoped replacement."""
        self.recover_received_attempts(job,roles=roles)
        from .paths import resolve_job_owned_path
        value=self.read();selected=set(roles or ())
        for key,row in value['requests'].items():
            grant=row.get('resolution') or {}
            if (row['status']!='unknown' and not (row['status']=='retry_authorized' and grant.get('original_outcome')=='unknown'
                    and not grant.get('consumed_by')) or not row['context'].get('trace')
                    or row['kind']=='tool_calls' and selected and not selected.intersection(row['context'].get('roles') or [])):continue
            try:
                trace=resolve_job_owned_path(job,row['context']['trace'])
                if self._railway_timeout(key,trace,row):self._check_railway_original(key,job,trace,time.time())
            except (OSError,ValueError,KeyError) as exc:
                self.record_recovery_issue(key,str(exc)[:350])

    def _original_reply(self,key,job,trace,kind,roles):
        if kind=='tool_calls':
            from .planning_feedback import recover_tool_decision
            packets={r:recover_tool_decision(job,trace,s['dispatch_context']) for r,s in (roles or {}).items()
                     if r in self.read()['requests'][key]['context'].get('roles',[])}
            if packets and all(packets.values()):
                for role in packets:roles[role]['dispatch_trace']=trace.relative_to(job).as_posix()
                return key,trace,packets
        else:
            from .paths import resolve_job_owned_path
            for e in reversed(read_json(trace/'attempts.json')):
                if e.get('status')=='success' and e.get('response_path'):
                    return key,trace,resolve_job_owned_path(trace,e['response_path']).read_text(encoding='utf-8')
        raise PlanningResponsePending(f'Original body recovered; its bound planner must consume it: {key}')

    def execute_request(self,kind,*,job,trace,context,invoke,roles=None,records=None,replacement_for=None):
        """Each submitted request gets its own receipt. Try each available route once."""
        from .vision_gemini_client import gemini_clients,ordered_gemini_clients
        from .model_call_health import model_provider_cooldown_active
        from .service_response import request_admission_scope
        from .paths import resolve_job_owned_path
        job=Path(job);trace=Path(trace)
        prior=self.read()
        before=self.blocking_requests(context,value=prior)+[k for k,r in prior['requests'].items()
            if r['kind']==kind and self._authorization_current(prior,k) and self._remaining_scope(prior,r,set(context.get('roles') or []))]
        self.reconcile_requests(job,roles=context.get('roles'))
        value=self.read();selected=set(context.get('roles') or [])
        for key in dict.fromkeys([*before,*([replacement_for] if replacement_for else [])]):
            original=value['requests'][key];scope=original['context']
            if original['status']=='received' and original['kind']==kind:
                if any(scope.get(k)!=context.get(k) for k in ('initial_key','work_keys')):raise PlanningResponsePending('Recovered body belongs to its original planning inputs')
                return self._original_reply(key,job,resolve_job_owned_path(job,scope['trace']),kind,roles)
        if replacement_for and not self._authorization_current(value,replacement_for):
            raise PlanningResponsePending('A different worker already owns this planning disposition')
        pending=self.pending_request_ids(value,selected,kind='plan' if kind=='plan' else None)
        if pending:
            raise PlanningResponsePending(f'Original planning request awaits reconciliation: {pending[0]}',
                                          value['requests'][pending[0]].get('response_error'))
        scoped={k:r for k,r in value['requests'].items() if r['kind']==kind and set(r['context'].get('roles') or [])==selected}
        if context.get('initial_key') or context.get('work_keys'):
            for key,r in reversed(scoped.items()):
                if (r['status']=='received' and not r.get('semantic_error') and not r.get('resolution') and
                        any((value['requests'][p].get('resolution') or {}).get('official_model') for p in r.get('replaces',())) and
                        all(r['context'].get(k)==context.get(k) for k in ('initial_key','work_keys'))):
                    return self._original_reply(key,job,resolve_job_owned_path(job,r['context']['trace']),kind,roles)
        if scoped and not any(self._authorization_current(value,k) for k in scoped):
            identity,row=next(reversed(scoped.items()))
            if row['status']=='rejected' and not row.get('resolution') and (self._confirmed_failure(row) or row.get('result_path')):
                self.resolve_request(identity,reason='Continue after verified terminal supplier failure')
        value=self.read();previous=[];grant=None
        for key,row in value['requests'].items():
            if (row['kind']!=kind or not self._remaining_scope(value,row,selected)
                    or not self._authorization_current(value,key)):continue
            grant=key
            while row not in previous:
                previous.append(row)
                if not row.get('replaces'):break
                row=value['requests'][row['replaces'][0]]
        excluded={r['context'].get('provider') for r in previous if not r['context'].get('dispatch_binding')}
        for row in previous:
            path=row.get('context',{}).get('trace')
            if path:
                attempts=resolve_job_owned_path(job,Path(path)/'attempts.json')
                if attempts.is_file():
                    excluded.update(e.get('provider') for e in read_json(attempts)
                                    if e.get('status')!='queue_unavailable' and (e.get('transport') or {}).get('request_outcome')!='not_sent'
                                    and (not row['context'].get('dispatch_binding') or e.get('provider')!=row['context'].get('provider')))
        clients=ordered_gemini_clients(gemini_clients(client_scope='visual_planning'),'',[],client_scope='visual_planning')
        from .planning_lookup import lookup_binding, verified_lookup
        bindings={c.get('name'):lookup_binding(c) for c in clients}
        used={bindings[n] for n in excluded if n in bindings}
        used.update(r['context'].get('dispatch_binding') for r in previous)
        if any((r.get('resolution') or {}).get('allow_same_provider') is True
               and self._authorization_current(value,key)
               for key,r in value['requests'].items() if r in previous):
            excluded.clear()
            used.clear()
        alternatives=[]
        from urllib.parse import urlsplit
        official=next((r['resolution']['official_model'] for r in previous if (r.get('resolution') or {}).get('official_model')),None)
        recoverable={client.get('name') for client in clients if verified_lookup(client)}
        for client in sorted(clients,key=lambda c:c.get('name') in recoverable,reverse=True):
            if official and (urlsplit(client.get('base_url','')).netloc!='api.openai.com'
                    or urlsplit(client['base_url']).scheme!='https' or client.get('model')!=official):continue
            physical=bindings[client.get('name')]
            if client.get('name') not in excluded and physical not in used:
                alternatives.append(client);used.add(physical)
        candidates=[str(c.get('name') or '') for c in alternatives
            if not model_provider_cooldown_active(scope='visual_planning',provider=str(c.get('name') or ''),model=str(c.get('model') or ''))]
        if official:candidates=candidates[:1]
        if alternatives and not candidates:
            from .vision_errors import VisionRequestError
            raise VisionRequestError('visual_planning','provider_cooldown','Planning alternatives are cooling down; no request sent',
                metadata={'physical_request_count':0,'attempts':[]})
        if official and not candidates:raise PlanningResponsePending('Official planning route unavailable; the original authorization is retained')
        if not clients:candidates=['']  # The existing client reports missing configuration before submission.
        if not candidates:
            for identity,row in self.read()['requests'].items():
                if row['kind']==kind and self._authorization_current(self.read(),identity):
                    if set(row.get('context',{}).get('roles') or [])==selected:
                        self.resolve_request(identity,reason='No different configured planning route remains',replacement=False)
            raise PlanningRecoveryExhausted('No different configured planning route remains for the original request')
        for index,provider in enumerate(candidates):
            dispatch=trace if index==0 else trace.parent/('work-'+uuid.uuid4().hex)
            dispatch.mkdir(parents=True,exist_ok=True)
            bound={**context,'trace':dispatch.relative_to(job).as_posix(),'provider':provider,'durable_send':True}
            if provider in bindings:bound['dispatch_binding']=bindings[provider]
            if roles:
                for role in selected:roles[role]['dispatch_trace']=bound['trace']
            identity=self.reserve(kind,context=bound,roles=roles,records=records,expected_grant=grant)
            try:
                def checkpoint(stage,evidence,body):
                    self.save_transport(identity,dispatch,stage,evidence,body)
                with request_admission_scope(self.path,identity,transport_observer=checkpoint,another_route=index+1<len(candidates)):
                    result=invoke(identity,dispatch,provider)
                if (dispatch/'http_response.receipt').is_file():
                    self.settle_attempt(identity,job=job,trace=dispatch)
                return identity,dispatch,result
            except Exception as exc:
                from .image_provider_common import ProviderQueueUnavailable
                row=self.read()['requests'][identity]
                try:
                    self.settle_attempt(identity,job=job,trace=dispatch,known_unsent=row.get('physical_count')==0
                                        or row.get('physical_count') is None and isinstance(exc,ProviderQueueUnavailable))
                except (OSError,ValueError,PlanningJournalError) as recovery_error:
                    self.record_recovery_issue(identity,str(recovery_error))
                    raise PlanningResponsePending(f'Original planning receipt needs recovery: {identity}') from recovery_error
                row=self.read()['requests'][identity]
                if row['status']=='not_sent' and index+1<len(candidates):
                    from .vision_errors import VisionRequestError
                    if row.get('submission_proof') or isinstance(exc,(VisionRequestError,ProviderQueueUnavailable)):continue
                if row['status']=='unknown':
                    if self._railway_timeout(identity,dispatch,row):
                        self._check_railway_original(identity,job,dispatch,time.time())
                        row=self.read()['requests'][identity]
                        if row['status']=='received':return self._original_reply(identity,job,dispatch,kind,roles)
                    raise PlanningResponsePending(f'Original planning request awaits reconciliation: {identity}',row.get('response_error')) from exc
                if row['status']=='received' and (dispatch/'http_response.receipt').is_file():
                    raise  # Retain the exact reply for parser/owner recovery after interruption.
                if row['status'] not in {'received','rejected'}:raise
                more=index+1<len(candidates)
                disposition=self.resolve_request(identity,reason='Planning attempt failed; continue on a different route',replacement=more)
                if more and disposition['resolution'].get('official_model'):
                    return self.execute_request(kind,job=job,trace=trace.parent/('work-'+uuid.uuid4().hex),
                                                context=context,invoke=invoke,roles=roles,records=records,replacement_for=identity)
                if more:grant=identity
                if not more:raise PlanningRecoveryExhausted('Planning routes exhausted; original result closed and retained') from None

    def semantic_error(self,identity,message):
        with process_file_lock(self.path.with_suffix('.lock')):
            value=self.read();value['requests'][identity]['semantic_error']=str(message);write_json(self.path,value)

def journal_path(job,child):
    # Historical supplier receipts bind this pathname as their request journal.
    return Path(job)/'reports/visual_design_kit_traces'/child/'attempt_budget.json'
