"""Content dependencies only. Request wording does not change the content."""
from __future__ import annotations
from copy import deepcopy
from hashlib import sha256
from .status import input_revision_id
from .image_task_inputs import role_art_direction

CONTENT_POLICY = 'role-content-v2-source-correction'
_ISSUED_DEFAULT_DESIGN_PRIORITY = '71a94c072027eace1d387df1c6e5c84577b50f7f5cdb822eb7d7f25c57b85bc2'

# Immutable digests of the factory appendix on issued receipts. Never send or
# recreate that text in the design inputs of new plans.
_ISSUED_COMPOSITION = {
    'd2c1272113eece15a7a2f8a4acb691cb7b995392df401b374531b9dec597ac40',
    '575426673add6f6de9526ac0e48a2eeffa8316eed42912a6651f3a199f1da856',
    '597c91514bb4d4c28666992da98f9599d72b83eda1406fc77df5930a1ce7fedc',
}


def design_context(policy, brand_brief):
    """Effective inputs seen by the single planner, not request prose or logging policy."""
    effective={key:deepcopy(policy.get(key)) for key in (
        'category_id', 'main_image_policy', 'structure_invariants', 'allowed_internal_props', 'replaceable_staging',
        'forbidden_additions', 'role_specific_rules', 'visual_context', 'role_visual_direction', 'recovery_fact_policy')}
    return {'brand_brief':deepcopy(brand_brief),'policy':effective}


def scoped_design_context(context, roles=(), *, as_recorded=False):
    """Same design authority, projected to shared-only or the specified roles."""
    from .required_role_policy import scope_image_policy
    from .design_reference_library import DEFAULT_BRAND_BRIEF, UNFRAMED_TEXT, unframed_direction
    result=deepcopy(context or {})
    brief = result.get('brand_brief') or {}
    # Factory request wording is not a seller design change. Recognize the exact
    # stock wording on issued receipts without importing its retired instructions.
    priority = brief.get('design_priorities')
    if not as_recorded and isinstance(priority,str):
        if priority == DEFAULT_BRAND_BRIEF['design_priorities'] or sha256(priority.encode()).hexdigest() == _ISSUED_DEFAULT_DESIGN_PRIORITY:
            brief.pop('design_priorities')
    if brief.get('avoid') and not as_recorded:
        # Fixed production lettering is independent of a particular family's approved design.
        other = unframed_direction(brief['avoid']) if brief['avoid'] != UNFRAMED_TEXT else ''
        if other:brief['avoid'] = other
        else:brief.pop('avoid')
    if isinstance(result.get('policy'),dict):
        policy=scope_image_policy(result['policy'],roles)
        directions=policy.get('role_visual_direction') or {}
        for role,items in list(directions.items()) if not as_recorded else ():
            if isinstance(items,list) and items and isinstance(items[-1],str) and sha256(items[-1].encode()).hexdigest() in _ISSUED_COMPOSITION:
                if len(items)==1:directions.pop(role)
                else:directions[role]=items[:-1]
        result['policy']=policy
    return result


def work_design_context(context, epoch, role):
    """Stable shared-plan epoch for stop/retry bookkeeping; never an approval.

    Keep the existing work-key formula and the sealed initial context's other-role
    values. Only this role's policy advances. No legacy hash probing or reset.
    """
    from .required_role_policy import ROLE_POLICY_FIELDS, scope_image_policy
    result=deepcopy(context or {});policy=result.get('policy');frozen=(epoch or {}).get('policy',{})
    if not isinstance(policy,dict) or not isinstance(frozen,dict):return result
    if frozen and scoped_design_context(context,[role])==scoped_design_context(epoch,[role]):
        return deepcopy(epoch)
    family=str(role).split('_',1)[0];known={'main','scene','func','size'}
    if frozen and 'replaceable_staging' in policy:
        # Keep a sealed work key when only a sibling's permissions changed.
        current_slots = scope_image_policy(policy, [family])['replaceable_staging']
        original_slots = scope_image_policy(frozen, [family]).get('replaceable_staging', [])
        policy['replaceable_staging'] = (deepcopy(frozen.get('replaceable_staging', []))
                                        if current_slots == original_slots else current_slots)
    for field in ROLE_POLICY_FIELDS:
        current=policy.get(field);prior=frozen.get(field)
        if current is not None and not isinstance(current,dict):continue
        if prior is not None and not isinstance(prior,dict):continue
        current=current or {};base=deepcopy(prior or {})
        for key in list(base):
            if key not in known and key not in current:base.pop(key)
        base.update({k:deepcopy(v) for k,v in current.items() if k==family or k not in known})
        if family not in current:base.pop(family,None)
        policy[field]=base if base or prior is not None else None
    return result


def _copy_ids(draft):
    from .visual_design_kit_compiler import brief_draft
    copy = brief_draft(draft).get('display_copy') or {}
    rows = [copy.get('title'), *copy.get('labels', [])] if isinstance(copy, dict) and isinstance(copy.get('labels', []), list) else []
    return {key for row in rows if isinstance(row, dict) and isinstance(row.get('evidence_ids'),list) for key in row['evidence_ids'] if isinstance(key,str)}


def consumed_source_ids(draft, sources):
    direction = draft.get('image_direction') or {}
    used = {draft['source_id']} if draft.get('source_id') else set()
    if isinstance(direction, dict):
        used.update(k for k in direction.get('product_sources', []) if isinstance(k, str))
        used.update(k.split(':', 1)[0] for k in direction.get('measurement_ids', []) if isinstance(k, str) and not k.startswith('statement:'))
        presentation=direction.get('presentation')
        if draft.get('role','').split('_',1)[0]=='size' and isinstance(presentation,dict):
            from .measurement_sources import measurement_source
            if owner:=measurement_source(direction,sources):used.add(owner)
    evidence = _copy_ids(draft)
    for source in sources:
        if any(c.get('evidence_id') in evidence for c in source.get('claims', [])):
            used.add(source['source_id'])
        if any(k.startswith(('physical:'+source['source_id']+':', 'measurement:'+source['source_id']+':')) for k in evidence):
            used.add(source['source_id'])
    return used


def source_dependency(source, *, brief=None, sources=()):
    observation = source.get('observation') or {}
    record = {'source_id': source['source_id'], 'sha256': source['source_sha256'],
        'claims': [{k:c[k] for k in ('evidence_id','text','type','label_box') if k in c} for c in source.get('claims', [])],
        'measurements': [{k:v for k,v in m.items() if k not in {'confidence'}} for m in source.get('measurements', [])],
        'observation': {k:observation.get(k) for k in ('status','objects','product_features','product_extent',
            'reference_purposes','evidence_origin','review_fingerprint')}}
    if brief is not None:
        from .text_evidence import extract_measurements
        evidence = _copy_ids(brief)
        direction = brief.get('image_direction') or {}
        measurements = set(direction.get('measurement_ids', []))
        stated = {q['canonical_pair'] for q in extract_measurements(direction.get('visual_goal',''))}
        source_id = source['source_id']
        record['claims'] = sorted((claim for claim in record['claims'] if claim['evidence_id'] in evidence),
                                  key=lambda claim:claim['evidence_id'])
        from .measurement_sources import optional_source_marks,original_measurement_panel,panel_measurements,measurement_source
        role = brief.get('role','')
        if (role.split('_',1)[0]=='size' and measurement_source(direction,sources)==source_id
                and not any(k.startswith('statement:') for k in measurements)):
            panel,_ = original_measurement_panel('size',direction,sources,source_id,source,brief.get('evidence_assessment'))
            optional = optional_source_marks(role,source_id,sources)
            measurements = measurements | {source_id+':'+m['source_occurrence'] for m in panel_measurements(source,panel)
                                            if not optional or m.get('measurement_kind') in {'capacity','printed_weight'}}
        record['measurements'] = [m for i,m in enumerate(record['measurements'])
                                  if source_id+':'+m['source_occurrence'] in measurements
                                  or f'measurement:{source_id}:{i}' in evidence or m.get('canonical_pair') in stated]
        if observation.get('evidence_origin')=='local_gallery':
            # A gallery-use hint does not change the attached pixels or the
            # selected view. Extent, explicit conflicts and cited evidence do.
            record['observation'].pop('reference_purposes',None)
        elif not record['measurements']:
            record['observation']['reference_purposes'] = [p for p in observation.get('reference_purposes', [])
                                                          if p != 'measurement']
    return record


def dependencies(draft, art, sources, product_claims=(), design_references=(), main_policy=''):
    family = str(draft.get('role') or '').split('_',1)[0]
    used = consumed_source_ids(draft, sources)
    direction = draft.get('image_direction') or {}
    try:
        shared = role_art_direction(art, direction, family, main_policy=main_policy)
    except (KeyError, TypeError, ValueError):
        shared = art  # Incomplete draft identity; never an execution approval.
    copy_ids = _copy_ids(draft)
    from .product_family import physical_fact_field
    membership_ids = {e.get('fact_id') for source in sources if source['source_id'] in used
        for obj in source.get('observation', {}).get('objects', []) for e in obj.get('membership_evidence', [])}
    from .measurement_sources import claim_scope
    scoped_claims=claim_scope(product_claims,[draft.get('role','')],selected_ids=direction.get('measurement_ids',[]) if isinstance(direction,dict) else [])
    constraints = [row for row in scoped_claims if physical_fact_field(row.get('field_path', ''))
        or row.get('field_path') == 'product.title' or row.get('evidence_id') in copy_ids
        or row.get('field_path') in membership_ids]
    transfers = direction.get('design_transfer', []) if isinstance(direction, dict) else []
    chosen = {r.get('reference_id') for r in transfers if isinstance(r, dict)}
    return {'sources': [source_dependency(s,brief=draft,sources=sources) for s in sources if s['source_id'] in used],
        'missing_sources': sorted(used-{s['source_id'] for s in sources}), 'facts': constraints,
        'shared_design': shared, 'main_policy': main_policy,
        'design_references': [{k:v for k,v in r.items() if k not in {'path','local_path'}}
                              for r in design_references or [] if r['source_id'] in chosen]}


def content_key(draft, art, sources, product_claims=(), design_references=(), main_policy=''):
    from .visual_design_kit_compiler import canonical_draft,project_edit_brief
    canonical = canonical_draft(draft)
    # Diagnostic prose is not a permission, a product fact or a renderable string.
    if isinstance(canonical.get('evidence_assessment'), dict):canonical['evidence_assessment'].pop('reason',None)
    try:
        canonical=project_edit_brief(canonical,sources,product_claims)
        closure=dependencies(canonical,art,sources,product_claims,design_references,main_policy)
    except (KeyError,TypeError,ValueError,AttributeError):
        # An invalid draft still needs an identity for an atomic repair. This is
        # never an approval; full contract validation remains mandatory.
        closure={'unvalidated':True,'art':art,'sources':[source_dependency(s) for s in sources],
            'facts':list(product_claims),'references':list(design_references or []),'main_policy':main_policy}
    return input_revision_id({'policy': CONTENT_POLICY, 'draft': canonical,'dependencies':closure})


def repair_key(draft,art,sources,claims=(),refs=(),main_policy=''):
    from .planning_contract import WIRE_VERSION
    return input_revision_id({'content':content_key(draft,art,sources,claims,refs,main_policy),
        'catalog':[source_dependency(s) for s in sources],'contract':WIRE_VERSION})


def journal_scope(job, child):
    from .run_scope import read_run_scope
    scope = read_run_scope(job)
    if child not in scope['selected_children']:raise ValueError('Planning child is outside RunScope')
    from .job import load_job
    config=load_job(job)
    owner={key:config[key] for key in ('created_at','seed_asin','category_id','marketplace')}
    return input_revision_id({'job':owner, 'child':child, 'sources':scope['selected_sources'][child]})
