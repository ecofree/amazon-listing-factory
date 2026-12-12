"""Self-contained work contracts and immutable per-role receipts. No scheduler."""
from __future__ import annotations
from copy import deepcopy
from pathlib import Path
import json,re,time
from .io import file_sha256,read_json,write_json
from .paths import resolve_job_owned_path
from .status import input_revision_id
from .planning_contract import WIRE_VERSION,response_row_schema,batch_schema,compact_schema,schema_issues,role_requirements,planner_guidance
from .visual_design_kit_compiler import PLANNING_POLICY,cleaned_source_claims
from .vision_gemini_client import gemini_stream_generate,_vision_image_payload
from .image_reference_context import has_visible_product_evidence

TRACE_SCHEMA='planner-work-receipt-v2'
PROVENANCE_FIELDS={'response_path','response_sha256'}


def output_budget(context):
    """Bound response space by the requested action, not just the role count."""
    draft=context.get('draft') or {}
    fields=context.get('writable_fields',[])
    size=len(json.dumps(draft,ensure_ascii=False))//3
    return min(7000,max(2800,size+1800 if context['work_kind']=='create_draft' else size+len(fields)*80))


class _DecodedObject(dict):
    """Retain ambiguous field locations without discarding valid sibling rows."""
    pass


def parse_object(text):
    def unique(pairs):
        result=_DecodedObject();result.repeated_keys=[]
        for key,value in pairs:
            if key in result:result.repeated_keys.append(key)
            result[key]=value
        return result
    raw=str(text or '').strip()
    if raw.startswith('```'):
        raw=re.sub(r'^```(?:json)?\s*','',raw,flags=re.I);raw=re.sub(r'\s*```$','',raw)
    start=raw.find('{')
    if start<0:raise ValueError('Response needs a JSON object')
    value,end=json.JSONDecoder(object_pairs_hook=unique).raw_decode(raw[start:])
    tail=raw[start+end:].strip()
    wrapped=raw[:start].rstrip().endswith('<escape>') and tail=='</escape>'
    if not isinstance(value,dict) or tail and not wrapped:raise ValueError('Response must contain one JSON object only')
    if value.repeated_keys:raise ValueError('Ambiguous response envelope keys: '+', '.join(value.repeated_keys))
    return value


def _problem(context,code,message,actual=None):
    return {'role':context['role'],'key':context['key'],'issue':{'kind':'protocol','code':code,
            'path':'/decisions','message':message,'actual':actual}}


def parse_decisions(value,contexts):
    """A partial response is partial, never a fabricated semantic refusal."""
    if not isinstance(value,dict) or not isinstance(value.get('decisions'),list):
        return {c['role']:_problem(c,'invalid_envelope','Expected a decisions array') for c in contexts}
    rows=value['decisions'];indexed={};duplicates=set();expected={c['role'] for c in contexts}
    for row in rows:
        if not isinstance(row,dict) or not isinstance(row.get('role'),str):continue
        if row['role'] in indexed:duplicates.add(row['role'])
        indexed[row['role']]=row
    result={}
    for context in contexts:
        role=context['role'];row=indexed.get(role)
        if role in duplicates:result[role]=_problem(context,'duplicate_role','Duplicate decision for this role');continue
        if row is None:result[role]=_problem(context,'missing_role','Response omitted this requested role');continue
        schema=context.get('response_schema') or response_row_schema(context)
        branches=[s for s in schema.get('anyOf',[]) if s.get('properties',{}).get('action',{}).get('const')==row.get('action')]
        errors=schema_issues(row,branches[0] if len(branches)==1 else schema,role=role)
        if errors:
            result[role]=_problem(context,'invalid_fields','Decision violates the supplied role contract',errors);continue
        if row['action']=='blocked' and not row.get('reason','').strip():
            result[role]=_problem(context,'block_reason_missing','An evidence refusal needs a specific reason');continue
        result[role]={**deepcopy(row),'reason':row.get('reason',''),'key':context['key']}
    return result


def _seal(job,trace_dir,contexts,text,basis):
    raw_path=trace_dir/'raw_response.txt'
    if not raw_path.exists():raw_path.write_text(text,encoding='utf-8')
    elif raw_path.read_text(encoding='utf-8')!=text:raise ValueError('Immutable planner response changed')
    try:value=parse_object(text)
    except ValueError:value=None
    decisions=parse_decisions(value,contexts)
    payload={'trace_schema':TRACE_SCHEMA,'wire_version':WIRE_VERSION,'policy':PLANNING_POLICY,
        'contexts':contexts,'basis':basis,'request_path':(trace_dir/'request.txt').relative_to(job).as_posix(),
        'request_sha256':file_sha256(trace_dir/'request.txt'),'raw_response_path':raw_path.relative_to(job).as_posix(),
        'raw_response_sha256':file_sha256(raw_path),'decisions':decisions}
    path=trace_dir/'response.json'
    if path.is_file():
        prior=read_json(path)
        if prior!=payload:
            # New parsing may recover a sealed response. Preserve the old projection and every origin hash.
            if {k:v for k,v in prior.items() if k!='decisions'}!={k:v for k,v in payload.items() if k!='decisions'}:
                raise ValueError('Immutable planner request or source binding changed')
            path=trace_dir/('response-'+input_revision_id(decisions)+'.json')
            if path.is_file() and read_json(path)!=payload:
                raise ValueError('Immutable planner receipt projection changed')
    if not path.is_file():write_json(path,payload)
    provenance={'response_path':path.relative_to(job).as_posix(),'response_sha256':file_sha256(path)}
    return {role:{**row,**provenance} for role,row in decisions.items()}


def review_source_ids(note):
    """Exact gallery IDs cited in an explicit visual revision, in reading order."""
    return list(dict.fromkeys(re.findall(r'\bsource_\d+\b',note or '')))


def prepare_tool_request(contexts,*,job:Path,child:str,source_manifest:list[dict],product_claims,
        shared_design:dict,design_references=(),main_policy='',design_context=None,image_sizes=None,neighboring_views=None):
    if not 1<=len(contexts)<=5:raise ValueError('Planning work batch must contain 1..5 roles')
    from .planning_identity import scoped_design_context
    from .required_role_policy import scoped_planning_art
    roles = [c['role'] for c in contexts]
    design_context=scoped_design_context(design_context,roles)
    from .measurement_sources import claim_scope, diagram_attribute_fields, diagram_planning_claims
    product_claims=claim_scope(product_claims,[c['role'] for c in contexts])
    source_manifest=[s for s in source_manifest if s.get('role')!='excluded_wrong_variant']
    catalog={s['source_id']:s for s in source_manifest};images=[];numbers={};inputs=[];selected=set()
    def attach(path,sha):
        path=resolve_job_owned_path(job,path)
        if not path.is_file() or file_sha256(path)!=sha:raise ValueError('Planning input bytes changed')
        if sha not in numbers:images.append(path);numbers[sha]=len(images)
        return numbers[sha]
    for context in contexts:
        draft=context['draft'];direction=draft.get('image_direction');direction=direction if isinstance(direction,dict) else {}
        requested=direction.get('product_sources') or [draft.get('source_id')]
        ids=[v for v in requested if isinstance(v,str) and v in catalog
             and has_visible_product_evidence(catalog[v]['observation'])] if isinstance(requested,list) else []
        anchor=draft.get('source_id')
        if anchor in catalog and anchor not in ids and has_visible_product_evidence(catalog[anchor]['observation']):
            ids.append(anchor)
        if context['role'].split('_',1)[0]=='func' and (not anchor or catalog.get(anchor,{}).get('role')=='scene'):
            ids.extend(s for s,row in catalog.items() if row.get('role')=='scene'
                       and 'appearance' in row['observation']['reference_purposes'] and has_visible_product_evidence(row['observation']))
        source_issues=[e for e in context.get('issues',[]) if e.get('code')=='evidence_question' or e.get('path')=='/image_direction' or e.get('path','').startswith('/image_direction/product_sources')]
        cited=[s for issue in source_issues for s in issue.get('source_ids',[])]
        cited.extend(review_source_ids(context.get('revision_note')))
        ids=list(dict.fromkeys(ids+[s for s in cited if s in catalog]))
        selected.update(ids)
        item={'role':context['role'],'work_kind':context['work_kind'],
            'slot_requirements':role_requirements(context['role'],draft.get('source_id',''),source_manifest,product_claims),
            'draft':{k:v for k,v in draft.items() if k != 'source_id'},
            'issues':context.get('issues',[]),'writable_fields':context.get('writable_fields',[]),'removable_fields':context.get('removable_fields',{}),
            'field_specs':{k:{'path':v['path']} for k,v in context.get('field_specs',{}).items()},
            'response_schema_ref':'#/response_schema/$defs/'+context['role'],
            'edit_sources':[{'source_id':key,'attachment':attach(catalog[key]['source_path'],catalog[key]['source_sha256'])} for key in ids]}
        if context.get('revision_note'):item['requested_revision']=context['revision_note']
        if context.get('last_operation_error'):item['last_operation_error']=deepcopy(context['last_operation_error'])
        inputs.append(item)
    from .image_reference_context import gallery_index
    overview=None
    if selected!=set(catalog) and any(c['work_kind']=='create_draft' or c.get('issues') for c in contexts):
        sheet=gallery_index(job,source_manifest)
        if sheet:overview=attach(sheet,file_sha256(sheet))
    instructions=(
        'Complete EACH requested role exactly once. This is one planner continuing its own work, not another judge. '
        'create_draft supplies a full new image_brief using its supplied schema. repair_contract changes only supplied field IDs through patch_plan/field_updates. '
        'Apply requested revisions to the actual editable fields: change the selected caption and its binding for a wording edit, the photo corners and joins for a photo-edge edit, or visual_goal for a requested new reading order. Preserve the evidenced contact, motion and all unrelated approved details. Do not accept unchanged copy when the requested words are missing. '
        'For an evidence question, name the actual conflicting part and original. Omit an optional disputed claim, keep proven functions, distinguish staging from sold contents, or choose a supported same-child view. A legible dimension with its endpoints needs no second attribute. '
        'Missing work is not a refusal. Return a specific blocked row only for genuine unsupported evidence, citing the relevant supplied source/fact. '
        'Use the supplied current contract: no memory of a previous request is assumed. Do not move fields to other levels or invent IDs. '
        'reference_structure contains existing observations from other images of this child, not confirmed geometry of the edit base. '
        'Use their source/feature/owner provenance to check small visible product parts in the actual edit attachment; '
        'never transplant hidden parts, equate object IDs across images, add captions, or infer sold quantity from these references. '
        'Correct last_operation_error within the writable_fields; it reports a rejected operation, not new permission. '
        'If removable_fields is supplied, remove_fields may explicitly delete only those listed invalid fields by their program-issued IDs; never silently relocate or normalize them. '
        'Optional reason is audit commentary, not extra evidence. A field patch does not authorize a new source/owner or product fact. '
        'Main/scene contain no added marketing text. Size numbers belong to measurement IDs. '
        'Explicitly authorized statement: IDs are product specifications, not image measurements. Follow their annotation_mode: text_only permits standalone text only; declared_diagram permits schematic arrows on visible product extents. Preserve subjects, units and qualifiers; no calibrated endpoints, rulers, hidden endpoints or pixel-derived values. Never mix statement IDs with image measurement IDs in one size role. '
        'Respect catalog facts, measured subjects, quantities, units and conditions. Source arrangement count is not sale quantity. '
        'For confirm_policy, decide this existing role under the supplied CURRENT role rules: accept unchanged content only if it fits, otherwise patch or block. Shared art remains read-only; no other role policy is permission to change this role. '
        "Use this child's gallery concept and swatches. In the shot goal specify the subject placement, materials, lighting and the distribution of neutrals and accents for that view. "
        'Complementary roles may reuse facts; do not omit a frozen output because another role mentioned the same feature. '
        'Keep the distinct buying question of the assigned original. Use nearby ready views to identify already-shown uses and to choose a complementary composition within this child gallery. Return only the JSON object described by response_schema. No unrequested roles, policy, source paths, hashes or runtime artifacts.\n')
    payload={'wire_version':WIRE_VERSION,'child':child,'required_roles':[c['role'] for c in contexts],
            'roles':inputs,'numbered_gallery_index_attachment':overview,'child_gallery_direction':scoped_planning_art(shared_design, design_context.get('policy'), roles),'design_inputs_read_only':design_context or {},
            'category_guidance':planner_guidance((design_context or {}).get('policy',{}).get('category_id'),roles,main_policy),
            'source_evidence':[{**{k:s[k] for k in ('source_id','measurements','observation')},'claims':cleaned_source_claims(s)}
                               for s in source_manifest if s['source_id'] in selected],
            'reference_structure':[{'source_id':s['source_id'],'source_sha256':s['source_sha256'],
                'objects':s['observation'].get('objects',[]),'product_features':s['observation'].get('product_features',[]),
                'evidence_gaps':s['observation'].get('evidence_gaps',[])} for s in source_manifest
                if s['source_id'] not in selected and s['observation'].get('product_features') and has_visible_product_evidence(s['observation'])],
            'product_facts':diagram_planning_claims(product_claims,diagram_attribute_fields([catalog[s] for s in selected])),
            'response_schema':compact_schema(batch_schema(contexts))}
    prompt=instructions+json.dumps(payload,ensure_ascii=False,separators=(',',':'))
    basis=deepcopy({'sources':source_manifest,'claims':list(product_claims),'art':shared_design,
        'design_references':list(design_references or []),'main_policy':main_policy,'design_context':design_context or {}})
    minimum=_tool_wire_bytes(prompt,images,image_sizes if image_sizes is not None else {})
    if neighboring_views:
        from .vision_gemini_client import MAX_VISION_REQUEST_BYTES
        families={c['role'].split('_',1)[0] for c in contexts}
        neighbors=sorted((r for r,g in neighboring_views.items() if isinstance(g,str) and g),
                         key=lambda r:r.split('_',1)[0] not in families)[:4]
        if neighbors:
            payload['nearby_ready_views']={r:neighboring_views[r][:350] for r in neighbors}
            with_views=instructions+json.dumps(payload,ensure_ascii=False,separators=(',',':'))
            cost=len(json.dumps(with_views,ensure_ascii=False).encode('utf-8'))-len(json.dumps(prompt,ensure_ascii=False).encode('utf-8'))
            if minimum+cost+2048+128*len(images)<=MAX_VISION_REQUEST_BYTES:
                prompt,minimum=with_views,minimum+cost
    return dict(prompt=prompt,images=images,basis=basis,contexts=deepcopy(contexts),
        minimum_wire_bytes=minimum,wire_bytes=minimum+2048+128*len(images))


def _tool_wire_bytes(prompt,images,image_sizes):
    # A lower bound for both JSON transports. Protocol headroom is only for packing batches.
    total=len(json.dumps(prompt,ensure_ascii=False).encode('utf-8'))
    for path in images:
        key=str(path)
        if key not in image_sizes:image_sizes[key]=len(_vision_image_payload(path)[1])
        total+=4*((image_sizes[key]+2)//3)
    return total


def request_planner_tool_decisions(request,*,job:Path,trace_dir:Path,deadline_monotonic:float,attempt_observer=None,preferred_client_name=''):
    prompt,images,basis,contexts=(request[k] for k in ('prompt','images','basis','contexts'))
    trace_dir.mkdir(parents=True,exist_ok=True);(trace_dir/'request.txt').write_text(prompt,encoding='utf-8')
    write_json(trace_dir/'request_context.json',{'contexts':contexts,'basis':basis})
    from .visual_semantics import _attempt_trace
    def observe(event):
        if event.get('status')=='success' and event.get('response_text'):
            try:parsed=parse_decisions(parse_object(event['response_text']),contexts)
            except ValueError:parsed=parse_decisions(None,contexts)
            good=sum('issue' not in v for v in parsed.values())
            event.update(semantic_valid_rows=good,semantic_failed_rows=len(contexts)-good,
                         semantic_errors={r:v['issue'] for r,v in parsed.items() if 'issue' in v})
        if attempt_observer:attempt_observer(event)
    _,record=_attempt_trace(trace_dir/'attempts.json',observer=observe)
    remaining=deadline_monotonic-time.monotonic()
    if remaining<=0:raise TimeoutError('Existing planning deadline exhausted')
    if attempt_observer:attempt_observer({'event':'tool_model_entered'})
    text=gemini_stream_generate(prompt,images,client_scope='visual_planning',attempts=1,
        preferred_client_name=preferred_client_name,
        deadline_monotonic=deadline_monotonic,
        max_output_tokens=min(16384,max(8192,2048+sum(output_budget(c) for c in contexts))),
        request_id='planner-work:'+input_revision_id(contexts),attempt_observer=record)
    return _seal(job,trace_dir,contexts,text,basis)


def recover_tool_decision(job,trace_dir,context):
    raw=trace_dir/'raw_response.txt';request=trace_dir/'request_context.json'
    if not raw.is_file():
        attempts=trace_dir/'attempts.json'
        events=read_json(attempts) if attempts.is_file() else []
        received=[e for e in events if e.get('status')=='success' and e.get('response_path')]
        if not received:return None
        response=resolve_job_owned_path(job,trace_dir/received[-1]['response_path'])
        raw.write_text(response.read_text(encoding='utf-8'),encoding='utf-8')
    saved=read_json(request);contexts=saved['contexts']
    if sum(c==context for c in contexts)!=1:raise ValueError('Saved work context changed')
    packets=_seal(job,trace_dir,contexts,raw.read_text(encoding='utf-8'),saved['basis'])
    packet=packets[context['role']];verified_tool_decision(job,packet,role=context['role'],key=context['key']);return packet


def verified_tool_decision(job,record,*,role,key):
    """Verify this consumed row, never today's interpretation of failed siblings."""
    if Path(record.get('response_path','')).is_absolute():raise ValueError('Planner receipt must be job-relative')
    path=resolve_job_owned_path(job,record['response_path'])
    if not path.is_file() or file_sha256(path)!=record['response_sha256']:raise ValueError('Planner tool receipt changed')
    trace=read_json(path)
    if trace.get('trace_schema')!=TRACE_SCHEMA or trace.get('policy')!=PLANNING_POLICY:raise ValueError('Planner receipt schema/policy changed')
    for original in trace.get('origins',[]):
        if file_sha256(resolve_job_owned_path(job,original['path']))!=original['sha256']:raise ValueError('Sealed authorization lineage changed')
    for path_key,sha_key in [('request_path','request_sha256'),('raw_response_path','raw_response_sha256')]:
        artifact=resolve_job_owned_path(job,trace[path_key])
        if not artifact.is_file() or file_sha256(artifact)!=trace[sha_key]:raise ValueError('Raw planner request/response changed')
    contexts=[c for c in trace['contexts'] if c['role']==role and c['key']==key]
    if len(contexts)!=1:raise ValueError('Ambiguous planner role/context binding')
    context=contexts[0];decision=trace['decisions'].get(role)
    if not decision or decision['key']!=key or {k:v for k,v in record.items() if k not in PROVENANCE_FIELDS}!=decision:
        raise ValueError('Planner decision changed')
    if 'issue' not in decision:
        value=parse_object(resolve_job_owned_path(job,trace['raw_response_path']).read_text(encoding='utf-8'))
        raw_rows=[r for r in value.get('decisions',[]) if isinstance(r,dict) and r.get('role')==role]
        if len(raw_rows)!=1:raise ValueError('Consumed planner role is missing or repeated in raw response')
        raw={**raw_rows[0],'reason':raw_rows[0].get('reason',''),'key':key}
        if raw!=decision:raise ValueError('Consumed planner action differs from raw response')
        if schema_issues(raw_rows[0],context['response_schema'],role=role):raise ValueError('Consumed action violates its frozen request schema')
    return context,decision


def receipt_basis(job,record):
    path=resolve_job_owned_path(job,record['response_path'])
    if file_sha256(path)!=record['response_sha256']:raise ValueError('Receipt basis changed')
    return read_json(path)['basis']
