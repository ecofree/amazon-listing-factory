"""Loopback console for the existing workspace and stage decision authorities.
No model call, candidate approval shortcut, or second exception/dispatch controller.
"""
from __future__ import annotations
import json,re,secrets,time,os
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse,parse_qs
from .batch_ledger import BATCH_TASKS, LISTING_TASKS, BatchLedger, identity, order_type
from .io import read_json,read_jsonl,file_sha256,write_json
from .paths import resolve_job_owned_path

PAGE_PATH=Path(__file__).with_name('assets')/'batch_console.html'


def _row(ledger,key):
    value=next((r for r in ledger.rows() if r['id']==key),None)
    if value is None:raise ValueError('Order is not enrolled in this workspace')
    return value


def _optional(path,default):return read_json(path) if path.is_file() else default


def _receipts(job):
    result=[]
    from .production_batch import authority_receipts
    from .service_response import FUNDING_RECOVERY_ACTIONS, provider_request_id
    from .image_response import RESPONSE_SCHEMA, image_receipt_status
    for path in authority_receipts(job):
        try:
            record=read_json(path)
            if not isinstance(record,dict):raise ValueError('Receipt metadata is not an object')
        except (OSError,ValueError) as exc:
            result.append({'path':path.relative_to(job).as_posix(),'status':'unreadable','error':type(exc).__name__})
            continue
        provider_error = (record.get('request_audit') or {}).get('provider_error') or {}
        error_summary = {k:provider_error[k] for k in ('http_status','code','next_action') if k in provider_error}
        funding_action = FUNDING_RECOVERY_ACTIONS.get(error_summary.get('code'))
        if funding_action:
            error_summary['next_action'] = funding_action
        schema = record.get('schema')
        result.append({'path':path.relative_to(job).as_posix(),'sha256':file_sha256(path),
            'schema':schema,'status':image_receipt_status(record) if schema == RESPONSE_SCHEMA else record.get('status'),
            'owners':record.get('owners') or [record.get('request_audit',{}).get('logical_task_id','')],
            'request_id':record.get('id') or path.stem,'request_key':record.get('key'),'submitted_at':record.get('submitted_at'),
            'provider_request_id':(record.get('request_audit') or {}).get('remote_request_id') or provider_request_id(provider_error.get('request_id'), provider_error.get('message','')),
            'client_request_id':(record.get('request_audit') or {}).get('client_request_id'),'upstream_task_id':(record.get('request_audit') or {}).get('upstream_task_id'),
            'provider_error':error_summary,
            'resolution':record.get('resolution'),'actual_cost':'unknown'})
    return result


def _template_preflight(job, job_hash, family_hash):
    for phase in ('source', 'business'):
        record = _optional(job/'reports'/f'template_preflight_{phase}.json', {})
        if (record and not record.get('proposal') and record.get('job_sha256') == job_hash
                and record.get('family_sha256') in (None, family_hash)):
            return record
    return {}


def evidence(ledger,key):
    from .production_batch import review_revision
    from .release_manifest import RELEASE_ARTIFACT
    from .final_source_intents import FINAL_SOURCE_INTENT_ARTIFACT, FINAL_SOURCE_INTENT_POLICY_VERSION
    row=_row(ledger,key);job=Path(row['path']);spec=json.loads(row['spec'])
    task_type=order_type(spec);listing=task_type in LISTING_TASKS
    metadata=_optional(job/'job.json',{});family=_optional(job/'source/product_family_v3.json',{})
    release=_optional(job/'reports'/RELEASE_ARTIFACT,{})
    receipts=_receipts(job)
    safe_fields=('seed_asin','brand','seller_id','marketplace','listing_intent','category_id','sku_prefix','gtin_exempt','business_input','publication_policy','execution_policy','conditional_dispositions')
    from .template_runtime import child_sku
    children=family.get('family',{}).get('children',[])
    declarations=[{'child':c['asin'],'sku':child_sku(metadata,c,i)} for i,c in enumerate(children,1)]
    planning={}
    if children:
        try:
            from .visual_design_kit import planning_status
            from .plugin import load_plugin
            planning=planning_status(job,load_plugin(spec['category']))
        except (OSError,ValueError,KeyError,RuntimeError) as exc:
            planning={'status':'currentness_blocked','reason':str(exc),'read_only':True,'requests_sent':0}
    download=_optional(job/'images/download_manifest_v2.json',{})
    sources=[{k:r.get(k) for k in ('child','index','source_index','source_sha256','raw_path','status','error','attempts')} for r in download.get('rows',[])]
    intent_path=job/'reports'/FINAL_SOURCE_INTENT_ARTIFACT
    if intent_path.is_file():
        classifications={(r['child'],r['source_index'],r['source_sha256']):r for r in read_jsonl(intent_path)
                         if r.get('policy_version')==FINAL_SOURCE_INTENT_POLICY_VERSION}
        for source in sources:
            intent=classifications.get((source['child'],source['index'],source['source_sha256']))
            if intent:
                source.update(classified_role=intent['role'],classification_reason=intent['classification_reason'],
                              ocr_error=(intent.get('ocr_evidence') or {}).get('error',''))
    frozen=_optional(job/'reports/run_scope_v5.json',{}).get('selected_children') or spec.get('child_ids') or []
    target=set(frozen);source=family.get('source',{})
    skus={d['child']:d['sku'] for d in declarations}
    job_hash=file_sha256(job/'job.json') if (job/'job.json').is_file() else ''
    family_hash=file_sha256(job/'source/product_family_v3.json') if family else ''
    summary=_optional(job/'reports/production_summary_v3.json',{})
    summary.pop('production_budget',None)
    if release.get('rows'):
        from .production import image_pipeline_boundaries
        summary['image_pipeline_boundaries']=image_pipeline_boundaries(release['rows'],assets=summary.get('asset_roles') or [])
    draft=summary.get('template_status') in {'draft','draft_with_blockers'}
    plan=_optional(job/'template/plan.json',{}) if draft else {}
    for slot in release.get('rows',[]):
        if slot.get('final_decision')!='blocked_candidate':continue
        directory=resolve_job_owned_path(job,Path('reports/candidate_manifests')/slot['child']/slot['role'])
        originals=[]
        for manifest in sorted(directory.glob('*/candidate*.json')):
            try:
                from .candidate_state import _adoption_original
                ref={'path':manifest.relative_to(job).as_posix(),'sha256':file_sha256(manifest)}
                item=_adoption_original(job,ref)
                if not slot.get('source_sha256') or any(item[k]!=slot[k] for k in ('child','role')):continue
                originals.append({**ref,'candidate_sha256':item['candidate_sha256']})
            except (OSError,ValueError,KeyError,TypeError,RuntimeError):continue
        slot['original_candidates']=originals
    coverage=plan.get('template_field_coverage') or {}
    draft_missing=[{k:r.get(k) for k in ('sku','label','field')}
                   for group in ('unfilled_required_fields','conditional_risks','invalid_values')
                   for r in coverage.get(group,[]) if not r.get('value')]
    preflight=_template_preflight(job,job_hash,family_hash) if listing and not draft else {}
    result={'id':key,'seed_asin':spec.get('seed_asin',''),'state':row['state'],'reason':row.get('reason',''),'archive_revision':row.get('package'),
        'job':{k:metadata.get(k) for k in safe_fields},'job_sha256':job_hash,'facts_sha256':family_hash,
        'rows':release.get('rows',[]),'sources':sources,'skus':declarations,'receipts':receipts,'planning':planning,'images':image_progress(release,job),
        'task_type':task_type,'listing':listing,'history_only':task_type not in BATCH_TASKS or row['state']=='superseded',
        'family_progress':{'discovered_count':source.get('expected_child_count'),'target_count':len(frozen) if frozen else None,
                           'target_children':frozen,'facts_ready_count':len(skus.keys() & target),
                           'pending_members':[member for member in source.get('child_fetch_errors',[]) if member.get('asin') in target]},
        'execution_policy':spec.get('execution_policy','progressive'),
        'preflight':preflight,'draft_missing':draft_missing,'draft_family_issues':plan.get('family_relation_issues',[]),
        'summary':summary,
        'authority_revision':review_revision(job,ledger=ledger),'requests_sent':0}
    if not result['history_only'] and row['state'] in {'queued','retry'}:
        from .production_batch import order_configuration_hold
        if hold:=order_configuration_hold(spec,job):
            result.update(configuration_hold=hold,reason=hold['reason'],order_spec_revision=identity(spec))
    result['snapshot']=identity({k:result[k] for k in ('job_sha256','facts_sha256','rows','sources','receipts','authority_revision','state','archive_revision','preflight','task_type','family_progress')})
    return result


def image_progress(release,job=None):
    slots=release.get('rows',[])
    completion=release.get('production_task_completion') or {}
    required=completion.get('required',{})
    actionable=lambda s: s.get('final_decision') in {'switch_provider','recover_local'} or (
        s.get('final_decision')=='awaiting_generation' and (bool(s.get('receipt_evidence')) or
        (s.get('request_outcome')!='unknown' and (s.get('recovery') or {}).get('remote_request_allowed') is not False)))
    approved=sum(s.get('final_decision')=='approved' for s in slots)
    optional=[s for s in slots if not s.get('required_slot')]
    coverage = release.get('source_inventory_coverage') or {}
    unformed=completion.get('unformed_planned_slots',coverage.get('unformed_slots',[]))
    inventory=coverage.get('rows',[])
    covered=coverage.get('covered_count')
    basis='sent_attachments'
    unresolved=coverage.get('unresolved_count')
    if inventory and all('sent_attachments' in row for row in inventory):
        covered=sum(bool(row['sent_attachments']) for row in inventory)
    elif inventory or coverage.get('source_count'):
        from .delivery_package import archived_source_count
        covered=archived_source_count(job,release) if job and inventory else None
        basis='archived_receipts' if covered is not None else 'unverified'
        unresolved=None if covered is None else max(0,sum(r.get('status') not in {'reference_only','excluded_wrong_variant','outside_slot_selection'} for r in inventory)-covered)
    return {'source_count':coverage.get('source_count'),'source_covered':covered,'source_coverage_basis':basis,
        'source_submitted':coverage.get('submitted_source_count'),'source_started':coverage.get('submission_started_source_count'),
        'historical_coverage':coverage.get('covered_count') if basis!='sent_attachments' else None,
        'source_unresolved':unresolved, 'unformed':len(unformed),
        'reference_only':sum(r.get('status')=='reference_only' for r in coverage.get('rows',[])),
        'planned_total':len({(r.get('child'),r.get('role')) for r in [*slots,*unformed]}),
        'total':len(slots),'done':approved,'optional_total':len(optional),
        'optional_done':sum(s.get('final_decision')=='approved' for s in optional),
        'receipt_waiting':sum(s.get('final_decision')=='awaiting_receipt' or (s.get('request_outcome')=='unknown' and not actionable(s) and s.get('final_decision')!='approved') for s in slots),
        'required_done':required.get('approved_count',0),'required_total':required.get('expected_count'),
        'optional_waiting':sum(not s.get('required_slot') and s.get('final_decision')!='approved' and not actionable(s) for s in slots),
        'actionable':sum(actionable(s) for s in slots)}


def status_snapshot(ledger):
    from .batch_notifications import notification_configuration
    from .status import logical_task_id
    from .production_batch import production_revision,order_configuration_hold
    settings=ledger.settings();rows=[];pending_receipts={};orders=ledger.rows()
    source_current=settings['source_revision']==production_revision()
    free_worker=sum(r['state']=='running' for r in orders)<settings['policy'].get('workers',1)
    for row in orders:
        spec=json.loads(row['spec']);job=Path(row['path'])
        item={k:row[k] for k in ('id','state','attempt','automatic_retries','elapsed','reason','package','lease_until')}
        item.update(seed_asin=spec.get('seed_asin','diagnostic'),category=spec.get('category','diagnostic'),task_type=order_type(spec),archive_available=False,
                    current_eligibility='not_checked')
        pointer=_optional(job/'delivery/current.json',{})
        revision=str(pointer.get('revision') or '')
        if re.fullmatch(r'[0-9a-f]{64}',revision) and (job/'delivery'/revision/'listing-package.zip').is_file():
            item['archive_available']=True;item['archive_revision']=pointer['revision'];item['download']='/download/'+row['id']
            # Download verifies all bytes. Polling a status page never re-hashes a large ZIP or calls storage.
        from .release_manifest import RELEASE_ARTIFACT
        history=order_type(spec) not in BATCH_TASKS or row['state']=='superseded'
        item['history_only']=history
        item['claimable']=source_current and not history and free_worker and not settings['paused'] and row['state'] in {'queued','retry'} and row['due']<=time.time()
        if not history and row['state'] in {'queued','retry'}:
            hold=order_configuration_hold(spec,job)
            if hold:
                item.update(claimable=False, configuration_hold=hold, reason=hold['reason'])
        if not history and item['task_type'] in BATCH_TASKS:
            release=_optional(job/'reports'/RELEASE_ARTIFACT,{})
            item['images']=image_progress(release,job)
            intents=ledger.revision_intents(row['id'])
            approved={(s['child'],s['role']) for s in release.get('rows',[]) if s.get('final_decision')=='approved'}
            item['images']['delivered_revision_waits']=sorted({i['child']+'/'+i['role'] for i in intents if i.get('wait')
                and i.get('authority','generation') in {'planning','generation'} and (i['child'],i['role']) in approved})
            item['claimable_slots']=0
            if item['claimable']:
                if item['archive_available'] or row['reason']=='Explicit single revision queued':
                    item['claimable_slots']=sum(not i.get('wait') for i in intents)
                    if row['reason']=='Explicit single revision queued' and not item['claimable_slots']:
                        from .production_batch import review_revision
                        item['claimable_slots']=sum(i['wait']['evidence']!=review_revision(job,ledger=ledger,target=i) for i in intents if i.get('wait'))
                else:item['claimable_slots']=item['images']['actionable']
            if item['archive_available']:
                pending_receipts[row['id']]=(job,{logical_task_id('generate',child=s['child'],role=s['role'])
                    for s in release.get('rows',[]) if s['final_decision']!='approved'})
        if item['archive_available']:
            from .template_contract import TEMPLATE_INPUT_POLICY_VERSION
            import csv
            commit=_optional(job/'delivery'/revision/'commit.json',{})
            item['archived_at']=commit.get('delivered_at')
            context=commit.get('context') or {};policy=context.get('job',{}).get('publication_policy') or {}
            need=context.get('delivery',{}).get('required_urls',[])
            item['url_total']=len(need);item['url_stale']=None
            try:
                with (job/'images/_r2_image_urls.csv').open(encoding='utf-8-sig',newline='') as handle:
                    keys=('child','role','candidate_sha256','url')
                    stamps={tuple(r[k] for k in keys):float(r.get('verified_at') or 0) for r in csv.DictReader(handle)}
                item['url_stale']=sum(time.time()-stamps.get(tuple(r[k] for k in keys),0)>policy['verification_max_age_seconds'] for r in need)
            except (KeyError,OSError,ValueError):pass
            if context.get('listing_rules',{}).get('template')!=TEMPLATE_INPUT_POLICY_VERSION:
                item['current_eligibility']='template_upgrade'
            elif item['url_stale']!=0:item['current_eligibility']='verification_due'
            item['workbook_download']='/workbook/'+row['id']
            plan=_optional(job/'template/plan.json',{})
            if plan.get('final_export_path'):
                workbook=Path(plan['final_export_path'])
                if workbook.is_file():
                    item['workbook_path']=str(workbook)
                    family_folder=workbook.parent.name
                    pics=job/'Fianl_pics'/family_folder
                    if pics.is_dir():item['pictures_path']=str(pics)
        rows.append(item)
    heartbeat=settings.get('heartbeat')
    try:ledger.require_workspace();workspace_ready=True
    except RuntimeError:workspace_ready=False
    archived={item['id'] for item in rows if item['history_only'] or item['state'] in {'delivered','cancelled','completed'}}
    alerts=ledger.alerts()
    for alert in alerts:
        key=alert.get('job')
        alert['historical']=bool(alert.get('ack') or key in archived)
        if not alert.get('ack') and key in pending_receipts and alert['code'] in {'evidence_unavailable','archive_maintenance_pending'}:
            alert['historical']=False
        if alert.get('ack') or key not in pending_receipts:continue
        job,owners=pending_receipts[key]
        if alert['code']=='unreadable_receipt':
            path=alert['message'].partition(': ')[0]
            try:alert['historical']=isinstance(read_json(resolve_job_owned_path(job,path)),dict)
            except (OSError,ValueError):alert['historical']=False
        if alert['code']=='receipt_evidence_invalid':
            slot=alert['message'].partition(':')[0].split('/')
            if len(slot)==2 and logical_task_id('generate',child=slot[0],role=slot[1]) in owners:
                alert['historical']=False
        if owners and alert['code']=='unknown_over_sla':
            path=re.fullmatch(r'Original request remains unresolved: (reports/image_responses/[a-f0-9]{64}/[a-f0-9]{32}\.json)',alert['message'])
            if path:
                try:record=_optional(resolve_job_owned_path(job,path[1]),{})
                except (OSError,ValueError):continue
                if record.get('status')=='submitted' and (record.get('request_audit') or {}).get('logical_task_id') in owners:
                    alert['historical']=False
    return {'jobs':rows,'paused':bool(settings['paused']),'cost':ledger.cost(),'currency':settings['policy'].get('currency'),
        'dispatcher_alive':bool(heartbeat and time.time()-heartbeat<15),'heartbeat':heartbeat,
        'workspace_ready':workspace_ready,'source_current':source_current,'alerts':alerts,'workspace_revision':identity({k:settings[k] for k in ('policy','source_revision','paused')}),
        'notification_status':notification_configuration()[2] or notification_configuration()[0],
        'notice':'Archive download is not current listing eligibility. UI alone does not start a dispatcher. Actual fees remain unreconciled.'}


def apply_action(ledger,body):
    """Serialize one decision; persisted results and original owners reconcile crashes."""
    from .process_lock import process_file_lock
    path=ledger.path.parent/'action_results'/(identity(body.get('decision_id'))+'.json')
    path.parent.mkdir(parents=True,exist_ok=True)
    with process_file_lock(path.with_suffix('.lock')):
        from .batch_ledger import action_authority
        with action_authority(ledger,body.get('decision_id')):
            return _apply_action_locked(ledger,body,path)


def recover_authorized_order(ledger,row,*,preview=False):
    """Apply a standing remote retry decision to a current, bound failure."""
    settings=ledger.settings();grant=settings['policy'].get('recovery_authorization') or {}
    now=time.time()
    if (settings['paused'] or row['state']!='exception' or row['id'] not in grant.get('jobs',[]) or
            grant.get('expires_at',0)<=now):return False
    prefix='auto-recovery:'+str(grant['id'])+':'+row['id']+':'
    with ledger.transaction() as db:
        decisions=list(db.execute('SELECT id,created,result,status FROM decisions WHERE job=? AND kind=? AND substr(id,1,?)=?',
            (row['id'],'console_action',len(prefix),prefix)))
    applied=[d for d in decisions if not d['result'] or json.loads(d['result']).get('status') in {'applied','already_applied'}]
    if len(applied)>=grant['max_actions_per_order']:return False
    cooldown=max([r['created'] for r in applied]+[row.get('execution_end') or row.get('started') or 0])+grant['backoff_seconds']
    job=Path(row['path']);state=_optional(job/'job_state.json',{});tasks=state.get('tasks',{})
    pending=[]
    for task in tasks.values() if isinstance(tasks,dict) else tasks:
        if task.get('status') in {'blocked','retryable'} and task.get('reason_code') in {
                'remote_result_unknown','provider_retry_exhausted','planning_receipt_unresolved'}:
            parts=task['logical_task_id'].split(':')
            if len(parts)>=2 and parts[0]==task.get('owner_stage'):
                pending.append({**task,'child':parts[1],'slot':parts[2] if len(parts)>2 else ''})
    if not pending:return False
    view=evidence(ledger,row['id']);choices=[];seen=set()
    for receipt in sorted(view['receipts'],key=lambda r:(r.get('submitted_at') or '',r['path']),reverse=True):
        owners=receipt['owners']
        relevant=[]
        for task in pending:
            wanted={task['logical_task_id']}
            if not wanted.intersection(owners):continue
            if task.get('receipt_id'):
                if receipt['request_id']!=task['receipt_id'] or task.get('receipt_key') and task['receipt_key']!=receipt.get('request_key'):continue
            elif sum(bool(wanted.intersection(other['owners'])) for other in view['receipts'])!=1:continue
            relevant.append(task)
        if not relevant or any(owner in seen for owner in owners):continue
        seen.update(owners)
        record=_optional(job/receipt['path'],{});status=receipt['status']
        if (record.get('resolution') or {}).get('consumed_by'):continue
        if status in {'unknown','submitted','known_failure','received'}:
            if record.get('schema','').startswith('service-'):
                body=(job/receipt['path']).with_suffix('.response')
                resolution = 'approve_one_retry' if not body.is_file() and (
                    status in {'unknown','submitted'} or record.get('rejection_sha256')) else ''
                if resolution:choices.append({'action':'resolve_service','receipt':receipt['path'],
                    'receipt_sha256':receipt['sha256'],'resolution':resolution})
            elif (status=='submitted' and not record.get('body_sha256')
                    and not receipt.get('provider_error',{}).get('code','').startswith('funding_')):
                choices.append({'action':'resolve_image','receipt':receipt['path'],
                    'receipt_sha256':receipt['sha256'],'resolution':'approve_one_resend'})
    # Planning retains its own journal and one-replacement consumption semantics.
    from .planning_journal import journal_path,PlanningJournal
    for child in {t['child'] for t in pending if t['owner_stage']=='brief'}:
        journal=_optional(journal_path(job,child),{})
        roles={t['slot'] for t in pending if t['child']==child and t['owner_stage']=='brief'}
        for request_id in PlanningJournal.pending_request_ids(journal,roles):
            request=journal['requests'][request_id]
            if request['status']=='unknown':
                choices.append({'action':'planning_retry','child':child,'request_id':request_id})
    for choice in choices:
        decision=prefix+identity({**choice,'source_revision':settings['source_revision']})
        if decision in {d['id'] for d in decisions}:continue
        try:
            if choice['action']=='resolve_service':
                from .service_response import resolve_service_response
                resolve_service_response(job/choice['receipt'],action=choice['resolution'],reason='Validate the bound receipt',preview=True)
            elif choice['action']=='planning_retry':
                from .planning_identity import journal_scope
                child=choice['child']
                planner=PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child),initialize=False)
                planner.resolve_request(choice['request_id'],reason='Validate the bound planning request',preview=True)
        except (ValueError,OSError,KeyError,RuntimeError):
            continue
        if now<cooldown:return 'waiting'
        if preview:return True
        result=apply_action(ledger,{**choice,'id':row['id'],'decision_id':decision,'expected_snapshot':view['snapshot'],
            'acknowledge_risk':True,'reason':'Standing recovery authorization '+grant['id']+
                '; retain original unknown/cost records; one retry within original order and monetary limits.'})
        return result.get('status') in {'applied','already_applied'}
    return False


def _finish_action(ledger,body,path,result):
    write_json(path,{'request':identity(body),'result':result})
    ledger.finish_action(body['decision_id'],result)
    return result


def _reconciled_owner(ledger,body):
    action=body['action'];decision=body['decision_id']
    if action in {'pause','resume'}:
        return bool(ledger.settings()['paused'])==(action=='pause')
    if action in {'cancel','publication_refresh','acknowledge_alert'}:
        with ledger.transaction() as db:
            return db.execute('SELECT 1 FROM decisions WHERE id=?',(decision+'/authority',)).fetchone() is not None
    row=_row(ledger,body['id']);job=Path(row['path']);metadata=_optional(job/'job.json',{})
    if action in {'business_input','template_conditions','download_recheck'}:
        field={'business_input':'business_decisions','template_conditions':'template_decisions','download_recheck':'download_rechecks'}[action]
        return any(r['id']==decision for r in metadata.get(field,[]))
    if action in {'resolve_service','resolve_image'}:
        path=resolve_job_owned_path(job,body['receipt'])
        receipt=_optional(path,{})
        if action=='resolve_image' and body['resolution']=='provider_confirmed_failure':
            from .image_response import confirmed_provider_failure
            return bool(receipt and body.get('provider_record') and file_sha256(path)==body['receipt_sha256']
                        and confirmed_provider_failure(path,receipt)==body['provider_record'])
        resolution=receipt.get('resolution') or {}
        return resolution.get('action')==body['resolution'] and resolution.get('reason')==body['reason']
    if action in {'planning_retry','planning_recover'}:
        from .planning_journal import journal_path
        journal=_optional(journal_path(job,body['child']),{})
        request=journal.get('requests',{}).get(body['request_id'],{})
        if action=='planning_retry':return (request.get('resolution') or {}).get('reason')==body['reason']
        return request.get('status') in {'received','rejected','not_sent'}
    from .io import read_jsonl
    if action=='source_review':
        from .final_source_intents import SOURCE_INTENT_REVIEW_ARTIFACT
        path=job/'reports'/SOURCE_INTENT_REVIEW_ARTIFACT
        return any(all(r.get(k)==body.get(k) for k in ('child','source_index','role','source_sha256','reason')) for r in (read_jsonl(path) if path.is_file() else []))
    return False


def _resume_decided_work(ledger,row,body):
    from .production_batch import queue_image_receipts, queue_planning_receipt, review_revision
    job=Path(row['path'])
    if body['action'] in {'planning_retry','planning_recover'}:
        return queue_planning_receipt(ledger, row, body['child'], body['request_id'])
    if body['action']=='resolve_image' and (row.get('package') or body.get('resolution')=='provider_confirmed_failure'):
        receipt=read_json(resolve_job_owned_path(job,body['receipt']))
        return bool(queue_image_receipts(ledger,row,job,{receipt['request_audit']['logical_task_id']}))
    return bool(ledger.requeue(row['id'],review_revision=review_revision(job,ledger=ledger),explicit=True,
                               source_review=body['action']=='source_review'))


def _apply_action_locked(ledger,body,result_path):
    key=body.get('id') or 'workspace';decision=body.get('decision_id');action=body.get('action')
    previous=ledger.begin_action(key,decision,body)
    if previous is not None:
        if previous.get('status')!='pending_reconciliation':return previous
        if result_path.is_file():
            saved=read_json(result_path)
            if saved['request']!=identity(body):raise ValueError('Console result belongs to another decision')
            ledger.finish_action(decision,saved['result']);return saved['result']
        if _reconciled_owner(ledger,body):
            queued=_resume_decided_work(ledger,_row(ledger,key),body) if key!='workspace' and action not in {'cancel','acknowledge_alert','publication_refresh'} else False
            return _finish_action(ledger,body,result_path,{'status':'applied','recovered_from':'original_owner','queued':queued,'requests_sent':0})
    try:
        if action in {'pause','resume'}:
            if body.get('expected_snapshot')!=status_snapshot(ledger)['workspace_revision']:raise ValueError('Workspace view is stale')
            if action=='resume':ledger.require_workspace()
            ledger.pause(action=='pause');result={'status':action,'requests_sent':0}
        elif action=='acknowledge_alert':
            ledger.acknowledge(body['alert_id'],decision_id=decision+'/authority',reason=body['reason']);result={'status':'acknowledged','requests_sent':0}
        elif action=='cancel':
            # Stopping an idle order must not depend on readable image artifacts.
            if order_type(json.loads(_row(ledger,key)['spec'])) not in BATCH_TASKS:raise ValueError('该任务仅供查看记录')
            ledger.cancel_order(key,decision_id=decision+'/authority',reason=body['reason'])
            result={'status':'cancelled','requests_sent':0}
        else:
            row=_row(ledger,key);job=Path(row['path'])
            if row['state']=='superseded':raise ValueError('原订单已留档，请操作新的正式订单')
            view=evidence(ledger,key)
            if row['state']=='running':raise ValueError('A worker owns this order; pause and wait for settlement before changing evidence')
            if body.get('expected_snapshot')!=view['snapshot']:raise ValueError('Order evidence changed; refresh the page before deciding')
            if view['task_type'] not in BATCH_TASKS:raise ValueError('该任务仅供查看记录')
            if not view['listing'] and (action in {'business_input','template_conditions','publication_refresh'}
                    or action=='revise' and body.get('revision_mode')=='publication_reprocess'):
                raise ValueError('图片测试只交付本地成图；此动作适用于正式生产')
            from .plugin import load_plugin
            plugin=load_plugin(json.loads(row['spec'])['category'])
            reason=body['reason']
            if action in {'revise','planning_review','resolve_service','resolve_image','planning_retry','publication_refresh','download_recheck'}:
                if body.get('acknowledge_risk') is not True:raise ValueError('Explicit acknowledgement required for this action')
            if action=='business_input':
                from .job import update_business_inputs,_validate_business_input,load_job
                data=body['data'];_validate_business_input(data,load_job(job))
                target=job/'reports/business_inputs'/(identity(data)+'.json');write_json(target,data)
                result=update_business_inputs(job,target,expected_job_sha256=view['job_sha256'],decision_id=decision,reason=reason)
            elif action=='template_conditions':
                from .template_engine import update_template_dispositions
                result=update_template_dispositions(job,plugin,records=body['records'],expected_job_sha256=view['job_sha256'],decision_id=decision,reason=reason,
                    work_children=tuple(view['preflight'].get('work_children') or ()))
            elif action=='download_recheck':
                from .asset_manager import authorize_download_recheck
                result=authorize_download_recheck(job,body['targets'],decision_id=decision,reason=reason)
            elif action=='source_review':
                from .final_source_intents import record_source_intent_review
                result=record_source_intent_review(job,child=body['child'],source_index=int(body['source_index']),role=body['role'],reason=reason,
                    expected_source_sha256=body['source_sha256'])
            elif action=='planning_review':
                from .visual_design_kit import preflight_planning_tasks
                selection={k:body[k] for k in ('child','role','visual_design_kit_id')}
                selection['revision_note']=reason
                preflight_planning_tasks(job,plugin,[selection])
                ledger.queue_revision(key,decision,{'authority':'planning',**selection,'reason':reason,'outcome':'pending'})
                result={'status':'planning_revision_queued','decision_id':decision,'requests_sent':0}
            elif action=='revise':
                from .image_tasks import read_image_tasks
                from .image_prompt_compiler import read_image_prompts,prompt_for_task
                from .candidate_state import current_candidate,next_candidate_revision,_adoption_original,revision_original_matches
                from .status import job_run_lock
                with job_run_lock(job):
                    task=next(t for t in read_image_tasks(job,category_id=plugin.category_id)['tasks']
                              if (t['child'],t['role'])==(body['child'],body['role']))
                    mode=body.get('revision_mode','targeted_edit')
                    if mode not in {'targeted_edit','full_redraw','publication_reprocess'}:raise ValueError('Unsupported revision mode')
                    original=body.get('original_candidate')
                    if original:
                        if mode!='full_redraw':raise ValueError('Changed-contract revision requires explicit full_redraw from the current bound source')
                        candidate=_adoption_original(job,original)
                        if not revision_original_matches(candidate,task,body.get('redraw_source_sha256')):raise ValueError('Confirm the current original for this child and role')
                    else:candidate=current_candidate(job,task,required=True)
                    if candidate['candidate_sha256']!=body['candidate_sha256']:raise ValueError('Revision candidate changed')
                    if original:
                        from .image_prompt_compiler import refresh_reviewed_slot
                        task=refresh_reviewed_slot(job,plugin,body['child'],body['role'])
                        if task['formation_status']!='ready' or not revision_original_matches(candidate,task,body.get('redraw_source_sha256')):
                            raise ValueError('Reviewed output has no current contract for this original')
                    if mode=='publication_reprocess' and body.get('upscale_artifact_confirmed') is not True:
                        raise ValueError('Publication reprocessing requires a confirmed upscale artifact on this candidate')
                    prompt=prompt_for_task(read_image_prompts(job,category_id=plugin.category_id,task_keys={(body['child'],body['role'])}),task)
                    intent={k:body[k] for k in ('child','role','candidate_sha256','reason')}
                    intent.update(task_fingerprint=task['task_fingerprint'],prompt_sha256=prompt['prompt_sha256'],
                                  revision_mode=mode,revision=next_candidate_revision(job,task,candidate['candidate_revision']+1,skip_existing=True),
                                  outcome='pending',status='revision_queued',upscale_artifact_confirmed=body.get('upscale_artifact_confirmed',False))
                    if 'display_copy' in body:
                        if mode=='publication_reprocess' or original:raise ValueError('Use the current edit candidate for a copy correction')
                        from .image_tasks import revision_edit_task
                        corrected=revision_edit_task(job,plugin,task,display_copy=body['display_copy'])
                        if corrected['display_copy_contract']==task['display_copy_contract'] and mode=='full_redraw':
                            raise ValueError('The selected copy already matches the original full-redraw instructions')
                        intent['display_copy']=body['display_copy']
                    elif original:intent.update(original_candidate=original,redraw_source_sha256=task['source_sha256'])
                    elif mode!='publication_reprocess' and task['role'].split('_',1)[0] in {'func','size'}:
                        from .candidate_state import _manifest_path
                        from .visual_design_kit import _read_previous
                        parent=_manifest_path(job,{**task,'task_fingerprint':Path(candidate['candidate_path']).name.split('.')[0]},candidate['candidate_revision'])
                        kit=_read_previous(job,plugin.category_id)[task['child']]
                        intent.update(authority='planning',visual_design_kit_id=kit['visual_design_kit_id'],revision_note=reason,
                                      planned_parent={'path':str(parent.relative_to(job)),'sha256':file_sha256(parent)})
                    ledger.queue_revision(key,decision,intent)
                result={'status':'revision_queued','decision_id':decision,'requests_sent':0}
            elif action in {'resolve_service','resolve_image'}:
                from .status import job_run_lock
                matching=next((r for r in view['receipts'] if r['path']==body['receipt'] and r['sha256']==body['receipt_sha256']),None)
                if not matching:raise ValueError('Receipt is not in the displayed enrolled order evidence')
                receipt=resolve_job_owned_path(job,body['receipt'])
                with job_run_lock(job):
                    if file_sha256(receipt)!=body['receipt_sha256']:raise ValueError('Receipt changed; refresh evidence')
                    if action=='resolve_image':
                        from .image_response import resolve_response
                        result=resolve_response(job,str(receipt),action=body['resolution'],reason=reason,provider_record=body.get('provider_record'))
                    else:
                        from .service_response import resolve_service_response
                        result=resolve_service_response(receipt,action=body['resolution'],reason=reason)
            elif action in {'planning_retry','planning_recover'}:
                from .status import job_run_lock
                from .planning_journal import PlanningJournal,journal_path
                from .planning_identity import journal_scope
                child=body['child']
                if child not in {s['child'] for s in view['skus']}:raise ValueError('Planning child is outside enrolled family')
                with job_run_lock(job):
                    journal=PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child),initialize=False)
                    if action=='planning_retry':result=journal.resolve_request(body['request_id'],reason=reason,allow_same_provider=body.get('allow_same_provider') is True)
                    else:
                        request=journal.read()['requests'][body['request_id']]
                        journal.settle_attempt(body['request_id'],job=job,trace=request['context']['trace'],known_unsent=request.get('physical_count')==0)
                        result=journal.read()['requests'][body['request_id']]
            elif action=='publication_refresh':
                ledger.publication_refresh(key,decision_id=decision+'/authority',reason=reason)
                result={'status':'queued_publish_and_template_only','requests_sent':0}
            else:raise ValueError('Unsupported authority action')
            if action not in {'revise','planning_review'}:
                result={**result,'queued':_resume_decided_work(ledger,row,body)}
            result={'status':'applied' ,'owner_result':result,'requests_sent':0,'note':'Resident dispatcher may resume within the original order limits'}
        return _finish_action(ledger,body,result_path,result)
    except Exception as exc:
        if result_path.is_file():
            return {**read_json(result_path)['result'],'settlement_pending':True}
        result={'status':'rejected','error':str(exc),'requests_sent':0}
        return _finish_action(ledger,body,result_path,result)


def make_server(path, *, port=8766):
    ledger=BatchLedger(path);ledger.require_workspace();ledger.settings();token=secrets.token_hex(24)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def respond(self,data, *, status=200,content_type='application/json; charset=utf-8',attachment=False):
            self.send_response(status);self.send_header('Content-Type',content_type);self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff');self.send_header('X-Frame-Options','DENY')
            self.send_header('Content-Security-Policy',"default-src 'self'; img-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            if attachment:self.send_header('Content-Disposition',f'attachment; filename="{attachment}"')
            self.end_headers()
            if isinstance(data,Path):
                import shutil
                with data.open('rb') as handle:shutil.copyfileobj(handle,self.wfile)
            else:self.wfile.write(data if isinstance(data,bytes) else json.dumps(data,ensure_ascii=False,default=str).encode())
        def host(self):
            if self.headers.get('Host')!=f'127.0.0.1:{self.server.server_port}':raise ValueError('Unexpected host')
        def do_GET(self):
            try:
                self.host();route=urlparse(self.path);key=route.path.split('/')[-1]
                if route.path=='/':self.respond(PAGE_PATH.read_text(encoding='utf-8').replace('__TOKEN__',token).encode(),content_type='text/html; charset=utf-8')
                elif route.path=='/api/status':self.respond(status_snapshot(ledger))
                elif route.path=='/healthz':
                    from .production_batch import production_revision,order_configuration_hold
                    settings=ledger.settings();now=time.time();rows=ledger.rows()
                    dispatcher=getattr(self.server,'dispatcher_thread',None)
                    notifier=getattr(dispatcher,'notification_thread',None) if dispatcher else getattr(self.server,'notification_thread',None)
                    reasons=[]
                    if settings['source_revision']!=production_revision():reasons.append('source_revision_changed')
                    if getattr(self.server,'dispatch_required',False) and (not dispatcher or not dispatcher.is_alive() or not settings['heartbeat'] or now-settings['heartbeat']>15):reasons.append('dispatcher_stalled')
                    if not notifier or not notifier.is_alive():reasons.append('notification_loop_stopped')
                    from .batch_notifications import notification_configuration
                    if notification_configuration()[2]:reasons.append(notification_configuration()[2])
                    if any(r['state']=='running' and r['lease_until']<now-15 for r in rows):reasons.append('expired_worker_unsettled')
                    if any(not r['ack'] and (delivery:=json.loads(r['delivery'] or '{}')).get('status')!='delivered' and delivery.get('attempt',0)>=5 for r in ledger.alerts()):reasons.append('notification_delivery_exhausted')
                    waiting=sorted(r['id'] for r in rows if r['state'] in {'queued','retry'} and r['due']<=now
                                   and order_type(spec:=json.loads(r['spec'])) in BATCH_TASKS and not order_configuration_hold(spec,r['path']))
                    signature=(tuple(waiting),max((r['started'] or 0 for r in rows),default=0))
                    probe=getattr(self.server,'claim_progress_probe',None)
                    if not probe or probe[0]!=signature or settings['paused'] or sum(r['state']=='running' for r in rows)>=settings['policy'].get('workers',1):
                        self.server.claim_progress_probe=(signature,now)
                    elif waiting and now-probe[1]>30:reasons.append('dispatcher_not_claiming_ready_orders')
                    self.respond({'ready':not reasons,'paused':bool(settings['paused']),'reasons':reasons,
                                  'heartbeat':settings['heartbeat'],'source_revision':settings['source_revision'],
                                  'service_pid':os.getpid(),'requests_sent':0},status=503 if reasons else 200)
                elif route.path.startswith('/api/evidence/'):self.respond(evidence(ledger,key))
                elif route.path.startswith('/api/eligibility/'):
                    from .delivery_package import current_delivery
                    row=_row(ledger,key)
                    if row['state']=='superseded':self.respond({'eligible':False,'reason':'原订单已留档'});return
                    result=current_delivery(row['path']);self.respond({'eligible':True,'revision':result['revision'],'checked_at':time.time()})
                elif route.path.startswith('/workbook/'):
                    from zipfile import ZipFile
                    from .delivery_package import archive_delivery
                    result=archive_delivery(_row(ledger,key)['path'])
                    with ZipFile(result['download_path']) as archive:
                        self.respond(archive.read('listing.xlsm'),content_type='application/vnd.ms-excel.sheet.macroEnabled.12',attachment='listing.xlsm')
                elif route.path.startswith('/download/'):
                    from .delivery_package import archive_delivery
                    result=archive_delivery(_row(ledger,key)['path']);self.respond(Path(result['download_path']),content_type='application/zip',attachment='listing-package.zip')
                elif route.path.startswith('/image/'):
                    view=evidence(ledger,key);sha=parse_qs(route.query).get('sha',[''])[0]
                    allowed={r.get('candidate_sha256'):r.get('local_path') for r in view['rows']}
                    allowed.update({r['candidate_sha256']:r['local_delivery_path']
                                    for r in view['summary'].get('image_delivery', [])
                                    if r.get('candidate_sha256') and r.get('local_delivery_path')})
                    allowed.update({r.get('source_sha256'):r.get('raw_path') for r in view['sources']})
                    allowed.update({ref.get('sha256'):ref.get('path') for row in view['rows'] for ref in row.get('reference_images',[])})
                    image=resolve_job_owned_path(_row(ledger,key)['path'],allowed[sha])
                    if file_sha256(image)!=sha:raise ValueError('Image changed; refresh source evidence')
                    self.respond(image,content_type='image/png' if image.suffix.lower()=='.png' else 'image/jpeg')
                else:self.respond({'error':'Not found'},status=404)
            except Exception as exc:self.respond({'error':str(exc)},status=409)
        def do_POST(self):
            try:
                self.host()
                origin=f'http://127.0.0.1:{self.server.server_port}'
                if self.headers.get('Origin')!=origin or self.headers.get('X-Factory-Token')!=token:raise ValueError('Action origin/token mismatch')
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=262144:raise ValueError('Invalid action size')
                body=json.loads(self.rfile.read(length))
                if self.path=='/api/action':
                    result=apply_action(ledger,body);self.respond(result,status=409 if result.get('status')=='rejected' else 200)
                elif self.path=='/api/order':
                    from .production_batch import create_batch
                    spec=body['spec']
                    if 'business_input' in body:
                        if spec.get('purpose') not in LISTING_TASKS:raise ValueError('业务档案适用于正式生产')
                        target=ledger.path.parent/'inputs'/(identity(body['business_input'])+'.json');write_json(target,body['business_input'])
                        spec={**spec,'business_input_path':str(target)}
                    enrolled=create_batch(ledger.path,{'policy':ledger.settings()['policy'],'group_id':body.get('group_id','console'),'jobs':[spec]})
                    self.respond({'status':'enrollment_result','items':enrolled.enrollment_results,'requests_sent':0})
                else:self.respond({'error':'Not found'},status=404)
            except Exception as exc:self.respond({'error':str(exc)},status=409)
    return ThreadingHTTPServer(('127.0.0.1',port),Handler)


def serve(path, *, port=8766,dispatch=False):
    import threading
    from .paths import FACTORY_ROOT
    from .io import load_env
    for name in ('config.env','config.local.env'):
        load_env(FACTORY_ROOT/name,override=True,only_keys={'FACTORY_ALERT_CHANNEL','FACTORY_ALERT_WEBHOOK_URL'})
    ledger=BatchLedger(path);ledger.require_workspace();settings=ledger.settings()
    server=make_server(path,port=port);stop=threading.Event();worker=None
    from .batch_notifications import run_notifications
    notifier=None
    if not dispatch:
        notifier=threading.Thread(target=run_notifications,args=(BatchLedger(path),stop),daemon=False);notifier.start()
    server.notification_thread=notifier;server.dispatch_required=dispatch
    if dispatch:
        from .production_batch import run_batch
        outcome={}
        def dispatch_loop():outcome.update(run_batch(path,stop_event=stop))
        worker=threading.Thread(target=dispatch_loop,daemon=False);worker.start()
        server.dispatcher_thread=worker
    print(f'Workspace console: http://127.0.0.1:{server.server_port}; dispatcher={dispatch}',flush=True)
    server.timeout=1
    try:
        while True:
            if worker and not worker.is_alive() and outcome.get('retired'):break
            if (worker and not worker.is_alive()) or (notifier and not notifier.is_alive()):
                raise RuntimeError('Production service loop stopped; supervisor may restart the same paused workspace')
            server.handle_request()
    finally:
        server.server_close();stop.set()
        if worker:worker.join()
        if notifier:notifier.join(timeout=12)
    if dispatch and outcome.get('retired'):
        import sys
        os.execv(sys.executable,[sys.executable,*sys.orig_argv[1:]])
