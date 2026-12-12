from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from .io import file_sha256, write_json
from .paths import resolve_job_owned_path
from .plugin import ProductPlugin


REFERENCE_KINDS = {"edit_base", "product_evidence", "measurement_evidence", "design_reference"}


def valid_copy_target(target):
    if target is None:
        return True
    if not isinstance(target,dict) or not isinstance(target.get('source_id'),str) or not target['source_id']:
        return False
    if set(target) == {'source_id','feature_id'}:
        return isinstance(target['feature_id'],str) and bool(target['feature_id'].strip())
    subject = target.get('subject')
    return (set(target) <= {'source_id','subject','box','mark'} and isinstance(subject,str)
            and 0 < len(subject.strip()) <= 160 and ('box' not in target or valid_source_box(target['box']))
            and ('mark' not in target or 'box' in target and target['mark'] in ('check','cross')))


def product_features(observation: dict[str, Any]) -> list[dict[str, Any]]:
    """Product evidence describes facts, not crop geometry or output panels."""
    if observation.get('product_extent') not in ('whole_view', 'detail', 'none', 'unassessed'):
        raise ValueError('Product evidence needs whole_view, detail or none extent')
    purposes = observation.get('reference_purposes')
    if (not isinstance(purposes, list) or any(not isinstance(p, str) or p not in
            {'appearance', 'feature', 'measurement', 'demonstration', 'scene'} for p in purposes)
            or len(purposes) != len(set(purposes))):
        raise ValueError('Invalid or duplicate source reference purpose')
    features = observation.get('product_features')
    if not isinstance(features, list):
        raise ValueError('Product evidence needs a feature list')
    seen = set()
    for feature in features:
        if (not isinstance(feature, dict) or set(feature) != {'feature_id', 'object_id', 'physical_facts'}
                or any(not isinstance(feature[k], str) or not feature[k].strip() for k in ('feature_id', 'object_id'))
                or feature['feature_id'] in seen or not isinstance(feature['physical_facts'], list)
                or not feature['physical_facts'] or any(not isinstance(f, str) or not f.strip() for f in feature['physical_facts'])):
            raise ValueError('Product feature needs unique identity, object and visible physical facts')
        seen.add(feature['feature_id'])
    if 'feature' in purposes and (not features or observation['product_extent'] == 'none'):
        raise ValueError('Feature references need visible functional evidence')
    return features


def source_usability(observation: dict[str, Any]) -> dict:
    """One readiness predicate for source settlement, attachment admission and plans."""
    if not isinstance(observation, dict) or observation.get('status') != 'success':
        return {'status':'needs_source','code':'observation_unresolved'}
    try:
        features = product_features(observation)
    except (ValueError, TypeError, KeyError):
        return {'status':'needs_source','code':'observation_contract_invalid'}
    if (observation.get('variant_identity') or {}).get('status') == 'contradiction':
        return {'status':'needs_source','code':'variant_conflict'}
    if observation['product_extent'] == 'none':
        return {'status':'not_product','code':'no_visible_product'}
    visible = any(isinstance(obj, dict) and obj.get('visibility') == 'visible'
        and obj.get('sale_membership') in {'product','included_accessory'}
        and isinstance(obj.get('membership_evidence'), list) and obj['membership_evidence']
        for obj in observation.get('objects', []))
    if not features and not visible:
        return {'status':'needs_source','code':'visible_product_index_missing'}
    return {'status':'ready','code':''}


def has_visible_product_evidence(observation: dict[str, Any]) -> bool:
    return source_usability(observation)['status'] == 'ready'


def planned_edit_source(brief, sources):
    """Bind an evidenced edit on a child photograph even when its initial purpose differed."""
    if not isinstance(brief,dict):
        return ''
    family = str(brief.get('role','')).split('_',1)[0]
    if family not in {'size','func'}:
        return ''
    assessment = brief.get('evidence_assessment')
    direction = brief.get('image_direction')
    if not (isinstance(assessment,dict) and assessment.get('status')=='supported' and assessment.get('reason')
            and isinstance(direction,dict) and isinstance(direction.get('presentation'),dict)):
        return ''
    selected = direction.get('product_sources')
    if not isinstance(selected,list) or not selected or not isinstance(selected[0],str):
        return ''
    source = next((s for s in sources if s.get('source_id')==selected[0]), {})
    if family=='size':
        from .measurement_sources import measurement_source
        if not source or source.get('role')=='excluded_wrong_variant':
            return ''
        observation=source.get('observation') or source.get('visual_evidence') or {}
        if (observation.get('variant_identity') or {}).get('status')=='contradiction':
            return ''
        panel=direction['presentation']
        if (panel.get('measurement_panel_source')==selected[0] and
                measurement_source(direction,sources)==selected[0] and panel.get('visual_measurements')):
            return selected[0]
        return ''
    if source.get('role') in {'main','scene','func','reference_only','review_required'} and has_visible_product_evidence(
            source.get('observation') or source.get('visual_evidence') or {}):
        return selected[0]
    return ''


def planning_reference_inputs(sources: list[dict[str, Any]], *, anchors=None) -> list[dict[str, Any]]:
    selected = [s for s in sources if has_visible_product_evidence(s['observation'])
                and (anchors is None or s['source_id'] in anchors or s.get('role')=='review_required'
                     or 'appearance' in s['observation']['reference_purposes'])]
    selected.sort(key=lambda s: 'appearance' not in s['observation']['reference_purposes'])
    numbers, inputs = {}, []
    for source in selected:
        number = numbers.setdefault(source['source_sha256'], len(numbers) + 1)
        inputs.append({'attachment_number': number, 'source_id': source['source_id']})
    return inputs


def gallery_index(job,sources):
    from io import BytesIO
    from PIL import Image, ImageDraw
    from .io import write_bytes_atomic
    from .status import input_revision_id
    from .process_lock import process_file_lock
    entries=[(s['source_id'],s['source_path'],s['source_sha256']) for s in sources
             if s.get('role')!='excluded_wrong_variant' and s.get('source_path') and s.get('source_sha256')]
    if len({sha for _,_,sha in entries})<2:return None
    key=input_revision_id({'version':'gallery-index-v1','sources':entries})
    target=Path(job)/'reports'/'planning_gallery'/(key+'.jpg')
    with process_file_lock(target.with_suffix('.lock')):
        if not target.is_file():
            columns=min(5,len(entries))
            board=Image.new('RGB',(columns*200,((len(entries)+columns-1)//columns)*184),'white')
            draw=ImageDraw.Draw(board)
            for n,(source_id,relative,sha) in enumerate(entries):
                path=resolve_job_owned_path(job,relative)
                if not path.is_file() or file_sha256(path)!=sha:raise ValueError('Gallery original changed before planning')
                with Image.open(path) as original:view=original.convert('RGB')
                view.thumbnail((194,154));x=n%columns*200;y=n//columns*184
                board.paste(view,(x+(200-view.width)//2,y));draw.text((x+3,y+155),source_id,fill='black')
            stream=BytesIO();board.save(stream,format='JPEG',quality=86)
            write_bytes_atomic(target,stream.getvalue())
    return target


def prepare_planning_references(job: Path, sources: list[dict[str, Any]], directory: Path,
                                *, deadline_monotonic: float | None = None, anchors=None) -> list[Path]:
    """Planning and editing use verified originals; transport bounds pixel size."""
    paths, manifest = [], []
    catalog = {source['source_id']: source for source in sources}
    for item in planning_reference_inputs(sources,anchors=anchors):
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            raise TimeoutError('Child planning deadline exhausted while preparing references')
        source = catalog[item['source_id']]
        path = resolve_job_owned_path(job, source['source_path'])
        if not path.is_file() or file_sha256(path) != source['source_sha256']:
            raise ValueError('Source changed before planning')
        if item['attachment_number'] > len(paths):
            paths.append(path)
        manifest.append({**item, 'path': source['source_path'], 'sha256': source['source_sha256']})
    proof={'attachments':manifest,'selection':'same_child_originals'}
    sheet=gallery_index(job,sources)
    if sheet:
        paths.append(sheet)
        proof['gallery_index']={'attachment_number':len(paths),'sha256':file_sha256(sheet)}
    write_json(directory/'manifest.json',proof)
    return paths


def source_reference(source: dict[str, Any], *, job: Path, child: str, kind: str) -> dict[str, Any]:
    path = resolve_job_owned_path(job, source['source_path'])
    if not path.is_file() or file_sha256(path) != source['source_sha256']:
        raise ValueError('Source changed before generation reference binding')
    return {'kind': kind, 'child': child, 'source_id': source['source_id'],
            'purpose': 'Same-child product facts; source styling and composition are not target design.',
            'evidence_ids': [f['feature_id'] for f in product_features(source['observation'])],
            'path': source['source_path'], 'sha256': source['source_sha256'],
            'extent': source['observation']['product_extent'],
            'visible_evidence': source['observation']['product_features']}


def measurement_attachment(row: dict[str, Any], references: list[dict[str, Any]]) -> int:
    if not row.get('source_box') and not row.get('measurement_panel'):
        for number,ref in enumerate(references,1):
            if ref['source_id']==row['source_id'] and ref.get('measurement_panel'):return number
    return source_attachment(row['source_id'],references,box=row.get('source_box'),panel=row.get('measurement_panel'))


class AttachmentRegionMissing(ValueError):
    """The selected source region is outside the actual attachment."""


def source_attachment(source_id, references, *, box=None, panel=None, subject_locator=False):
    whole=None
    partial=None
    containing=[]
    for index,ref in enumerate(references,1):
        if ref['source_id']!=source_id or ref['kind']=='design_reference':continue
        crop=ref.get('measurement_panel') or ref.get('detail_panel')
        if not crop:
            if whole is None:whole=index
        elif not panel or panel==crop:
            # The crop and photographed subject are rounded independently to a 1000-unit grid.
            margin = int(subject_locator and ref.get('detail_panel') is not None and box is not None
                         and min(box[2]-box[0],box[3]-box[1])>2)
            if box and crop[0]-margin<=box[0] and crop[1]-margin<=box[1] and box[2]<=crop[2]+margin and box[3]<=crop[3]+margin:
                containing.append((crop!=box,(crop[2]-crop[0])*(crop[3]-crop[1]),index))
            if panel and not box:return index
            if not box:
                partial=index
    if containing:return min(containing)[2]
    if whole is not None:return whole
    if partial is not None:return partial
    raise AttachmentRegionMissing('Selected evidence is missing its original source attachment')


def valid_source_box(box):
    return (isinstance(box,list) and len(box)==4 and all(type(n) is int for n in box)
            and 0<=box[0]<box[2]<=1000 and 0<=box[1]<box[3]<=1000)


def reference_semantics(reference: dict[str, Any], *, execution=False) -> dict[str, Any]:
    """Execution attachments. Observations remain evidence; authored constraints are in the brief."""
    keys = ('kind', 'sha256', 'source_id', 'extent', 'measurement_panel','detail_panel') + (() if execution else ('visible_evidence',))
    return {key: reference[key] for key in keys if key in reference}


def canonical_selection_text(text: str) -> str:
    """Canonicalize only machine-authored selection JSON, never copy or free prose."""
    import json
    import re
    pattern = r'(Keep these selected instances from attachment 1 \([^\n]+?\): | Remove these unselected primary instances: )'
    for match in reversed(list(re.finditer(pattern, text))):
        start = match.end()
        try:
            value, length = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(value, list):
            text = text[:start] + json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + text[start+length:]
    return text


def validate_reference_set(references: Any, *, child: str, edit_base_sha256: str) -> None:
    if not isinstance(references, list) or not references:
        raise ValueError("ImageTask needs an ordered reference set")
    if any(not isinstance(row, dict) for row in references):
        raise ValueError("Every reference must be an object")
    if references[0].get("kind") != "edit_base" or sum(row.get("kind") == "edit_base" for row in references) != 1:
        raise ValueError("The first and only edit_base must be attachment 1")
    seen = {}
    originals = {}
    for row in references:
        if not isinstance(row, dict) or row.get("kind") not in REFERENCE_KINDS:
            raise ValueError("Unknown reference kind")
        if row.get("child") != child or not row.get("source_id") or not row.get("purpose") or not row.get("path"):
            raise ValueError("Reference ownership, source or purpose is missing")
        if len(str(row.get("sha256") or "")) != 64 or not isinstance(row.get("evidence_ids"), list):
            raise ValueError("Reference SHA or evidence scope is invalid")
        panel = row.get('detail_panel',row.get('measurement_panel'))
        if panel is not None and (not valid_source_box(panel) or 'detail_panel' in row and 'measurement_panel' in row):
            raise ValueError('Invalid original image crop')
        identity = (row["source_id"], tuple(panel or ()))
        if identity in seen:
            raise ValueError("Duplicate reference")
        owner = (row['path'],row['sha256'])
        if originals.setdefault(row['source_id'],owner) != owner:
            raise ValueError('One original identity cannot name two image files')
        if (row['source_id'],()) in seen:
            evidence_panel = {'measurement_evidence': 'measurement_panel', 'product_evidence': 'detail_panel'}.get(row['kind'])
            if not evidence_panel or not row.get(evidence_panel):
                raise ValueError('A second use of an original must be a distinct source-bound evidence crop')
        seen[identity] = row['kind']
        if row["kind"] == "design_reference":
            if row["evidence_ids"] or not row.get("approved_by") or not row.get("approved_at"):
                raise ValueError("Design references require explicit approval and cannot authorize facts")
    if references[0]["sha256"] != edit_base_sha256:
        raise ValueError("Edit-base SHA disagrees with attachment 1")


def selected_objects(brief, base):
    observation = base['observation']
    by_id = {obj['object_id']: obj for obj in observation.get('objects', [])}
    positions = brief['image_direction']['presentation'].get('visible_instances')
    result = []
    for oid in brief['retained_object_ids']:
        obj = by_id.get(oid)
        if not obj:
            result.append({'object_id': oid, 'sale_membership': 'observed_owned_target'})
            continue
        target = {key: obj[key] for key in ('object_id', 'kind', 'state', 'sale_membership')}
        if positions is not None and oid == 'product' and observation.get('evidence_origin') == 'local_gallery':
            if not isinstance(positions,list) or not positions or any(
                    not isinstance(item,dict) or not isinstance(item.get('location'),str) or not item['location'].strip()
                    or item.get('depicts') not in {'independent_product','detail_of_product','staging','included_accessory'} for item in positions):
                raise ValueError('Describe each visible location and its relationship to the sold product')
            units=[item['location'].strip() for item in positions if item['depicts']=='independent_product']
            if brief['role'].split('_',1)[0] in {'main','scene'} and len({s.casefold() for s in units})!=len(units):
                raise ValueError('Distinct physical instances need distinct locations on the edit base')
            if brief['role'].split('_',1)[0] in {'func','size'}:
                for index, item in enumerate(positions, 1):
                    if isinstance(item, dict) and item.get('depicts') == 'detail_of_product' and isinstance(item.get('location'), str):
                        result.append({**target, 'object_id': f'{oid}:detail:{index}', 'sale_membership': 'product_detail',
                                       'state': item['location'].strip()})
            result.extend({**target, 'object_id': f'{oid}:{n}', 'state': location}
                          for n, location in enumerate(units, 1))
        else:
            result.append(target)
    return result


def assigned_edit_original(role, source):
    family = role.split('_', 1)[0]
    from .measurement_sources import size_edit_source
    if family in {'func','size'} and (source.get('role')==family or family=='size' and size_edit_source(source)):
        return source.get('source_id')
    return None


def function_views(source, sources):
    """Expose the same action and structural evidence at planning and formation."""
    views={}
    for candidate in sources:
        obs=candidate.get('observation') or {}
        if candidate.get('role')=='excluded_wrong_variant' or obs.get('shared_across_configurations'):continue
        purposes=obs.get('reference_purposes',())
        if 'demonstration' in purposes:
            views[candidate['source_id']]='action'
        elif ('appearance' in purposes and source.get('observation',{}).get('shared_across_configurations')
              and has_visible_product_evidence(obs)):
            views[candidate['source_id']]='visible fit'
    return views


def require_assigned_edit_original(brief, source, regions=None, *, sources=()):
    anchor=assigned_edit_original(brief['role'],source)
    direction=brief['image_direction']
    if not anchor:
        return
    if brief['role'].split('_', 1)[0] == 'size':
        if direction['product_sources'][:1] == [anchor]:
            return
    else:
        regions = edit_regions(brief) if regions is None else regions
        anchor_views = [r for r in regions if r['source_id'] == anchor]
        comparison = [c['label_box'] for c in source.get('claims', ()) if c.get('type')=='excluded_comparison'
                      and c['text'].strip().casefold()=='ours' and valid_source_box(c.get('label_box'))]
        demo = 'demonstration' in source.get('observation', {}).get('reference_purposes', ())
        views=function_views(source,sources)
        if source.get('observation',{}).get('shared_across_configurations'):
            if direction['presentation'].get('scope')=='whole_product' and any(not r.get('detail_panel') for r in anchor_views):
                raise ValueError('This diagram is shared across different configurations. Use the current child for the complete view and isolate only the common hardware or action.')
            # A labelled, observable fit is a state, not a claim of an installation action.
            copy=brief.get('display_copy_contract') or brief.get('display_copy') or {}
            labels=copy.get('bindings') or copy.get('labels',())
            claims={c['evidence_id'] for c in source.get('claims',())}
            if labels and all(isinstance(b,dict) and claims.intersection(b.get('evidence_ids',()))
                    and views.get((b.get('target') or {}).get('source_id'))=='visible fit'
                    and valid_source_box(b['target'].get('box')) for b in labels):
                for b in labels:
                    source_attachment(b['target']['source_id'],regions,box=b['target']['box'],subject_locator=True)
                return
        if demo:
            captions = [c['label_box'] for c in source.get('claims', ()) if valid_source_box(c.get('label_box'))
                        and c['label_box'][2]-c['label_box'][0] > 2*(c['label_box'][3]-c['label_box'][1])]
            for view in anchor_views:
                crop = view.get('detail_panel')
                if not crop:
                    return
                # A heading's position cannot locate a physical operation on a poster.
                if comparison:
                    if not view.get('purpose','').startswith('same state:'):
                        continue
                    joints=direction.get('presentation',{}).get('matched_joints',())
                    joint_in_view=any(pair.get('source_id')==anchor and valid_source_box(pair.get('box'))
                                      and crop[0]<=pair['box'][0] and crop[1]<=pair['box'][1]
                                      and pair['box'][2]<=crop[2] and pair['box'][3]<=crop[3] for pair in joints)
                    if not joint_in_view and all(crop[1]>=heading[1] for heading in comparison):
                        continue
                if crop not in captions:
                    return
            if any(u.get('use')=='same_state' and views.get(u.get('source_id'))=='action'
                   and any(r['source_id']==u['source_id'] and (not r.get('detail_panel') or r['detail_panel']==u.get('box')) for r in regions)
                   for u in direction.get('reference_uses', ())):
                return
            raise ValueError('Select the assigned demonstration or the same visible action in a same-child view; a caption or comparison panel alone cannot show it.')
        if anchor_views:
            return
        copy = brief.get('display_copy_contract') or brief.get('display_copy') or {}
        bindings = copy.get('bindings') or [*copy.get('labels', ()), copy.get('title')]
        targets = [r.get('target') for r in bindings if isinstance(r, dict) and r.get('evidence_ids')]
        # A located, evidenced subject in a declared supporting view is sufficient. A bare rectangle is not.
        if targets and all(isinstance(t,dict) and valid_source_box(t.get('box')) for t in targets):
            try:
                for target in targets:
                    source_attachment(target.get('source_id'), regions, box=target['box'], subject_locator=True)
                return
            except AttachmentRegionMissing:
                pass
    raise ValueError('The selected feature needs its assigned original or located evidence from a selected same-child view')


def project_reference_uses(direction):
    """Select supplementary originals only for their declared use; preserve the edit base."""
    selected = direction.get('product_sources')
    if not isinstance(selected,list) or not selected or not all(isinstance(k,str) for k in selected):
        return direction
    uses = {}
    raw = direction.get('reference_uses')
    for use in raw if isinstance(raw,list) else ():
        if (isinstance(use,dict) and use.get('use')=='state_comparison' and use.get('source_id')==selected[0]
                and use.get('box') == [0,0,1000,1000]):
            use={k:v for k,v in use.items() if k!='box'}
        if (not isinstance(use,dict) or set(use)-{'box'}!={'source_id','use','subject'} or 'box' in use and not valid_source_box(use['box']) or not isinstance(use['source_id'],str)
                or use['source_id']==selected[0] and 'box' not in use and use['use']!='state_comparison'
                or not isinstance(use['subject'],str) or not use['subject'].strip()
                or use['use'] not in ('same_state','state_independent','state_comparison','conflicting_state')):
            continue
        key = (use['source_id'],tuple(use.get('box',())))
        if key not in uses or use['use']=='conflicting_state':
            uses[key]=use
    declared=[use for (key,box),use in uses.items() if use['use']!='conflicting_state'
              and uses.get((key,()),{}).get('use')!='conflicting_state']
    view=direction.get('presentation')
    detail=view.get('detail_panel') if isinstance(view,dict) else None
    kept=list(dict.fromkeys([selected[0],*(use['source_id'] for use in declared)]))
    if isinstance(detail,dict) and detail.get('use')=='standalone_photo' and isinstance(detail.get('source_id'),str) and valid_source_box(detail.get('box')):
        source=detail.get('source_id')
        if any(u.get('use')=='conflicting_state' for u in (uses.get((source,()),{}),uses.get((source,tuple(detail['box'])),{}))):
            direction={**direction,'presentation':{k:v for k,v in view.items() if k!='detail_panel'}}
        elif source in selected[1:] and source not in kept:
            kept.append(source)
    if selected==kept and (raw==declared or raw is None and 'reference_uses' not in direction):
        return direction
    result={**direction,'product_sources':kept}
    if declared:
        result['reference_uses']=declared
    else:
        result.pop('reference_uses',None)
    return result


def unrepresented_scene_original(role,drafts,source):
    """A gallery slot may use an alternate base when another planned edit covers its own original."""
    if role.split('_',1)[0]!='scene' or source.get('role')!='scene':
        return False
    anchor=source.get('source_id')
    for draft in drafts:
        direction=draft.get('image_direction')
        if not isinstance(direction,dict) or not isinstance(direction.get('product_sources'),list):
            continue
        selected=project_reference_uses(direction).get('product_sources',())
        if anchor in selected:
            return False
    return bool(anchor)


def edit_regions(brief):
    """Locate the selected product and its distinct supporting views in original-image coordinates."""
    direction = project_reference_uses(brief['image_direction'])
    family = brief['role'].split('_', 1)[0]
    if not direction.get('product_sources'):
        return []
    refs = [{'source_id': direction['product_sources'][0], 'kind': 'edit_base'}]
    for use in direction.get('reference_uses', ()):
        ref = {'source_id': use['source_id'], 'kind': 'product_evidence',
               'purpose': f"{use['use'].replace('_', ' ')}: {use['subject']}."}
        if 'box' in use:
            ref['detail_panel'] = use['box']
        if ref.get('detail_panel') or ref['source_id']!=refs[0]['source_id']:
            refs.append(ref)
    presentation = direction.get('presentation') or {}
    detail = presentation.get('detail_panel') if isinstance(presentation, dict) else None
    if isinstance(detail,dict) and (family=='func' or detail.get('use')=='selected_product') and valid_source_box(detail.get('box')):
        if detail.get('use')=='selected_product' and refs[0]['source_id']==detail['source_id']:
            refs[0]['detail_panel']=detail['box']
        elif detail.get('use')=='standalone_photo' or detail.get('use')!='locator' and presentation.get('scope')=='detail_only':
            refs.append(dict(source_id=detail['source_id'],kind='product_evidence',detail_panel=detail['box']))
    pairs = presentation.get('matched_joints') if isinstance(presentation, dict) else None
    for joint in pairs if isinstance(pairs, list) else ():
        # A joint on a comparison poster can be used only inside a selected product view.
        if not isinstance(joint, dict) or not valid_source_box(joint.get('box')):
            continue
        try:
            owner = refs[source_attachment(joint.get('source_id'), refs, box=joint['box']) - 1]
        except AttachmentRegionMissing:
            continue
        if (not joint.get('mark') and detail and detail.get('use')=='standalone_photo'
                and detail.get('source_id')==joint['source_id'] and owner.get('detail_panel')==detail['box']):
            continue  # The selected photograph already contains the entire connection.
        if owner.get('detail_panel')!=joint['box']:
            refs.append({'source_id': joint['source_id'], 'kind': 'product_evidence',
                         'detail_panel': joint['box'], 'purpose': 'Both mating ends and their physical markings.'})
    unique = {}
    for ref in refs:
        unique.setdefault((ref['source_id'], tuple(ref.get('detail_panel', ()))), ref)
    refs = list(unique.values())
    # Promote a selected photograph, not its source poster, when the independent
    # views together contain every cited subject and the entire state sequence.
    if family=='func' and not refs[0].get('detail_panel'):
        base=refs[0]['source_id']
        panels=[r for r in refs[1:] if r['source_id']==base and r.get('detail_panel')]
        sequence=[u for u in direction.get('reference_uses',()) if u['source_id']==base and u['use']=='state_comparison']
        copy=brief.get('display_copy_contract') or brief.get('display_copy') or {}
        bindings=copy.get('bindings') or [*copy.get('labels',[]),copy.get('title')]
        targets=[b['target'].get('box') for b in bindings if isinstance(b,dict) and
                 isinstance(b.get('target'),dict) and b['target'].get('source_id')==base]
        targets.extend(p['box'] for p in presentation.get('matched_joints',[]) if p['source_id']==base)
        # Movable props in an evidenced view are not additional product views.
        instances=[v for v in presentation.get('visible_instances',()) if v.get('depicts')!='staging']
        orientation=next((u['box'] for u in direction.get('reference_uses',())
                          if u.get('source_id')==base and u.get('use')=='same_state' and u.get('box')),None)
        solo=bool(presentation.get('scope')=='detail_only' and instances
                  and all(v.get('depicts')=='detail_of_product' for v in instances))
        selected=detail and detail.get('use')!='locator' and (solo or orientation)
        if (selected or len(sequence)>1) and len(instances)<=len(panels) and panels and all(u.get('box') for u in sequence):
            try:
                for box in targets:
                    if not box:raise AttachmentRegionMissing('A target needs the surrounding photograph')
                    source_attachment(base,panels,box=box,subject_locator=True)
            except AttachmentRegionMissing:pass
            else:
                lead=orientation if presentation.get('scope')=='whole_product' else (detail or {}).get('box')
                primary=next((r for r in panels if r['detail_panel']==lead),panels[0])
                refs=[{**primary,'kind':'edit_base'},*[r for r in refs[1:] if r is not primary]]
    return refs


def resolve_edit_references(brief: dict[str, Any], sources: list[dict[str, Any]], *, job: Path, child: str,
                            measurements: dict, design_references: list[dict[str, Any]] = (), edit_contract: dict | None = None, reference_regions=None) -> list[dict[str, Any]]:
    """One projection of actual original attachments, including selected measurements."""
    catalog = {source['source_id']: source for source in sources}
    family=brief['role'].split('_',1)[0]
    direction = project_reference_uses(brief['image_direction'])
    selected = direction['product_sources']
    if not selected or len(selected) != len(set(selected)) or not set(selected) <= set(catalog):
        raise ValueError('Select unique original product references from this child')
    if any(catalog[k].get('role')=='excluded_wrong_variant' for k in selected):
        raise ValueError('Choose a source depicting the current child configuration')
    anchor = brief.get('source_id')
    regions = edit_regions(brief) if reference_regions is None else reference_regions
    require_assigned_edit_original(brief, catalog.get(anchor,{}), regions, sources=sources)
    refs = [{**source_reference(catalog[r['source_id']], job=job, child=child, kind=r['kind']), **r}
            for r in regions]
    presentation = direction['presentation']
    if refs[0].get('extent') == 'unassessed':
        whole=direction['presentation']['scope']=='whole_product'
        refs[0]['extent'] = 'whole_view' if whole else 'detail'
        if edit_contract is not None and brief['role'].split('_',1)[0]!='size':
            edit_contract['reference_completeness']='complete_product_view' if whole else 'partial_feature_view'
    crop=measurements.get('reference_crop')
    if crop:
        original=catalog[crop['source_id']]
        if original['source_sha256']!=crop['source_sha256']:
            raise ValueError('Measurement crop belongs to a different original')
        if refs[0]['source_id']==crop['source_id'] and presentation.get('measurement_panel_content')=='complete_product':
            refs[0]['measurement_panel']=crop['box']
        else:
            ref=source_reference(original,job=job,child=child,kind='measurement_evidence')
            refs.append({**ref,'measurement_panel':crop['box']})
    annotations=measurements.get('source_annotations') or {}
    diagram=annotations.get('source_id')
    if diagram and not any(r['source_id']==diagram for r in refs):
        refs.append(source_reference(catalog[diagram],job=job,child=child,kind='measurement_evidence'))
    measurements_to_send=[row for row in measurements.get('measurement_groups', []) if row.get('origin_kind')!='product_statement']
    if diagram:
        printed=[mark['box'] for mark in annotations.get('printed_weights', [])]
        if annotations.get('printed_weight_region'):printed.append(annotations['printed_weight_region'])
        measurements_to_send.extend({'source_id':diagram,'source_box':box} for box in printed)
    for row in measurements_to_send:
        try:measurement_attachment(row,refs)
        except AttachmentRegionMissing:
            source_id=row['source_id'];ref=source_reference(catalog[source_id],job=job,child=child,kind='measurement_evidence')
            box=row.get('source_box')
            if valid_source_box(box) and any(r['source_id']==source_id for r in refs):
                # The product panel stays selected; send only the separate evidenced inscription.
                ref['measurement_panel']=box
            refs.append(ref)
    unique={}
    for ref in refs:
        unique.setdefault((ref['source_id'],tuple(ref.get('measurement_panel') or ref.get('detail_panel') or ())),ref)
    refs=list(unique.values())
    available = {row['source_id']: row for row in design_references}
    for transfer in direction['design_transfer']:
        key = transfer['reference_id']
        if key not in available or brief['role'].split('_', 1)[0] not in available[key]['roles']:
            raise ValueError('Selected design reference is not approved for this role')
        refs.append(available[key])
    if edit_contract is not None:
        import json
        protected=[{'source_id':ref['source_id'],**{k:obj[k] for k in ('object_id','kind','sale_membership')}}
            for ref in {r['source_id']:r for r in refs if r['source_id'] in catalog and r['kind']!='design_reference'}.values()
            if catalog[ref['source_id']]['observation'].get('evidence_origin') != 'local_gallery'
            for obj in catalog[ref['source_id']]['observation'].get('objects',[])
            if obj['sale_membership'] in {'product','included_accessory','unknown'}]
        if protected:edit_contract['preserve'].append('Non-sold staging colors never authorize restyling these registered instances, regardless of their description or resemblance to a prop: '
            +json.dumps(protected,ensure_ascii=False,separators=(',',':'))+'. Product instance removal is authorized only by the explicit product selection, never by a staging slot.')
    if edit_contract is not None and brief['retained_object_ids']:
        import json
        objects = catalog[refs[0]['source_id']]['observation'].get('objects', [])
        targets = selected_objects(brief, catalog[refs[0]['source_id']])
        selection = (f"Keep these selected instances from attachment 1 ({refs[0]['source_id']}): "
                     + json.dumps(targets, ensure_ascii=False, separators=(',', ':')) + '.') if targets else ''
        if brief['role'].split('_', 1)[0] in {'main', 'scene'} and direction['presentation']['scope'] == 'whole_product':
            selected_ids = set(brief['retained_object_ids'])
            excluded = [{key: obj[key] for key in ('object_id', 'kind', 'state')}
                        for obj in objects if obj['visibility'] == 'visible'
                        and obj['sale_membership'] == 'product' and obj['object_id'] not in selected_ids]
            if excluded:
                selection += (' Remove these unselected primary instances: '
                              + json.dumps(excluded, ensure_ascii=False, separators=(',', ':'))
                              + '. Continue the non-product surroundings where they stood.')
            primary = [target for target in targets if target['sale_membership'] == 'product']
            known = all(target['sale_membership'] in {'product', 'included_accessory'} for target in targets)
            count = len(primary) if known else len(targets)
            noun = 'primary product assembly/assemblies' if known else 'owned target group(s)'
            selection += (f' Retain exactly {count} selected source-visible {noun}. '
                          'Accessories and repeated detail views do not add primary units; package quantity is a separate fact.')
        edit_contract['product_selection'] = {'source_id': refs[0]['source_id'], 'selected': targets,
            'excluded': [{key: obj[key] for key in ('object_id', 'kind', 'state')} for obj in objects
                if obj['sale_membership'] == 'product' and obj['object_id'] not in brief['retained_object_ids']]}
        if selection:
            edit_contract['create'] = str(edit_contract['create']).rstrip() + '\n' + selection
    return refs


def reference_prompt(references: list[dict[str, Any]], *, design_transfer: list[dict[str, Any]], targeted_edit: bool = False, unframed_copy: bool = False, project_text=None, detail=None) -> str:
    from .design_reference_library import unframed_direction
    decisions = {row["reference_id"]: row for row in design_transfer}
    actual = {row["source_id"] for row in references if row["kind"] == "design_reference"}
    if actual != set(decisions):
        raise ValueError("Selected design references do not match generation attachments")
    lines = []
    if actual:
        lines.append('Design attachments authorize reviewed styling only, never product, branding, copy or dimensions.')
    for index, row in enumerate(references, 1):
        if row["kind"] == "design_reference":
            decision = decisions[row["source_id"]]
            use, scope = row['purpose'], row['visual_review']['transfer_scope']
            inherit, adapt = decision['inherit'], decision['adapt']
            if project_text:
                inherit,adapt=project_text(inherit),project_text(adapt)
            if unframed_copy:
                inherit, adapt = unframed_direction(inherit), unframed_direction(adapt)
            purpose = f"Reviewed use: {use} Approval boundary: {scope} " + (
                "Style verification only; retain the candidate's established design except for the requested correction."
                if targeted_edit else f"Inherit within that scope: {inherit} Adapt: {adapt}")
        elif row['kind'] == 'measurement_evidence':
            purpose = 'Measurement verification only: quantities, measured objects and endpoints; not styling or an extra output panel.'
        elif row['kind'] == 'product_evidence':
            purpose = ('Original product facts and depicted details; source position or scale may guide only an explicitly requested restoration, never unrelated redesign.'
                       if targeted_edit else 'Use this photograph for its specified subject in the planned view. ROLE sets its size and placement.')
        elif not targeted_edit:
            purpose = 'Photograph to edit. It identifies the selected physical product, visible surfaces and actions. ROLE defines the new composition.'
        else:
            purpose = "Selected candidate: retain its design and physical state except for the requested correction."
        if (not targeted_edit and isinstance(detail,dict) and detail.get('source_id')==row['source_id']
                and detail.get('box')==row.get('detail_panel') and detail.get('use')=='standalone_photo'):
            purpose = 'Lead photograph. Show this independent detail at the prominence and position in ROLE. Its own caption, if selected, belongs beside this photograph.'
        if not targeted_edit and row['kind'] in {'edit_base','product_evidence'} and row.get('purpose'):
            purpose += ' ' + (project_text(row['purpose']) if project_text else row['purpose'])
        identity = row['source_id']
        if row.get('detail_panel'):
            purpose += ' This is a crop of the original. Retain the physical parts, their markings and the action together. Use ROLE for the treatment of the detail.'
        if row.get('measurement_panel'):
            purpose += (' This is only the selected reading region. Use its current-child markings on the product in attachment 1.'
                        if row['kind'] == 'measurement_evidence' else
                        ' Use only the current-child product and markings in this selected region.')
        lines.append(f"Attachment {index}: {row['kind']} ({identity}). {purpose}")
    return "\n".join(lines)


def generation_reference_sources(
    task: dict[str, Any],
    *,
    plugin: ProductPlugin,
) -> list[dict[str, Any]]:
    del plugin
    references = task.get("generation_references")
    validate_reference_set(references, child=str(task.get("child") or ""), edit_base_sha256=str(task.get("edit_base_sha256") or ""))
    job_dir = str(task.get("job_dir") or "").strip()
    if not job_dir:
        raise ValueError("Runtime image task has no current job_dir")
    result: list[dict[str, Any]] = []
    for row in references:
        path = resolve_job_owned_path(job_dir, str(row.get("path") or ""))
        expected_sha = str(row.get("sha256") or "")
        if not path.is_file() or len(expected_sha) != 64 or file_sha256(path) != expected_sha:
            raise FileNotFoundError(f"ImageTask generation reference is missing or changed: {path}")
        resolved = {**row, "path": path}
        result.append(resolved)
    return result


def generation_reference_primary_path(
    task: dict[str, Any],
    *,
    plugin: ProductPlugin,
) -> Path:
    references = generation_reference_sources(task, plugin=plugin)
    return references[0]["path"]
