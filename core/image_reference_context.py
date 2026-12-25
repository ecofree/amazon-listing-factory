from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from .io import file_sha256, write_json
from .paths import resolve_job_owned_path
from .plugin import ProductPlugin


REFERENCE_KINDS = {"edit_base", "product_evidence", "measurement_evidence", "design_reference"}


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


ORIGINAL_PURPOSE = 'Same-child product facts; source styling and composition are not target design.'


def source_reference(source: dict[str, Any], *, job: Path, child: str, kind: str) -> dict[str, Any]:
    path = resolve_job_owned_path(job, source['source_path'])
    if not path.is_file() or file_sha256(path) != source['source_sha256']:
        raise ValueError('Source changed before generation reference binding')
    return {'kind': kind, 'child': child, 'source_id': source['source_id'],
            'purpose': ORIGINAL_PURPOSE,
            'evidence_ids': [f['feature_id'] for f in product_features(source['observation'])],
            'path': source['source_path'], 'sha256': source['source_sha256'],
            'extent': source['observation']['product_extent'],
            'visible_evidence': source['observation']['product_features']}


def _guide_panels(source):
    """Find a page made of peer illustrations, never magnify an isolated inset."""
    obs = source['observation']
    if obs['product_extent'] != 'unassessed' or obs.get('framing') or source.get('measurements'):
        return []
    # OCR may assign the whole illustration to its small badge, even when
    # the badge is read as a symbol. The geometry matters, not the label.
    positions = (source.get('ocr_evidence') or {}).get('text_positions') or ()
    boxes = []
    for item in positions:
        box = item.get('box')
        if not valid_source_box(box):
            continue
        x,y,r,b = box
        if min(r-x,b-y) >= 150 and box not in boxes:
            boxes.append(box)
    areas = [(r-x)*(b-y) for x,y,r,b in boxes]
    if len(boxes)<2 or sum(areas)<450000 or max(areas)>2*min(areas):
        return []
    for i,(x,y,r,b) in enumerate(boxes):
        if any(x<right and left<r and y<bottom and top<b for left,top,right,bottom in boxes[:i]):
            return []
    # Follow the observed panels, leaving the outline and bottom badge outside.
    return [[x+round((r-x)*.02), y+round((b-y)*.01), r-round((r-x)*.02), b-round((b-y)*.05)]
            for x,y,r,b in boxes]


def _isolated_view(path, boxes):
    """A freestanding object on a light ground has space around its outline."""
    from PIL import Image
    import numpy as np
    with Image.open(path) as page:
        page.thumbnail((640,640))
        for box in boxes:
            region=page.crop(tuple(round(p*s/1000) for p,s in zip(box,page.size*2)))
            ink = np.asarray(region.convert('RGB')).min(axis=2)<210
            if (.04<ink.mean()<.65 and max(side.mean() for side in
                    (ink[:3],ink[-3:],ink[:,:3],ink[:,-3:]))<.15 and ink.any(axis=1).mean()>.6):
                return box


def _unit_from_pack(path, count):
    """Find a light gap between side-by-side units; never cut through a joined product."""
    from PIL import Image
    import numpy as np
    from scipy import ndimage
    with Image.open(path) as image:
        width,height=image.size
        image.thumbnail((1600,1600))
        grey=np.asarray(image.convert('RGB')).min(axis=2)
    h,w=grey.shape
    # Count comes from the same child, not from the number of panels.
    pitch=w/count
    lo,hi=round(.6*pitch),round(1.4*pitch)
    if hi<=lo or not (grey[:,:lo]<210).any() or not (grey[:,hi:]<210).any():
        return
    # Find a continuous background seam. A vertical midpoint clips overhanging edges.
    cost=np.maximum(0.,242.-grey[:,lo:hi])+abs(np.arange(lo,hi)-pitch)/pitch
    for row in range(1,h):
        cost[row]+=ndimage.minimum_filter1d(cost[row-1],3)
    edge=np.empty(h,dtype=int)
    edge[-1]=cost[-1].argmin()
    for row in range(h-2,-1,-1):
        start=max(0,edge[row+1]-1)
        edge[row]=start+cost[row,start:edge[row+1]+2].argmin()
    edge+=lo
    if (grey[np.arange(h),edge]<210).mean()>.01:
        return
    cuts=np.rint(edge*width/w).astype(int)
    pad=round(min(height,cuts.max())*.04)
    strips=[]
    for row in np.flatnonzero(np.r_[np.diff(cuts),1]):
        strips.append([round((int(row)+1)*height/h),0,int(cuts[row])])
    return {'canvas':[int(cuts.max())+2*pad,height+2*pad],'offset':[pad,pad],'strips':strips}


def guide_references(guide, source, subject, *, job, count):
    """Optional illustration extraction. Ordinary edits keep the assigned original."""
    boxes=_guide_panels(source)
    if not boxes:
        return [guide], set()
    try:
        inset=_isolated_view(resolve_job_owned_path(job,guide['path']),boxes)
    except (OSError,ValueError):
        return [guide], set()
    base=None
    if (subject and subject.get('child')==guide['child'] and subject.get('role')!='excluded_wrong_variant'
            and subject['source_sha256']!=guide['sha256'] and (subject.get('signals') or {}).get('complete_view_candidate')
            and has_visible_product_evidence(subject.get('visual_evidence'))):
        original=dict(subject,source_id=f"source_{int(subject['source_index']):02d}",observation=subject['visual_evidence'])
        try:
            photo=source_reference(original,job=job,child=guide['child'],kind='edit_base')
            if type(count) is int and count>1:
                unit=_unit_from_pack(resolve_job_owned_path(job,photo['path']),count)
                if unit:
                    base={**photo,'detail_panel':unit}
            else:
                base=photo
        except (OSError,ValueError):
            pass  # Supplementary only. The guide itself was already bound.
    if base is None:
        if not inset:
            return [guide], set()
        base={**guide,'detail_panel':inset}
    refs=[{**base,'purpose':'Complete product for the demonstration. Preserve its shape and construction.'}]
    refs.extend({**guide,'kind':'product_evidence','detail_panel':box,
                 'purpose':'Original view for visible movement, contact or finished state.'}
                for box in boxes if box!=inset)
    # Only captions directly below different photos are ambiguous as action labels.
    captions={}
    for p in source['ocr_evidence']['text_positions']:
        if not valid_source_box(p.get('box')):
            continue
        left,top,right,_=p['box']
        for i,(x,y,r,b) in enumerate(boxes):
            if x<(left+right)/2<r and 0<=top-b<(b-y)*.25:
                captions.setdefault(p.get('text'),set()).add(i)
    # A repeated quantity (for example a hold time) can apply to both actions.
    return refs, {text for text, panels in captions.items()
                  if len(panels)>1 and text and not any(c.isdigit() for c in text)}


def valid_source_box(box):
    return (isinstance(box,list) and len(box)==4 and all(type(n) is int for n in box)
            and 0<=box[0]<box[2]<=1000 and 0<=box[1]<box[3]<=1000)


def valid_unit_crop(panel):
    """Pixel strips follow the white gap between units of a group photograph."""
    if not isinstance(panel,dict) or set(panel)!={'canvas','offset','strips'}:
        return False
    try:
        w,h=panel['canvas']
        x,y=panel['offset']
        top=0
        for bottom,left,right in panel['strips']:
            if not (0<=top<bottom<=h-y and 0<=left<right<=w-x):
                return False
            top=bottom
        return top>0 and x>=0 and y>=0
    except (TypeError,ValueError):
        return False


def reference_semantics(reference: dict[str, Any], *, execution=False) -> dict[str, Any]:
    """Execution attachments. Observations remain evidence; authored constraints are in the brief."""
    keys = ('kind', 'sha256', 'source_id', 'extent', 'measurement_panel','detail_panel') + (() if execution else ('visible_evidence',))
    return {key: reference[key] for key in keys if key in reference}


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
        unit = 'detail_panel' in row and valid_unit_crop(panel)
        if panel is not None and (not (valid_source_box(panel) or unit) or 'detail_panel' in row and 'measurement_panel' in row):
            raise ValueError('Invalid original image crop')
        identity = (row["source_id"], ('unit',) if unit else tuple(panel or ()))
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
