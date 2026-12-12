from __future__ import annotations

import re
from typing import Any

from .status import input_revision_id
from .product_family import effective_product_facts, fact_resolutions
from .text_evidence import clean_evidence_text, has_bad_encoding


def role_art_direction(art: dict[str, Any], direction: dict[str, Any], role: str, *, main_policy: str = '', image_policy=None) -> dict[str, Any]:
    """Project shared design within the role's existing environment contract."""
    result = {key: art[key] for key in ('audience_and_market', 'photography_direction')}
    white_main = role.split('_', 1)[0] == 'main' and main_policy == 'white_background'
    if white_main or direction['environment_mode'] == 'graphic_canvas':
        result['photography_direction'] = {'lighting': 'source', 'exposure': 'source'}
    selected = set(direction['presentation']['components'])
    if image_policy is not None:
        from .required_role_policy import authorized_staging_targets
        allowed=authorized_staging_targets(image_policy, role=role, environment_mode=direction['environment_mode'])
        if selected - allowed.keys():
            raise ValueError('Palette contains targets outside this role/environment policy: ' + ', '.join(sorted(selected-allowed.keys())))
        if any(not isinstance(color,str) or not re.fullmatch(r'#[0-9A-Fa-f]{6}',color)
               for parts in art['palette_direction'].values() for color in parts.values()):
            raise ValueError('Palette swatches require strict #RRGGBB colors')
    result['palette_direction'] = {
        group: chosen for group, parts in art['palette_direction'].items()
        if (chosen := {part: value for part, value in parts.items()
                       if f'{group}.{part}' in selected})}
    if role.split('_', 1)[0] in {'func', 'size'}:
        result.update({key: art[key] for key in ('typography_direction', 'graphic_direction')})
    return result

def display_quantity_issues(direction: dict[str, Any], selected_count: int, product_type: str, *, product_title: str = '') -> dict[str, str]:
    """Check explicit primary-count claims, not actions, aesthetics or free-text meaning."""
    presentation = direction.get('presentation') or {}
    if presentation.get('scope') != 'whole_product' or not selected_count or not product_type:
        return {}
    from products.generic_extractors import product_pack_counts
    issues = {}
    for path, value in (('visual_goal', direction.get('visual_goal')), ('presentation/state', presentation.get('state'))):
        counts = product_pack_counts(value, title=product_title or product_type.replace('_', ' '), display=True)
        if counts - {selected_count}:
            issues[path] = f'Explicit primary product count {sorted(counts)} contradicts {selected_count} selected instances; correct this field in the same plan'
    return issues


def build_renderable_text_contract(family: str, measurement: dict[str, Any], *, display_copy: dict[str, Any]) -> dict[str, Any]:
    """Return the only strings an image provider may render as pixels."""
    if family in {"main", "scene"}:
        return {"mode": "none", "strings": []}
    from .measurement_sources import MEASUREMENT_MODES
    if family == 'size' and measurement.get('mode') not in MEASUREMENT_MODES:
        raise ValueError('size renderable text requires an explicit measurement source')
    if family in {'func','size'}:
        contract=authored_text_contract(display_copy)
        if family=='size':
            original = measurement.get('source_annotations') or {}
            literals = [g['render_text'] for g in measurement.get('measurement_groups',[]) if g.get('evidence_type')=='printed_on_original']
            if not measurement.get('optional_source_marks'):
                literals.extend(mark['text'] for mark in original.get('printed_weights',[]))
            for literal in literals:
                if literal.casefold() not in {s.casefold() for s in contract['strings']}:
                    contract['strings'].append(literal)
        if measurement.get('mode')=='product_statement':
            present = {text.casefold() for text in contract['strings']}
            for text in measurement['render_text']:
                if text.casefold() not in present:
                    contract['strings'].append(text)
                    present.add(text.casefold())
        return contract
    raise ValueError("Unknown image role")


def build_display_copy_contract(
    sources: list[dict[str, Any]],
    image_brief: dict[str, Any],
    *,
    product_claims: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify and copy the one immutable DisplayCopyContract chosen upstream."""
    from .visual_design_kit_compiler import _available_claims, _copy_binding
    claims = _available_claims(sources, product_claims)
    selected = image_brief.get("display_copy_contract")
    if (
        not isinstance(selected, dict)
        or set(selected) != {"mode", "title", "labels", "bindings"}
        or selected.get("mode") != "source_claims"
        or not isinstance(selected.get("labels"), list)
        or not isinstance(selected.get("bindings"), list)
    ):
        raise ValueError("immutable DisplayCopyContract is missing")
    title = str(selected.get("title") or "")
    labels = [str(value or "") for value in selected.get("labels") or []]
    strings = ([title] if title else []) + labels
    bindings = selected["bindings"]
    if (
        any(not value.strip() for value in strings)
        or sum(len(value) for value in strings) > 1200
        or len(strings) != len(bindings)
        or len({copy_occurrence(row) for row in bindings if isinstance(row,dict)}) != len(bindings)
        or any(_copy_binding(row, claims)['text'] != strings[index] for index, row in enumerate(bindings))
    ):
        raise ValueError("immutable DisplayCopyContract or its evidence binding changed")
    return {
        "mode": "source_claims", "title": title, "labels": labels,
        "bindings": [
            _copy_binding(row, claims)
            for row in bindings
        ],
    }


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


def visual_variation_values(child: dict[str, Any]) -> dict[str, Any]:
    """Project variation values for image prompts without changing source facts."""
    normalized = child.get("normalized_facts") if isinstance(child.get("normalized_facts"), dict) else {}
    raw = normalized.get("variation") if isinstance(normalized.get("variation"), dict) else child.get("variation_values")
    values = dict(raw) if isinstance(raw, dict) else {}
    resolutions = fact_resolutions(child)
    from .product_family import fact_key
    for key in list(values):
        if fact_key(key) in {'size', 'dimensions', 'physical_dimensions', 'product_dimensions', 'length', 'width', 'height', 'item_depth'}:
            values.pop(key)
            continue
        decision = resolutions.get(fact_key(key))
        if decision:
            values.pop(key)
            if decision['status'] == 'confirmed':
                values[key] = decision.get('value')
    size = effective_product_facts(child).get('size')
    if size:
        values['size'] = size
    color = visual_product_color(child)
    if color:
        for key in list(values):
            if str(key).casefold() in {"color", "colour", "color_name"}:
                values[key] = color
    return values


def copy_occurrence(binding):
    import json
    if not isinstance(binding,dict):
        return None
    ids = binding.get('evidence_ids')
    return (str(binding.get('text','')).strip().casefold(),
            json.dumps(binding.get('target'), sort_keys=True), tuple(sorted(map(str,ids))) if isinstance(ids,list) else ())


def authored_text_contract(story: dict[str, Any]) -> dict[str, Any]:
    """Project buyer-facing strings from one immutable DisplayCopyContract."""
    if not isinstance(story, dict) or story.get("mode") != "source_claims":
        raise ValueError("display copy contract is not ready")
    title = str(story.get("title") or "").strip()
    labels = [str(value or "").strip() for value in story.get("labels") or [] if str(value or "").strip()]
    strings = ([title] if title else []) + labels
    from .image_reference_context import valid_copy_target
    bindings = story.get('bindings')
    if (not isinstance(bindings, list) or len(bindings) != len(strings)
            or any(not isinstance(row, dict) or set(row) != {'text', 'evidence_ids', 'target'}
                   or row['text'] != text or not isinstance(row['evidence_ids'], list) or not row['evidence_ids']
                   or not valid_copy_target(row['target']) for text, row in zip(strings, bindings))
            or len({copy_occurrence(row) for row in bindings}) != len(bindings)):
        raise ValueError('DisplayCopyContract must retain its exact copy-to-feature bindings')
    return {
        "mode": "exact",
        "strings": strings,
    }


def task_renderable_text(task: dict[str, Any]) -> list[str]:
    contract = task.get("renderable_text_contract") if isinstance(task.get("renderable_text_contract"), dict) else {}
    return list(contract.get("strings") or [])


def _appearance_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from .image_reference_context import has_visible_product_evidence
    appearances = []
    for source in sources:
        if source.get('role') == 'excluded_wrong_variant':
            continue
        observation = source.get('observation', source.get('visual_evidence')) or {}
        if (has_visible_product_evidence(observation) and observation.get('product_extent') in {'whole_view','unassessed'}
                and 'appearance' in observation.get('reference_purposes', [])):
            appearances.append(source)
    return sorted(appearances, key=lambda row: (row.get('role') != 'main', int(row.get('source_index') or 0)))


def _gallery_role(source):
    observation = source.get('observation') or source.get('visual_evidence') or {}
    if source.get('role') == 'review_required' and 'scene' in observation.get('reference_purposes', ()):
        return 'scene'
    return source.get('role')


def _role_sources(sources: list[dict[str, Any]], family: str) -> list[dict[str, Any]]:
    from .final_source_intents import STORAGE_REPLACEMENT_INTENT, diagram_feature_caption
    if family == 'main':
        return _appearance_sources(sources)
    if family == 'size':
        from .measurement_sources import whole_size_source, size_edit_source
        return sorted((row for row in sources if size_edit_source(row)), key=lambda row: (
            not whole_size_source(row), row.get('role')!='size', not bool((row.get('signals') or {}).get('capped_rulers')),
            not bool((row.get('signals') or {}).get('capped_rulers') and (row.get('signals') or {}).get('white_background'))))
    matches = [row for row in sources if _gallery_role(row) == family]
    if family=='func' and not matches:
        matches=[row for row in sources if row.get('role')=='size'
                 and any(diagram_feature_caption(c['text']) for c in row.get('claims',[]))]
    if family == 'func' and (not matches or any(row.get('role')=='excluded_wrong_variant' and
            row.get('shopping_intent')==STORAGE_REPLACEMENT_INTENT for row in sources)):
        # A provisional planning anchor keeps the slot open. The planner must
        # identify the actual visible use and can select a different gallery photo.
        photos=[row for row in _appearance_sources(sources) if row.get('role')=='scene']
        return photos[:1] + matches if matches else photos
    return matches or (_appearance_sources(sources)[:1] if family == 'scene' else [])


def _source_gallery(sources,previous=None):
    from .image_reference_context import has_visible_product_evidence
    prior=(previous or {}).get('output_inventory',[])
    non_main={s['source_id'] for s in prior if s['role'].split('_',1)[0]!='main'}
    retained={s['source_id'] for s in (previous or {}).get('source_references',[]) if s.get('role')=='reference_only'}
    retained.difference_update(s['source_id'] for s in prior)
    result={}
    for source in sources:
        observation=source.get('observation',source.get('visual_evidence')) or {}
        if source.get('role')=='excluded_wrong_variant' or not has_visible_product_evidence(observation):continue
        key,role=source['source_id'],_gallery_role(source)
        pixels=source.get('signals') or {}
        if (role=='reference_only' and key not in (retained|non_main) and pixels.get('white_background')
                and (observation.get('product_extent')=='whole_view' or pixels.get('complete_view_candidate'))
                and not observation.get('review_fingerprint') and not source.get('claims') and 'appearance' in observation.get('reference_purposes',[])):
            role='main'
        result[key]=(role,source.get('source_sha256') or key)
    return result


def _misclassified_gallery_roles(slots, sources, statement_sources=None, *, briefs=()):
    """Identify stale allocation while retaining independent secondary purposes."""
    from .final_source_intents import diagram_feature_caption
    from .image_reference_context import planned_edit_source
    catalog = {s['source_id']: s for s in sources}
    from .measurement_sources import size_edit_source
    plans={b['role']:b for b in briefs}
    stale = set()
    for slot in slots:
        brief = plans.get(slot['role'],slot)
        selected = planned_edit_source(brief, sources)
        source = catalog.get(selected or slot['source_id'])
        if not source:
            continue
        role = slot['role'].split('_', 1)[0]
        current = _gallery_role(source)
        if current == role or current not in {'main','scene','size','func','reference_only','excluded_wrong_variant'}:
            continue
        obs = source.get('observation') or source.get('visual_evidence') or {}
        purposes = obs.get('reference_purposes', [])
        if current != 'excluded_wrong_variant':
            if role == 'scene' and current in {'main','reference_only'} and 'appearance' in purposes:
                continue
            if role == 'main' and 'appearance' in purposes:
                continue
            if role == 'func':
                claims=source.get('claims') or []
                if current=='size':
                    if any(diagram_feature_caption(c.get('text','')) for c in claims) or (obs.get('product_features') and 'demonstration' in purposes):
                        continue
                elif (claims or 'feature' in purposes or 'demonstration' in purposes or obs.get('product_features')):
                    continue
                elif selected:
                    # A fresh visual selection can establish a wordless demonstration.
                    # An old selection alone cannot override a corrected gallery purpose.
                    anchor=catalog.get(slot['source_id'],{})
                    revision=brief.get('source_intent_revision_id')
                    if (not revision or revision==anchor.get('input_revision_id') or
                            _gallery_role(anchor)=='func'):
                        continue
            if role == 'size' and ((statement_sources or {}).get(slot['role']) == slot['source_id'] or
                    size_edit_source(source) or selected==source['source_id']):
                # A measured detail can keep its existing slot. Release counts only whole-product diagrams.
                continue
        stale.add(slot['role'])
    return stale


def _superseded_gallery_roles(job, previous, slots, sources, statement_sources=None):
    """Replace obsolete assignments only after their outstanding requests settle."""
    from pathlib import Path
    from .image_response import RESPONSE_SCHEMA, image_receipt_status
    from .io import read_json
    from .planning_journal import PlanningJournal, journal_path
    from .status import logical_task_id
    roles = _misclassified_gallery_roles(slots, sources, statement_sources, briefs=previous.get('image_briefs',()))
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
    if not roles or not job:
        return roles
    job = Path(job)
    child = previous['child']
    path = journal_path(job, child)
    if not path.is_file():
        return set()  # The disposition of paid work cannot be verified.
    state = read_json(path)
    roles = {r for r in roles if not PlanningJournal.pending_request_ids(state, [r])}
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
                         {'finalized','known_failure','rejected_content','output_rejected','superseded'}):
                roles.discard(role)
    return roles


def output_inventory_extends(sealed, current, sources, *, superseded=(), rebound=()):
    """Verify immutable slots and locally allocated, source-backed gallery additions."""
    from collections import Counter
    counts=Counter(s['role'].split('_',1)[0] for s in sealed)
    sealed=[s for s in sealed if s['role'] not in superseded]
    if len(current) < len(sealed) or any(s['role'] in superseded for s in current):
        return False
    ids = {s['source_id'] for s in sources}
    for before, after in zip(sealed, current):
        if before != after and (before['role'] != after['role'] or
                before['source_id'] and before['role'] not in rebound or after['source_id'] and after['source_id'] not in ids):
            return False
    if len(current) == len(sealed):
        return True
    # The inventory records the allocation. Its source can acquire another
    # purpose through later OCR without revoking the other slots of this child.
    # Current role evidence is checked for each individual edit contract.
    hashes={s['source_id']:s['source_sha256'] for s in sources}
    used={(s['role'].split('_',1)[0],hashes[s['source_id']]) for s in current[:len(sealed)] if s['source_id'] in hashes}
    for slot in current[len(sealed):]:
        family=slot['role'].split('_',1)[0];sha=hashes.get(slot['source_id'])
        counts[family]+=1
        while f'{family}_{counts[family]:02d}' in superseded:counts[family]+=1
        if family=='main' and not any(s['source_id']==slot['source_id'] and s.get('role') in {'main','reference_only'}
                                      for s in _appearance_sources(sources)):return False
        if (family not in {'main','scene','size','func'} or not sha or (family,sha) in used
                or slot['role']!=f'{family}_{counts[family]:02d}'):
            return False
        used.add((family,sha))
    return True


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
    if requested_roles:
        all_slots = initial_output_inventory(ordered, statement_sources=statement_sources, requested_counts=requested_counts)
        named = {slot['role']: slot for slot in all_slots}
        named.update({slot['role']: slot for slot in prior if slot['source_id'] and slot['role'] not in corrected})
        # A numbered slot cannot migrate to a sibling photograph after a
        # reclassification. Move only the reassigned source to its new purpose.
        allocated = {slot['role'] for slot in prior}
        moved = {slot['source_id'] for slot in prior if slot['role'] in corrected}
        allocated.update(role for role, slot in named.items() if slot['source_id'] in moved)
        return [dict(named.get(role, {'role': role, 'source_id': ''})) for role in requested_roles
                if role not in superseded and (not prior or role in allocated or required(role))]
    if previous is not None:
        inventory = [{**row, 'source_id':''} if row['role'] in corrected else dict(row)
                     for row in prior if row['role'] not in superseded]
        for slot in inventory:
            if slot['source_id']:
                continue
            family = slot['role'].split('_', 1)[0]
            used = {s['source_id'] for s in inventory if s['role'].split('_', 1)[0] == family}
            matches=[s for s in _role_sources(ordered,family) if s['source_id'] in gallery]
            source=next((s for s in matches if s['source_id'] not in used),None)
            if source is None and required(slot['role']):
                # Optional views can share a qualified original with the required view after reclassification.
                source=next(iter(matches),None)
            if source is None and family == 'scene' and slot['role'] in corrected:
                source = next((s for s in _appearance_sources(ordered) if s['source_id'] not in used), None)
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
        if not slot['source_id'] and selected:
            if selected not in gallery:
                raise ValueError('Statement coverage lacks a usable child source')
            slot['source_id'] = selected
    occupied={s['role'] for s in (previous or {}).get('output_inventory',inventory)}
    history=None
    for family in ('main', 'scene', 'func', 'size'):
        slots = [slot for slot in inventory if slot['role'].split('_', 1)[0] == family]
        used = {gallery[slot['source_id']] for slot in slots if slot['source_id'] in gallery}
        count = len(slots)
        for source_id, entry in gallery.items():
            if entry[0] == family and entry not in used:
                if previous and job and history is None:
                    from .planning_journal import journal_path
                    from .planning_provenance import saved_plan_snapshots
                    history={}
                    for snapshot in saved_plan_snapshots(journal_path(job,previous['child']).parent):
                        for prior in snapshot['output_inventory']:history.setdefault(prior['role'],prior['source_id'])
                    occupied.update(history)
                restored=next((r for r,s in (history or {}).items() if s==source_id and r.split('_')[0]==family
                               and r not in superseded and all(slot['role']!=r for slot in inventory)),None)
                if restored:
                    order=list(history);index=order.index(restored)
                    position=next((i for i,s in enumerate(inventory) if s['role'] in order[index+1:]),len(inventory))
                    inventory.insert(position,{'role':restored,'source_id':source_id})
                    used.add(entry)
                    continue
                count += 1
                while f'{family}_{count:02d}' in occupied:count+=1
                inventory.append({'role': f'{family}_{count:02d}', 'source_id': source_id})
                used.add(entry)
    return inventory


def task_specs(child: dict[str, Any], sources: list[dict[str, Any]], *, inventory: list[dict[str, str]],
               include_optional: bool = False) -> list[dict[str, Any]]:
    """Resolve frozen output slots against current evidence, never renumber them."""
    if (not isinstance(inventory, list) or not inventory
            or any(not isinstance(row, dict) or set(row) != {'role', 'source_id'}
                   or not isinstance(row['source_id'], str)
                   or not re.fullmatch(r'(main|scene|func|size)(?:_\d{2,})?', str(row['role'])) for row in inventory)
            or len({row['role'] for row in inventory}) != len(inventory)):
        raise ValueError('Current child needs its frozen output inventory')
    catalog = {row.get('source_id') or f"source_{int(row['source_index']):02d}": row for row in sources
               if row.get('role')!='excluded_wrong_variant' and (not child.get('asin') or row.get('child') in (None, child['asin']))}
    specs = []
    for slot in inventory:
        role = slot['role']
        if not include_optional and role not in {'main', 'scene', 'func', 'size'}:
            continue
        source = catalog.get(slot['source_id'])
        reason = ''
        if not source:
            reason = ('Size has no bound original measurement or declared same-child field. '
                      'Use an eligible original or configure-measurement-source for this child and slot.'
                      if not slot['source_id'] and role.split('_', 1)[0] == 'size'
                      else 'Output evidence anchor is unresolved')
        specs.append({'role': role, 'source': source, 'reason': reason})
    for spec in specs:
        family = spec['role'].split('_', 1)[0]
        peers = [row for row in specs if row['role'].split('_', 1)[0] == family]
        spec.update(instance_index=peers.index(spec) + 1, instance_count=len(peers), evidence_pending=spec['source'] is None)
    return specs


def task_facts(child: dict[str, Any], *, product_type: str) -> dict[str, Any]:
    facts = effective_product_facts(child)
    return {
        "asin": str(child.get("asin") or ""),
        "product_type": str(product_type or ""),
        "color": visual_product_color(child),
        "size": str(facts.get("size") or "")[:120],
        "physical_dimensions": {key: facts[key] for key in ('length', 'width', 'height', 'item_depth',
            'length_unit', 'width_unit', 'height_unit', 'item_depth_unit') if key in facts},
        "variation": visual_variation_values(child),
        "sold_unit_count": fact_resolutions(child).get("sold_unit_count", {}).get("value"),
    }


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
