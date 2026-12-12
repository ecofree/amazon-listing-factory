"""Self-contained immutable archive; current eligibility is a separate read-only check."""
from __future__ import annotations
import csv,hashlib,json,os,re,shutil,tempfile,time
from functools import lru_cache
from pathlib import Path
from zipfile import ZipFile,ZIP_DEFLATED
from .io import file_sha256,read_json,write_json
from .paths import resolve_job_owned_path
from .status import input_revision_id

SCHEMA=3
FINAL_DELIVERY_STATES = frozenset({'listing_ready', 'order_complete'})
POLICY='delivery-package-v3-scoped-streamed-evidence'
MAX_STRUCTURED_BYTES=16*1024*1024


def _bounded_bytes(path):
    with path.open('rb') as handle:data=handle.read(MAX_STRUCTURED_BYTES+1)
    if len(data)>MAX_STRUCTURED_BYTES:raise ValueError('Structured evidence exceeds bounded serialization size')
    return data


def _context(job,release=None):
    from .template_contract import TEMPLATE_INPUT_POLICY_VERSION
    from .final_source_intents import SOURCE_INTENT_REVIEW_ARTIFACT,FINAL_SOURCE_INTENT_ARTIFACT
    from .image_tasks import IMAGE_TASK_ARTIFACT
    from .image_prompt_compiler import IMAGE_PROMPT_ARTIFACT
    from .visual_design_kit import VISUAL_DESIGN_KIT_ARTIFACT
    from .run_scope import RUN_SCOPE_ARTIFACT
    from .io import read_jsonl
    metadata=read_json(job/'job.json')
    if release is None:
        from .plugin import load_plugin
        from .release_manifest import build_release_manifest
        try:release=build_release_manifest(job_dir=job,plugin=load_plugin(metadata['category_id']),read_only=True)
        except RuntimeError as exc:raise ValueError('Current release requires revalidation: '+str(exc)) from exc
    from .release_manifest import release_submit_ready,release_order_complete
    if not release_submit_ready(release):
        raise ValueError('Current release requires factual, approval or role revalidation')
    if metadata.get('business_input'):
        from .job import _validate_business_input,JobError
        try:_validate_business_input(metadata['business_input'],metadata)
        except JobError as exc:raise ValueError('Business evidence is no longer eligible: '+str(exc)) from exc
    # Credentials, config paths, source code and workstation paths are not listing semantics.
    fields=('seller_id','listing_intent','seed_asin','category_id','brand','sku_prefix','marketplace','r2_prefix',
            'manufacturer','country','condition','gtin_exempt','product_id_type','product_id','fulfillment',
            'shipping_template','dangerous_goods','batteries_required','batteries_included','contains_battery',
            'is_fragile','package_level','business_input','conditional_dispositions','publication_policy','design_inputs','measurement_decisions')
    plan=read_json(job/'template/plan.json')
    def decision_hash(name):
        path=job/'reports'/name
        if not path.is_file():return None
        if name in (IMAGE_TASK_ARTIFACT,IMAGE_PROMPT_ARTIFACT):
            from .io import read_image_inventory
            rows,issues=read_image_inventory(path, lambda row: None)
            return input_revision_id({'rows':rows,'issues':issues} if issues else rows)
        return input_revision_id(read_jsonl(path) if name.endswith('.jsonl') else read_json(path))
    return {'job':_redact({key:metadata.get(key) for key in fields},{}),
        'listing_rules':{'required_roles':release['required_role_policy_id'],'template':TEMPLATE_INPUT_POLICY_VERSION,
                         'order_complete':release_order_complete(release),
                         'approved':sorted(({'child':r['child'],'role':r['role'],'candidate':r['candidate_sha256'],
                                             'candidate_binding':r['release_candidate_fingerprint']}
                                            for r in release['rows'] if r['final_decision']=='approved'),
                                           key=lambda r:(r['child'],r['role']))},
        'template_sha256':file_sha256(Path(plan['template_path'])) if plan.get('template_path') else None,
        'decisions':{name:decision_hash(name)
        for name in (SOURCE_INTENT_REVIEW_ARTIFACT,FINAL_SOURCE_INTENT_ARTIFACT,
                     IMAGE_TASK_ARTIFACT,IMAGE_PROMPT_ARTIFACT,VISUAL_DESIGN_KIT_ARTIFACT,RUN_SCOPE_ARTIFACT)}}


def _bound_evidence(job,approved,selected,generated):
    from .image_tasks import read_image_tasks
    from .candidate_state import candidate_by_sha,production_candidate_error
    from .image_response import finalized_native_response
    tasks=read_image_tasks(job,task_keys={(r['child'],r['role']) for r in approved})['tasks']
    def add(name,path,expected=None):
        path=resolve_job_owned_path(job,path)
        if not path.is_file() or expected and file_sha256(path)!=expected:raise ValueError('Delivery evidence missing/changed: '+name)
        selected[name]=path
    for row in approved:
        matches=[t for t in tasks if (t['child'],t['role'])==(row['child'],row['role'])]
        if len(matches)!=1:raise ValueError('Delivery task evidence is missing/ambiguous')
        task=matches[0];candidate=candidate_by_sha(job,task,row['candidate_sha256'])
        if production_candidate_error(candidate) or candidate['candidate_sha256']!=row['candidate_sha256']:
            raise ValueError('Delivery candidate provenance is not current provider output')
        prefix=f"evidence/{row['child']}/{row['role']}"
        generated[prefix+'/task.json']=task;generated[prefix+'/candidate-binding.json']=candidate
        from .measurement_sources import statement_evidence
        for evidence in statement_evidence(task).values():
            ref=evidence['raw_source'];add('evidence/source/'+evidence['child']+'.json',ref['path'],ref['sha256'])
        references=task.get('generation_references') or []
        if not any(r.get('kind')!='design_reference' and r.get('child')==row['child'] for r in references):
            raise ValueError('Delivery lacks bound same-child references')
        for ref in references:
            path=resolve_job_owned_path(job,ref['path'])
            add('evidence/references/'+ref['sha256']+path.suffix.lower(),path,ref['sha256'])

        origins=candidate['provenance_manifests']
        for index,ref in enumerate(origins):
            add(prefix+('/candidate.json' if index==0 else f'/generation-parent-{index}.json'),ref['path'],ref['sha256'])
        origin=read_json(resolve_job_owned_path(job,origins[-1]['path']))
        native=finalized_native_response(job,origin)
        add(prefix+'/image-receipt.json',native['native_receipt_path'],native['native_receipt_sha256'])
        add(prefix+'/native.bin',native['native_path'],origin['native_image']['sha256'])
        add(prefix+'/original-edit-prompt.txt',origin['prompt_path'],origin['request_prompt_fingerprint'])
        receipt_path=resolve_job_owned_path(job,native['native_receipt_path']);receipt=read_json(receipt_path)
        if receipt.get('local_finalization'):
            local=receipt['local_finalization']
            add(prefix+'/original-receipt.json',receipt_path.with_suffix('.local-before'),local['request']['receipt']['sha256'])
            private=receipt_path.with_suffix('.http')
            if not private.is_file() or file_sha256(private)!=receipt['body_sha256']:raise ValueError('Private response integrity changed')
            generated[prefix+'/original-response-provenance.json']={'sha256':receipt['body_sha256'],
                'distribution':'Private raw HTTP retained by its original owner; not embedded in distribution archive'}
    family=read_json(job/'source/product_family_v3.json')
    from .source_fetch.apify import raw_source_directory
    members={row['child'] for row in approved}
    for asin,digest in family['source'].get('raw_sha256',{}).items():
        if asin not in members:continue
        add('evidence/source/'+asin+'.json',raw_source_directory(job,family['family']['marketplace'])/(asin+'.json'),digest)


def _redact(value,mapping):
    if isinstance(value,Path):value=str(value)
    if isinstance(value,dict):
        return {key:_redact(item,mapping) for key,item in value.items()
            if str(key).lower() not in {'api_key','api_token','authorization','secret','secret_access_key','access_key_id','bearer_token',
                'upload_url','upload_base','config_path','http_proxy','https_proxy','all_proxy','headers'}
            and not re.search(r'upload.*url',str(key),re.I)}
    if isinstance(value,list):return [_redact(v,mapping) for v in value]
    if isinstance(value,str):
        if value in mapping:return mapping[value]
        if re.match(r'^[A-Za-z]:[\\/]|^/',value):return '[non-delivery local diagnostic path omitted]'
        from urllib.parse import urlparse
        def scrub(match):
            url=match[0];parts=urlparse(url)
            if parts.username or parts.password or '/p/' in parts.path or re.search('token|api.?key|secret|signature',parts.query,re.I):
                return '[credential-bearing diagnostic URL omitted]'
            return url
        return re.sub(r'https?://[^\s"<>]+',scrub,value)
    return value


def _structured_values(name, path, source_hash, semantic_hash):
    def decode(raw):
        value = json.loads(raw.decode('utf-8-sig'))
        semantic_hash.update(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode() + b'\n')
        return value

    if not name.endswith('.jsonl'):
        raw = _bounded_bytes(path)
        source_hash.update(raw)
        yield decode(raw)
        return
    with path.open('rb') as handle:
        for line in iter(lambda: handle.readline(MAX_STRUCTURED_BYTES + 1), b''):
            if len(line) > MAX_STRUCTURED_BYTES:
                raise ValueError('Evidence line exceeds serialization bound')
            source_hash.update(line)
            if line.strip():
                yield decode(line)


def commit_delivery(job_dir,plugin, *, config_path=''):
    from .release_manifest import RELEASE_ARTIFACT, build_release_manifest,release_submit_ready,release_order_complete
    from .template_contract import template_plan_current
    from .publish import url_record_current
    job=Path(job_dir).resolve();release=build_release_manifest(job_dir=job,plugin=plugin)
    if not release_submit_ready(release):raise ValueError('Whole family release is incomplete; no delivery commit')
    if not template_plan_current(job_dir=job,plugin=plugin,config_path=config_path,mode='submit_ready',write_excel=True,release=release):
        raise ValueError('Current final workbook missing/stale; no delivery commit')
    plan=read_json(job/'template/plan.json')
    if any(r.get('severity')=='error' for r in plan.get('audit',[])):raise ValueError('Blocking template audit')
    selected={'listing.xlsm':resolve_job_owned_path(job,plan['output_path']),
        'listing_data.json':job/'template/listing_data.json','copy.json':job/'reports/copy_v1.json',
        'product_facts.json':job/'source/product_family_v3.json','release.json':job/'reports'/RELEASE_ARTIFACT,
        'template_plan.json':job/'template/plan.json',
        'image_urls.csv':job/'images/_r2_image_urls.csv'}
    generated={};policy=read_json(job/'job.json').get('publication_policy')
    import io
    url_bytes=_bounded_bytes(selected['image_urls.csv'])
    urls=list(csv.DictReader(io.StringIO(url_bytes.decode('utf-8-sig'))))
    url_source_sha=hashlib.sha256(url_bytes).hexdigest()
    approved=[r for r in release['rows'] if r['final_decision']=='approved']
    from .publish import _required_rows_from_published
    verified=[u for u in urls if u.get('url','').startswith('https://') and url_record_current(job,u,policy)
              and any((u.get('child'),u.get('role'),u.get('candidate_sha256'))==(r['child'],r['role'],r['candidate_sha256']) for r in approved)]
    needed,missing=_required_rows_from_published(release,approved,{(u['child'],u['role']) for u in verified})
    if missing:raise ValueError('Required publication is incomplete: '+', '.join(missing))
    used={(r['child'],r['role']) for r in needed}
    published_keys = {(u['child'],u['role'],u['candidate_sha256']) for u in verified}
    complete = release_order_complete(release) and all(
        (row['child'],row['role'],row['candidate_sha256']) in published_keys for row in approved)
    if complete:used.update((row['child'],row['role']) for row in approved)
    for child in read_json(selected['listing_data.json']).get('children',[]):
        images=child.get('images') or {}
        for url in [images.get('main'),*images.get('other',[])]:
            if not url:continue
            matches=[u for u in verified if u['child']==child['asin'] and u['url']==url]
            if len(matches)!=1:raise ValueError('An actual template image lacks current approved publication evidence')
            used.add((matches[0]['child'],matches[0]['role']))
    required_urls=[]
    for row in approved:
        matching=[u for u in verified if (u['child'],u['role'],u['candidate_sha256'])==(row['child'],row['role'],row['candidate_sha256'])]
        if (row['child'],row['role']) in used:
            if len(matching)!=1:raise ValueError('Required URL is missing, stale or ambiguous')
            required_urls.append({k:matching[0][k] for k in ('child','role','candidate_sha256','url')})
        image=resolve_job_owned_path(job,row['local_path'])
        if file_sha256(image)!=row['candidate_sha256']:raise ValueError('Approved image changed')
        selected[f"images/{row['child']}/{row['role']}.png"]=image
    _bound_evidence(job,approved,selected,generated)
    mapping={}
    for name,path in selected.items():
        mapping[str(path.resolve())]=name;mapping[path.relative_to(job).as_posix()]=name
    context=_context(job,release);bindings={};source_seen={};source_semantics={}
    context['delivery']={'completion':'order_complete' if complete else 'listing_ready',
                         'required_urls':required_urls}
    try:
        existing=_check_delivery(job,release=release)
        if existing['context']==context:return existing
    except (OSError,ValueError,KeyError):
        pass  # Changed delivery content needs a new immutable archive.
    folder=job/'delivery';folder.mkdir(parents=True,exist_ok=True)
    staging=Path(tempfile.mkdtemp(prefix='.pending-',dir=folder));archive=staging/'listing-package.zip'
    def encode(value):return json.dumps(_redact(value,mapping),ensure_ascii=False,sort_keys=True).encode()
    def chunks(name,path):
        if name.endswith(('.json','.jsonl')):
            digest, semantic = hashlib.sha256(), hashlib.sha256()
            for value in _structured_values(name, path, digest, semantic):
                yield encode(value) + (b'\n' if name.endswith('.jsonl') else b'')
            source_semantics[name] = semantic.hexdigest()
            source_seen[name]=digest.hexdigest()
        elif name=='image_urls.csv':
            source_seen[name]=url_source_sha
            buffer=io.StringIO();fields=('child','role','candidate_sha256','upload_sha256','upload_encoding','object_key','url','verified_at','verified_sha256','valid_until','retention_source','publication_policy_sha256','verification_receipt','verification_receipt_sha256')
            writer=csv.DictWriter(buffer,fieldnames=fields);writer.writeheader()
            writer.writerows({key:row.get(key,'') for key in fields} for row in verified);yield buffer.getvalue().encode()
        else:
            with path.open('rb') as handle:yield from iter(lambda:handle.read(65536),b'')
    def add(bundle,name,parts):
        if '\\' in name or name.startswith('/') or '..' in Path(name).parts:raise ValueError('Unsafe archive member')
        digest=hashlib.sha256()
        with bundle.open(name,'w',force_zip64=True) as member:
            for part in parts:
                member.write(part);digest.update(part)
        return digest.hexdigest()
    try:
        with ZipFile(archive,'w',ZIP_DEFLATED) as bundle:
            for name,path in selected.items():
                source_sha=file_sha256(path);digest=add(bundle,name,chunks(name,path))
                bindings[name]={'source':path.relative_to(job).as_posix(),'source_sha256':source_sha,'sha256':digest}
                if name in source_semantics:
                    bindings[name]['source_semantic_sha256'] = source_semantics[name]
                if source_seen.get(name,source_sha)!=source_sha or file_sha256(path)!=source_sha:raise ValueError('Delivery inputs changed during assembly')
                if not name.endswith(('.json','.jsonl','.csv')) and digest!=source_sha:raise ValueError('Binary evidence changed while streaming')
            for name,value in generated.items():bindings[name]={'source':None,'sha256':add(bundle,name,[encode(value)])}
            text=b'Immutable distribution archive; not Amazon submission. Raw private HTTP is retained locally, represented by its original SHA. Archive integrity and current eligibility are different.\n'
            bindings['README.txt']={'source':None,'sha256':add(bundle,'README.txt',[text])}
            revision=input_revision_id({'policy':POLICY,'files':bindings,'context':context})
            embedded={'schema':SCHEMA,'revision':revision,'files':bindings,'context':context}
            add(bundle,'package.json',[json.dumps(embedded,ensure_ascii=False,sort_keys=True).encode()])
        with archive.open('r+b') as handle:os.fsync(handle.fileno())
        if any(file_sha256(selected[name])!=row['source_sha256'] for name,row in bindings.items() if row['source']):raise ValueError('Delivery inputs changed during assembly')
        if {k:v for k,v in context.items() if k!='delivery'}!=_context(job):raise ValueError('Delivery decisions changed during assembly')
        manifest={**embedded,'archive':archive.name,'archive_sha256':file_sha256(archive),'status':'committed',
                  'delivered_at':time.time(),'amazon_submission':'not_submitted'}
        write_json(staging/'commit.json',manifest);verify_delivery(staging)
        destination=folder/revision
        if not destination.exists():
            from .io import replace_file_with_retries
            replace_file_with_retries(staging,destination,activation=True)
        result=verify_delivery(destination)
        write_json(folder/'current.json',{'revision':revision},activation=True);return result
    finally:
        if staging.exists():shutil.rmtree(staging)


def _archive_manifest(folder):
    manifest=read_json(folder/'commit.json')
    if manifest.get('schema')!=SCHEMA or manifest.get('status')!='committed':raise ValueError('No current-format committed archive')
    expected=input_revision_id({'policy':POLICY,'files':manifest['files'],'context':manifest['context']})
    if manifest.get('revision')!=expected or manifest.get('archive')!='listing-package.zip':raise ValueError('Delivery manifest identity changed')
    return manifest


def verify_delivery(directory):
    folder=Path(directory).resolve()
    manifest=_archive_manifest(folder)
    archive=folder/manifest['archive']
    if file_sha256(archive)!=manifest['archive_sha256']:raise ValueError('Delivery archive changed')
    with ZipFile(archive) as bundle:
        names=bundle.namelist()
        if len(names)!=len(set(names)) or set(names)!={*manifest['files'],'package.json'}:raise ValueError('Archive inventory changed')
        if any('\\' in n or n.startswith('/') or '..' in Path(n).parts for n in names):raise ValueError('Unsafe archive member')
        if bundle.getinfo('package.json').file_size>MAX_STRUCTURED_BYTES:raise ValueError('Embedded manifest exceeds serialization bound')
        if json.loads(bundle.read('package.json'))!={k:manifest[k] for k in ('schema','revision','files','context')}:raise ValueError('Embedded identity changed')
        for name,row in manifest['files'].items():
            digest=hashlib.sha256()
            with bundle.open(name) as member:
                for chunk in iter(lambda:member.read(65536),b''):digest.update(chunk)
            if digest.hexdigest()!=row['sha256']:raise ValueError('Archive member changed: '+name)
    return {**manifest,'directory':str(folder),'download_path':str(archive)}


@lru_cache(maxsize=32)
def _archived_sources(folder, signatures):
    from .release_manifest import receipt_source_attachments
    manifest=_archive_manifest(folder)
    if manifest['revision']!=folder.name:raise ValueError('Archive revision mismatch')
    files=manifest['files']
    with ZipFile(folder/manifest['archive']) as bundle:
        def member(name):
            if bundle.getinfo(name).file_size>MAX_STRUCTURED_BYTES:raise ValueError('Oversize evidence')
            data=bundle.read(name)
            if hashlib.sha256(data).hexdigest()!=files[name]['sha256']:raise ValueError('Archive evidence changed')
            return json.loads(data)
        release=member('release.json')
        approved={(s['child'],s['role'],s['candidate_sha256']) for s in release['rows'] if s['final_decision']=='approved'}
        sent=set()
        for child,role,_ in approved:
            name=f'evidence/{child}/{role}/image-receipt.json'
            for use in receipt_source_attachments(member(name),(child,role),files[name]['source']):
                sent.add((child,use['source_id'],use['original_sha256']))
    return approved,sent


def archived_source_count(job, release):
    """Count only immutable receipt members belonging to this release's candidates."""
    from zipfile import BadZipFile
    try:
        revision=read_json(Path(job)/'delivery/current.json')['revision']
        if not re.fullmatch('[0-9a-f]{64}',revision):return None
        folder=Path(job)/'delivery'/revision
        signatures=[]
        for p in (folder/'commit.json',folder/'listing-package.zip'):
            st=p.stat();signatures.append((st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns))
        approved,sent=_archived_sources(folder,tuple(signatures))
        if approved!={(s['child'],s['role'],s['candidate_sha256']) for s in release['rows'] if s['final_decision']=='approved'}:
            return None
        inventory={(s['child'],s['source_id'],s['source_sha256']) for s in release['source_inventory_coverage']['rows']}
        return len(inventory & sent)
    except (KeyError,OSError,TypeError,ValueError,BadZipFile):
        return None


def archive_delivery(job_dir,revision=None):
    job=Path(job_dir).resolve()
    revision=revision or read_json(job/'delivery/current.json')['revision']
    if not re.fullmatch('[0-9a-f]{64}',revision):raise ValueError('Invalid archive revision')
    result=verify_delivery(resolve_job_owned_path(job/'delivery',revision))
    if result['revision']!=revision:raise ValueError('Archive pointer changed')
    return result


def current_delivery(job_dir):
    return _check_delivery(job_dir)


def refresh_archived_urls(job_dir,revision,*,config_path=''):
    from .status import job_run_lock
    from .io import frozen_execution_environment
    from .paths import FACTORY_ROOT
    job=Path(job_dir).resolve()
    with job_run_lock(job), frozen_execution_environment(FACTORY_ROOT/'config.env',FACTORY_ROOT/'config.local.env',
            read_json(job/'job.json').get('config_path',''),config_path):
        return _check_delivery(job,refresh_revision=revision,config_path=config_path)


def _check_delivery(job_dir,*,refresh_revision=None,release=None,config_path=''):
    from .publish import url_record_current,verify_publication_row,PublicationVerificationError,_retention_current
    from .io import write_csv
    job=Path(job_dir).resolve();result=archive_delivery(job)
    if refresh_revision is not None and result['revision']!=refresh_revision:raise ValueError('Archive changed before publication refresh')
    expected=_context(job,release)
    archived_context={k:v for k,v in result['context'].items() if k!='delivery'}
    old_rules=archived_context.get('listing_rules',{})
    rules=expected['listing_rules']
    upgrade=bool(refresh_revision and old_rules!=rules and old_rules.get('required_roles')==rules['required_roles']
                 and all(row in rules['approved'] for row in old_rules.get('approved',[]))
                 and (not old_rules.get('order_complete') or rules['order_complete']))
    if upgrade:
        archived_context['listing_rules']={**old_rules,**{k:rules[k] for k in ('template','approved','order_complete')}}
    if archived_context.get('listing_rules')!=expected.get('listing_rules'):
        raise ValueError('Archived package requires revalidation under current publishing and template rules')
    if archived_context!=expected:raise ValueError('Listing facts or decisions differ from delivery commit')
    source_paths = {name: resolve_job_owned_path(job, row['source']) for name, row in result['files'].items() if row['source']}
    for name, path in source_paths.items():
        if name == 'image_urls.csv' or upgrade and name in {'listing.xlsm','listing_data.json','template_plan.json','release.json'}:
            continue
        row = result['files'][name]
        if file_sha256(path) == row['source_sha256']:
            continue
        if name.endswith(('.json', '.jsonl')) and row.get('source_semantic_sha256'):
            semantic = hashlib.sha256()
            for _ in _structured_values(name, path, hashlib.sha256(), semantic):
                pass
            if semantic.hexdigest() == row['source_semantic_sha256']:
                continue
        raise ValueError('Current source differs from delivered revision; new commit required')
    csv_path=job/'images/_r2_image_urls.csv'
    urls,columns=[],[]
    if csv_path.is_file():
        with csv_path.open(encoding='utf-8-sig',newline='') as handle:
            reader=csv.DictReader(handle);urls=list(reader);columns=reader.fieldnames or []
    # A GET verification timestamp is operational evidence, not changed listing
    # content. Keep the original archive and independently check live eligibility.
    import io
    with ZipFile(result['download_path']) as bundle:
        if bundle.getinfo('image_urls.csv').file_size>MAX_STRUCTURED_BYTES:raise ValueError('URL evidence exceeds bound')
        archived=list(csv.DictReader(io.StringIO(bundle.read('image_urls.csv').decode('utf-8-sig'))))
        if refresh_revision is not None:
            if bundle.getinfo('release.json').file_size>MAX_STRUCTURED_BYTES:raise ValueError('Archived release exceeds bound')
            import json
            parents={(r['child'],r['role']):r.get('parent','') for r in json.loads(bundle.read('release.json'))['rows']}
    errors=[];invalid=set()
    required={(r['child'],r['role'],r['candidate_sha256']) for r in result['context']['delivery']['required_urls']}
    key_fields=('child','role','candidate_sha256')
    verification={'verified_at','verification_receipt','verification_receipt_sha256'}
    restore={}
    for old in archived:
        key=tuple(old[k] for k in key_fields)
        if key not in required:continue
        matching=[r for r in urls if tuple(r.get(k) for k in key_fields)==key]
        same=all(all(r.get(k,'')==v for k,v in old.items() if k not in verification) for r in matching)
        if len(matching)==1 and same:continue
        if refresh_revision is not None and same and not any(
                (r.get('child'),r.get('role'))==key[:2] and r.get('candidate_sha256')!=key[2] for r in urls):
            restore[key]=dict(old)
            continue
        exc=ValueError('Published URL content/binding changed for '+key[0]+'/'+key[1])
        if refresh_revision is None:raise exc
        invalid.add(key[:2])
        errors.append(('/'.join(key[:2]),exc))
    if refresh_revision is not None:
        policy=result['context']['job']['publication_policy']
        checks=[r for r in urls if tuple(r.get(k) for k in key_fields) not in restore]+list(restore.values())
        for row in checks:
            key=tuple(row.get(k) for k in key_fields)
            if key[:2] in invalid or key not in required:continue
            if key not in restore and url_record_current(job,row,policy):continue
            checked=dict(row)
            try:
                if not _retention_current(checked,policy,time.time()):
                    raise ValueError('The original object retention has expired or changed')
                if key in restore:
                    from .publish import _publish_candidate_row
                    image=source_paths[f'images/{key[0]}/{key[1]}.png']
                    local=_publish_candidate_row((parents[key[:2]],*key[:2],image,key[2]))
                    if row.get('upload_sha256'):
                        from .image_upload import prepare_upload_copy
                        encoded=prepare_upload_copy(job,image,key[2])
                        if any(encoded[k]!=row[k] for k in ('upload_sha256','upload_encoding')):
                            raise ValueError('Local upload bytes differ from the archived object')
                        local.update(encoded)
                    checked.update(local,job_id=job.name)
                verified=verify_publication_row(job,checked,force=True) if key in restore else verify_publication_row(job,checked)
                if not verified:raise PublicationVerificationError(checked)
                if checked.get('valid_until') and (not row.get('valid_until') or float(checked['valid_until'])<float(row['valid_until'])):
                    raise ValueError('Archive URL retention or content binding changed')
            except (ValueError,RuntimeError,OSError) as exc:
                from .batch_ledger import AdmissionDenied
                if isinstance(exc,AdmissionDenied):raise
                errors.append((row['child']+'/'+row['role'],exc))
                continue
            row.update({k:checked[k] for k in ('verified_at','verification_receipt','verification_receipt_sha256')})
            if key in restore:
                row.update(local,job_id=job.name)
                urls=[r for r in urls if tuple(r.get(k) for k in key_fields)!=key]+[row]
            columns=list(dict.fromkeys([*columns,*row]))
            write_csv(csv_path,urls,columns,activation=True)
        if errors:
            owner,first=errors[0]
            first.add_note('URL verification pending for '+', '.join(name for name,_ in errors))
            first.args=(f'{owner} ({len(errors)} pending): {first}',)
            raise first
    for needed in result['context']['delivery']['required_urls']:
        matching=[row for row in urls if all(row.get(k)==v for k,v in needed.items())]
        if len(matching)!=1 or not url_record_current(job,matching[0],result['context']['job'].get('publication_policy')):
            raise ValueError('Publication verification expired/revoked; refresh publishing, never regenerate images')
    if upgrade:
        from .production import JobRunRequest,_run_job_locked
        from .plugin import load_plugin
        request=JobRunRequest(job_dir=job,plugin=load_plugin(read_json(job/'job.json')['category_id']),config_path=config_path,
                              production=True,upload=True,write_excel=True,resume=True,execution_policy='progressive',scheduled_unit=True)
        summary=_run_job_locked(request,['template'])
        if summary.get('delivery_status') not in FINAL_DELIVERY_STATES:
            raise ValueError('Template revision is pending: '+str(summary.get('error') or summary.get('template_status')))
        return archive_delivery(job)
    return result
