"""Persistent batch entry to the existing production stage controller, one process per job."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from functools import lru_cache, partial
from typing import Any

import psutil

from .image_role_ocr import PADDLEOCR_RECEIPTS
from .batch_ledger import (
    AdmissionDenied, BatchLedger, BATCH_TASKS, IMAGE_TEST, LISTING_TASKS,
    REVIEW_PREFIX, identity, order_identity, order_stages, order_type,
)
from .io import file_sha256, read_json, write_json
from .paths import FACTORY_ROOT
from .process_lock import stop_process


def _connection_independent(value):
    """Code and configuration that affect execution, with credentials removed."""
    import re
    from urllib.parse import urlsplit,urlunsplit,parse_qsl,urlencode
    secret=re.compile(r'^(key|token|access_token|api_?key|api_?token|x_api_key|authorization|proxy_authorization|bearer_token|secret.*|password)$',re.I)
    if isinstance(value,dict):return {k:_connection_independent(v) for k,v in value.items() if not secret.fullmatch(k.replace('-','_'))}
    if isinstance(value,list):return [_connection_independent(v) for v in value]
    if isinstance(value,str) and value.startswith(('https://','http://')):
        parsed=urlsplit(value);host=parsed.hostname or ''
        if ':' in host:host='['+host+']'
        if parsed.port:host+=':'+str(parsed.port)
        query=urlencode([(k,'<credential>' if re.search('key|token|secret|signature',k,re.I) else v) for k,v in parse_qsl(parsed.query,keep_blank_values=True)])
        return urlunsplit((parsed.scheme,host,re.sub(r'/p/[^/]+/','/p/<credential>/',parsed.path),query,parsed.fragment))
    return value


def configuration_revision(config_path, *, metadata_config=''):
    from .io import environment_values
    import re
    values=environment_values(FACTORY_ROOT/'config.env',FACTORY_ROOT/'config.local.env',metadata_config,config_path)
    registry=(json.loads(values['AMAZON_FACTORY_API_REGISTRY']) if values.get('AMAZON_FACTORY_API_REGISTRY') else
              read_json(Path(values.get('AMAZON_FACTORY_API_REGISTRY_FILE') or FACTORY_ROOT/'configs/api_registry.json')))
    from .api_registry import _items_from_payload
    entries=_items_from_payload(registry)
    aliases={r.get(k) for r in entries if isinstance(r,dict) for k in ('key_env','api_key_env','bearer_env','bearer_token_env','token_env','authorization_env')}
    semantic={k:_connection_independent(v) for k,v in values.items() if k not in aliases
        and not k.startswith('FACTORY_ALERT_')
        and not re.search(r'(?:^|_)(?:API_KEY|API_TOKENS?|ACCESS_TOKEN|SECRET(?:_ACCESS_KEY)?|ACCESS_KEY_ID|BEARER_TOKEN|PASSWORD|TOKENS?)$',k,re.I)
        and k.upper() not in {'HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','NO_PROXY','AMAZON_FACTORY_API_REGISTRY'}}
    # The installed workspace revision already pins its explicitly managed backup routes.
    # Per-order overrides and all primary routes remain frozen in the original order.
    workspace_registry=FACTORY_ROOT/'configs/api_registry.json'
    installed=Path(values.get('AMAZON_FACTORY_API_REGISTRY_FILE') or workspace_registry).resolve()==workspace_registry.resolve()
    if installed and not values.get('AMAZON_FACTORY_API_REGISTRY') and isinstance(registry,dict) and 'providers' in registry:
        def workspace_backup(route):
            return (isinstance(route,dict) and route.get('workspace_fallback') is True
                    and route.get('scope') in {'visual_planning','image_generation'})
        registry={**registry,'providers':[route for route in registry['providers'] if not workspace_backup(route)]}
    return identity({'environment':semantic,'registry':_connection_independent(registry)})


def order_configuration_hold(spec, job):
    saved = spec.get('config_semantics_sha256')
    if not saved and not spec.get('config_path'):
        return None
    try:
        metadata = read_json(Path(job)/'job.json')
        current = configuration_revision(spec['config_path'], metadata_config=metadata.get('config_path', ''))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {'recorded': saved, 'current': None, 'reason': '订单执行配置暂不可读取（'+type(exc).__name__+'）'}
    if saved == current:
        return None
    # Accept only the explicitly recorded pair of complete config hashes for a supplier withdrawal.
    from .provider_policy import ProviderPolicyError, load_provider_policy
    try:
        if load_provider_policy().get('retired_route_config_revisions', {}).get(saved) == current:
            return None
    except (OSError, ValueError, ProviderPolicyError):
        pass
    return {'recorded': saved, 'current': current, 'reason': '订单执行配置已变化，恢复原配置或明确修订本单即可领取'}


def _config_file_revision(path):
    try:return identity(_connection_independent(read_json(path)))
    except ValueError:return identity({'invalid_configuration_sha256':file_sha256(path)})


def _ui_execution_revision(text):
    from html.parser import HTMLParser
    class Contract(HTMLParser):
        def __init__(self):super().__init__();self.script=False;self.parts=[]
        def handle_starttag(self,tag,attrs):
            if tag=='script':self.script=True
            if tag in {'script','form','input','select','option','button','textarea'}:
                self.parts.append((tag,sorted((k,v) for k,v in attrs if k not in {'class','style'})))
        def handle_endtag(self,tag):
            if tag=='script':self.script=False
        def handle_data(self,data):
            if self.script:self.parts.append(data)
    parser=Contract();parser.feed(text);return identity(parser.parts)


@lru_cache(maxsize=512)
def _python_execution_revision(source: bytes) -> str:
    import ast
    import hashlib

    try:
        tree = ast.parse(source)
    except (SyntaxError, UnicodeError, ValueError):
        return hashlib.sha256(source).hexdigest()
    return identity(ast.dump(tree, include_attributes=False))


def production_revision():
    scripts = {'factory.py','Start-ProductionConsole.ps1',
               'Install-ProductionConsole.ps1','Observe-ProductionConsole.ps1'}
    files = [path for folder in ('core', 'products', 'schemas', 'configs')
             for path in (FACTORY_ROOT / folder).rglob('*')
             if path.is_file() and path.suffix in {'.py', '.json', '.yaml', '.ps1', '.html', '.js'} and '__pycache__' not in path.parts]
    files.extend(path for path in (FACTORY_ROOT/'scripts').glob('*') if path.name in scripts and path.is_file())
    return identity({path.relative_to(FACTORY_ROOT).as_posix():
                     _ui_execution_revision(path.read_text(encoding='utf-8-sig')) if path.suffix=='.html' else
                     _python_execution_revision(path.read_bytes()) if path.suffix == '.py' else
                     _config_file_revision(path) if path.suffix=='.json' and path.is_relative_to(FACTORY_ROOT/'configs') else file_sha256(path)
                     for path in sorted(files)})


def create_batch(path, manifest, *, fresh_freeze=False):
    """Per-item admission receipts; atomic means all-or-none ledger enrollment."""
    from .batch_ledger import _validate_policy,execution_policy
    from .job import JobError, initialize_prepared_job, prepare_job, resume_job_initialization
    from .plugin import load_plugin
    import inspect,re
    ledger=BatchLedger(path)
    policy=execution_policy(manifest['policy']) if 'policy' in manifest else (execution_policy(ledger.settings()['policy']) if ledger.path.is_file() else {})
    _validate_policy(policy)
    entries=manifest.get('jobs');atomic=True if fresh_freeze else manifest.get('atomic',False)
    if not isinstance(entries,list) or not entries or type(atomic) is not bool:
        raise ValueError('Explicit job list and boolean atomic policy required')
    fields=set(inspect.signature(prepare_job).parameters)-{'plugin'}
    image_fields={'seed_asin','brand','marketplace','config_path','design_pack_path','brand_brief_path'}
    batch_fields={'category','child_ids','stages','purpose'}
    root=ledger.path.parent/'new_jobs';prepared=[];receipts=[]
    for index,original in enumerate(entries):
        try:
            if (not isinstance(original,dict) or not isinstance(original.get('purpose'),str)
                    or original['purpose'] not in BATCH_TASKS):
                raise ValueError('请选择任务类型：image_test、selected_production 或 family_production')
            spec={k:v for k,v in original.items() if k not in {'max_paid_calls','budget_microunits'}}
            kind=spec['purpose']; image_test=kind==IMAGE_TEST
            job_fields=image_fields if image_test else fields
            allowed=job_fields|batch_fields|{'image_roles'}
            if 'image_roles' in spec:
                from .run_scope import image_role_selection
                spec['image_roles']=image_role_selection(spec['image_roles'])
            allowed.add('freeze_id' if image_test else 'reproduce_from')
            if 'freeze_id' in spec and (not isinstance(spec['freeze_id'],str) or not re.fullmatch('[0-9a-f]{32}',spec['freeze_id'])):
                raise ValueError('重新冻结使用独立的 32 位运行标识，接续时沿用原标识')
            unsupported=set(spec)-allowed
            if unsupported:raise ValueError('所选任务类型不接受这些字段：'+', '.join(sorted(unsupported)))
            if 'reproduce_from' in spec and (not isinstance(spec['reproduce_from'],str)
                    or not re.fullmatch('[0-9a-f]{64}',spec['reproduce_from'])):
                raise ValueError('重新生产需要完整的原正式订单号')
            if spec.get('stages') is not None:spec['stages']=order_stages(spec)
            children=spec.get('child_ids',[])
            if not isinstance(children,list) or any(not isinstance(c,str) or not re.fullmatch('[A-Z0-9]{10}',c) for c in children) or len(set(children))!=len(children):raise ValueError('Explicit child IDs must be unique ASINs')
            if kind=='selected_production' and not children:raise ValueError('指定子体生产需要填写目标子体 ASIN')
            if kind=='family_production' and children:raise ValueError('全家族生产使用核实到的家族成员，子体清单须留空')
            if not image_test and not str(spec.get('seller_id') or '').strip():raise ValueError('Seller identity required')
            plugin=load_plugin(spec['category'])
            if plugin.manifest.get('lifecycle')!='production_ready':raise ValueError('Unsupported production category')
            config=Path(spec.get('config_path') or FACTORY_ROOT/'config.local.env').resolve()
            if not config.is_file():raise ValueError('Explicit execution configuration file is missing')
            spec.update(config_path=str(config),config_semantics_sha256=configuration_revision(config))
            if spec.get('business_input_path'):spec['business_input_sha256']=file_sha256(Path(spec['business_input_path']))
            job_inputs={k:v for k,v in spec.items() if k in job_fields}
            if image_test:
                job_inputs.update(brand=job_inputs.get('brand') or 'Generic',sku_prefix='IMGTEST')
            inputs = prepare_job(plugin=plugin, **job_inputs)
            if 'reproduce_from' in spec:
                inputs[0]['reproduce_from'] = spec['reproduce_from']
            if 'freeze_id' in spec:inputs[0]['freeze_id']=spec['freeze_id']
            for field in ('seed_asin', 'seller_id', 'marketplace', 'listing_intent'):
                if field in spec:
                    spec[field] = inputs[0][field]
            if image_test and not children:
                spec['child_ids']=[spec['seed_asin']]
            key=order_identity(spec)
            prepared.append((index,spec,root/f"{spec['seed_asin']}_{key[:20]}",inputs))
        except (ValueError,OSError,KeyError,TypeError,JobError) as exc:
            receipts.append({'index':index,'status':'rejected','error':str(exc)})
    if atomic and receipts or not prepared:
        raise ValueError('No enrollment performed: '+json.dumps(receipts,ensure_ascii=False))
    ledger.require_workspace()
    if not ledger.path.exists():
        try:ledger.create(policy=policy,source_revision=production_revision())
        except FileExistsError:pass  # A concurrent complete publication is checked below.
        ledger.pause()
    if execution_policy(ledger.settings()['policy'])!=policy:raise ValueError('Order enrollment cannot replace workspace dispatch settings')
    group=str(manifest.get('group_id') or 'default')
    atomic_rows=ledger.enqueue_many([(s,p) for _,s,p,_ in prepared],group=group,fresh_freeze=fresh_freeze) if atomic else None
    for position,(index,spec,target,inputs) in enumerate(prepared):
        row=None
        try:
            row=atomic_rows[position] if atomic_rows is not None else ledger.enqueue(spec,target,group=group)
            target=Path(row['path']);key=row['id'];result='reused'
            from .process_lock import process_file_lock
            with process_file_lock(ledger.path.parent/'initializers'/(key+'.lock')):
                row=next(current for current in ledger.rows() if current['id']==key)
                if row['state']=='initializing':
                    initialization_key=identity(json.loads(row['spec']))
                    if (target/'initialization.json').is_file():
                        resume_job_initialization(target,expected_key=initialization_key)
                    else:
                        initialize_prepared_job(inputs,out_root=root,timestamp=key[:20],
                                                reserved_path=target,initialization_key=initialization_key)
                    ledger.initialized(key);result='accepted'
            receipts.append({'index':index,'id':key,'status':result})
        except (ValueError,OSError,KeyError,TypeError,JobError) as exc:
            receipts.append({'index':index,'id':row['id'] if row else None,
                             'status':'initialization_incomplete' if row else 'rejected','error':str(exc)})
    ledger.enrollment_results=sorted(receipts,key=lambda r:r['index'])
    return ledger


RECEIPT_LOCATIONS=('reports/image_responses','source/apify_requests','reports/copy_requests',
    PADDLEOCR_RECEIPTS,'reports/storage_requests','reports/storage_verifications')


def _receipt_files(directory):
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    yield from _receipt_files(entry.path)
                elif entry.name.endswith('.json') and entry.is_file(follow_symlinks=False):
                    try:yield Path(entry.path),entry.stat(follow_symlinks=False)
                    except FileNotFoundError:continue
    except FileNotFoundError:
        return


def authority_receipts(job):
    return (path for folder in RECEIPT_LOCATIONS for path,_ in _receipt_files(Path(job)/folder))


@lru_cache(maxsize=8192)
def _poll_json(path, identity):
    return read_json(path)


def _observed_json(path, stat=None):
    stat=stat or path.stat()
    return _poll_json(path,(stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns))


def _pending_receipts(job,directory=None,*,waiting=(),include_images=True):
    # Rebuild the index on cold start. Closed immutable receipts need no sidecar polling.
    for root in ([directory] if directory else (Path(job)/folder for folder in RECEIPT_LOCATIONS if include_images or folder!='reports/image_responses')):
        for path,stat in _receipt_files(root):
            try:
                row=_observed_json(path,stat)
                if not isinstance(row,dict):raise ValueError('Receipt is not an object')
            except (OSError,ValueError) as exc:
                yield path,None,exc
                continue
            if row.get('status') in {'finalized','known_failure','closed'}:continue
            if (row.get('schema')=='service-response-v1' and row.get('status')=='received'
                    and row.get('response_sha256') and not set(row.get('owners') or ()).intersection(waiting)):
                continue
            yield path,row,None


@lru_cache(maxsize=2048)
def _arrival_digest(path, size, mtime_ns, ctime_ns):
    # A polling hint only. Every consuming owner independently validates bytes;
    # these cached hints cannot qualify a candidate, settle money or allow POST.
    return file_sha256(Path(path)) if size<=128*1024*1024 else 'oversize-arrival'


@lru_cache(maxsize=256)
def _poll_digest(path, identity):
    return file_sha256(path)


def _observed_digest(path):
    stat=path.stat()
    return _poll_digest(path,(stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns))


def _observed_since(task,started):
    from datetime import datetime
    try:return datetime.fromisoformat(task.get('updated_at','')).timestamp()>=started
    except (ValueError,TypeError):return False


def review_revision(job, *, ledger=None, target=None, recording_wait=False, ocr_bindings=None):
    from .final_source_intents import SOURCE_INTENT_REVIEW_ARTIFACT, SourceIntentPolicyStale, SourceRoleReviewPending
    from .production import PRODUCTION_STAGES
    job = Path(job)
    files = [] if target else [job/'job.json',job/'source/product_family_v3.json',job/'reports'/SOURCE_INTENT_REVIEW_ARTIFACT]
    stage='brief' if target and target.get('authority') in {'planning','planning_receipt'} else 'generate'
    from .status import logical_task_id
    logical=logical_task_id(stage,child=target['child'],role=target['role'] or ('design_kit' if stage=='brief' else '')) if target else None
    decisions={str(p.relative_to(job)):_observed_digest(p) for p in files if p.is_file()}
    state=_observed_json(job/'job_state.json') if (job/'job_state.json').is_file() else {}
    storage_dir=None
    if target:
        if target.get('authority')=='receipt':
            publication=(state.get('tasks') or {}).get(logical_task_id('publish',child=target['child'],role=target['role']),{})
            directory=publication.get('storage_receipt_dir')
            if directory and publication.get('status')!='success':
                from .paths import resolve_job_owned_path
                storage_dir=resolve_job_owned_path(job/'reports',directory)
                decisions['storage_owner']=directory
                logical=publication['logical_task_id']
        from .io import read_image_inventory
        from .image_tasks import IMAGE_TASK_ARTIFACT
        from .image_prompt_compiler import IMAGE_PROMPT_ARTIFACT
        for artifact,field in ((IMAGE_TASK_ARTIFACT,'task_fingerprint'),(IMAGE_PROMPT_ARTIFACT,'prompt_sha256')):
            path=job/'reports'/artifact
            if path.is_file():
                owned,issues=read_image_inventory(path, lambda _: None, task_keys={(target['child'],target['role'])})
                decisions[field]=[r.get(field) for r in owned]
                decisions[field+'_issues']=[r['reason'] for r in issues if r['child']==target['child'] and r['role']==target['role']]
                if (artifact==IMAGE_TASK_ARTIFACT and target.get('authority')=='ocr' and target.get('source_revision')
                        and target.get('action')!='read_source' and not any(r.get('formation_status')=='ready'
                            and r.get('source_sha256')==target.get('source_sha256') for r in owned)):
                    from .plugin import load_plugin
                    category=_observed_json(job/'job.json')['category_id']
                    if ocr_bindings is None:ocr_bindings={}
                    owner=(job,target['child'])
                    if owner not in ocr_bindings:
                        try:ocr_bindings[owner]=_current_ocr_inventory(job,load_plugin(category),target['child'])
                        except SourceRoleReviewPending as review:ocr_bindings[owner]=review
                        except SourceIntentPolicyStale as stale:ocr_bindings[owner]=stale
                    bindings=ocr_bindings[owner]
                    if isinstance(bindings,SourceIntentPolicyStale):
                        # A code change alone is not a receipt arrival. The outer source-review
                        # digest can wake the order when new SHA-bound evidence is actually saved.
                        previous=(target.get('wait') or {}).get('evidence')
                        if previous:return previous
                    elif isinstance(bindings,SourceRoleReviewPending):
                        decisions['pending_child_source_review']=bindings.review_fingerprint
                    else:
                        current=bindings.get((target['source_index'],target['source_sha256'],target['source_revision']))
                        if current:decisions['settled_source_output_roles']=current
                if artifact==IMAGE_TASK_ARTIFACT and len(owned)==1 and target.get('revision_mode')=='full_redraw':
                    from .image_generation import unissued_redraw_evidence
                    evidence=unissued_redraw_evidence(job,owned[0],target)
                    if evidence:
                        from .image_tasks import image_tasks_current
                        from .plugin import load_plugin
                        decisions['unissued_redraw_prompt']=[evidence,image_tasks_current(job,load_plugin(owned[0]['category_id']),
                            include_optional=True,task_keys={(target['child'],target['role'])})]
        slot=(state.get('tasks') or {}).get(logical,{})
        if slot.get('local_export_error') and (job/'source/product_family_v3.json').is_file():
            from .publish import export_family_folder
            family=_observed_json(job/'source/product_family_v3.json')['family']
            directory=job/'Fianl_pics'/export_family_folder(job,family)/target['child']
            for export in directory.glob(target['role']+'.*'):
                if export.stem==target['role'] and export.suffix.lower() in {'.png','.jpeg','.jpg','.webp'} and export.is_file():
                    st=export.stat()
                    decisions[export.name]=_arrival_digest(str(export),st.st_size,st.st_mtime_ns,st.st_ctime_ns)
    row=next((r for r in ledger.rows() if Path(r['path']).resolve()==job.resolve()),None) if ledger else None
    order=row
    selected=order_stages(json.loads(row['spec']),resume_stages=json.loads(row['resume_stages']) if row.get('resume_stages') else None) if row else None
    oversized=[t for t in (state.get('tasks') or {}).values() if t.get('reason_code')=='generation_prompt_length'
               and t.get('status')=='blocked' and (not target or t.get('logical_task_id')==logical)]
    if oversized:
        from .api_registry import image_provider_entries
        from .image_prompt_compiler import IMAGE_PROMPT_ARTIFACT
        from .io import read_image_inventory
        from .image_provider_routing import role_key
        roles={role_key(t['role']) for t in oversized if t.get('role')}
        if not roles:
            roles={role_key(t['logical_task_id'].rsplit(':',1)[-1]) for t in oversized}
        entries=image_provider_entries()
        decisions['image_route_limits']=[(e.name,e.raw.get('prompt_max_chars'),e.raw.get('allowed_roles')) for e in entries
                                         if roles.intersection(e.raw.get('allowed_roles') or [])]
        if not target and (path:=job/'reports'/IMAGE_PROMPT_ARTIFACT).is_file():
            keys={tuple(t['logical_task_id'].rsplit(':',2)[-2:]) for t in oversized}
            prompts,_=read_image_inventory(path,lambda _:None,task_keys=keys)
            decisions['oversized_image_prompts']=[r.get('prompt_sha256') for r in prompts]
    pending=[t for t in (state.get('tasks') or {}).values() if t.get('status') not in {'success','skipped','deferred','not_required'}
             and (not target or t.get('logical_task_id')==logical)
             and t.get('owner_stage') in PRODUCTION_STAGES and (not selected or t.get('owner_stage') in selected)
             and t.get('request_outcome')!='unknown' and t.get('remote_request_allowed') is not False]
    failure=_observed_json(job/'reports/batch_failure.json') if not target and (job/'reports/batch_failure.json').is_file() else {}
    if row and failure.get('attempt')==row['attempt'] and failure.get('task_status')=='retryable' and failure.get('request_outcome')=='not_sent':
        pending.append({**failure,'status':'retryable','owner_stage':failure.get('stage')})
    # Only a failed service depends on its connections; contract/receipt waits do not.
    connection_stages={t.get('owner_stage') for t in pending if t.get('status')=='retryable'
        and t.get('owner_stage')!='classify' and t.get('reason_code') not in {'local_commit_pending','contract_repairable','protocol_incomplete','needs_policy_confirmation','local_tool_failed'}}
    if connection_stages and (job/'job.json').is_file():
        from .io import environment_values
        metadata=read_json(job/'job.json')
        connections=environment_values(FACTORY_ROOT/'config.env',FACTORY_ROOT/'config.local.env',metadata.get('config_path',''))
        from .api_registry import configured_registry_entries
        scopes={scope for stage,scope in {'brief':'visual_planning','generate':'image_generation'}.items() if stage in connection_stages}
        entries=[entry for entry in configured_registry_entries(settings=connections) if scopes.intersection(entry.scopes)]
        variables={value for entry in entries for name,value in entry.raw.items() if name.endswith('_env') and isinstance(value,str)}
        prefixes=tuple(prefix for stage,prefixes in {'fetch':('APIFY_',),'copy':('COPY_','DEEPSEEK_'),
                         'publish':('R2_','OCI_','ORACLE_')}.items() if stage in connection_stages for prefix in prefixes)
        decisions['failed_service_connections']=identity({'entries':[entry.raw for entry in entries],'values':{k:v for k,v in connections.items() if k in variables or prefixes and k.startswith(prefixes)}})
        # A provider cooldown is time-dependent state. Include its active bit in
        # the wake revision so an exception is requeued when the cooldown expires,
        # even if credentials/configuration did not change and no new call occurred.
        from .model_call_health import model_call_health_ledger_path, model_provider_cooldown_active
        health_path=model_call_health_ledger_path()
        health=read_json(health_path) if health_path.is_file() else {}
        health_rows={}
        for entry in entries:
            for scope in set(entry.scopes).intersection(scopes):
                health_key=f'{scope}|{entry.name}|{entry.model}'
                health_row=(health.get('entries') or {}).get(health_key)
                if not isinstance(health_row,dict):
                    continue
                revision=str(health_row.get('configuration_revision') or '')
                health_rows[health_key]={
                    'last_status':health_row.get('last_status'),
                    'cooldown_active':model_provider_cooldown_active(
                        scope=scope,provider=entry.name,model=entry.model,
                        configuration_revision=revision,
                    ),
                }
        decisions['provider_health_cooldowns']=identity(health_rows)
    # Owner receipts/local arrivals wake existing work for owner validation.
    # Polling never re-hashes all finalized images; a wake is not new permission.
    directory=(storage_dir or job/'reports/image_responses') if target else None
    waiting={logical} if target else {k for k,t in (state.get('tasks') or {}).items()
                                   if t.get('status') in {'retryable','blocked','failed','awaiting_receipt'}}
    for path,row,error in (() if target and stage=='brief' else _pending_receipts(job,directory,waiting=waiting,include_images=bool(target))):
        if error:
            if storage_dir or not target:decisions[path.relative_to(job).as_posix()]='unreadable'
            continue
        if target and not storage_dir and (row.get('request_audit') or {}).get('logical_task_id')!=logical:continue
        key=path.relative_to(job).as_posix()
        if path.with_suffix('.provider-failure').is_file():decisions[key+'.provider-failure']=file_sha256(path.with_suffix('.provider-failure'))
        if row.get('resolution'):decisions[key]=row['resolution']
        awaiting_body = row.get('status') in {'submitted','unknown','received','resend_authorized'} or (
            row.get('status')=='retry_authorized' and (row.get('resolution') or {}).get('action')=='approve_one_retry')
        for field,suffix in (('response_sha256','.response'),('raw_sha256','.bin'),('body_sha256','.http')):
            saved=path.with_suffix(suffix)
            if row.get(field):
                decisions[key+suffix]={'declared_sha256':row[field],'present':saved.is_file(),
                    'status':row.get('status'),'local_finalization':row.get('local_finalization')}
            elif awaiting_body and saved.is_file():
                stat=saved.stat()
                if stat.st_size:
                    decisions[key+suffix]={'unsettled_arrival':_arrival_digest(str(saved),stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns)}
    family=_observed_json(job/'source/product_family_v3.json') if not storage_dir and (job/'source/product_family_v3.json').is_file() else {}
    if target and not storage_dir:
        decisions['child_facts']=next((c for c in family.get('family',{}).get('children',[]) if c['asin']==target['child']),{})
    from .planning_journal import journal_path
    for child in (family.get('family') or {}).get('children',[]):
        if target and (stage!='brief' or child['asin']!=target['child']):continue
        path=journal_path(job,child['asin'])
        if path.is_file():
            try:row=_observed_json(path)
            except (OSError,ValueError):
                decisions[path.relative_to(job).as_posix()]='unreadable'
                continue
            requests={k:r for k,r in row.get('requests',{}).items() if target and
                      (not target.get('request_id') or k==target['request_id']) and
                      (not target.get('role') or not r.get('context',{}).get('roles') or target['role'] in r['context']['roles'])}
            arrivals={}
            for k,r in requests.items() if target else ():
                if r.get('provider_result') and not (r.get('resolution') or {}).get('consumed_by'):
                    arrivals[k]=r['provider_result']
                if r.get('status') not in {'closed','submitted','unknown','retry_authorized'} or (r.get('resolution') or {}).get('consumed_by'):continue
                trace=r.get('context',{}).get('trace')
                if trace:
                    from .paths import resolve_job_owned_path
                    envelope=resolve_job_owned_path(job,Path(trace)/'http_response.receipt')
                    if envelope.is_file():
                        stat=envelope.stat()
                        arrivals[k]=(arrivals.get(k),_arrival_digest(str(envelope),stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns))
            decisions[path.relative_to(job).as_posix()]={
                # Preserve the digest of decisions already made. They cannot authorize new work.
                'grants':row.get('grants',[]),'adoptions':row.get('operation_authorizations',[]),
                'restorations':{k:r for k,r in row.get('restorations',{}).items() if r.get('status') in {'completed','cancelled'}},
                **({'arrivals':arrivals} if arrivals else {}),
                'received':{k:r['result_sha256'] for k,r in requests.items() if target and r.get('status')=='received'
                            and r.get('result_path') and r.get('result_sha256')
                            and (job/r['result_path']).resolve().is_relative_to(job.resolve())
                            and (job/r['result_path']).is_file()},
                'resolutions':{k:r['resolution'] for k,r in requests.items() if r.get('resolution')}}
            if target and target.get('authority')=='planning':
                slot=row.get('roles',{}).get(target['role'],{})
                origin=slot.get('origin') or {}
                if (slot.get('issue') or {}).get('code')=='source_missing':
                    from .planning_feedback import review_source_ids
                    from .release_manifest import RELEASE_ARTIFACT
                    release=job/'reports'/RELEASE_ARTIFACT
                    cited=review_source_ids(target.get('revision_note'))
                    if cited and release.is_file():
                        sources=_observed_json(release).get('source_inventory_coverage',{}).get('rows',[])
                        available={r['source_id']:r['source_sha256'] for r in sources if r.get('child')==target['child'] and r.get('source_id') in cited and r.get('source_sha256')}
                        if available:decisions['review_attachments']=available
                if slot.get('phase')=='ready' and origin.get('kind')=='tool' and origin.get('packet',{}).get('response_sha256'):
                    decisions['reviewed_role_origin']=(origin.get('content_id'),origin['packet']['response_sha256'])
    for path in (() if target else (job/'reports/image_contract_reprojection').glob('*/decision.json')):
        row=read_json(path)
        if row.get('status') in {'completed','cancelled'}:decisions[path.relative_to(job).as_posix()]=file_sha256(path)
    # A newly actionable intent has not been consumed by recording the order's wait.
    if order and not target and not recording_wait:
        ocr_bindings={}
        changes=[intent['decision_id'] for intent in ledger.revision_intents(order['id']) if intent.get('wait') and
                 intent['wait']['evidence']!=review_revision(job,ledger=ledger,target=intent,ocr_bindings=ocr_bindings)]
        if changes:decisions['revisions_ready']=changes
    return REVIEW_PREFIX+identity(decisions)


def _current_ocr_inventory(job,plugin,child):
    from .final_source_intents import ocr_output_inventory,read_final_source_intents
    from .run_scope import read_run_scope
    from .visual_design_kit import _read_previous
    kit=_read_previous(job,plugin.category_id).get(child,{})
    sources=[s for s in read_final_source_intents(job,plugin=plugin,children={child}) if s.get('status')=='success']
    allocated=ocr_output_inventory(job,plugin,read_run_scope(job),kit,sources)
    by_source={}
    for slot in allocated:
        by_source.setdefault(slot['source_id'],[]).append(slot['role'])
    return {(s['source_index'],s['source_sha256'],s['input_revision_id']):by_source.get(f"source_{s['source_index']:02d}",[]) for s in sources}


def _ocr_output_roles(release,intent,slots,projected=()):
    child,role=intent['child'],intent['role']
    sha=intent.get('source_sha256')
    if (child,role) in slots and (not sha or slots[child,role].get('source_sha256')==sha):
        return [role]
    if not sha:return [role]
    source=next((s for s in release.get('source_inventory_coverage',{}).get('rows',[])
                 if (s.get('child'),s.get('source_index'),s.get('source_sha256'))==
                    (child,intent.get('source_index'),sha)),{})
    # Reclassification can move the original to a different slot. Verify the
    # replacement's edit base before crediting it with this source's delivery.
    assigned=projected or source.get('allocated_roles',[])
    return [r for r in assigned if (child,r) not in slots or slots[child,r].get('source_sha256')==sha
            or not slots[child,r].get('source_sha256') and not slots[child,r].get('candidate_sha256')
            and slots[child,r].get('request_outcome')!='unknown']


def _queue_settled_source(ledger,key,child,role,index,sha,original,revision,*,worker_lease=None):
    intent={'authority':'ocr','child':child,'role':role,'source_index':index,'source_sha256':sha,
            'ocr_job_id':original,'source_revision':revision,'reason':'Original source transcription received'}
    ledger.queue_revision(key,'ocr:'+identity([key,intent]),intent,worker_lease=worker_lease)


def _delivered_slot_proofs(job, slots):
    from .product_family import read_product_family
    from .publish import export_family_folder,local_delivery_current
    from .status import logical_task_id
    path=job/'job_state.json'
    approved=[s for s in slots if s.get('final_decision')=='approved']
    if not approved or not path.is_file():return {}
    tasks=read_json(path)['tasks']
    folder=export_family_folder(job,read_product_family(job,source_snapshot=True)['family'])
    return {(s['child'],s['role']):s['candidate_sha256'] for s in approved
            if (task:=tasks.get(logical_task_id('generate',child=s['child'],role=s['role']),{})).get('status')=='success'
            and local_delivery_current(job,folder,s,task)}


def _execute_ocr_revisions(request,intents,*,queue):
    from dataclasses import replace
    from .production import run_job
    from .release_manifest import build_release_manifest
    from .final_source_intents import SourceIntentPolicyStale, SourceRoleReviewPending, build_final_source_intents, read_final_source_intents, reconcile_ocr_results
    child=intents[0]['child'];job=request.job_dir
    from .io import frozen_execution_environment
    metadata=read_json(job/'job.json')
    config=(FACTORY_ROOT/'config.env',FACTORY_ROOT/'config.local.env',metadata.get('config_path',''),request.config_path)
    reads = { (i['child'],i['source_index'],i['source_sha256']):i['next_read']
              for i in intents if i.get('action')=='read_source' and i['next_read']['at']<=time.time() }
    if reads:
        with frozen_execution_environment(*config):
            reconcile_ocr_results(job,request.plugin,read_sources=reads,settings=os.environ,queue=queue)
    outcome={i['decision_id']:'' for i in intents if i.get('action')=='read_source'}
    intents=[i for i in intents if i['decision_id'] not in outcome]
    if not intents:
        return outcome
    try:
        child_rows=read_final_source_intents(job,plugin=request.plugin,children={child})
    except (SourceRoleReviewPending,SourceIntentPolicyStale):
        # Apply the saved SHA-bound review through normal local classification before allocating its siblings.
        child_rows=build_final_source_intents(job_dir=job,plugin=request.plugin,work_children=(child,),
                                             allow_ocr_submit=False)['tasks']
    sources={r['source_index']:r for r in child_rows if r['child']==child}
    def slots():
        with frozen_execution_environment(*config):
            current=build_release_manifest(job_dir=job,plugin=request.plugin,work_children=(child,))
        return current,{(r['child'],r['role']):r for r in current['rows']}
    release,current=slots();work={};inventory=None
    delivered=_delivered_slot_proofs(job,current.values())
    for intent in intents:
        key=intent['decision_id']
        source=sources.get(intent['source_index'],{});proof=source.get('ocr_evidence',{})
        roles=_ocr_output_roles(release,intent,current)
        if roles and all((child,r) in delivered for r in roles):outcome[key]=''
        elif (source.get('source_sha256')!=intent['source_sha256'] or not proof.get('available')
              or proof.get('job_id')!=intent['ocr_job_id'] or source.get('input_revision_id')!=intent['source_revision']):
            outcome[key]='Original OCR result has not settled on the selected child source'
        else:
            if not roles:
                # A paid read can create a new gallery slot. The last export
                # predates that slot. Resolve its owner against current evidence.
                if inventory is None:
                    inventory=_current_ocr_inventory(job,request.plugin,child)
                bound=inventory.get((source['source_index'],source['source_sha256'],source['input_revision_id']),[])
                roles=_ocr_output_roles(release,intent,current,bound)
            remaining=[r for r in roles if (child,r) not in delivered]
            if remaining:work[key]=remaining
            elif roles:outcome[key]=''
            else:outcome[key]='The current gallery has no output bound to the settled source'
    if work:
        scoped=replace(request,scheduled_unit=True,work_children=(child,),work_roles=tuple(sorted({r for roles in work.values() for r in roles})),
                       required_only=False,all_generation_tasks=True)
        result=run_job(scoped,stages=['brief','generate']+(['publish'] if request.production else []))
        _,current=slots()
        for key,roles in work.items():
            pending=next((current.get((child,r),{}) for r in roles if current.get((child,r),{}).get('final_decision')!='approved'),None)
            outcome[key]='' if pending is None else (pending.get('task_error') or result.get('error') or pending.get('final_decision') or 'Source arrived; its slot has no task yet')
    return outcome


def _execute_revision(ledger,row,request,intent):
    from dataclasses import replace
    from .io import frozen_execution_environment
    from .status import record_task_successes,record_task_failures,job_run_lock
    job=request.job_dir
    child,role=intent['child'],intent['role']
    if intent.get('authority')=='planning_receipt':
        from .planning_identity import journal_scope
        from .planning_journal import PlanningJournal,journal_path
        from .production import run_job
        book=PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child),initialize=False)
        original=book.read()['requests'][intent['request_id']]
        if (book.arrival_evidence(original)!=intent['evidence'] or book.work_intent(child,intent['request_id'],original)['roles']!=intent['roles']):
            return 'Original planning request or its scope changed'
        if intent.get('authorization_id') and (original.get('resolution') or {}).get('authorization_id') != intent['authorization_id']:
            return 'The original planning retry decision changed'
        from .release_manifest import build_release_manifest
        current=build_release_manifest(job_dir=job,plugin=request.plugin,work_children=(child,))
        requested=intent['roles'] or ([s['role'] for s in current['rows']]
            if current.get('production_task_completion',{}).get('frozen_inventory_complete') is True else [])
        scoped_slots={s['role']:s for s in current['rows'] if s['role'] in requested}
        if requested and row.get('package') and all(scoped_slots.get(r,{}).get('final_decision')=='approved' for r in requested):
            from .delivery_package import archive_delivery
            archived=archive_delivery(job)
            if all(archived['files'].get(f"images/{child}/{r}.png",{}).get('sha256')==scoped_slots[r]['candidate_sha256']
                   for r in requested):return None
        delivered=_delivered_slot_proofs(job,scoped_slots.values())
        remaining=tuple(r for r in requested if (child,r) not in delivered)
        scoped=replace(request,scheduled_unit=True,work_children=(child,),work_roles=remaining,
                       required_only=False,all_generation_tasks=True)
        if requested and not remaining:
            if request.production:
                scoped=replace(scoped,work_roles=tuple(requested),all_generation_tasks=False)
                run_job(scoped,stages=['publish']+([] if row.get('package') else ['copy']))
            return ''
        stages=['brief','generate']+(['publish'] if request.production else [])
        result=run_job(scoped,stages=stages)
        if request.production and not row.get('package'):
            run_job(replace(scoped,all_generation_tasks=False),stages=['copy'])
        release=build_release_manifest(job_dir=job,plugin=request.plugin,work_children=(child,))
        formed=[s for s in release['rows'] if not remaining or s['role'] in remaining]
        if not any(s['formation_status']=='ready' and s['final_decision']!='blocked_task' for s in formed):
            return next((s['task_error'] for s in formed if s.get('task_error')),None) or result.get('error') or 'Original planning response has not formed any of its image tasks'
        return ''  # Any subsequent image or storage failure belongs to that stage and slot.
    if intent.get('authority')=='receipt':
        from .production import run_job
        from .publish import current_published_release_rows
        from .image_tasks import read_image_tasks
        from .image_prompt_compiler import read_image_prompts,prompt_for_task
        from .candidate_state import current_candidate,candidate_prompt_current
        from .image_response import receipt_work
        task=next(t for t in read_image_tasks(job,category_id=request.plugin.category_id,task_keys={(child,role)})['tasks']
                  if (t['child'],t['role'])==(child,role))
        prompts=read_image_prompts(job,category_id=request.plugin.category_id,task_keys={(child,role)})
        prompt=prompt_for_task(prompts,task)
        scoped=replace(request,scheduled_unit=True,work_children=(child,))
        candidate=current_candidate(job,task,read_only=True,current_prompt=prompt)
        if not candidate:
            from .status import task_record
            actual=receipt_work(job,task,prompt['prompt'],task_record(job,task['logical_task_id']))
            if actual!=(intent['action'],intent.get('receipt_evidence',{})) or (
                    not actual[1] and intent.get('task_binding')!=[task['task_fingerprint'],prompt['prompt_sha256']]):
                return 'Original slot evidence changed; no replacement submitted'
            ran=run_job(replace(scoped,all_generation_tasks=True,work_slots=((child,role),)),stages=['generate'])
            candidate=current_candidate(job,task,read_only=True,current_prompt=prompt)
            if not candidate:return ran.get('error') or 'Original image still unresolved'
        if not candidate_prompt_current(task=task,candidate=candidate,prompt=prompt):return 'Candidate prompt changed'
        if not request.production:
            return ''
        run_job(replace(scoped,all_generation_tasks=False,work_roles=(role,)),stages=['publish'])
        selected={'child':child,'role':role,'candidate_sha256':candidate['candidate_sha256'],'local_path':candidate['candidate_path']}
        if not current_published_release_rows(job,[selected],verified=True,finalized_only=True):return 'Original slot URL awaits verification'
        if not row.get('package') and request.production:
            run_job(replace(scoped,all_generation_tasks=False),stages=['copy'])
        return ''
    if intent.get('authority')=='planning':
        from .visual_design_kit import _read_previous,_review_seen,planning_revision_inputs_current,preflight_planning_tasks
        from .production import run_job
        def reviewed():
            kit=_read_previous(job,request.plugin.category_id)[child]
            origin=kit['planner']['role_origins'].get(role)
            ready=any(brief['role']==role and brief['status']=='ready' for brief in kit['image_briefs'])
            seen=ready and origin and _review_seen(job,role,origin,{role:intent['revision_note']})
            if not planning_revision_inputs_current(job,kit,intent['visual_design_kit_id']):
                if not seen:raise ValueError('Planning review sources or design inputs changed; original decision retained')
                preflight_planning_tasks(job,request.plugin,[{'child':child,'role':role,'revision_note':intent['revision_note'],
                                                            'visual_design_kit_id':kit['visual_design_kit_id']}])
            return seen
        if not reviewed():
            selection={k:intent[k] for k in ('child','role','revision_note')}
            selection['visual_design_kit_id']=_read_previous(job,request.plugin.category_id)[child]['visual_design_kit_id']
            run_job(replace(request,planning_tasks=(selection,),all_generation_tasks=False,
                production=False,upload=False,write_excel=False,child_ids=(),limit=0),stages=['brief'])
            if not reviewed():
                from .planning_journal import journal_path
                issue=read_json(journal_path(job,child))['roles'][role].get('issue') or {}
                return issue.get('message') or 'Planning revision awaits the original role evidence'
            if not intent.get('planned_parent'):return ''
        from .image_prompt_compiler import refresh_reviewed_slot,read_image_prompts,prompt_for_task
        with job_run_lock(job):
            task=refresh_reviewed_slot(job,request.plugin,child,role)
            if task['formation_status']!='ready':return task['formation_reason']
            if not intent.get('planned_parent'):return ''
            prompt=prompt_for_task(read_image_prompts(job,category_id=request.plugin.category_id,task_keys={(child,role)}),task)
            if intent['revision_mode']=='full_redraw' and prompt['prompt_sha256']==intent['prompt_sha256']:
                return 'The scoped planning revision left the actual image instructions unchanged; original image retained'
            intent={**intent,'task_fingerprint':task['task_fingerprint'],'prompt_sha256':prompt['prompt_sha256']}
    from .image_generation import run_image_revision
    from .job import load_job
    with job_run_lock(job), frozen_execution_environment(FACTORY_ROOT/'config.env',FACTORY_ROOT/'config.local.env',
                                                        load_job(job).get('config_path',''),request.config_path):
        result=run_image_revision(job_dir=job,plugin=request.plugin,config_path=request.config_path,
            production=request.production,authorized_revision=intent,upscale_artifact_confirmed=intent.get('upscale_artifact_confirmed',False),
            deadline_monotonic=request.deadline_monotonic,**{k:intent[k] for k in ('child','role','candidate_sha256','reason','revision_mode')})
        attempt='revision:'+intent['decision_id']
        if result.get('failures'):
            record_task_failures(job,owner_stage='generate',attempt_id=attempt,failures=result['failures'])
            return ' | '.join(str(f.get('error') or f['failure_owner']) for f in result['failures'])
        if not result.get('tasks'):return 'Revision returned no saved candidate for the selected role'
        record_task_successes(job,owner_stage='generate',attempt_id=attempt,tasks=result['tasks'])
        return next((t['local_export_error'] for t in result['tasks'] if t.get('local_export_error')),'')


def _worker(path, key, lease):
    ledger = BatchLedger(path)
    ledger.require_workspace()
    row = ledger.worker(key, lease)
    # The worker registers itself before importing or entering any stage.
    ledger.attach_process(row,os.getpid(),psutil.Process().create_time())
    import threading
    started=time.monotonic();finished=threading.Event()
    def measure():
        while not finished.wait(1):ledger.record_execution(row,time.monotonic()-started)
    clock_thread=threading.Thread(target=measure,daemon=True);clock_thread.start()
    try:
        spec = json.loads(row['spec'])
        kind = order_type(spec)
        if kind not in BATCH_TASKS:raise ValueError('This order type does not use the batch stage worker')
        production = kind in LISTING_TASKS
        if production_revision() != ledger.settings()['source_revision']:
            raise ValueError('Source changed; pause and explicitly reconcile execution revision on the original workspace/order')
        hold = order_configuration_hold(spec, row['path'])
        if hold:
            raise ValueError(hold['reason'])
        os.environ.update(FACTORY_BATCH_DB=str(ledger.path), FACTORY_BATCH_JOB=key, FACTORY_BATCH_LEASE=lease)
        from .plugin import load_plugin
        from .production import JobRunRequest, run_job
        selected_stages=order_stages(spec,resume_stages=json.loads(row['resume_stages']) if row.get('resume_stages') else None)
        request = JobRunRequest(job_dir=Path(row['path']), plugin=load_plugin(spec['category']),
            config_path=spec['config_path'], child_ids=tuple(spec.get('child_ids') or ()), image_roles=tuple(spec.get('image_roles') or ()),
            production=production, upload=production and spec.get('upload', True), write_excel=production,
            execution_policy=spec.get('execution_policy', 'progressive'),
            resume=True, all_generation_tasks=not selected_stages or 'generate' in selected_stages,
            deadline_monotonic=time.monotonic() + max(0, row['lease_until'] - time.time()))
        if production and row.get('package') and row.get('resume_stages') and selected_stages==['publish','template']:
            from .delivery_package import refresh_archived_urls
            refresh_archived_urls(request.job_dir,row['package'],config_path=request.config_path)
            return
        settle_delivered_waits(ledger,row)
        ocr_bindings={}
        revisions=[intent for intent in ledger.revision_intents(key) if not intent.get('wait') or
                   intent['wait']['evidence']!=review_revision(request.job_dir,ledger=ledger,target=intent,ocr_bindings=ocr_bindings)]
        if not revisions and row.get('reason')=='Explicit single revision queued':return
        if revisions:
            completed=[];already_archived=set()
            groups={}
            for intent in revisions:
                group=('ocr',intent['child']) if intent.get('authority')=='ocr' else ('decision',intent['decision_id'])
                groups.setdefault(group,[]).append(intent)
            for (kind,_),group in groups.items():
                for intent in group:ledger.revision_execution(key,lease,intent['decision_id'])
                try:
                    outcomes=(_execute_ocr_revisions(request,group,queue=partial(_queue_settled_source,ledger,key,worker_lease=lease)) if kind=='ocr' else
                              {group[0]['decision_id']:_execute_revision(ledger,row,request,group[0])})
                except AdmissionDenied:
                    raise
                except (ValueError,RuntimeError,OSError,KeyError,StopIteration) as exc:
                    outcomes={i['decision_id']:str(exc) or type(exc).__name__ for i in group}
                for intent in group:
                    error=outcomes[intent['decision_id']]
                    if error:
                        wait={'reason':error[:1000],'evidence':review_revision(request.job_dir,ledger=ledger,target=intent)}
                        if intent.get('authority')=='planning' and (original:=_waiting_plan_request(wait)):
                            wait['request_id']=original
                        ledger.revision_execution(key,lease,intent['decision_id'],waiting=wait)
                    else:
                        completed.append(intent['decision_id'])
                        if intent.get('authority')=='planning_receipt' and error is None:already_archived.add(intent['decision_id'])
            receipt_slots={i['decision_id']:(i['child'],i['role']) for i in revisions
                           if i.get('authority') in {'receipt','ocr'} and i.get('action')!='read_source'
                           and request.production and i['decision_id'] in completed}
            planning_arrived=any(i.get('authority')=='planning_receipt' and i['decision_id'] in completed
                                 and i['decision_id'] not in already_archived for i in revisions)
            if receipt_slots or request.production and planning_arrived:
                from dataclasses import replace
                packaged=run_job(replace(request,scheduled_unit=True,all_generation_tasks=False),stages=['template'])
                files={}
                if packaged.get('delivery_status') in {'listing_ready','order_complete'}:
                    from .paths import resolve_job_owned_path
                    folder=request.job_dir/'delivery'
                    revision=read_json(folder/'current.json')['revision']
                    files=read_json(resolve_job_owned_path(folder,Path(revision)/'commit.json'))['files']
                for decision,(child,role) in receipt_slots.items():
                    intent=next(i for i in revisions if i['decision_id']==decision)
                    if not row.get('package'):continue
                    if f'images/{child}/{role}.png' not in files:
                        completed.remove(decision)
                        ledger.revision_execution(key,lease,decision,waiting={'reason':packaged.get('error') or 'Updated workbook/archive pending',
                            'evidence':review_revision(request.job_dir,ledger=ledger,target=intent)})
            if row.get('package') and all(i.get('authority')=='receipt' or i['decision_id'] in already_archived for i in revisions):
                for decision in completed:ledger.revision_execution(key,lease,decision,completed=True)
                return
            from .release_manifest import build_release_manifest
            from .status import job_run_lock
            from .production import _write_summary
            with job_run_lock(request.job_dir):
                release=build_release_manifest(job_dir=request.job_dir,plugin=request.plugin)
                for decision in completed:ledger.revision_execution(key,lease,decision,completed=True)
                settle_delivered_waits(ledger,row,release=release)
                waits=[r['wait']['reason'] for r in ledger.revision_intents(key) if r.get('wait')]
                _write_summary(request,status='partial_success' if waits else 'success',timings={},started=started,
                               release=release,error=' | '.join(waits))
            return
        if row.get('package') and row.get('reason')=='Explicit single revision queued':return
        run_job(request, stages=selected_stages)
    except Exception as exc:
        from .status import exception_recovery
        disposition,recovery=exception_recovery(exc,'bootstrap')
        cause=exc;seen=set()
        while not getattr(cause,'reason_code',None) and (cause.__cause__ or cause.__context__) and id(cause) not in seen:
            seen.add(id(cause));cause=cause.__cause__ or cause.__context__
        # The old worker may fail after its lease expired or was replaced.
        # Serialize this diagnostic write with lease changes; never clobber the
        # replacement worker's failure report. Request receipts remain untouched.
        try:
            with ledger.transaction() as db:
                ledger._leased_job(db, key, lease, time.time())
                write_json(Path(row['path']) / 'reports/batch_failure.json',
                           {'lease': lease, 'attempt':row['attempt'], 'error': f'{type(exc).__name__}: {exc}'[:2000],
                            **recovery,'task_status':disposition,'stage':getattr(cause,'stage',''),
                            'service':getattr(cause,'service','')})
        except AdmissionDenied:
            pass
        raise
    finally:
        finished.set();clock_thread.join(timeout=2)
        ledger.record_execution(row,time.monotonic()-started,finished=True)


def settle_delivered_waits(ledger, row, *, release=None):
    """Finish source/transport waits whose exact child slots have already been delivered."""
    key=row['id'];job=Path(row['path'])
    waits=[i for i in ledger.revision_intents(key) if i.get('wait') and
           i.get('authority') in {'ocr','receipt','planning_receipt'}]
    if not waits:return 0
    from .release_manifest import RELEASE_ARTIFACT
    path=job/'reports'/RELEASE_ARTIFACT
    if release is None and not path.is_file():return 0
    archive=None
    try:
        release=release or read_json(path)
        slots={(s['child'],s['role']):s for s in release['rows']}
        candidates=[]
        for intent in waits:
            child=intent['child']
            roles=intent.get('roles') if intent.get('authority')=='planning_receipt' else [intent['role']]
            if intent.get('authority')=='ocr':
                roles=_ocr_output_roles(release,intent,slots)
                if roles!=[intent['role']] and not all(any(a.get('kind')=='edit_base' and a.get('phase')=='delivered'
                        and a.get('original_sha256')==intent.get('source_sha256') for a in slots.get((child,r),{}).get('sent_source_attachments',[])) for r in roles):continue
            if not roles and intent.get('authority')=='planning_receipt' and release.get('production_task_completion',{}).get('frozen_inventory_complete') is True:
                roles=[role for asin,role in slots if asin==child]
            if roles and all(slots.get((child,role),{}).get('final_decision')=='approved' for role in roles):
                candidates.append((intent,child,roles))
        delivered=_delivered_slot_proofs(job,(slots[key] for key in {(child,role) for _,child,roles in candidates for role in roles}))
        settled={i['decision_id']:(i,{role:delivered[child,role] for role in roles})
                 for i,child,roles in candidates if all((child,role) in delivered for role in roles)}
        if settled and row.get('package'):
            from .delivery_package import archive_delivery
            archive=archive_delivery(job)
            settled={key:(i,proof) for key,(i,proof) in settled.items()
                     if all(archive['files'].get(f"images/{i['child']}/{role}.png",{}).get('sha256')==sha
                            for role,sha in proof.items())}
    except (OSError,ValueError,KeyError,RuntimeError) as exc:
        ledger.record_alert(key,'image_delivery_read','Could not settle delivered waits: '+str(exc)[:350])
        return 0
    if not settled:return 0
    with ledger.transaction() as db:
        owner=db.execute('SELECT lease,state FROM jobs WHERE id=?',(key,)).fetchone()
        if not owner or owner['lease']!=row.get('lease') or owner['state']!=row['state']:return 0
        reasons=set();count=0
        for decision,(intent,evidence) in settled.items():
            current=db.execute("SELECT result FROM decisions WHERE id=? AND job=? AND status='revision_waiting'",(decision,key)).fetchone()
            if not current:continue
            result=json.loads(current['result'])
            if result.get('wait')!=intent['wait']:continue
            result.update(outcome='completed',settled_wait=result.pop('wait'),delivered_slots=evidence)
            db.execute("UPDATE decisions SET status='revision_completed',result=? WHERE id=?",(json.dumps(result),decision))
            reasons.add(intent['wait']['reason'])
            count+=1
        # Remove only errors attributable to these closed decisions, including after a restart.
        summary_path=job/'reports/production_summary_v3.json'
        if reasons and summary_path.is_file():
            summary=read_json(summary_path)
            open_work=[json.loads(r['result']) for r in db.execute("SELECT result FROM decisions WHERE job=? AND status IN "
                       "('revision_waiting','revision_queued','revision_running')",(key,))]
            reasons.difference_update((i.get('wait') or {}).get('reason') for i in open_work)
            error=' | '.join(e for e in (summary.get('error') or '').split(' | ') if e not in reasons)
            if summary.get('workflow_status')=='partial_success' and error!=summary.get('error',''):
                from .production import _summary_status_reason,FINAL_DELIVERY_STATES
                status=summary['workflow_status']
                frozen=(order_type(json.loads(row['spec']))==IMAGE_TEST and
                        release.get('production_task_completion',{}).get('full_image_delivery_complete') is True and
                        summary.get('planned_image_completion_status')=='success' and not summary.get('active_task_failure_count')
                        and not summary.get('source_task_error'))
                archived=(archive or {}).get('context',{}).get('delivery',{}).get('completion')
                if not error and not open_work and (frozen or archived in FINAL_DELIVERY_STATES):status='success'
                reason=('selected_stages_completed_downstream_not_requested' if frozen and status=='success' else
                        _summary_status_reason(status,release,error))
                write_json(summary_path,{**summary,'workflow_status':status,'error':error,'workflow_reason':reason,
                                         **({'delivery_status':archived} if archived in FINAL_DELIVERY_STATES else {})})
    return count


def _frozen_image_delivery(ledger, row, spec, state):
    """Verify current full-gallery delivery, independently of an optional revision waiting for its result."""
    from .release_manifest import build_release_manifest,release_order_complete
    job=Path(row['path'])
    pending=ledger.revision_intents(row['id'])
    if any(r.get('authority','generation') not in {'ocr','receipt','planning_receipt'} and
           not (r.get('authority')=='planning' and r.get('wait')) for r in pending):
        return False,''
    from .plugin import load_plugin
    from .product_family import read_product_family
    from .publish import export_family_folder,local_delivery_current
    from .status import logical_task_id
    delivered=False;freeze_gap=''
    try:
        from .io import frozen_execution_environment
        metadata=read_json(job/'job.json')
        with frozen_execution_environment(FACTORY_ROOT/'config.env',FACTORY_ROOT/'config.local.env',
                                          metadata.get('config_path',''),spec.get('config_path','')):
            current=build_release_manifest(job_dir=job,plugin=load_plugin(spec['category']),read_only=True)
        completion = current.get('production_task_completion',{})
        required = completion.get('required',{})
        missing = [slot for slot in current['rows'] if slot['final_decision'] != 'approved']
        unformed = completion.get('unformed_planned_slots',[])
        source_issues = completion.get('source_inventory_issues',[])
        coverage = current.get('source_inventory_coverage') or {}
        scope_label='指定图位' if coverage.get('requested_roles') else '全图库'
        completeness='交付齐备' if completion.get('full_image_delivery_complete') else '交付有缺口'
        freeze_gap = (f"{scope_label}{completeness}。必需 {required.get('approved_count',0)}/{required.get('expected_count',0)}，"
                      f"图位 {len(current['rows'])-len(missing)}/{len(current['rows'])+len(unformed)}，"
                      f"原图实发 {coverage.get('covered_count','?')}/{coverage.get('source_count','?')}")
        if missing or unformed or source_issues:
            waits = [(s['child'],s['source_id'],s['status']) for s in coverage.get('rows',[])
                     if s.get('status') in {'gateway_result_unknown','local_submission_started','response_received','provider_failed'}]
            phase = {'gateway_result_unknown':'已到网关，最终结果未知','local_submission_started':'本地开始提交，远端接收未知',
                     'response_received':'已收到响应，等待本地交付','provider_failed':'供应商返回失败'}
            details = [f"{child}/{source} {phase[status]}" for child,source,status in waits]
            if not details:
                details = [f"{s['child']}/{s['role']} {s['final_decision']}" for s in missing]
                details.extend(f"{s['child']}/{s['role']} 未形成" for s in unformed)
                if not details:
                    details = [f"{s['child']}/{s['source_id']} {s['status']}" for s in source_issues]
            freeze_gap += '。' + ' | '.join(details[:4])
        if release_order_complete(current):
            folder=export_family_folder(job,read_product_family(job,source_snapshot=True)['family'])
            delivered=all(local_delivery_current(job,folder,s,state['tasks'].get(
                logical_task_id('generate',child=s['child'],role=s['role']),{})) for s in current['rows'])
    except (OSError,ValueError,KeyError,RuntimeError) as exc:
        ledger.record_alert(row['id'],'image_delivery_read','Could not verify local image delivery: '+str(exc)[:350])
    return delivered,freeze_gap


def _settle(ledger, row, *, expired=False):
    job = Path(row['path'])
    spec = json.loads(row['spec'])
    if row.get('id'):settle_delivered_waits(ledger,row)
    revisions=ledger.revision_intents(row['id'],lease=row['lease']) if row.get('lease') else []
    if revisions and any(i.get('authority')=='ocr' and not i.get('execution_lease')
                         for i in ledger.revision_intents(row['id'])):
        ledger.complete(row,state='retry',reason='Explicit single revision queued',count_retry=False)
        return
    if row.get('package') and revisions and all(r.get('authority') in {'receipt','ocr','planning_receipt'} for r in revisions):
        from .delivery_package import archive_delivery
        archive=archive_delivery(job)
        waits=[f"{r['child']}/{r['role']}: {r['wait']['reason']}" for r in revisions if r.get('wait')]
        ledger.complete(row,state='delivered',package=archive['revision'],
                        reason=' | '.join(waits) or 'Supplemental image work retained with the archive',count_retry=False)
        return
    if order_type(spec) in LISTING_TASKS:
        try:
            if row.get('package') and row.get('resume_stages'):
                journal=job/'reports/batch_failure.json'
                notice=read_json(journal) if journal.is_file() else {}
                if expired or notice.get('attempt')==row['attempt'] and notice.get('lease')==row.get('lease'):
                    raise ValueError('Settle the interrupted publication check before restoring current eligibility')
            from .delivery_package import current_delivery, FINAL_DELIVERY_STATES
            package = current_delivery(job)
            if package['context']['delivery']['completion'] in FINAL_DELIVERY_STATES:
                ledger.complete(row, state='delivered', package=package['revision'])
                return
        except (OSError, ValueError, KeyError):
            pass
    settings = ledger.settings()
    policy = settings['policy']
    summary_path = job / 'reports/production_summary_v3.json'
    state_path = job / 'job_state.json'
    failure_path = job / 'reports/batch_failure.json'
    try:
        summary = read_json(summary_path) if summary_path.is_file() else {}
        state = read_json(state_path) if state_path.is_file() else {}
        failure = read_json(failure_path) if failure_path.is_file() else {}
        if not all(isinstance(value, dict) for value in (summary, state, failure)):
            raise ValueError('Job evidence must contain objects')
    except (OSError, ValueError) as exc:
        ledger.complete(row, state='exception', reason=f'Unreadable job evidence: {type(exc).__name__}',
                        review_revision=REVIEW_PREFIX+'unreadable')
        return
    if row.get('package') and row.get('resume_stages') and json.loads(row['resume_stages'])==['publish','template']:
        from .delivery_package import archive_delivery
        archive=archive_delivery(job,row['package'])
        failed=failure.get('attempt')==row['attempt'] and failure.get('lease')==row.get('lease')
        reason=(failure.get('error') if failed else '') or 'Archived publication maintenance interrupted'
        if (failed and failure.get('task_status')=='retryable' or expired) and not settings['paused'] and row['automatic_retries']<policy.get('max_attempts',1)-1:
            ledger.complete(row,state='retry',reason=reason,due=time.time()+10*2**row['automatic_retries'])
        else:
            ledger.record_alert(row['id'],'archive_maintenance_pending',reason)
            ledger.complete(row,state='delivered',package=archive['revision'],reason=reason,count_retry=False)
        return
    # A completed requested stage range is not a delivery package or a failure.
    requested=order_stages(spec,resume_stages=json.loads(row['resume_stages']) if row.get('resume_stages') else None)
    from .production import PRODUCTION_STAGES
    selected_stages=set(requested or PRODUCTION_STAGES)
    def task_in_scope(task):
        stage=task.get('owner_stage') or str(task.get('logical_task_id') or '').split(':',1)[0]
        return stage in selected_stages
    all_tasks=list((state.get('tasks') or {}).values())
    tasks=[task for task in all_tasks if task_in_scope(task)]
    selection=state.get('generation_execution_scope') or {};execution=summary.get('generation_invocation') or {}
    limited=requested==['generate'] and selection.get('mode')=='selected'
    if limited:
        attempt=(state.get('stages',{}).get('generate') or {}).get('attempt_id')
        tasks=[task for task in tasks if task.get('attempt_id')==attempt]
        count=len(selection.get('tasks') or [])
        selection_complete=bool(not summary.get('error') and summary.get('workflow_status')!='failed'
            and execution.get('mode')=='selected' and attempt and execution.get('attempt_id')==attempt and count
            and selection.get('selection_sha256') and execution.get('selection_sha256')==selection['selection_sha256'] and execution.get('tasks')==selection['tasks']
            and execution.get('status')=='success' and execution.get('requested_count')==execution.get('completed_count')==count
            and execution.get('failed_count')==execution.get('blocked_count')==0)
    from datetime import datetime
    unresolved=[task for task in tasks if task.get('status') not in {'success','deferred','skipped','not_required'}]
    current_tasks=[task for task in unresolved if _observed_since(task,row['started'])
                   or task.get('status') in {'remote_unknown','needs_review','review'}
                   or task.get('request_outcome')=='unknown']
    selected_tasks_settled=not current_tasks
    try:fresh=datetime.fromisoformat(summary.get('snapshot_at','')).timestamp() >= row['started']
    except (ValueError,TypeError):fresh=False
    if fresh and spec.get('max_family_members') and summary.get('selection_excluded'):
        ledger.complete(row, state='cancelled', reason=summary['selection_excluded'])
        return
    from .release_manifest import RELEASE_ARTIFACT
    manifest_path=job/'reports'/RELEASE_ARTIFACT
    full_image_test=order_type(spec)==IMAGE_TEST and 'generate' in selected_stages and not limited
    freeze_gap = ''
    if full_image_test and (manifest_path.is_file() or any(t.get('local_delivery_path') for t in all_tasks)):
        delivered,freeze_gap=_frozen_image_delivery(ledger,row,spec,state)
        if delivered:
            ledger.complete(row,state='completed',reason=freeze_gap,count_retry=False)
            return
    if (requested and 'template' not in requested and fresh and selected_tasks_settled and not full_image_test
            and summary.get('run_environment',{}).get('stages')==requested
            and all(stage in summary.get('stage_times',{}) and (selection_complete if limited else
                state.get('stages',{}).get(stage,{}).get('status')=='success') for stage in requested)
            and not (row.get('lease') and failure.get('lease')==row['lease'])):
        ledger.complete(row,state='completed',reason=(f'Selected {count}/{count} generation tasks completed; whole-job coverage reported separately'
            if limited else 'Requested stages completed through '+requested[-1]+'; downstream not requested'))
        return
    optional=set()
    if (not requested or selected_stages == set(PRODUCTION_STAGES)) and manifest_path.is_file():
        from .status import logical_task_id
        optional={logical_task_id('generate',child=s['child'],role=s['role'])
                  for s in read_json(manifest_path).get('rows',[]) if s.get('required_slot') is False}
    retry_tasks=[task for task in current_tasks if task.get('logical_task_id') not in optional]
    waiting = any(
        str(task.get('status')) in {'remote_unknown', 'blocked', 'needs_review', 'review'}
        or task.get('request_outcome') == 'unknown' for task in retry_tasks)
    from .status import automatic_retry_allowed
    same_attempt = failure.get('attempt')==row['attempt'] and (not failure.get('lease') or failure['lease']==row.get('lease'))
    pending_failure = same_attempt and failure.get('task_status')
    if revisions and (not expired or row.get('execution_end')) and not same_attempt and all(r['outcome'] in {'completed','waiting'} for r in revisions):
        from .release_manifest import RELEASE_ARTIFACT
        release=read_json(job/'reports'/RELEASE_ARTIFACT)
        updated={(r['child'],r['role']) for r in revisions if r['outcome']=='completed' and r.get('authority')=='planning'}
        ready=any((s['child'],s['role']) in updated and s.get('final_decision')=='awaiting_generation'
                  and s.get('request_outcome')!='unknown' and (s.get('recovery') or {}).get('remote_request_allowed') is not False
                  for s in release.get('rows',[]))
        waits=[f"{r['child']}/{r['role']}: {r['wait']['reason']}" for r in ledger.revision_intents(row['id']) if r.get('wait')]
        reason=f"本轮图位修订完成 {sum(r['outcome']=='completed' for r in revisions)}/{len(revisions)}" + ('；'+' | '.join(waits) if waits else '')
        if ready or any(r.get('continue_queued_order') for r in revisions):
            ledger.complete(row,state='retry',reason=reason,count_retry=False)
        else:
            from .template_contract import committed_draft_workbook
            draft=committed_draft_workbook(job,state.get('stages',{}).get('template',{}),since=0)
            ledger.complete(row,state='draft_ready' if draft else 'exception',reason=freeze_gap or reason,
                            review_revision=review_revision(job,ledger=ledger,recording_wait=True),count_retry=False)
        return
    if (order_type(spec) in LISTING_TASKS and fresh and not same_attempt
            and selected_tasks_settled and summary.get('template_status') == 'draft'
            and 'template' in summary.get('stage_times', {})):
        from .template_contract import committed_draft_workbook
        if committed_draft_workbook(job, state.get('stages', {}).get('template', {}), since=row['started']):
            reason = '草稿已生成，字段提示见模板审计'
            ledger.complete(row, state='draft_ready', reason=reason, review_revision=review_revision(job,ledger=ledger,recording_wait=True))
            return
    interrupted = expired and not waiting and not pending_failure and not any(t.get('status')=='retryable' for t in retry_tasks)
    retryable = interrupted or any(automatic_retry_allowed(task) and _observed_since(task,row['started']) for task in retry_tasks)
    retryable = retryable or same_attempt and automatic_retry_allowed({**failure,'status':failure.get('task_status')})
    reason = ('Worker deadline/interruption; receipts retained' if expired else
              str((summary.get('workflow_status') if fresh else '') or 'worker_failed'))
    if same_attempt and row.get('lease') and failure.get('lease') == row['lease']:
        reason += ': ' + str(failure.get('error') or 'Worker initialization failed')
    errors = list(dict.fromkeys(str(task['error']) for task in current_tasks if task.get('error')))
    if not errors and fresh and summary.get('error'):
        errors = [str(summary['error'])]
    if errors:
        reason += ': ' + ' | '.join(error[:420] for error in errors[:2])
    if len(unresolved)>len(current_tasks):
        reason += f' | Historical unresolved tasks retained: {len(unresolved)-len(current_tasks)}'
    blockers=[t for t in retry_tasks if t.get('status') in {'blocked','review','retryable'}]
    if pending_failure and (failure.get('retry_at') or not blockers):blockers.append({**failure,'status':failure['task_status']})
    may_retry_order = not waiting and not settings['paused']
    if may_retry_order and blockers and all(t.get('status')=='retryable' and t.get('reason_code')=='provider_cooldown' and t.get('retry_at',0)>time.time() for t in blockers):
        ledger.complete(row,state='retry',reason=reason,due=min(t['retry_at'] for t in blockers),count_retry=False)
    elif may_retry_order and retryable and row['automatic_retries'] < policy.get('max_attempts',1)-1:
        ledger.complete(row, state='retry', reason=reason, due=time.time() + min(300, 10 * 2 ** row['automatic_retries']))
    else:
        subjects = sorted({(t.get('receipt_id') or t['logical_task_id'], t.get('reason_code', 'needs_evidence'),
                            t.get('next_action', 'inspect_original_stage_evidence'))
                           for t in unresolved if t.get('logical_task_id')})
        ledger.complete(row, state='exception', reason=freeze_gap or reason, review_revision=review_revision(job,ledger=ledger,recording_wait=True),
                        alert_subject=subjects or (failure.get('reason_code', reason),))


def _waiting_plan_request(wait):
    if wait.get('request_id'):return wait['request_id']
    match=re.fullmatch(r'Original planning request awaits reconciliation: ([0-9a-f]{32})',wait.get('reason',''))
    return match[1] if match else None


def queue_planning_receipt(ledger, row, child, request_id):
    from .planning_journal import PlanningJournal, journal_path
    request = read_json(journal_path(Path(row['path']), child))['requests'][request_id]
    if request['status'] not in {'received','rejected','not_sent','retry_authorized'} or (request.get('resolution') or {}).get('consumed_by'):
        return False
    intent = PlanningJournal.work_intent(child, request_id, request)
    if row['state']=='completed':
        owner=next((i for i in ledger.revision_intents(row['id']) if i.get('authority')=='planning' and i['child']==child
                    and _waiting_plan_request(i.get('wait') or {})==request_id and (not intent['roles'] or i['role'] in intent['roles'])),None)
        if owner:return ledger.resume_receipt_wait(row['id'],decision_id=owner['decision_id'],arrival=intent)
    return bool(ledger.queue_revision(row['id'], 'planning-receipt:'+identity([row['id'],intent]), intent, explicit=True))


def queue_image_receipts(ledger,row,job,changed,*,include_unsent=False):
    """Claim eligible missing gallery slots against their current edit and original response."""
    if not (changed or include_unsent):return 0
    from .release_manifest import RELEASE_ARTIFACT
    from .image_tasks import read_image_tasks
    from .image_prompt_compiler import read_image_prompts
    from .image_response import receipt_work
    from .image_provider_common import CandidateCommitError
    from .status import logical_task_id
    manifest=job/'reports'/RELEASE_ARTIFACT
    if manifest.is_file():
        slots={(s['child'],s['role']) for s in read_json(manifest)['rows'] if (not row.get('package') or not s['required_slot']) and
               s['final_decision']!='approved' and (logical_task_id('generate',child=s['child'],role=s['role']) in changed
               or include_unsent and s['final_decision']=='awaiting_generation' and s.get('request_outcome')!='unknown'
               and (s.get('recovery') or {}).get('remote_request_allowed') is not False)}
    elif not row.get('package'):
        # A worker may exit after sealing a dispatch but before writing the first release.
        from .image_tasks import IMAGE_TASK_ARTIFACT
        from .image_prompt_compiler import IMAGE_PROMPT_ARTIFACT
        if not all((job/'reports'/name).is_file() for name in (IMAGE_TASK_ARTIFACT,IMAGE_PROMPT_ARTIFACT)):return 0
        slots={(t['child'],t['role']) for t in read_image_tasks(job)['tasks'] if t['logical_task_id'] in changed}
    else:
        return 0
    if not slots:return 0
    tasks=[t for t in read_image_tasks(job,task_keys=slots)['tasks'] if t['formation_status']=='ready']
    prompts={(p['child'],p['role']):p for p in read_image_prompts(job,task_keys=slots)['prompts']}
    state=read_json(job/'job_state.json').get('tasks',{})
    queued=0
    for task in tasks:
        key=(task['child'],task['role'])
        try:
            action,proof=receipt_work(job,task,prompts[key]['prompt'],state.get(task['logical_task_id'],{}))
        except (CandidateCommitError, KeyError, OSError, ValueError) as exc:
            ledger.record_alert(row['id'],'receipt_evidence_invalid',f'{key[0]}/{key[1]}: {exc}')
            continue
        if action not in {'recover_local','switch_provider','awaiting_generation'} or (not proof and not include_unsent):continue
        intent={'authority':'receipt','child':key[0],'role':key[1],'action':action,'receipt_evidence':proof,
                'outcome':'pending','reason':'Resume the original archived gallery slot on bound receipt evidence' if row.get('package')
                else 'Resume the original image slot on bound receipt evidence'}
        if not proof:
            intent.update(task_binding=[task['task_fingerprint'],prompts[key]['prompt_sha256']],
                          reason='Complete an unsent optional image in the original production scope')
        queued+=bool(ledger.queue_revision(row['id'],'receipt:'+identity([row['id'],intent]),intent))
    return queued


def _idle_receipt_order(row):
    return row['state'] in {'exception','draft_ready','delivered'} or (
        row['state']=='completed' and order_type(json.loads(row['spec']))==IMAGE_TEST)


def _poll_source_receipts(ledger, rows, stop, *, wait_for_planning=True, first_pass=False):
    from .final_source_intents import reconcile_ocr_results, FINAL_SOURCE_INTENT_ARTIFACT
    from .image_role_ocr import next_original_ocr_poll
    from .io import read_jsonl
    due_times=[]
    from .io import environment_values
    from .plugin import load_plugin
    for row in rows:
        if stop.is_set() or ledger.settings()['paused']:break
        if not _idle_receipt_order(row):continue
        job=Path(row['path']);spec=json.loads(row['spec']);key=row['id']
        completed=row['state']=='completed'
        waiting=[i for i in ledger.revision_intents(key) if i.get('authority')=='planning' and i.get('wait')] if completed else []
        def active():
            return not stop.is_set() and not ledger.settings()['paused']
        metadata=read_json(job/'job.json') if (job/'job.json').is_file() else {}
        settings=environment_values(FACTORY_ROOT/'config.env',FACTORY_ROOT/'config.local.env',
                                    metadata.get('config_path',''),spec.get('config_path',''))
        from .planning_journal import PlanningJournal,journal_path
        from .planning_identity import journal_scope
        from .status import JobLockError,job_run_lock
        from .run_scope import read_run_scope,RUN_SCOPE_ARTIFACT
        if not first_pass and (not completed or waiting) and (job/'reports/visual_design_kit_traces').is_dir() and (job/'reports'/RUN_SCOPE_ARTIFACT).is_file():
            def planning_idle():
                if stop.is_set():return False
                with ledger.transaction() as db:
                    return bool(db.execute("SELECT 1 FROM jobs,batch WHERE jobs.id=? AND batch.id=1 AND batch.paused=0 "
                        "AND (jobs.state IN ('exception','draft_ready','delivered','queued') OR (jobs.state='completed' AND ?)) AND jobs.lease IS NULL",(key,completed)).fetchone())
            try:
                arrivals=[]
                for child in read_run_scope(job)['selected_children']:
                    owners=[i for i in waiting if i['child']==child]
                    if completed and not owners:continue
                    path=journal_path(job,child)
                    if not path.is_file() or not active():continue
                    try:
                        snapshot=_observed_json(path)
                        if completed:
                            owners_by_request={original:i for i in owners if (original:=_waiting_plan_request(i['wait']))
                                and (request:=snapshot['requests'].get(original)) and (not request['context'].get('roles')
                                or i['role'] in request['context']['roles'])}
                            keys=owners_by_request
                        else:keys=[None] if next(PlanningJournal.idle_originals(job,snapshot),None) else []
                        if not keys:continue
                        book=PlanningJournal(path,child=child,scope_key=journal_scope(job,child),initialize=False)
                        for original in keys:
                            owner=owners_by_request[original] if completed else None
                            when=book.recover_idle_requests(job,now=time.time(),only=original,queue=lambda intent:arrivals.append((book,intent,owner)),
                                                           active=planning_idle,settings=settings,lock=lambda:job_run_lock(job))
                            if when and wait_for_planning:due_times.append(when)
                    except (OSError,ValueError,KeyError) as exc:
                        ledger.record_alert(key,'planning_receipt_read',f'{child}: {str(exc)[:350]}')
                for book,intent,owner in arrivals:
                    if not active():break
                    if completed:
                        if not ledger.resume_receipt_wait(key,decision_id=owner['decision_id'],arrival=intent):continue
                    else:ledger.queue_revision(key,'planning-receipt:'+identity([key,intent]),intent)
                    book.dispatched_arrival(intent['request_id'],intent['evidence'])
            except JobLockError:continue
            except (OSError,ValueError,KeyError,RuntimeError) as exc:
                ledger.record_alert(key,'planning_receipt_read',str(exc)[:350])
        if not (job/'reports/paddleocr_vl/requests').is_dir():continue
        def persist(rows):
            from .final_source_intents import FINAL_SOURCE_INTENT_ARTIFACT
            from .io import write_jsonl
            # Only the registered resident can apply recovered original evidence
            # on idle work. Dispatch and all paid writes still require a worker.
            owner=f'{os.getpid()}:{psutil.Process().create_time()}'
            with ledger.transaction() as db:
                state=db.execute('SELECT paused,dispatcher FROM batch WHERE id=1').fetchone()
                order=db.execute('SELECT path,state FROM jobs WHERE id=?',(key,)).fetchone()
                if (state['paused'] or state['dispatcher']!=owner or not order or Path(order['path'])!=job or
                        order['state'] not in {'exception','queued','draft_ready','delivered','completed'}):
                    raise ValueError('Original OCR result saved; defer source activation to the idle order')
                write_jsonl(job/'reports'/FINAL_SOURCE_INTENT_ARTIFACT,rows,activation=False)
        def queue(child,role,index,sha,original,revision):
            _queue_settled_source(ledger,key,child,role,index,sha,original,revision)
        try:
            artifact=job/'reports'/FINAL_SOURCE_INTENT_ARTIFACT
            if not artifact.is_file():continue
            if completed and not any(next_original_ocr_poll(job,r)[0] is not None or r['ocr_evidence'].get('next_read')
                                     for r in read_jsonl(artifact)):continue
            reconcile_ocr_results(job,load_plugin(spec['category']),queue=None if first_pass else queue,
                                  active=active,persist=persist,settings=settings)
            for source in read_jsonl(artifact):
                due,deferred=next_original_ocr_poll(job,source)
                if due is not None and not deferred and not (first_pass and due==0):due_times.append(due)
                if first_pass:continue
                pending=source['ocr_evidence'].get('next_read')
                if not pending:continue
                if pending['at']>time.time():
                    due_times.append(pending['at'])
                    continue
                index=source['source_index']
                intent=dict(authority='ocr',action='read_source',reason='Read the identified original transcription after its recorded delay',
                            child=source['child'],role=f'source_{index:02d}',
                            source_index=index,source_sha256=source['source_sha256'],next_read=pending)
                ledger.queue_revision(key,'ocr-read:'+identity([key,intent]),intent)
        except (OSError,ValueError,KeyError,RuntimeError) as exc:
            ledger.record_alert(key,'source_receipt_read','Original OCR recovery: '+str(exc)[:350])
    return min(due_times,default=None)


def reconcile_operational_state(ledger,*,job_ids=()):
    """Queue safe publication maintenance or alert through the original ledger; no network."""
    from datetime import datetime,timezone
    settings=ledger.settings();policy=settings['policy'];now=time.time();sla=policy.get('unknown_sla_seconds',300)
    orders=ledger.rows()
    for row in orders:
        if job_ids and row['id'] not in job_ids:continue
        job=Path(row['path'])
        if row['state'] in {'cancelled','initializing','superseded'}:continue
        spec=json.loads(row['spec']);kind=order_type(spec)
        if kind not in BATCH_TASKS:continue
        try:
            if kind==IMAGE_TEST and row['state']=='exception' and not row.get('resume_stages') and 'generate' in (order_stages(spec) or []):
                from .release_manifest import RELEASE_ARTIFACT,release_order_complete
                path=job/'reports'/RELEASE_ARTIFACT
                if path.is_file() and release_order_complete(_observed_json(path)) and any(
                        i.get('authority')=='planning' and i.get('wait') for i in ledger.revision_intents(row['id'])):
                    verified,detail=_frozen_image_delivery(ledger,row,spec,read_json(job/'job_state.json'))
                    if verified:
                        with ledger.transaction() as db:
                            db.execute("UPDATE jobs SET state='completed',reason=?,due=0 "
                                       "WHERE id=? AND state='exception' AND lease IS NULL AND attempt=? AND review_revision IS ?",
                                       (detail,row['id'],row['attempt'],row['review_revision']))
                        continue
            if row['state'] in {'delivered','completed'}:settle_delivered_waits(ledger,row)
            if kind==IMAGE_TEST and row['state']=='completed' and not settings['paused']:
                for intent in ledger.revision_intents(row['id']):
                    wait=intent.get('wait') or {}
                    if intent.get('authority')=='planning' and wait and not _waiting_plan_request(wait):
                        evidence=review_revision(job,ledger=ledger,target=intent)
                        if evidence!=wait['evidence']:
                            ledger.resume_receipt_wait(row['id'],decision_id=intent['decision_id'],arrival={'evidence':evidence})
            changed=set()
            for receipt,data,error in _pending_receipts(job):
                try:
                    if error:raise error
                    if data.get('schema')=='image-response-v1' and data.get('status') in {'submitted','unknown','received','resend_authorized'} and (
                            data.get('resolution') or any(receipt.with_suffix(s).is_file() for s in ('.bin','.http','.provider-failure'))):
                        changed.add((data.get('request_audit') or {}).get('logical_task_id'))
                    if data.get('status') not in {'submitted','unknown'}:continue
                    stamp=data.get('submitted_at')
                    if stamp and now-datetime.fromisoformat(stamp).timestamp()>sla:
                        ledger.record_alert(row['id'],'unknown_over_sla','Original request remains unresolved: '+receipt.relative_to(job).as_posix())
                except (OSError,ValueError,TypeError,AttributeError) as exc:
                    ledger.record_alert(row['id'],'unreadable_receipt',receipt.relative_to(job).as_posix()+': '+type(exc).__name__)
            family_path=job/'source/product_family_v3.json'
            family=_observed_json(family_path) if family_path.is_file() else {}
            from .planning_journal import journal_path
            from .paths import resolve_job_owned_path
            for child in family.get('family',{}).get('children',[]):
                journal=resolve_job_owned_path(job,journal_path(job,child['asin']))
                try:
                    data=_observed_json(journal) if journal.is_file() else {}
                    for key,request in data.get('requests',{}).items():
                        if request.get('status') in {'reserved','submitted','unknown'} and now-datetime.fromisoformat(request['created_at']).timestamp()>sla:
                            ledger.record_alert(row['id'],'planning_unknown_over_sla',f"{child['asin']} / {key}: retain original request; no automatic retry")
                except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
                    ledger.record_alert(row['id'],'unreadable_receipt',journal.relative_to(job).as_posix()+': '+type(exc).__name__)
            if kind in LISTING_TASKS and row['state']=='queued' and row.get('package') and row.get('reason')=='Explicit single revision queued':
                if not settings['paused']:queue_image_receipts(ledger,row,job,changed,include_unsent=True)
            if row['state'] in {'exception','draft_ready'} and changed and not settings['paused']:
                queue_image_receipts(ledger,row,job,changed)
            if kind in LISTING_TASKS and row['state']=='delivered':
                if not settings['paused'] and queue_image_receipts(ledger,row,job,changed,include_unsent=True):continue
                pending=[i for i in ledger.revision_intents(row['id']) if i.get('authority')=='receipt']
                if not settings['paused'] and any(not i.get('wait') or i['wait']['evidence']!=review_revision(job,ledger=ledger,target=i) for i in pending):
                    ledger.resume_receipt_wait(row['id'])
                    continue
                from .publish import url_record_current,publication_verification_due
                import csv
                metadata=read_json(job/'job.json')
                if metadata.get('business_input'):
                    from .job import _validate_business_input
                    _validate_business_input(metadata['business_input'],metadata)
                url_path=job/'images/_r2_image_urls.csv'
                urls=[]
                if url_path.is_file():
                    with url_path.open(encoding='utf-8-sig',newline='') as handle:urls=list(csv.DictReader(handle))
                from .template_contract import TEMPLATE_INPUT_POLICY_VERSION
                from .paths import resolve_job_owned_path
                commit_path=resolve_job_owned_path(job/'delivery',Path(row['package'])/'commit.json')
                commit=read_json(commit_path) if commit_path.is_file() else {}
                context=commit.get('context') or {}
                upgrade=bool(context and context['listing_rules']['template']!=TEMPLATE_INPUT_POLICY_VERSION)
                missing=[]
                if context:
                    required=context['delivery']['required_urls']
                    needed={(r['child'],r['role'],r['candidate_sha256']) for r in required}
                    urls=[r for r in urls if (r.get('child'),r.get('role'),r.get('candidate_sha256')) in needed]
                    groups={}
                    for u in urls:
                        groups.setdefault((u['child'],u['role'],u['candidate_sha256']),[]).append(u)
                    for binding in required:
                        matches=groups.get((binding['child'],binding['role'],binding['candidate_sha256']),[])
                        if len(matches)!=1 or not all(matches[0].get(k)==v for k,v in binding.items()):
                            missing.append(binding['child']+'/'+binding['role'])
                if upgrade or missing or not urls or any(not url_record_current(job,r,metadata.get('publication_policy')) for r in urls):
                    arrivals=[]
                    due=publication_verification_due(job,urls,metadata.get('publication_policy'),now=now,
                                                     arrivals=None if settings['paused'] else arrivals)
                    if missing:
                        ledger.record_alert(row['id'],'publication_expired','Archived URL bindings require repair: '+', '.join(missing))
                    if upgrade or missing or due:
                        binding=sorted((r.get('child'),r.get('role'),r.get('candidate_sha256'),r.get('url'),r.get('verified_at')) for r in urls)
                        if not settings['paused']:
                            ledger.publication_refresh(row['id'],decision_id='publication-check:'+identity([row['id'],row['package'],TEMPLATE_INPUT_POLICY_VERSION,metadata['publication_policy'],binding,sorted(arrivals)]),
                                reason='Verification expired; recheck the original URLs and refresh the published package',
                                verified_since=None if upgrade or missing or arrivals else max((float(r.get('verified_at') or 0) for r in urls),default=0))
                    else:
                        ledger.record_alert(row['id'],'publication_expired','URL retention/binding needs a decision; archived package remains separate')
        except (OSError,ValueError,KeyError,TypeError,AttributeError,RuntimeError) as exc:
            ledger.record_alert(row['id'],'evidence_unavailable',str(exc))


def _worker_command(ledger: BatchLedger, row: dict[str, Any]) -> list[str]:
    """Build the canonical isolated worker command; injectable at this boundary in tests."""
    return [sys.executable, '-B', '-m', 'core.production_batch',
            '--worker', str(ledger.path), row['id'], row['lease']]


def run_batch(path, *, drain=False, poll_seconds=2, stop_event=None,job_ids=(),first_pass=False):
    ledger = BatchLedger(path)
    ledger.require_workspace()
    settings = ledger.settings()
    loaded_revision=production_revision()
    if settings['source_revision']!=loaded_revision:
        if stop_event is None:raise ValueError('Batch source fingerprint is stale; no worker launched')
        ledger.pause(source_revision=settings['source_revision'])
    policy = settings['policy']
    selected=set(job_ids)
    if selected-set(row['id'] for row in ledger.rows()):raise ValueError('Selected order is not in the original ledger')
    if first_pass:
        if not selected or any(order_type(spec)!='image_test' or not spec.get('freeze_id')
                for row in ledger.rows() if row['id'] in selected for spec in [json.loads(row['spec'])]):
            raise ValueError('First pass requires explicit frozen image-test orders')
        drain=True
    def rows_in_scope():
        return [row for row in ledger.rows() if (not selected or row['id'] in selected)
                and order_type(json.loads(row['spec'])) in BATCH_TASKS]
    dispatcher=f'{os.getpid()}:{psutil.Process().create_time()}'
    active = {};next_monitor=0.0;retiring=False;ocr_poll=None
    last_idle=None;ocr_due=[None];next_source_scan=0.0
    def poll_receipts(rows):
        ocr_due[0]=_poll_source_receipts(ledger,rows,notice_stop,wait_for_planning=not drain,first_pass=first_pass)
    foreground_until=time.monotonic()+policy.get('job_timeout_seconds',7200)
    import threading
    from .batch_notifications import run_notifications
    from .io import load_env
    for name in ('config.env','config.local.env'):
        load_env(FACTORY_ROOT/name,override=True,only_keys={'FACTORY_ALERT_CHANNEL','FACTORY_ALERT_WEBHOOK_URL'})
    notice_stop=threading.Event()
    notifier=threading.Thread(target=run_notifications,args=(ledger,notice_stop),daemon=False)
    threading.current_thread().notification_thread=notifier
    notifier.start()
    try:
        while True:
            if not notifier.is_alive():raise RuntimeError('Production notification loop stopped')
            stopping=stop_event is not None and stop_event.is_set()
            ledger.heartbeat(dispatcher)
            if not retiring and production_revision()!=loaded_revision:
                retiring=True
                if ledger.pause(source_revision=loaded_revision):
                    ledger.record_alert('workspace','execution_revision_changed','Retiring old dispatcher; reconcile the workspace revision')
            stopping=stopping or retiring
            reconciled=ledger.settings()['source_revision']==loaded_revision
            if reconciled and not stopping and not first_pass and time.monotonic()>=next_monitor:
                reconcile_operational_state(ledger,job_ids=selected);next_monitor=time.monotonic()+30
            idle=[r for r in rows_in_scope() if _idle_receipt_order(r)]
            stamp=tuple((r['id'],r['state'],r['attempt']) for r in idle)
            if (reconciled and not stopping and not ledger.settings()['paused'] and not (ocr_poll and ocr_poll.is_alive())
                    and (stamp!=last_idle or (ocr_due[0] is not None and time.time()>=ocr_due[0])
                         or not drain and time.monotonic()>=next_source_scan)):
                last_idle=stamp;next_source_scan=time.monotonic()+30
                ocr_due[0]=None
                ocr_poll=threading.Thread(target=poll_receipts,args=(idle,))
                ocr_poll.start()
            now = time.time();recovery_waiting=False
            for row in rows_in_scope():
                if row['state'] == 'running':
                    process = active.get(row['id'])
                    expired = now >= row['lease_until']
                    alive = process.poll() is None if process else (not row['pid'] and not expired) or _alive(row)
                    if expired or not alive:
                        _stop_owned_worker(row,process)
                        if process:
                            process.wait(timeout=5)
                            active.pop(row['id'], None)
                        try:
                            _settle(ledger, row, expired=expired or not process)
                        except AdmissionDenied:
                            pass  # Another dispatcher already settled this fenced lease.
                        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                            # Invalid per-order evidence is not a dispatcher outage.
                            # Database/admission failures are deliberately not swallowed.
                            try:
                                ledger.complete(row, state='exception',
                                    reason=f'Invalid settlement evidence: {type(exc).__name__}: {exc}',
                                    review_revision=REVIEW_PREFIX+'unreadable')
                            except AdmissionDenied:
                                pass
                elif not first_pass and not stopping and row['state'] in {'exception','draft_ready'}:
                    try:
                        from .batch_console import recover_authorized_order
                        recovery=recover_authorized_order(ledger,row) if row['state']=='exception' and not stopping else False
                        if recovery:
                            recovery_waiting=recovery_waiting or recovery=='waiting'
                            continue
                        changed = review_revision(row['path'],ledger=ledger)
                        ledger.requeue(row['id'], review_revision=changed)
                    except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
                        ledger.record_alert(row['id'], 'evidence_unavailable', str(exc))
                        continue  # Unreadable authority stays an exception; other jobs still run.
            running = sum(row['state'] == 'running' for row in rows_in_scope())
            while reconciled and not stopping and running < policy.get('workers',1):
                row = ledger.claim(ttl=policy.get('job_timeout_seconds',7200), keys=selected,first_pass=first_pass)
                if not row:
                    break
                # Every launch has a fresh interpreter and a job-specific environment load.
                env = {key: value for key, value in os.environ.items() if not key.startswith('FACTORY_BATCH_')}
                env['PYTHONDONTWRITEBYTECODE'] = '1'
                log_path = Path(row['path']) / 'reports' / f"batch-attempt-{row['attempt']}-{row['lease']}.log"
                try:
                    with log_path.open('wb') as log:
                        process = subprocess.Popen(_worker_command(ledger, row), cwd=FACTORY_ROOT, env=env,
                            stdout=log, stderr=subprocess.STDOUT,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                except OSError as exc:
                    # No worker started. Retain the order and its existing receipts;
                    # A repeated worker launch failure is handled by the existing retry policy.
                    try:
                        revision = review_revision(row['path'], ledger=ledger)
                    except (OSError, ValueError, KeyError, TypeError, AttributeError):
                        revision = REVIEW_PREFIX+'unreadable'
                    try:
                        ledger.complete(row, state='retry',
                            reason=f'Worker launch failed: {type(exc).__name__}: {exc}',
                            due=time.time() + min(300, 10 * 2 ** row['automatic_retries']), review_revision=revision)
                    except AdmissionDenied:
                        pass
                    continue
                # A Windows venv launcher can have a different PID from its interpreter.
                # Only the worker registers the lease. This handle supervises our launch.
                active[row['id']] = process
                running += 1
            rows = rows_in_scope()
            current_idle=tuple((r['id'],r['state'],r['attempt']) for r in rows if _idle_receipt_order(r))
            pending_ocr=(current_idle!=last_idle or not first_pass and ocr_due[0] is not None) and time.monotonic()<foreground_until
            if first_pass:rows=[r for r in rows if r['state']=='running' or not r['attempt']]
            if drain and not recovery_waiting and not pending_ocr and not (ocr_poll and ocr_poll.is_alive()) and not any(row['state']=='running' or (row['state'] in {'queued','retry'} and not order_configuration_hold(json.loads(row['spec']),row['path'])) for row in rows):
                break
            if (stopping or drain and ledger.settings()['paused']) and not any(row['state'] == 'running' for row in rows):
                break
            time.sleep(max(0.05, min(poll_seconds, 5)))
    except KeyboardInterrupt:
        ledger.pause()
        for row in ledger.rows():
            if row['id'] in active:
                requested_at = time.time()
                _stop_owned_worker(row,active[row['id']])
                active[row['id']].wait(timeout=5)
                ledger.record_execution(row, max(0, min(requested_at, row['lease_until'])-row['started']), finished=True)
                _settle(ledger, row, expired=True)
        raise
    finally:
        notice_stop.set();notifier.join(timeout=25)
        if ocr_poll:ocr_poll.join()
    return {'jobs': rows_in_scope(), 'cost': ledger.cost(), 'paused': bool(ledger.settings()['paused']), 'retired':retiring}


def _stop_owned_worker(row, process):
    if row['pid']:
        stop_process(row['pid'], row['process_start'])
    elif process and process.poll() is None:
        # Only our still-open Popen handle can identify an unregistered launch.
        try:
            start = psutil.Process(process.pid).create_time()
            if process.poll() is None:
                stop_process(process.pid, start)
        except psutil.NoSuchProcess:
            pass


def _alive(row):
    if not row['pid']:
        return False
    try:
        process=psutil.Process(row['pid'])
        return bool(process.create_time()==row['process_start']
                    and process.status() not in {psutil.STATUS_ZOMBIE,getattr(psutil,'STATUS_DEAD','dead')})
    except psutil.NoSuchProcess:
        return False


if __name__ == '__main__':
    if len(sys.argv) != 5 or sys.argv[1] != '--worker':
        raise SystemExit('Use factory.py batch for dispatch')
    _worker(*sys.argv[2:])
