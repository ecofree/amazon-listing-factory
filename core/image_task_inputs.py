from __future__ import annotations

import re
from typing import Any

from .status import input_revision_id
from .product_family import effective_product_facts, fact_resolutions


def visual_product_color(child: dict[str, Any]) -> str:
    """Return a visual-only color without mutating commerce variation facts.

    Apify variation labels often combine color with size or configuration (for
    example, ``Grey Full Over Full with Trundle``).  Templates and Copy must
    keep that original variation value; image planning only needs the clean
    color from structured specs, with the normalized color used only when it
    is already a standalone value.
    """
    normalized = child.get("normalized_facts") if isinstance(child.get("normalized_facts"), dict) else {}
    specs = child.get("specs") if isinstance(child.get("specs"), dict) else {}
    spec_color = next(
        (str(value).strip() for key, value in specs.items()
         if str(key).casefold() in {"color", "colour", "color_name"} and str(value or "").strip()),
        "",
    )
    # This projection is intentionally limited to structured product facts.
    # Image planning must never infer the product colour from bedding, props,
    # walls, or other staging visible in a reference image.
    candidates = [spec_color, str(normalized.get("color") or "").strip(), str(child.get("color") or "").strip()]
    if 'color' in fact_resolutions(child):
        candidates = [str(effective_product_facts(child).get('color') or '')]
    polluted = re.compile(
        r"\b(?:with|without|over|under|full|twin|queen|king|trundle|bed|frame|cabinet|drawer|door|pack|set|count|size)\b",
        re.IGNORECASE,
    )
    for value in candidates:
        if value and not polluted.search(value):
            return value[:100]
    return ""


def _appearance_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from .image_reference_context import has_visible_product_evidence
    appearances = []
    for source in sources:
        if source.get('role') == 'excluded_wrong_variant' or source.get('role')=='size' and source.get('measurements'):
            continue
        observation = source.get('observation', source.get('visual_evidence')) or {}
        if (has_visible_product_evidence(observation) and observation.get('product_extent') in {'whole_view','unassessed'}
                and 'appearance' in observation.get('reference_purposes', [])):
            appearances.append(source)
    def rank(row):
        obs = row.get('observation') or row.get('visual_evidence') or {}
        # Framing only ranks alternatives. A weak hint cannot drop a gallery slot.
        return (row.get('role') != 'main', obs.get('framing') in {'close','separate'},
                row.get('role') in {'func','size'}, obs.get('product_extent')!='whole_view',
                int(row.get('source_index') or 0))
    return sorted(appearances, key=rank)


def _gallery_role(source):
    observation = source.get('observation') or source.get('visual_evidence') or {}
    if source.get('role') == 'review_required' and 'scene' in observation.get('reference_purposes', ()):
        return 'scene'
    return source.get('role')


def _role_sources(sources: list[dict[str, Any]], family: str) -> list[dict[str, Any]]:
    from .final_source_intents import STORAGE_REPLACEMENT_INTENT, diagram_feature_caption
    if family == 'main':
        # A provisional mixed-use photograph needs a whole-product selection before binding.
        return [s for s in _appearance_sources(sources) if s['role'] not in {'func','size'}
                or (s.get('observation') or s.get('visual_evidence') or {}).get('product_extent')=='whole_view']
    if family == 'size':
        from .measurement_sources import whole_size_source, size_edit_source
        return sorted((row for row in sources if size_edit_source(row)), key=lambda row: (
            not whole_size_source(row), not bool(row.get('measurements')), row.get('role')!='size',
            not bool((row.get('signals') or {}).get('capped_rulers'))))
    matches = [row for row in sources if _gallery_role(row) == family]
    if family=='func' and not matches:
        matches=[row for row in sources if row.get('role') in {'size','scene','main'}
                 and any(diagram_feature_caption(c['text']) for c in row.get('claims',[]))]
    if family == 'func' and (not matches or any(row.get('role')=='excluded_wrong_variant' and
            row.get('shopping_intent')==STORAGE_REPLACEMENT_INTENT for row in sources)):
        # A visible product photograph can illustrate a feature even without OCR.
        photos=[row for row in _appearance_sources(sources) if row.get('role')=='scene']
        return photos[:1] + matches if matches else photos
    if not matches and family=='scene':
        return _role_sources(sources,'main')[:1]
    return matches


def _source_gallery(sources,previous=None):
    from .image_reference_context import has_visible_product_evidence
    prior=(previous or {}).get('output_inventory',[])
    non_main={s['source_id'] for s in prior if s['role'].split('_',1)[0]!='main'}
    retained={s['source_id']:(s.get('source_sha256'),s.get('input_revision_id')) for s in (previous or {}).get('source_references',[]) if s.get('role')=='reference_only'}
    for slot in prior:retained.pop(slot['source_id'],None)
    result={}
    for source in sources:
        observation=source.get('observation',source.get('visual_evidence')) or {}
        if source.get('role')=='excluded_wrong_variant' or not has_visible_product_evidence(observation):continue
        key,role=source['source_id'],_gallery_role(source)
        pixels=source.get('signals') or {}
        if (role=='reference_only' and key not in non_main and pixels.get('white_background')
            and retained.get(key)!=(source.get('source_sha256'),source.get('input_revision_id'))
                and (observation.get('product_extent')=='whole_view' or pixels.get('complete_view_candidate'))
                and not observation.get('review_fingerprint') and not source.get('claims') and 'appearance' in observation.get('reference_purposes',[])):
            role='main'
        result[key]=(role,source.get('source_sha256') or key)
    return result


def _misclassified_gallery_roles(slots, sources, statement_sources=None):
    """Identify stale allocation while retaining independent secondary purposes."""
    from .final_source_intents import diagram_feature_caption
    catalog = {s['source_id']: s for s in sources}
    from .measurement_sources import size_edit_source
    stale = set()
    for slot in slots:
        source=catalog.get(slot['source_id'])
        if not source:
            if slot['source_id']:stale.add(slot['role'])
            continue
        role = slot['role'].split('_', 1)[0]
        current = _gallery_role(source)
        if current == role or current not in {'main','scene','size','func','reference_only','excluded_wrong_variant'}:
            continue
        obs = source.get('observation') or source.get('visual_evidence') or {}
        purposes = obs.get('reference_purposes', [])
        if current != 'excluded_wrong_variant':
            if role in {'main','scene'} and _appearance_sources([source]):
                continue
            if role == 'func':
                claims=source.get('claims') or []
                if current=='size':
                    if any(diagram_feature_caption(c.get('text','')) for c in claims) or (obs.get('product_features') and 'demonstration' in purposes):
                        continue
                elif claims or 'feature' in purposes or 'demonstration' in purposes or obs.get('product_features'):
                    continue
            if role == 'size' and ((statement_sources or {}).get(slot['role']) == slot['source_id'] or
                    size_edit_source(source)):
                continue
        stale.add(slot['role'])
    return stale


def _superseded_gallery_roles(job, previous, slots, sources, statement_sources=None):
    """Replace obsolete assignments only after their outstanding requests settle."""
    roles = _misclassified_gallery_roles(slots, sources, statement_sources)
    primary=next((s['source_id'] for s in slots if s['role']=='size'),None)
    if (primary and not (statement_sources or {}).get('size')
            and any(s['source_id']==primary and s.get('role')=='size' for s in sources)):
        from .measurement_sources import whole_size_source
        # Allocate a newly discovered outline ahead of fit-only evidence. A
        # gallery already showing both is complete, regardless of slot order.
        # A shared demonstration keeps its independent size use and identity.
        assigned={s['source_id'] for s in slots if s['role'].split('_')[0]=='size'}
        gallery=_source_gallery(sources)
        whole={s['source_id'] for s in sources if s['source_id'] in gallery and whole_size_source(s)}
        if whole and not whole.intersection(assigned):
            roles.add('size')
    return unissued_gallery_roles(job,previous['child'],roles) if job and roles else roles


def unissued_gallery_roles(job, child, roles):
    # Both inventory changes and delayed reads must respect the same issued binding.
    from pathlib import Path
    from .image_response import RESPONSE_SCHEMA, image_receipt_status
    from .io import read_json
    from .planning_journal import PlanningJournal, journal_path
    from .release_manifest import RELEASE_ARTIFACT
    from .status import logical_task_id
    job = Path(job)
    path = journal_path(job, child)
    if not path.is_file():
        return set()  # The disposition of paid work cannot be verified.
    state = read_json(path)
    roles = {r for r in roles if not PlanningJournal.pending_request_ids(state, [r])}
    release=job/'reports'/RELEASE_ARTIFACT
    if release.is_file():
        roles.difference_update(s['role'] for s in read_json(release)['rows'] if s['child']==child and
            (s.get('candidate_sha256') or s.get('final_decision')=='approved' or s.get('request_outcome')=='unknown'))
    owners = {logical_task_id('generate',child=child,role=r):r for r in roles}
    if owners:
        for path in (job/'reports/image_responses').glob('*/*.json'):
            try:
                receipt = read_json(path)
            except (ValueError, OSError):
                continue
            role = owners.get((receipt.get('request_audit') or {}).get('logical_task_id'))
            if role and (receipt.get('schema') != RESPONSE_SCHEMA or receipt.get('binding') != path.parent.name
                         or not isinstance(receipt.get('status'),str) or image_receipt_status(receipt) not in
                         {'known_failure','superseded'}):
                roles.discard(role)
    return roles


def initial_output_inventory(sources: list[dict[str, Any]], *, previous: dict[str, Any] | None = None,
                             statement_sources=None, requested_counts=None, requested_roles=(), job=None) -> list[dict[str, str]]:
    """Keep allocated identities, restoring outputs for current source purposes."""
    ordered = sorted(({**row, 'source_id': row.get('source_id') or f"source_{int(row['source_index']):02d}"} for row in sources),
                     key=lambda row: int(row.get('source_index') or 0))
    gallery = _source_gallery(ordered,previous)
    prior = (previous or {}).get('output_inventory', [])
    corrected = _superseded_gallery_roles(job,previous,prior,ordered,statement_sources) if previous else set()
    def required(role):
        family, _, number = role.partition('_')
        return int(number or 1) <= (requested_counts or {}).get(family, 1)
    superseded = {role for role in corrected if not required(role)}
    vacant={slot['role'] for slot in prior if not slot['source_id']}
    locked=vacant-unissued_gallery_roles(job,previous['child'],vacant) if job and vacant else set()
    if requested_roles:
        all_slots = initial_output_inventory(ordered, statement_sources=statement_sources, requested_counts=requested_counts)
        named = {slot['role']: slot for slot in all_slots}
        named.update({slot['role']: slot for slot in prior if slot['role'] in locked or slot['source_id'] and slot['role'] not in corrected})
        # A numbered slot cannot migrate to a sibling photograph after a
        # reclassification. Move only the reassigned source to its new purpose.
        allocated = {slot['role'] for slot in prior}
        moved = {slot['source_id'] for slot in prior if slot['role'] in corrected}
        bound={s['source_id'] for s in prior if s['source_id']}
        for old in (previous or {}).get('source_references',[]):
            current=gallery.get(old['source_id'])
            if current and current[1]==old.get('source_sha256') and current[0]!=_gallery_role(old):
                bound.add(old['source_id'])
        for role, slot in named.items():
            family=role.split('_',1)[0]
            source_id=slot['source_id']
            if source_id in moved or (source_id in bound and gallery.get(source_id,('',))[0]==family
                    and not any(s['role'].split('_',1)[0]==family and s['source_id']==source_id for s in prior)):
                allocated.add(role)
        return [dict(named.get(role, {'role': role, 'source_id': ''})) for role in requested_roles
                if role not in superseded and (not prior or role in allocated or required(role))]
    if previous is not None:
        inventory = [{**row, 'source_id':''} if row['role'] in corrected else dict(row)
                     for row in prior if row['role'] not in superseded]
        for slot in inventory:
            if slot['source_id'] or slot['role'] in locked:continue
            family = slot['role'].split('_', 1)[0]
            used = {gallery[s['source_id']][1] for s in inventory
                    if s['role'].split('_', 1)[0] == family and s['source_id'] in gallery}
            matches=[s for s in _role_sources(ordered,family) if s['source_id'] in gallery]
            source=next((s for s in matches if gallery[s['source_id']][1] not in used),None)
            if source is None and required(slot['role']):
                # Optional views can share a qualified original with the required view after reclassification.
                source=next(iter(matches),None)
            if source is None and family == 'scene' and slot['role'] in corrected:
                source = next((s for s in _appearance_sources(ordered) if s['source_id'] in gallery and
                               gallery[s['source_id']][1] not in used), None)
            if source:
                slot['source_id'] = source['source_id']
    else:
        inventory = []
        for family in ('main', 'scene', 'func', 'size'):
            matches = _role_sources(ordered, family)
            if family == 'main' and not any(row.get('role')=='main' for row in matches):
                # Give the hero its own gallery photograph before borrowing a scene.
                # A registered lifestyle main is already first in the appearance list.
                matches.sort(key=lambda row: gallery.get(row['source_id'],('',))[0]!='main')
            if family != 'main':
                distinct = {}
                for row in matches:
                    identity = gallery.get(row['source_id'])
                    if identity:
                        distinct.setdefault(identity, row)
                matches = list(distinct.values())
            count = (requested_counts or {}).get(family, 1)
            for index in range(count):
                role = family if index == 0 else f'{family}_{index + 1:02d}'
                source_id = matches[index]['source_id'] if index < len(matches) else ''
                inventory.append({'role': role, 'source_id': source_id})
    for slot in inventory:
        selected = (statement_sources or {}).get(slot['role'])
        if not slot['source_id'] and selected and slot['role'] not in locked:
            if selected not in gallery:
                raise ValueError('Statement coverage lacks a usable child source')
            slot['source_id'] = selected
    occupied={s['role'] for s in (previous or {}).get('output_inventory',inventory)}
    for family in ('main', 'scene', 'func', 'size'):
        slots = [slot for slot in inventory if slot['role'].split('_', 1)[0] == family]
        used = {gallery[s['source_id']][1] for s in slots if s['source_id'] in gallery}
        count = len(slots)
        for source_id, entry in gallery.items():
            if entry[0] == family and entry[1] not in used:
                count += 1
                while f'{family}_{count:02d}' in occupied:count+=1
                inventory.append({'role': f'{family}_{count:02d}', 'source_id': source_id})
                used.add(entry[1])
    return inventory


def task_specs(child: dict[str, Any], sources: list[dict[str, Any]], *, inventory: list[dict[str, str]], subject_id: str,
               include_optional: bool = False, required_counts=None) -> list[dict[str, Any]]:
    """Resolve frozen output slots against current evidence, never renumber them."""
    if (not isinstance(inventory, list) or not inventory
            or any(not isinstance(row, dict) or set(row) != {'role', 'source_id'}
                   or not isinstance(row['source_id'], str)
                   or not re.fullmatch(r'(main|scene|func|size)(?:_\d{2,})?', str(row['role'])) for row in inventory)
            or len({row['role'] for row in inventory}) != len(inventory)):
        raise ValueError('Current child needs its frozen output inventory')
    catalog = {row.get('source_id') or f"source_{int(row['source_index']):02d}": row for row in sources
               if row.get('role')!='excluded_wrong_variant' and (not child.get('asin') or row.get('child') in (None, child['asin']))}
    # Reuse the approved child photograph even when only a function slot was requested.
    primary = catalog.get(subject_id)
    specs = []
    for slot in inventory:
        role = slot['role']
        family=role.partition('_')[0]
        if not include_optional and sum(r['role'].partition('_')[0]==family for r in specs)>=(required_counts or {}).get(family,1):
            continue
        source = catalog.get(slot['source_id'])
        reason = ''
        if not source:
            reason = ('Size has no bound original measurement or declared same-child field. '
                      'Use an eligible original or configure-measurement-source for this child and slot.'
                      if not slot['source_id'] and role.split('_', 1)[0] == 'size'
                      else 'Output evidence anchor is unresolved')
        specs.append({'role': role, 'source': source, 'reason': reason})
        if family=='func' and primary:
            specs[-1]['subject_source']=primary
    for spec in specs:
        family = spec['role'].split('_', 1)[0]
        peers = [row for row in specs if row['role'].split('_', 1)[0] == family]
        spec.update(instance_index=peers.index(spec) + 1, instance_count=len(peers), evidence_pending=spec['source'] is None)
    return specs



def local_purpose(source,family):
    """OCR is evidence about the photograph, never a copy contract."""
    obs=source['observation']
    result={'extent':obs['product_extent']}
    if family=='scene' and obs.get('framing') in {'close','separate','open_structure'}:
        result['framing']=obs['framing']
    if family!='func':return result
    lines=[str(t).strip() for t in source.get('trusted_text') or [] if t]
    if not lines:
        lines=[c['text'] for c in source.get('claims',[]) if c.get('source_sha256')==source['source_sha256']]
    # Numbered photos can identify a sequence, but a duplicated caption cannot
    # identify what happens in each view. Keep independent feature evidence.
    originals={line.casefold():line for line in lines}
    readings=(source.get('ocr_evidence') or {}).get('lines') or []
    numbered={n.strip() for n,t in zip(readings,readings[1:])
              if n.strip().isdigit() and not t.strip().isdigit() and t.strip().casefold() in originals}
    result['cues']=[line for key,line in originals.items()
                    if not any(key!=other and key in other for other in originals)]
    # Each entry describes one visible feature. Its conditions travel with it.
    result['features']=[' / '.join(feature['physical_facts']) for feature in obs.get('product_features',[])]
    if len(numbered)>1 or re.search(
            r'\b(?:assembly|guide|steps?|how to|instructions?)\b',' '.join(lines+result['features']),re.I):
        result['setup']=True
    return result


def visual_identity(child, product_type):
    # The same short, verified identity guides the shared look and the edit.
    facts={'product':product_type.replace('_',' ')}
    color=visual_product_color(child)
    if color and not color.lower().endswith(' '+facts['product'].split()[-1].lower()):facts['finish']=color
    return facts


def task_facts(child, *, product_type, family, purpose, metadata):
    """Only this variant's identity and evidence relevant to this view reach the image model."""
    asin=child['asin']
    facts=visual_identity(child,product_type)
    brand=str(metadata.get('brand') or '').strip()
    if brand and brand.casefold()!='generic':facts['target brand']=brand
    for field in ('number_of_doors','number_of_drawers'):
        value=(child.get('specs') or {}).get(field)
        if value and str(value).isdigit():facts[field.replace('_',' ')]=value
    if family=='main' or purpose.get('split_subject'):
        count=fact_resolutions(child).get('sold_unit_count',{}).get('value')
        if count:facts['sold_unit_count']=count
    variant=child.get('variation_values') or {}
    for key,value in variant.items():
        if re.search(r'\b(left|right)[- ]?(hinge|hand|opening)\b',str(value),re.I):
            facts['configuration']=re.search(r'\b(?:left|right)[- ]?(?:hinge|hand|opening)\b',str(value),re.I).group()
    size=effective_product_facts(child).get('size')
    if size and family in {'main','size'}:facts['variant']=size
    if family=='size':
        decision=metadata.get('image_size_decisions',{}).get(asin)
        if decision:facts['measurement scope']=decision
    materials=metadata.get('confirmed_materials',{}).get(asin,{}).get('parts',{})
    cues=' '.join(purpose.get('cues',[])+purpose.get('features',[])).casefold()
    if materials and any(str(t).casefold() in cues for t in (*materials,*materials.values())):
        facts['confirmed materials by part']=materials
    return facts


EXECUTION_PROFILES = frozenset({
    "reference_edit_soft_lock",
    "source_size_visual_restyle",
    "statement_size_visual_restyle",
    "reference_infographic_design",
})


def execution_profile(family: str, measurement: dict[str, Any]) -> str:
    if family == "size":
        if measurement.get('mode')=='product_statement':return 'statement_size_visual_restyle'
        if measurement.get('mode')!='source_image':raise ValueError('size execution requires an explicit measurement source')
        return 'source_size_visual_restyle'
    return "reference_infographic_design" if family == "func" else "reference_edit_soft_lock"


def release_candidate_fingerprint(task: dict[str, Any], candidate: dict[str, Any]) -> str:
    return input_revision_id({
        "schema": task.get("schema_version"), "task_fingerprint": task.get("task_fingerprint"),
        "candidate_sha256": candidate.get("candidate_sha256"), "candidate_path": str(candidate.get("candidate_path") or ""),
        "provider_physical": str(candidate.get("provider_physical") or ""),
        "request_prompt_fingerprint": str(candidate.get("request_prompt_fingerprint") or ""),
    })
