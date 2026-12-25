"""Durable transport receipts, not candidate or job authority."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import Any
import uuid
import json
from datetime import datetime, timezone, timedelta

from .process_lock import process_file_lock

from .io import file_sha256, read_json, write_bytes_atomic, write_json
from .paths import resolve_job_owned_path
from .status import input_revision_id
from .image_provider_common import CandidateCommitError, ImageOutputRejected, ProviderTransportError, ReceiptDispositionRequired
from .imagegen_artifacts import IMAGE_RESPONSE_MAX_BYTES, IMAGE_OUTPUT_MAX_BYTES
from .image_reference_context import reference_semantics

RESPONSE_SCHEMA = 'image-response-v1'


def image_receipt_status(row: dict[str, Any]) -> str:
    status = row['status']
    if (status == 'known_failure' and (row.get('resolution') or {}).get('action') == 'confirmed_not_generated'
            and row.get('known_not_executed') is not True):
        return 'submitted'
    return status


def response_binding(task: dict[str, Any]) -> str:
    return input_revision_id({**{key: task.get(key) for key in (
        'logical_task_id', 'task_fingerprint', 'candidate_revision', 'prompt')},
        'attachments': [{key: row[key] for key in ('kind', 'source_id', 'sha256','measurement_panel','detail_panel') if key in row}
                        for row in task.get('generation_references', [])]})


def response_directory(task: dict[str, Any]) -> Path:
    return resolve_job_owned_path(task['job_dir'], 'reports/image_responses/' + response_binding(task))


def _pending_responses(directory: Path, logical_id: str, *, reconcile: bool = True) -> list[tuple[Path, dict[str, Any]]]:
    records = []
    for path in sorted(directory.parent.glob('*/*.json') if logical_id else directory.glob('*.json')):
        try:
            row = read_json(path)
            if not isinstance(row,dict):raise ValueError('Image receipt must be an object')
        except (OSError, ValueError) as exc:
            if path.parent == directory:
                raise CandidateCommitError(f'Response receipt cannot be read: {path}: {exc}') from exc
            continue
        if path.parent == directory or (logical_id and row.get('request_audit', {}).get('logical_task_id') == logical_id):
            if row.get('schema') != RESPONSE_SCHEMA or row.get('binding') != path.parent.name:
                raise CandidateCommitError(f'Response receipt identity is invalid: {path}')
            current = _reconcile_saved_bytes(path, row) if reconcile else {**row,'status':image_receipt_status(row)}
            proof = confirmed_provider_failure(path,current)
            records.append((path, {**current,'status':'known_failure','provider_failure':proof} if proof else current))
    # The submitted replacement is the single durable authority. A crash before
    # this record is written leaves the old authorization active.
    identities = {(path.parent.name, path.name): row for path, row in records}
    replaced = set()
    for path, row in records:
        if row['status'] == 'prepared':
            continue
        origin_binding = row.get('replaces_binding', path.parent.name)
        for name in row.get('replaces', []):
            origin = identities.get((origin_binding, name))
            if origin_binding != path.parent.name and (not origin or not logical_id
                    or origin.get('request_audit', {}).get('logical_task_id') != logical_id
                    or row.get('request_audit', {}).get('logical_task_id') != logical_id):
                raise CandidateCommitError(f'Cross-binding replacement identity is invalid: {path}')
            replaced.add((directory.parent / origin_binding, name))
    submitted = {(path.parent, path.name) for path, row in records
                 if row['status'] in {'submitted', 'received', 'finalized', 'rejected_content', 'output_rejected', 'resend_authorized'}
                 or (row['status'] == 'superseded' and row.get('resolution', {}).get('action') == 'approve_one_resend')
                 or (row['status'] == 'known_failure' and row.get('request_audit', {}).get('endpoint'))}
    replaced.update((path.parent, path.name) for path, row in records
                    if (path.parent, row.get('replacement_receipt')) in submitted)
    records = [(path, {**row, 'status': 'resend_authorized' if row.get('resolution', {}).get('action') == 'approve_one_resend'
                       else 'submitted'} if row['status'] == 'superseded' and (path.parent, path.name) not in replaced
                else row) for path, row in records]
    records = [(path, {**row, 'status': 'superseded'} if (path.parent, path.name) in replaced
                and row['status'] == 'resend_authorized' else row) for path, row in records]
    return records


def _reconcile_saved_bytes(path: Path, row: dict[str, Any], *, persist=True) -> dict[str, Any]:
    if row.get('schema') != RESPONSE_SCHEMA or row.get('binding') != path.parent.name:
        raise CandidateCommitError(f'Response receipt identity is invalid: {path}')
    row = {**row, 'status': image_receipt_status(row)}
    if row['status'] not in {'submitted', 'received', 'resend_authorized', 'superseded'}:
        return row
    if (row.get('output_rejection') and row['status'] in {'resend_authorized', 'superseded'}
            and (row.get('resolution') or {}).get('action') == 'approve_one_resend'):
        return row  # Explicitly disposed rejected bytes remain evidence, not a recoverable output.
    if (row.get('resolution') or {}).get('result_unavailable_confirmed'):
        body = path.with_suffix('.http')
        if (not body.is_file() or file_sha256(body) != row.get('body_sha256')
                or row['resolution'].get('evidence_body_sha256') != row.get('body_sha256')):
            raise CandidateCommitError('Disposed unavailable-result evidence changed; replacement is not authorized')
    changed = False
    # Atomically saved image bytes are the completed local result. A leftover
    # envelope is only needed when the original image has not been decoded.
    for suffix, field in (('.bin', 'raw'), ('.http', 'body')):
        raw = path.with_suffix(suffix)
        maximum = IMAGE_RESPONSE_MAX_BYTES if suffix == '.http' else IMAGE_OUTPUT_MAX_BYTES
        if raw.is_file() and raw.stat().st_size > maximum:
            row.update(status='output_rejected', output_rejection=f'Saved {suffix} exceeds {maximum} bytes')
            if persist:write_json(path, row)
            return row
        if not raw.is_file():
            continue
        if row.get(field + '_sha256'):
            if suffix == '.bin':break
            continue
        try:
            if suffix == '.bin':
                from PIL import Image
                with Image.open(raw) as image:
                    image.verify()
            else:
                payload = json.loads(raw.read_text(encoding='utf-8'))
                if not isinstance(payload, (dict, list)) or not payload:
                    raise ValueError('Empty/non-object response')
        except (OSError, ValueError) as exc:
            raise CandidateCommitError(f'Saved response bytes need reconciliation: {path.name}: {type(exc).__name__}') from exc
        row.update({field + '_sha256': file_sha256(raw), field + '_bytes': raw.stat().st_size})
        row['status'] = 'received' if suffix == '.bin' else 'submitted'
        changed = True
        if suffix == '.bin':break
    if changed and persist:
        write_json(path, row)
    return row


def _remaining_submissions(directory, records):
    # Only new orders freeze a per-image budget. A queue wait has no POST marker.
    metadata=directory.parents[2]/'job.json'
    retries=read_json(metadata).get('image_generation_retries') if metadata.is_file() else None
    if type(retries) is not int or retries not in (1,2,3):return None
    return max(0,1+retries-sum(bool(r.get('submitted_at')) for p,r in records if p.parent==directory))


def _authorization_current(row: dict) -> bool:
    resolution = row.get('resolution') or {}
    if resolution.get('action') != 'approve_one_resend' or resolution.get('duplicate_charge_risk_accepted') is not True:
        return False
    if resolution.get('authorization_source')=='order_timeout':
        return bool(resolution.get('authorization_id') and resolution.get('binding')==row.get('binding'))
    try:
        expires=datetime.fromisoformat(resolution['expires_at'])
        return bool(resolution.get('authorization_source') == 'operator' and resolution.get('authorization_id')
            and resolution.get('binding') == row.get('binding') and expires.tzinfo is not None
            and expires > datetime.now(timezone.utc))
    except (KeyError, TypeError, ValueError):
        return False


def _check_pending_responses(directory: Path, records: list[tuple[Path, dict[str, Any]]], provider: str,
                             logical_id: str = '') -> None:
    pending = [(path, row) for path, row in records if row['status'] in {'submitted', 'resend_authorized'}]
    if provider and _remaining_submissions(directory,records)==0:
        raise ReceiptDispositionRequired('Image submission budget exhausted for this edit')
    for path, row in records:
        if provider and path.parent==directory and row['status']=='finalized':
            raise CandidateCommitError('This edit already has a finalized response')
        if provider and row.get('provider_failure') and row['provider']==provider and path.parent==directory:
            raise ProviderTransportError(provider,'Provider confirmed failure for this binding; use another route')
        if row['status'] == 'output_rejected':
            raise ReceiptDispositionRequired(f'Rejected output requires explicit receipt disposition before another POST: {path}')
        if row['status'] == 'received' or (row['status'] == 'submitted' and row.get('body_sha256')):
            raise CandidateCommitError(f'Saved response must be recovered under its original binding: {path}')
        resolution = row.get('resolution') or {}
        if row['status'] == 'resend_authorized' and not _authorization_current(row):
            raise ProviderTransportError(provider or row['provider'], 'Resend authorization is no longer current; explicit disposition required', ambiguous=True)
        authorized_cross_binding = (resolution.get('authorization_source')=='operator' and bool(logical_id) and len(pending) == 1
            and row.get('request_audit', {}).get('logical_task_id') == logical_id
            and resolution.get('action') == 'approve_one_resend'
            and resolution.get('duplicate_charge_risk_accepted') is True)
        if row['status'] == 'submitted' or (path.parent != directory and row['status'] == 'resend_authorized'
                                            and not authorized_cross_binding):
            raise ProviderTransportError(provider or row['provider'],
                f'Unresolved request or original-binding resend requires reconciliation before another request: {path}', ambiguous=True)


def admission_refused(row):
    audit=row.get('request_audit') or {}
    return (row.get('schema')==RESPONSE_SCHEMA and row.get('status')=='known_failure'
            and bool(row.get('submitted_at')) and not audit.get('upstream_task_id')
            and (audit.get('provider_error') or {}).get('next_action')=='switch_provider')


def receipt_work(job, task, prompt, state):
    """Decide transport eligibility from the same original receipts as the sender."""
    from .candidate_state import next_candidate_revision
    runtime = {**task, 'job_dir': str(job), 'prompt': prompt,
               'candidate_revision': next_candidate_revision(job, task, 0)}
    directory = response_directory(runtime)
    records = _pending_responses(directory, task['logical_task_id'], reconcile=False)
    saved = [(p,r) for p,r in records if r['status'] in {'submitted','received'}
             and (p.with_suffix('.bin').is_file() or p.with_suffix('.http').is_file())]
    if saved:
        path,row = saved[0]
        if len(saved)==1 and path.parent==directory:
            suffix='.bin' if path.with_suffix('.bin').is_file() else '.http'
            verified=_reconcile_saved_bytes(path,row,persist=False)
            digest=file_sha256(path.with_suffix(suffix))
            if verified['status']!='output_rejected' and digest==verified.get('raw_sha256' if suffix=='.bin' else 'body_sha256'):
                return 'recover_local', {'receipt':path.relative_to(job).as_posix(),'evidence':digest}
        return 'awaiting_receipt', {}
    try:
        _check_pending_responses(directory, records, '', task['logical_task_id'])
    except (ReceiptDispositionRequired, ProviderTransportError, CandidateCommitError):
        return 'awaiting_receipt', {}
    remaining=_remaining_submissions(directory,records)
    if remaining==0:
        return 'blocked_task', {'reason':'image_submission_budget_exhausted'}
    if remaining:
        path,last=max(((p,r) for p,r in records if p.parent==directory and r.get('submitted_at')),
                      key=lambda pair:pair[1]['submitted_at'],default=(None,{}))
        if admission_refused(last) and not any(p.parent==directory and r['status'] in {
                'finalized','rejected_content','resend_authorized'} for p,r in records):
            if any(path.with_suffix(s).is_file() for s in ('.bin','.http','.partial')):
                return 'awaiting_receipt', {}
            return 'switch_provider', {'receipt':path.relative_to(job).as_posix(),'evidence':input_revision_id(last)}
    for path,row in reversed(records):
        if path.parent==directory and row.get('provider_failure'):
            return 'switch_provider', {'receipt':path.relative_to(job).as_posix(),'evidence':input_revision_id(row['provider_failure'])}
        if row['status']=='resend_authorized' and _authorization_current(row):
            return 'awaiting_generation', {'receipt':path.relative_to(job).as_posix(),'evidence':row['resolution']['authorization_id']}
    if (state.get('request_outcome')=='not_sent' and state.get('status')=='blocked'
            and state.get('next_action')=='repair_input' and state.get('remote_request_allowed') is False):
        return 'blocked_task', {}
    if state.get('request_outcome')=='unknown' or state.get('remote_request_allowed') is False:
        return 'awaiting_receipt', {}
    return 'awaiting_generation', {}


def begin_response(directory: Path, *, provider: str, audit: dict[str, Any]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    with process_file_lock(directory.parent / '.receipt.lock'):
        records = _pending_responses(directory, str(audit.get('logical_task_id') or ''))
        _check_pending_responses(directory, records, provider, str(audit.get('logical_task_id') or ''))
        path = directory / (uuid.uuid4().hex + '.json')
        audit['attempt_id']=path.stem
        write_json(path, {'schema': RESPONSE_SCHEMA, 'binding': audit['response_binding'], 'provider': provider,
                         'status': 'prepared', 'submitted_at': None, 'request_audit': dict(audit)})
        return path


def prepared_without_submission(path: Path, row: dict) -> bool:
    """Under the receipt lock, a clean prepared record precedes every image POST."""
    return (row.get('schema') == RESPONSE_SCHEMA and row.get('binding') == path.parent.name
            and row.get('status') == 'prepared' and not row.get('submitted_at')
            and not any(row.get(field) for field in ('body_sha256', 'raw_sha256', 'http_status', 'transport_phase', 'remote_request_id'))
            and not any((row.get('request_audit') or {}).get(key) for key in ('transport_phase', 'remote_request_id', 'http_status'))
            and not any(path.with_suffix(suffix).exists() for suffix in ('.http', '.partial', '.bin')))


def unused_admission_matches(previous_path: Path, saved: dict, previous: dict, admission: str,
                             receipt_path: Path, operation: dict) -> bool:
    """Caller holds this job's receipt lock. Bind the paid slot to the same edit."""
    if (previous_path.resolve() == receipt_path.resolve()
            or previous_path.resolve().parent.parent != receipt_path.resolve().parent.parent):
        return False
    if previous['owners'] != operation['owners'] or previous['revision'] != operation['revision']:
        return False
    original = previous['receipt_snapshot']
    current = read_json(receipt_path)
    initial_audit = original.get('request_audit') or {}
    current_audit = current.get('request_audit') or {}
    # The queue wait and attempt counters belong to a worker, not to the edit.
    # The receipt revision binds the role and the wire contract binds its inputs.
    if (original.get('provider') != saved.get('provider') or original.get('provider') != current.get('provider')
            or initial_audit != saved.get('request_audit') or initial_audit.get('request_id') != current_audit.get('request_id')
            or not previous.get('image_contract') or previous['image_contract'] != operation.get('image_contract')):
        return False
    if (saved['status'] == 'known_failure' and saved.get('known_not_executed')
            and saved.get('unused_admission', admission) == admission):
        # The worker already fenced this request, or a prior handoff lost its SQL commit.
        saved = {**saved, 'status':'prepared'}
    return prepared_without_submission(previous_path, saved) and prepared_without_submission(receipt_path, current)


def submit_response(path: Path, audit: dict[str, Any]) -> None:
    """Record the POST boundary once; this is not proof of remote acceptance or billing."""
    with process_file_lock(path.parent.parent / '.receipt.lock'):
        row = read_json(path)
        if row.get('status') != 'prepared' or row.get('submitted_at'):
            raise ProviderTransportError(row['provider'], 'Submission already recorded; recover the original receipt, never repeat POST', ambiguous=True)
        records = _pending_responses(path.parent, str(audit.get('logical_task_id') or ''))
        _check_pending_responses(path.parent, [(p, r) for p, r in records if p != path], row['provider'],
                                 str(audit.get('logical_task_id') or ''))
        authorized = [(p, r) for p, r in records if r['status'] == 'resend_authorized']
        replaces = list(row.get('replaces', [])) if row.get('submitted_at') else [p.name for p, _ in authorized]
        origin = {'replaces_binding': authorized[0][0].parent.name} if authorized and authorized[0][0].parent != path.parent else {}
        write_json(path, {**row, **origin, 'status': 'submitted', 'request_audit': dict(audit), 'replaces': replaces,
                         'submitted_at': row.get('submitted_at') or datetime.now(timezone.utc).isoformat()})


def response_inventory(job: Path) -> dict:
    """Presence-only diagnostic projection; never reconcile, settle or authorize requests."""
    roles={};unreadable=0
    for path in (Path(job)/'reports/image_responses').glob('*/*.json'):
        try:
            row=read_json(path);logical=str(row.get('request_audit',{}).get('logical_task_id') or '').split(':')
            if row.get('schema')!=RESPONSE_SCHEMA or row.get('binding')!=path.parent.name or len(logical)!=3 or logical[0]!='generate':
                raise ValueError('Unbound receipt inventory')
            item=roles.setdefault(tuple(logical[1:]),{'native_files':0,'unresolved_requests':0,'remote_unknown_requests':0,'request_records':0})
            item['request_records']+=1
            item['native_files']+=int(bool(row.get('raw_sha256')) and path.with_suffix('.bin').is_file())
            item['unresolved_requests']+=int(row.get('status') in {'prepared','submitted','resend_authorized','output_rejected'})
            item['remote_unknown_requests']+=int(row.get('status') in {'submitted','resend_authorized'} and not row.get('body_sha256') and not row.get('raw_sha256'))
        except (OSError,ValueError,TypeError,KeyError,AttributeError):unreadable+=1
    return {'roles':roles,'unreadable':unreadable}


def response_submission_metrics(job: Path) -> dict[str, Any]:
    """Count current-job receipt boundaries only; never infer missing historical markers."""
    submitted, unrecorded, seen = 0, 0, set()
    records = {}; replaced = set()
    try:
        root = (Path(job) / 'reports/image_responses').resolve()
        for path in root.glob('*/*.json'):
            try:
                resolved = path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                if not resolved.is_relative_to(root):
                    raise ValueError('Receipt outside current job')
                row = read_json(path)
                if not isinstance(row, dict) or row.get('schema') != RESPONSE_SCHEMA \
                        or row.get('binding') != path.parent.name or 'submitted_at' not in row:
                    raise ValueError('Submission boundary not recorded')
                marker = row['submitted_at']
                if not isinstance(row.get('status'),str) or not isinstance(row.get('replaces',[]),list):
                    raise ValueError('Receipt disposition not recorded')
                if marker is not None:
                    if not isinstance(marker, str) or datetime.fromisoformat(marker).tzinfo is None:
                        raise ValueError('Invalid submission boundary')
                    submitted += 1
                records[(path.parent.name, path.name)] = row
                if row['status'] != 'prepared':
                    replaced.update((row.get('replaces_binding', path.parent.name), name) for name in row.get('replaces', []) if isinstance(name,str))
            except (OSError, ValueError, TypeError, RuntimeError):
                unrecorded += 1
    except (OSError, ValueError, RuntimeError):
        unrecorded += 1
    unresolved = [row for key, row in records.items() if key not in replaced]
    return {'image_provider_submission_count': submitted,
            'image_remote_unknown_receipt_count': sum(r['status'] in {'submitted','resend_authorized'} and not r.get('body_sha256') for r in unresolved),
            'image_saved_response_receipt_count': sum(r['status']=='received' or r['status']=='submitted' and bool(r.get('body_sha256')) for r in unresolved),
            'image_provider_submission_count_status': 'not_recorded' if unrecorded else 'complete',
            'image_provider_submission_unrecorded_count': unrecorded}


def _validate_failure_proof(path, row, proof):
    audit=row.get('request_audit') or {}
    ids={audit.get(k) for k in ('remote_request_id','upstream_task_id','client_request_id')}
    ids.add((audit.get('provider_error') or {}).get('request_id'))
    ids.discard(None);ids.discard('')
    if (not isinstance(proof,dict) or proof.get('status')!='failed' or proof.get('output_available') is not False
            or proof.get('provider')!=row.get('provider') or proof.get('request_id') not in ids
            or not str(proof.get('source_reference') or '').strip()):
        raise ValueError('Provider failure evidence requires a matching provider/request ID, final failure, no output and a source reference')
    return proof


def confirmed_provider_failure(path, row):
    proof_path=path.with_suffix('.provider-failure')
    if (row.get('status')!='submitted' or not proof_path.is_file()
            or row.get('body_sha256') or path.with_suffix('.http').exists() or path.with_suffix('.bin').exists()):
        return {}
    record=read_json(proof_path)
    if record['original_sha256']!=file_sha256(path):
        raise CandidateCommitError('Provider evidence no longer matches its original receipt')
    return _validate_failure_proof(path,row,record['provider_record'])


def resolve_response(job: Path, receipt: str, *, action: str, reason: str, provider_record=None) -> dict[str, Any]:
    """Explicit operator disposition, not an automatic retry or a new controller."""
    path = resolve_job_owned_path(job, receipt)
    root = (job / 'reports' / 'image_responses').resolve()
    if path.suffix != '.json' or path.parent.parent != root:
        raise ValueError('Response receipt must belong to this job image_responses directory')
    if action=='provider_confirmed_failure':
        with process_file_lock(root/'.receipt.lock'):
            row=read_json(path)
            if (row.get('schema')!=RESPONSE_SCHEMA or row.get('binding')!=path.parent.name
                    or row.get('status')!='submitted' or not row.get('submitted_at') or not reason.strip()
                    or path.with_suffix('.http').exists() or path.with_suffix('.bin').exists()):
                raise ValueError('Only an unresolved submitted receipt without original result bytes may be closed this way')
            proof=_validate_failure_proof(path,row,provider_record)
            out=path.with_suffix('.provider-failure')
            record={'original_sha256':file_sha256(path),'provider_record':proof}
            if out.exists() and read_json(out)!=record:
                raise ValueError('A different provider record already exists')
            if not out.exists():write_json(out,record)
        return {'receipt':str(path),'status':'provider_confirmed_failure','requests_sent':0}
    unavailable = action == 'approve_unavailable_result_resend'
    if action not in {'confirmed_not_generated', 'approve_one_resend', 'approve_unavailable_result_resend'} or not reason.strip():
        raise ValueError('Receipt resolution requires an explicit action and evidence/reason')
    action = 'approve_one_resend' if unavailable else action
    with process_file_lock(root / '.receipt.lock'):
        row = _reconcile_saved_bytes(path, read_json(path))
        if row.get('schema') != RESPONSE_SCHEMA or row.get('binding') != path.parent.name:
            raise ValueError('Response receipt identity is invalid')
        if row.get('unused_admission'):
            raise ValueError('This unsubmitted attempt already belongs to its original admission history')
        rejected = row.get('status') == 'output_rejected'
        if unavailable:
            failure = row.get('download_failure') or {}
            body = path.with_suffix('.http')
            if (row.get('status') != 'submitted' or path.with_suffix('.bin').exists()
                    or failure.get('http_status') not in {404, 410} or not row.get('body_sha256')
                    or failure.get('body_sha256') != row['body_sha256'] or not body.is_file()
                    or file_sha256(body) != row['body_sha256']):
                raise ValueError('Unavailable result requires a bound 404/410 download failure, retained envelope, no native bytes and operator confirmation')
        records = _pending_responses(path.parent, str(row.get('request_audit', {}).get('logical_task_id') or ''))
        renew = row.get('status') == 'resend_authorized' and not _authorization_current(row)
        if renew and (action != 'approve_one_resend' or not any(p == path and r['status'] == 'resend_authorized' for p,r in records)):
            raise ValueError('Only an unconsumed resend authorization may be explicitly renewed')
        if rejected and action != 'approve_one_resend':
            raise ValueError('Rejected output does not prove no remote generation; only explicit resend authorization is applicable')
        unsent = action == 'confirmed_not_generated'
        if unsent and not prepared_without_submission(path, row):
            raise ValueError('A submitted request cannot be declared unsent by an operator note; recover the original result or authorize one replacement')
        if not (rejected or renew or unavailable or unsent) and (row.get('status') != 'submitted' or row.get('body_sha256')):
            raise ValueError('Only unresolved submitted or explicitly rejected output can be resolved; valid saved responses must be recovered locally')
        if any(r.get('status') == 'received' or (r.get('status') == 'submitted' and r.get('body_sha256'))
               for p, r in records if not (unavailable and p == path)):
            raise ValueError('A saved result exists; recover it without paying for a replacement')
        if renew:
            row.setdefault('resolution_history', []).append(row['resolution'])
        if unsent:
            row['known_not_executed'] = True
        now=datetime.now(timezone.utc)
        row.update(status='resend_authorized' if action == 'approve_one_resend' else 'known_failure',
                   resolution={'action': action, 'reason': reason.strip(), 'authorization_source': 'operator',
                               'authorization_id': uuid.uuid4().hex, 'binding': row['binding'],
                               'expires_at': (now + timedelta(hours=1)).isoformat(), 'recorded_at': now.isoformat(),
                               'duplicate_charge_risk_accepted': action == 'approve_one_resend',
                               **({'result_unavailable_confirmed': True, 'evidence_body_sha256': row['body_sha256']} if unavailable else {})})
        write_json(path, row)
    return {'receipt': str(path), 'status': row['status'], 'resolution': row['resolution'], 'requests_sent': 0}


def record_image_timeout(path: Path) -> None:
    """Seal the permitted next attempt at the transport boundary, before worker handoff."""
    directory=path.parent
    with process_file_lock(directory.parent/'.receipt.lock'):
        audit=read_json(path).get('request_audit') or {}
        records=_pending_responses(directory,str(audit.get('logical_task_id') or ''))
        if not _remaining_submissions(directory,records):return
        pending=[(p,r) for p,r in records if r['status'] in {'submitted','received','resend_authorized','output_rejected'}]
        if len(pending)!=1 or pending[0][0]!=path:return
        row=pending[0][1]
        if (row['status']!='submitted' or not row.get('submitted_at') or row.get('body_sha256')
                or row.get('raw_sha256') or audit.get('upstream_task_id') or audit.get('response_bytes_received')
                or path.with_suffix('.partial').is_file() or row.get('partial_sha256')):return
        resolution={'action':'approve_one_resend','binding':directory.name,'authorization_source':'order_timeout',
                    'authorization_id':path.stem,'recorded_at':datetime.now(timezone.utc).isoformat(),
                    'reason':'Submitted image timed out without a saved response','duplicate_charge_risk_accepted':True}
        write_json(path,{**row,'status':'resend_authorized','resolution':resolution})


def authorize_unknown_resend(task: dict[str, Any]) -> bool:
    directory=response_directory(task)
    return _has_resend_grant(task,directory,_pending_responses(directory,str(task.get('logical_task_id') or '')))


def _has_resend_grant(task, directory, records):
    if any(row['status'] == 'received' or (row['status'] == 'submitted' and row.get('body_sha256')) for _, row in records):
        return False
    pending = [(path, row) for path, row in records if row['status'] in {'submitted', 'resend_authorized'}]
    if len(pending) != 1:
        return False
    path, row = pending[0]
    if row['status'] == 'resend_authorized':
        if not _authorization_current(row):
            return False
        resolution = row.get('resolution') or {}
        return path.parent == directory or (resolution.get('authorization_source')=='operator'
            and row.get('request_audit', {}).get('logical_task_id')==task.get('logical_task_id')
            and resolution.get('action')=='approve_one_resend' and resolution.get('duplicate_charge_risk_accepted') is True)
    return False


def save_response(path: Path, data: bytes, audit: dict[str, Any]) -> None:
    from .image_provider_transport import _validate_output_bytes
    _validate_output_bytes(data)
    raw = path.with_suffix('.bin')
    with process_file_lock(path.parent.parent / '.receipt.lock'):
        record = read_json(path)
        record['status'] = 'received'
        # A timed-out request may return after its replacement. Preserve both
        # native files without changing the first successful response.
        if record.get('replaces') or (record.get('resolution') or {}).get('authorization_source')=='order_timeout':
            for peer in path.parent.glob('*.json'):
                if peer==path or not peer.with_suffix('.bin').is_file():continue
                row=read_json(peer)
                if (row['status'] in {'received','finalized'} and row.get('binding')==record['binding']
                        and file_sha256(peer.with_suffix('.bin'))==row.get('raw_sha256')):
                    record.update(status='superseded', replacement_receipt=peer.name)
                    break
        write_bytes_atomic(raw, data)
        write_json(path, {**record, 'raw_sha256': file_sha256(raw),
                          'raw_bytes': raw.stat().st_size, 'request_audit': audit})


def save_transport_response(path: Path, phase: str, data: bytes, audit: dict[str, Any]) -> None:
    record = read_json(path)
    if phase in {'body', 'partial'}:
        if len(data) > IMAGE_RESPONSE_MAX_BYTES:
            from .image_provider_common import ImageOutputRejected
            raise ImageOutputRejected('Transport receipt bytes exceed envelope limit')
        raw = path.with_suffix('.http' if phase == 'body' else '.partial')
        write_bytes_atomic(raw, data)
        record.update({phase + '_sha256': file_sha256(raw), phase + '_bytes': len(data)})
    write_json(path, {**record, 'request_audit': dict(audit)})


def recover_response(task: dict[str, Any], *, check_pending: bool = True, dispatch: dict | None = None) -> dict[str, Any]:
    directory = response_directory(task)
    received = []
    for path in sorted(directory.glob('*.json')):
        try:
            record = _reconcile_saved_bytes(path, read_json(path))
            if record['schema'] != RESPONSE_SCHEMA or record['binding'] != response_binding(task):
                raise ValueError('Response binding mismatch')
            if record['status'] == 'output_rejected':
                raise ImageOutputRejected(f"Rejected generated output retained at {path.name}: {record.get('output_rejection')}")
            if record['status'] not in {'prepared', 'submitted', 'received', 'known_failure',
                                        'finalized', 'rejected_content', 'resend_authorized', 'superseded'}:
                raise ValueError('Unknown response disposition')
            if record['status'] == 'submitted' and record.get('body_sha256'):
                envelope = path.with_suffix('.http')
                if not envelope.is_file() or file_sha256(envelope) != record['body_sha256']:
                    raise ValueError('Saved HTTP response missing or changed')
                received.append({**record, 'receipt_path': str(path), 'raw_path': str(envelope)})
            elif record['status'] == 'received':
                raw = path.with_suffix('.bin')
                if not raw.is_file() or file_sha256(raw) != record['raw_sha256']:
                    raise ValueError('Saved paid response missing or changed')
                received.append({**record, 'receipt_path': str(path), 'raw_path': str(raw)})
        except (KeyError, OSError, ValueError) as exc:
            raise CandidateCommitError(f'Paid response requires local reconciliation: {path}: {exc}') from exc
    if len(received) > 1:
        raise CandidateCommitError('Multiple paid responses require explicit selection')
    if received:
        return received[0]
    if check_pending:
        logical_id = str(task.get('logical_task_id') or '')
        records = _pending_responses(directory, logical_id)
        _check_pending_responses(directory, records, '', logical_id)
        if dispatch is not None:
            recent=sorted((r for p,r in records if p.parent==directory and r.get('submitted_at')),
                          key=lambda r:r['submitted_at'])
            dispatch.update(resend=_has_resend_grant(task, directory, records),
                            remaining=_remaining_submissions(directory,records),
                            attempted=[r['provider'] for r in recent],
                            nodes=[r['request_audit'].get('image_node') for r in recent],
                            failed={row['provider'] for path, row in records
                                    if path.parent == directory and row.get('provider_failure')})
    return {}


def finalized_native_response(job: Path,candidate: dict,*,require_settled_role=False) -> dict:
    """Resolve existing paid bytes for local publication work; never fetch or resend."""
    if candidate.get('contract_adoption'):
        from .candidate_state import _adoption_original
        candidate=_adoption_original(job,candidate['contract_adoption']['proof']['request']['candidate'])
    import re
    audit=candidate['request_audit'];prompt_path=resolve_job_owned_path(job,candidate['prompt_path'])
    if file_sha256(prompt_path)!=candidate['request_prompt_fingerprint']:raise CandidateCommitError('Native request prompt changed')
    binding=audit.get('response_binding')
    if not isinstance(binding,str) or not re.fullmatch(r'[0-9a-f]{64}',binding):
        raise CandidateCommitError('Selected candidate has no valid original receipt identity')
    computed=response_binding({**candidate,'prompt':prompt_path.read_text(encoding='utf-8')})
    if computed!=binding:
        # Read only an already committed candidate at its original content-addressed path.
        from .candidate_state import _manifest_path
        original=_manifest_path(job,candidate,candidate['candidate_revision'])
        if not original.is_file() or read_json(original)!=candidate:
            raise CandidateCommitError('Native request binding differs from the selected candidate')
    directory=resolve_job_owned_path(job,'reports/image_responses/'+binding)
    if require_settled_role:
        pending=_pending_responses(directory,candidate['logical_task_id'],reconcile=False)
        if any(r['status'] in {'prepared','submitted','received','resend_authorized','output_rejected'} for _,r in pending):
            raise ReceiptDispositionRequired('Unsettled image request must be resolved before publication-only derivation')
    recorded_path=Path(str(audit.get('receipt_path') or ''))
    attempt=audit.get('attempt_id') or recorded_path.stem
    if not isinstance(attempt,str) or len(attempt)!=32 or any(c not in '0123456789abcdef' for c in attempt):
        raise CandidateCommitError('Selected native receipt has no valid attempt identity')
    path=directory/(attempt+'.json')
    if (not path.is_file() or recorded_path.name and
            (recorded_path.name!=path.name or recorded_path.parent.name!=binding)):
        raise CandidateCommitError('Selected native receipt is missing')
    row=read_json(path);origin=row.get('request_audit',{})
    if (row.get('schema')!=RESPONSE_SCHEMA or row.get('binding')!=binding or row.get('status')!='finalized'
            or computed!=binding and (origin.get('response_binding')!=binding
                or origin.get('logical_task_id')!=candidate['logical_task_id']
                or origin.get('request_fields',{}).get('prompt_sha256')!=candidate['request_prompt_fingerprint']
                or origin.get('references')!=audit.get('references'))
            or row.get('provider')!=candidate['provider_name'] or not audit.get('request_id')
            or any(origin.get(k)!=audit.get(k) for k in ('request_id','attempt_id','provider','model','endpoint','inputs'))
            or row.get('raw_sha256')!=candidate['native_image']['sha256']):
        raise CandidateCommitError('Selected native receipt is not finalized or its provenance changed')
    raw=path.with_suffix('.bin')
    if not raw.is_file() or raw.stat().st_size>IMAGE_OUTPUT_MAX_BYTES or file_sha256(raw)!=row['raw_sha256']:
        raise CandidateCommitError('Saved native image is missing or changed; no new request is authorized')
    return {'native_receipt_path':path.relative_to(job).as_posix(),'native_receipt_sha256':file_sha256(path),
            'native_path':raw.relative_to(job).as_posix()}


def _received_result_material(job,request):
    """Reconstruct only cryptographically proven original transport input, not a canonical plan."""
    from copy import deepcopy
    from .image_tasks import read_image_tasks
    from .run_scope import read_run_scope
    from .final_source_intents import read_final_source_intents
    from .imagegen_artifacts import assert_native_image
    import re,hashlib
    if (not isinstance(request,dict) or set(request)!={'child','role','task_fingerprint','receipt','prompt','source'}
            or request['child'] not in read_run_scope(job)['selected_children']
            or not re.fullmatch('[0-9a-f]{64}',str(request['task_fingerprint']))
            or not re.fullmatch(r'(main|scene|func|size)(?:_\d{2,})?',str(request['role']))):
        raise ValueError('Explicit same-child received-result references required')
    inventory=read_image_tasks(job,task_keys={(request['child'],request['role'])})['tasks']
    if not any((r.get('child'),r.get('role'))==(request['child'],request['role']) for r in inventory):
        raise ValueError('Local result must belong to the existing role inventory')
    ref=request['receipt'];path=resolve_job_owned_path(job,ref['path'])
    if path.parent.parent!=(job/'reports/image_responses').resolve() or path.suffix!='.json':raise ValueError('Foreign response receipt')
    record=read_json(path);local=record.get('local_finalization');backup=path.with_suffix('.local-before')
    original_bytes=backup.read_bytes() if local else path.read_bytes()
    if hashlib.sha256(original_bytes).hexdigest()!=ref['sha256']:raise ValueError('Original received receipt changed')
    original=json.loads(original_bytes.decode('utf-8-sig'));audit=original.get('request_audit') or {}
    if local and (local.get('schema')!='received-local-finalization-v1' or local.get('status') not in {'prepared','completed'}
                  or local.get('request')!=request or record!={**original,'local_finalization':local,'status':record['status']}
                  or record['status'] not in {'received','finalized'}):raise ValueError('Unfinished local receipt transaction changed')
    if (original.get('schema')!=RESPONSE_SCHEMA or original.get('status')!='received' or original.get('binding')!=path.parent.name
            or audit.get('logical_task_id')!=f"generate:{request['child']}:{request['role']}"
            or audit.get('provider')!=original.get('provider') or audit.get('provider') in {'copy','mock'}
            or any(not isinstance(audit.get(k),str) or not audit[k].strip() for k in ('provider','model','endpoint','request_id','independent_authorization'))):
        raise ValueError('Select an independently authorized original received result, not a new generation')
    source=request['source']
    if (not isinstance(source,dict) or set(source)!={'path','sha256','source_id'}
            or not isinstance(source['source_id'],str) or not source['source_id'].strip()):raise ValueError('Exact original source reference required')
    source_path=resolve_job_owned_path(job,source['path'])
    if file_sha256(source_path)!=source['sha256']:raise ValueError('Original source bytes changed')
    sources=read_final_source_intents(job,require_current=False)
    if not any(s['child']==request['child'] and s['source_sha256']==source['sha256'] and
               resolve_job_owned_path(job,s['source_path'])==source_path for s in sources):raise ValueError('Original input is not this child source')
    prompt_path=resolve_job_owned_path(job,request['prompt']['path'])
    if file_sha256(prompt_path)!=request['prompt']['sha256']:raise ValueError('Original prompt changed')
    prompt=prompt_path.read_text(encoding='utf-8')
    refs=[{'kind':'edit_base','source_id':source['source_id'],'sha256':source['sha256'],'path':source_path.relative_to(job).as_posix(),
        'child':request['child'],'purpose':'Original independently authorized edit input; no new factual claims','evidence_ids':[]}]
    task={'job_dir':str(job),'child':request['child'],'role':request['role'],'logical_task_id':audit['logical_task_id'],
        'task_fingerprint':request['task_fingerprint'],'candidate_revision':0,'prompt':prompt,'generation_references':refs}
    if response_binding(task)!=original['binding'] or audit.get('response_binding')!=original['binding']:
        raise ValueError('Original prompt, task identity, revision or attachment binding differs')
    sent=audit.get('inputs',[])
    if (not isinstance(sent,list) or len(sent)!=1 or not isinstance(sent[0],dict)
            or sent[0].get('original_sha256')!=source['sha256'] or not re.fullmatch('[0-9a-f]{64}',str(sent[0].get('sent_sha256')))):
        raise ValueError('Original actual-input evidence is missing or differs')
    native=path.with_suffix('.bin');body=path.with_suffix('.http')
    for artifact,key in ((native,'raw_sha256'),(body,'body_sha256')):
        if not original.get(key) or not artifact.is_file() or file_sha256(artifact)!=original[key]:raise ValueError('Saved native/envelope evidence changed')
    if native.stat().st_size>IMAGE_OUTPUT_MAX_BYTES or body.stat().st_size>IMAGE_RESPONSE_MAX_BYTES:raise ValueError('Saved response exceeds local limits')
    assert_native_image(native.read_bytes())
    proof={'request':request,'native_sha256':original['raw_sha256'],'body_sha256':original['body_sha256'],'binding':original['binding']}
    output=resolve_job_owned_path(job,f"images/generated/{request['child']}/{request['role']}/{request['task_fingerprint']}.candidate0.png")
    task.update(input_revision_id=input_revision_id({'local_received_derivation':proof}),provider=original['provider'],
        revision_mode='initial',edit_parent_candidate_sha256='',source_path=refs[0]['path'],source_sha256=source['sha256'],edit_base_sha256=source['sha256'],
        prompt_path=prompt_path.relative_to(job).as_posix(),task_prompt_fingerprint=request['prompt']['sha256'],
        request_prompt_fingerprint=request['prompt']['sha256'],request_audit=deepcopy(audit),output_path=str(output),candidate_path=str(output))
    return path,original_bytes,record,task,proof


def finalize_received_result(job_dir,request,*,apply=False,proposal_sha256='',decision_id='',reason=''):
    """Local-only native normalization/commit under original transport; never adopts a current role."""
    from .status import job_run_lock
    from .candidate_state import current_candidate,commit_candidate_output,_manifest_path
    import re
    job=Path(job_dir).resolve()
    if not apply:
        _,_,_,_,proof=_received_result_material(job,request)
        return {'status':'preview','proposal_sha256':input_revision_id(proof),'requests_sent':0,'quality_changed':False,
            'next_action':'local_processing_only_then_explicit_current_contract_adoption'}
    if (not isinstance(decision_id,str) or not 1<=len(decision_id.strip())<=128
            or not isinstance(reason,str) or not 1<=len(reason.strip())<=2000
            or not isinstance(proposal_sha256,str) or not re.fullmatch('[0-9a-f]{64}',proposal_sha256)):
        raise ValueError('Local finalization needs preview SHA, decision ID and reason')
    with job_run_lock(job):
        path,before,record,task,proof=_received_result_material(job,request);digest=input_revision_id(proof)
        fingerprint=input_revision_id({'request':request,'proposal_sha256':proposal_sha256,'decision_id':decision_id,'reason':reason})
        local=record.get('local_finalization')
        if local and local.get('decision_fingerprint')!=fingerprint:raise ValueError('Resume the original local finalization decision')
        if digest!=proposal_sha256:raise ValueError('Received-result proposal changed')
        if local and local['status']=='completed':return {**local['result'],'status':'already_applied','currentness_not_reasserted':True}
        backup=path.with_suffix('.local-before')
        if not local:
            if backup.is_file() and backup.read_bytes()!=before:raise ValueError('Original receipt backup conflict')
            if not backup.is_file():write_bytes_atomic(backup,before)
            local={'schema':'received-local-finalization-v1','status':'prepared','request':request,'proposal_sha256':digest,'decision_id':decision_id,'reason':reason,
                'decision_fingerprint':fingerprint,'prepared_at':datetime.now(timezone.utc).isoformat()}
            write_json(path,{**record,'local_finalization':local})
        # A crash after manifest commit resumes the exact local output, never POSTs or repeats enhancement.
        import time
        task['deadline_monotonic']=time.monotonic()+180
        candidate=current_candidate(job,task,revision=0)
        if not candidate:commit_candidate_output(job,task,path.with_suffix('.bin').read_bytes())
        manifest_path=_manifest_path(job,task,0)
        finish_response(path,'finalized')
        result={'status':'applied','requests_sent':0,'quality_changed':False,
            'candidate':{'path':manifest_path.relative_to(job).as_posix(),'sha256':file_sha256(manifest_path)},
            'original_receipt_backup':backup.relative_to(job).as_posix()}
        current=read_json(path);write_json(path,{**current,'local_finalization':{**local,'status':'completed','result':result,
            'completed_at':datetime.now(timezone.utc).isoformat()}})
        return result


def materialize_response(path: Path, *, deadline: float | None = None) -> Path:
    """Decode/download a saved response only under the existing local resource lease."""
    record = read_json(path)
    if record.get('status') == 'output_rejected':
        raise ImageOutputRejected(f'Rejected generated output retained at {path.name}')
    if record['status'] == 'submitted' and record.get('body_sha256'):
        from .image_provider_transport import _decode_image_response
        try:
            if file_sha256(path.with_suffix('.http')) != record['body_sha256']:
                raise CandidateCommitError('Saved response envelope changed')
            if path.with_suffix('.http').stat().st_size > IMAGE_RESPONSE_MAX_BYTES:
                raise ImageOutputRejected('Saved HTTP response exceeds envelope limit')
            save_response(path, _decode_image_response(path.with_suffix('.http').read_text(encoding='utf-8'), deadline=deadline), record['request_audit'])
        except (ImageOutputRejected, UnicodeDecodeError) as exc:
            reason = str(exc) if isinstance(exc, ImageOutputRejected) else 'Image response is not valid UTF-8'
            reject_response_output(path, reason)
            raise ImageOutputRejected(reason) from None
        except Exception as exc:
            error, status, seen = exc, None, set()
            while error is not None and id(error) not in seen:
                seen.add(id(error))
                status = getattr(error, 'code', None) or getattr(getattr(error, 'response', None), 'status_code', None) or status
                error = error.__cause__ or error.__context__
            with process_file_lock(path.parent.parent / '.receipt.lock'):
                current = read_json(path)
                if current['status'] == 'submitted' and current.get('body_sha256') == record['body_sha256']:
                    current['download_failure'] = {'body_sha256': record['body_sha256'], 'http_status': status,
                        'error_type': type(exc).__name__, 'attempts': int((current.get('download_failure') or {}).get('attempts') or 0) + 1,
                        'recorded_at': datetime.now(timezone.utc).isoformat()}
                    write_json(path, current)
            raise CandidateCommitError(f'Saved response decode/download needs local recovery: {type(exc).__name__}: {exc}') from exc
    return path.with_suffix('.bin')


def reject_response_output(path: Path, reason: str) -> None:
    """Keep bounded paid evidence; neither recovery nor standing unknown policy may resend it."""
    try:
        with process_file_lock(path.parent.parent / '.receipt.lock'):
            row = read_json(path)
            if row.get('status') != 'output_rejected':
                write_json(path, {**row, 'status': 'output_rejected', 'output_rejection': reason[:1200]})
    except Exception as exc:
        raise CandidateCommitError(f'Output rejection needs local receipt reconciliation, no resend: {exc}') from exc


def finish_response(path: Path, status: str, *, prepared_only: bool = False) -> bool:
    # Finalization may already hold this mutex. Only a stale sender's failure
    # can race a pre-submission admission handoff.
    lock = process_file_lock(path.parent.parent / '.receipt.lock') if status == 'known_failure' else nullcontext()
    with lock:
        record = read_json(path)
        if record.get('unused_admission'):
            return False  # An earlier handoff already fenced this attempt.
        if status == 'known_failure':
            unsent = prepared_without_submission(path, record)
            if prepared_only and not unsent:
                return False
            if unsent:
                record['known_not_executed'] = True
        write_json(path, {**record, 'status': status})
    if status in {'finalized', 'rejected_content'} and not record.get('local_finalization'):
        if not record.get('body_sha256'):
            path.with_suffix('.http').unlink(missing_ok=True)
        path.with_suffix('.partial').unlink(missing_ok=True)
    return True


def settle_candidate_response(job: Path, candidate: dict[str, Any]) -> None:
    """Settle only the response bound to an already validated current manifest."""
    audit = candidate.get('request_audit') or {}
    if not audit.get('response_binding'):
        return
    prompt = resolve_job_owned_path(job, candidate['prompt_path']).read_text(encoding='utf-8')
    task = {**candidate, 'job_dir': str(job), 'prompt': prompt}
    if response_binding(task) != audit['response_binding']:
        task = _saved_candidate_request_task(job, candidate, audit, prompt)
        if response_binding(task) != audit['response_binding']:
            raise CandidateCommitError('Committed candidate response binding disagrees with its task and saved origin')
    output = resolve_job_owned_path(job, candidate['candidate_path'])
    if file_sha256(output) != candidate['candidate_sha256']:
        raise CandidateCommitError('Committed candidate bytes changed before receipt settlement')
    directory = response_directory(task)
    with process_file_lock(directory.parent / '.receipt.lock'):
        matching = []
        for path in directory.glob('*.json'):
            row = read_json(path)
            if row.get('schema') != RESPONSE_SCHEMA or row.get('binding') != directory.name:
                raise CandidateCommitError(f'Response receipt identity is invalid: {path}')
            source = row['request_audit']
            if (source.get('request_id') == audit.get('request_id') and source.get('provider') == audit.get('provider')
                    and row['status'] in {'submitted', 'received', 'finalized'}):
                matching.append((path,row))
        if len(matching) > 1:
            raise CandidateCommitError('Candidate matches more than one receipt')
        for path, row in matching:
            if row['request_audit'].get('model') != audit.get('model') or row['request_audit'].get('endpoint') != audit.get('endpoint'):
                raise CandidateCommitError('Candidate receipt request identity differs')
            if row['status'] != 'finalized' or (not row.get('local_finalization') and (
                    path.with_suffix('.partial').exists() or not row.get('body_sha256') and path.with_suffix('.http').exists())):
                finish_response(path, 'finalized')


def _saved_candidate_request_task(job: Path, candidate: dict[str, Any], audit: dict[str, Any], current_prompt: str) -> dict[str, Any]:
    """Resolve a reused image to its exact earlier CandidateManifest request."""
    directory=job/'reports'/'candidate_manifests'/str(candidate.get('child') or '')/str(candidate.get('role') or '')
    matches=[]
    if not directory.is_dir():raise CandidateCommitError('Saved candidate origin is missing for response recovery')
    for path in directory.glob('*/candidate*.json'):
        try:
            prior=read_json(path)
            if (prior.get('task_fingerprint')==candidate.get('task_fingerprint')
                    or prior.get('status')!='candidate_ready'
                    or prior.get('candidate_sha256')!=candidate.get('candidate_sha256')
                    or prior.get('logical_task_id')!=candidate.get('logical_task_id')
                    or prior.get('source_sha256')!=candidate.get('source_sha256')
                    or prior.get('edit_base_sha256')!=candidate.get('edit_base_sha256')
                    or prior.get('request_prompt_fingerprint')!=candidate.get('request_prompt_fingerprint')
                    or prior.get('request_audit')!=audit):
                continue
            prior_prompt_path=resolve_job_owned_path(job,prior['prompt_path'])
            prior_prompt=prior_prompt_path.read_text(encoding='utf-8')
            if (file_sha256(prior_prompt_path)!=prior.get('request_prompt_fingerprint')
                    or prior_prompt!=current_prompt):
                continue
            if [reference_semantics(r) for r in prior.get('generation_references',[])] != [
                    reference_semantics(r) for r in candidate.get('generation_references',[])]:
                continue
            prior_output=resolve_job_owned_path(job,prior['candidate_path'])
            if not prior_output.is_file() or file_sha256(prior_output)!=prior.get('candidate_sha256'):
                continue
            original={**prior,'job_dir':str(job),'prompt':prior_prompt}
            if response_binding(original)!=audit.get('response_binding'):
                continue
            matches.append(original)
        except (OSError,ValueError,KeyError,TypeError):
            continue
    if len(matches)!=1:
        raise CandidateCommitError('Saved candidate origin is missing or ambiguous for response recovery')
    return matches[0]
