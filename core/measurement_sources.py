"""One measurement authority: observed image quantities or explicitly scoped product statements."""
from __future__ import annotations
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import json,re
from .io import read_json,write_json,file_sha256,utc_now
from .paths import resolve_job_owned_path
from .status import input_revision_id
from .text_evidence import extract_measurements,measurement_qualifiers,us_measurement_text,normalize_text,dimension_axes,measurement_values_match

ANNOTATION_MODES=frozenset({'text_only','declared_diagram'})
OPTIONAL_SOURCE_MARKS = (
    "Keep the visible product markings that explain the selected demonstration: spacing between adjustable positions, fit limits, range and operating settings. Read each clear inscription from its own span on the reference even when the transcription missed it. Other incidental, unselected measurements may be omitted. Render every selected measurement at its own original object and endpoints, exactly once per span with its unit and qualifier. "
    "Equal numbers at different positions describe separate spans. Omit uncertain labels and measurements of people, props or other variants. "
    "Keep objects that visibly demonstrate fit or use. On a selected dimension diagram retain each legible product load marking at its original part, including repeated limits. Never invent a number or leave an orphaned measurement arrow."
)
SOURCE_ANNOTATION_RULE = (
    "Preserve every clearly legible dimension of the sold product, included parts and functional clearances, "
    "and every printed load capacity on the original diagram, including small labels absent from OCR. "
    "Keep each value, unit, qualifier and per-part limit at its original object and span, including equal values "
    "at distinct endpoints. Keep printed unit pairs together. Load limits have no dimension arrow. "
    "Use only the current child's product panel. Remove other variants and scale figures together with their labels and leaders. "
    "Leave their space empty. Never replace a scale figure with another product. Exclude measurements of props and shipping packages. Never guess an unreadable value."
)

MEASUREMENT_PRECEDENCE = ("Use the current child title for the same measured part and axis, then the legible original "
                          "span, then a scoped attribute where both are silent. Never infer a span from a variation name. "
                          "An attribute discrepancy does not supersede a visible span or prevent its edit.")
STATEMENT_FIELD='measurement_statements'
MEASUREMENT_MODES=frozenset({'source_image','product_statement'})
_DIMENSION_AXES={'height':'height','width':'width','length':'length','item_depth':'depth',
                 'diameter':'diameter','thickness':'thickness'}


def _statement_quantity(value):
    rows=extract_measurements(value)
    if (len(rows)!=1 or rows[0]['kind']!='length_mm' or float(rows[0]['canonical_value'])<=0
            or normalize_text(value).casefold()!=normalize_text(rows[0]['raw_text']).casefold()):
        raise ValueError('Statement needs one unambiguous scalar length; do not discard scope/limit qualifiers')
    return rows[0]


def statement_render_text(rule,value,mode,label=None):
    rendered=us_measurement_text(value) if label is None else label
    amount=_statement_quantity(rendered)
    if amount['unit'] not in {'in','ft'} or not measurement_values_match(value,rendered):
        raise ValueError('Statement label must match its quantity and approved US conversion')
    return rendered if mode=='declared_diagram' else rule['label']+': '+rendered


def claim_scope(claims,roles=(),*,selected_ids=None):
    """Keep every fact; only permission metadata is scoped, never physical truth."""
    roles=set(roles);selected=None if selected_ids is None else set(selected_ids);result=[]
    for claim in claims or ():
        row={k:deepcopy(v) for k,v in claim.items() if k!=STATEMENT_FIELD}
        bindings=[deepcopy(s) for s in claim.get(STATEMENT_FIELD,[]) if s['role'] in roles and (selected is None or s['id'] in selected)]
        if bindings:row[STATEMENT_FIELD]=bindings
        result.append(row)
    return result


def _span_owner(source, mark, subject=None):
    """Use the measured object in this block, not a caption elsewhere on the page."""
    from .copy_measurements import _owner
    owner=_owner((mark.get('source_label') or '') if subject is None else subject)
    box=mark.get('source_box')
    if owner!='product' or not box:
        return owner
    spans=(source.get('ocr_evidence') or {}).get('text_positions') or source.get('claims',())
    # A mattress fit table can put the object name and its limits on different lines.
    if any((s.get('label_box') or s.get('box'))==box and _owner(s['text'])=='mattress' for s in spans):
        return 'mattress'
    return owner


def diagram_attribute_fields(sources):
    """Lower-tier catalog fields whose printed spans are owned by an original diagram."""
    from .copy_measurements import _axis
    fields = set()
    for source in sources:
        if source.get('role') != 'size':
            continue
        for mark in source.get('measurements', ()):
            label = _span_label(mark)
            if mark.get('measurement_kind') != 'dimension':
                continue
            owner = _span_owner(source,mark)
            axis = mark.get('axis_hint') or _axis(label)
            if owner != 'product':
                if axis:
                    fields.add(owner + '_' + axis)
                continue
            if axis:
                fields.add('item_depth' if axis == 'depth' else axis)
            elif not label:
                # The actual arrows bind unnamed OCR values to spans. A catalog tuple cannot make that association.
                fields.update(_DIMENSION_AXES)
            else:
                continue
            fields.update(('physical_dimensions','product_dimensions','dimensions'))
    return fields


def diagram_planning_claims(claims, fields):
    """Keep the original fact ledger intact; expose only applicable numeric authorities to the planner."""
    result = []
    for claim in claims:
        field = claim['field_path']
        key = field.rsplit('.', 1)[-1]
        if key not in fields or claim.get(STATEMENT_FIELD) or field == 'product.title':
            result.append(claim)
        elif field.startswith('product.fact_resolutions.'):
            resolution = json.loads(claim['text'])
            if resolution.get('source_priority') in {'title','source_image'} and resolution.get('status') == 'confirmed':
                result.append({**claim, 'text': resolution['value']})
    return result


def statement_catalog(claims,role):
    return {s['id']:s for c in claims or () for s in c.get(STATEMENT_FIELD,[]) if s.get('role')==role}


def statement_anchors(claims):
    result={}
    for claim in claims or ():
        for row in claim.get(STATEMENT_FIELD,[]):
            anchor=row['coverage']['source_id'];prior=result.setdefault(row['role'],anchor)
            if prior!=anchor:raise ValueError('Statement coverage is ambiguous')
    return result


def measurement_ids(sources,claims=(),role=''):
    return [s['source_id']+':'+m['source_occurrence'] for s in sources for m in s.get('measurements',[])]+list(statement_catalog(claims,role))


def size_edit_source(source):
    if source.get('role')=='size':
        return True
    observation=source.get('observation') or source.get('visual_evidence') or {}
    return (source.get('role')=='func' and 'measurement' in observation.get('reference_purposes',[])
            and any(m.get('measurement_kind')=='dimension' for m in source.get('measurements',[])))


def whole_size_source(source):
    """A single product span can answer size. A diagram measuring only parts cannot."""
    if not size_edit_source(source):
        return False
    marks = [m for m in source.get('measurements', []) if m.get('measurement_kind')=='dimension']
    return not marks or any(_span_owner(source,m)=='product' and not re.search(
        r'\bunder[- ]\w+[- ](?:storage[- ])?(?:space|clearance|gap)\b', m.get('source_label') or '', re.I) for m in marks)


def alternate_size_diagram(role, edit_id, sources):
    if not role.startswith('size_'):
        return None
    original = next((s for s in sources if s['source_id'] == edit_id), {})
    if not size_edit_source(original):
        return None
    return next((s['source_id'] for s in sources if s['source_id'] != edit_id
                 and whole_size_source(s) and s.get('measurements')
                 and (not original.get('source_sha256') or s.get('source_sha256') != original['source_sha256'])), None)


def optional_source_marks(role, edit_id, sources):
    if role.split('_', 1)[0] == 'func':
        return any(s['source_id'] == edit_id and s.get('measurements') for s in sources)
    return alternate_size_diagram(role, edit_id, sources) is not None


def _span_label(row):
    text = us_measurement_text(str(row['source_label']).replace('_', ' '))
    for q in extract_measurements(text):
        text = text.replace(q['raw_text'], ' ')
    return ' '.join(text.strip(' :()/-').lower().split())


def _printed_unit_span(line):
    """Two explicitly paired unit labels can describe one physical span."""
    values = extract_measurements(line)
    if len(values) != 2 or values[0]['kind'] != values[1]['kind'] or values[0]['kind'] not in {'length_mm','weight_g'}:
        return None
    metric = next((v for v in values if v['unit'] in {'mm','cm','m','g','kg'}), None)
    imperial = next((v for v in values if v['unit'] in {'in','ft','oz','lb'}), None)
    if not metric or not imperial:
        return None
    a,b = (re.escape(v['raw_text']) for v in values)
    paired = re.search(a + r'(?:\s*/\s*' + b + r'|\s*\(\s*' + b + r'\s*\))', normalize_text(line), re.I)
    if not paired and not re.fullmatch(a+r'\s*\n\s*'+b,line.strip(),re.I):
        return None
    def rounding(value):
        number = value['number']
        if not re.fullmatch(r'\d+(?:\.\d+)?', number) or not Decimal(number):
            return Decimal(0)
        step = Decimal(value['canonical_value']) / Decimal(number)
        return step.scaleb(Decimal(number).as_tuple().exponent) / 2
    delta = abs(Decimal(metric['canonical_value']) - Decimal(imperial['canonical_value']))
    precision = [rounding(v) for v in values]
    # Both figures are printed on the same mark. Allow a one-place rounding
    # discrepancy only when it is also below half a percent of the span.
    smaller = min(Decimal(v['canonical_value']) for v in values)
    tolerance = max(sum(precision), min(2 * max(precision), smaller * Decimal('.005')))
    return imperial['canonical_pair'], {v['canonical_pair'] for v in values}, delta <= tolerance


def _title_measurements(claims):
    from .copy_measurements import _records
    spans = {}
    for claim in claims:
        if claim.get('field_path') != 'product.title':
            continue
        for record in _records(str(claim.get('text') or '')):
            if record['axis'] not in _DIMENSION_AXES.values() or record['relations']:
                continue
            quantities = extract_measurements(record['text'])
            if len(quantities) == 1 and quantities[0]['kind'] == 'length_mm':
                value = quantities[0]
                if Decimal(value['canonical_value']) > 0 or record['owner'] == 'clearance':
                    spans.setdefault((record['owner'],record['axis']), []).append((value,claim))
    return spans


def _selected_image_value(source, row, claims):
    """Use current structured values only for the same explicit object and axis."""
    from .copy_measurements import _axis
    label = _span_label(row)
    subject = re.split(r'\b(?:from|between)\b', label, maxsplit=1, flags=re.I)[0].strip()
    axis = str(row.get('axis_hint') or '').casefold() or _axis(subject)
    if axis not in _DIMENSION_AXES.values() or row.get('measurement_kind') == 'capacity':
        return None
    owner = _span_owner(source, row, subject)
    for claim in claims:
        if claim.get('field_path') in {'product.specs.tree_type', 'product.specs.plant_type'}:
            subtype = re.sub(r'^[^:]+:\s*', '', claim.get('text', '')).strip()
            subject = re.sub(r'^' + re.escape(subtype) + r'\s+', '', subject, flags=re.I)
    # Unknown parts must not inherit the overall product's dimensions.
    if owner == 'product' and not re.fullmatch(
            r'(?:(?:overall|total|assembled|product|item|tree|cabinet|bed|frame)\s*)*(?:height|width|length|depth|diameter|thickness)?', subject, re.I):
        return None
    matches = _title_measurements(claims).get((owner,axis), [])
    if len({q['canonical_pair'] for q,_ in matches}) > 1:
        return None  # No unique title value for this span. Keep the legible original.
    if matches:
        quantity, claim = matches[0]
        return quantity, {k: claim[k] for k in ('evidence_id','field_path','text')}
    # The selected original already supplies this span. Lower-ranked
    # attributes and variant selectors cannot overwrite its visible label.
    return None


def printed_weight_read(assessment,source_id):
    """A literal inscription and its region on the selected original, without an inferred load scope."""
    read=assessment.get('read_text') if isinstance(assessment,dict) and assessment.get('status')=='supported' else None
    if not isinstance(read,dict) or read.get('source_id')!=source_id or read.get('rotation') not in (0,90,270):return None
    box=read.get('box');literal=read.get('printed_weight')
    if (not isinstance(box,list) or len(box)!=4 or not all(type(n) is int for n in box)
            or not (0<=box[0]<box[2]<=1000 and 0<=box[1]<box[3]<=1000) or not isinstance(literal,str)
            or len(literal)>32):
        return None
    # A stacked badge may put the unit on the line above the digits.
    prefix=re.fullmatch(r'\s*([a-z]+)\s+([\d]+(?:[.,]\d+)?)\s*',literal,re.I)
    if prefix:literal=f'{prefix[2]} {prefix[1]}'
    values=extract_measurements(literal)
    pair=_printed_unit_span(literal)
    remainder=literal
    for value in values:remainder=remainder.replace(value['raw_text'],'',1)
    if (values and all(v['kind']=='weight_g' and Decimal(str(v['canonical_value']))>0 for v in values)
            and re.fullmatch(r'[\s()/]*',remainder) and (len(values)==1 or pair and pair[2])):
        return {'text':literal.strip(),'box':box}


def measurement_source(direction, sources):
    """The selected attachment owning the diagram can differ from the product photograph."""
    presentation=direction.get('presentation') if isinstance(direction.get('presentation'),dict) else {}
    refs=direction.get('product_sources') or []
    owner=presentation.get('measurement_panel_source')
    candidate=next((s for s in sources if s['source_id']==owner and s.get('role')!='excluded_wrong_variant'),None)
    from .image_reference_context import valid_source_box
    visible=any(isinstance(mark,dict) and mark.get('part') and mark.get('text') and valid_source_box(mark.get('box'))
                for mark in presentation.get('visual_measurements') or ())
    if candidate and (size_edit_source(candidate) or visible and valid_source_box(presentation.get('measurement_panel'))):
        return owner
    return next((s['source_id'] for s in sources if refs and s['source_id']==refs[0] and size_edit_source(s)),None)


def _product_measurement_marks(presentation):
    from .image_reference_context import valid_source_box
    marks=presentation.get('visual_measurements')
    for mark in marks if isinstance(marks,list) else ():
        if not isinstance(mark,dict) or not valid_source_box(mark.get('box')):continue
        part=str(mark.get('part') or '').strip()
        if part and mark.get('text') and not re.search(
                r"\b(?:human|person|woman|man|scale figure|human silhouette|model height|shipping|packaging|carton|prop height)\b",part,re.I):
            yield mark


def original_measurement_panel(family,direction,sources,edit_id,diagram,assessment=None):
    presentation=direction.get('presentation') if isinstance(direction.get('presentation'),dict) else {}
    box=presentation.get('measurement_panel') if family=='size' else None
    owner=presentation.get('measurement_panel_source')
    panel_source=diagram if diagram and diagram['source_id']==owner else None
    from .image_reference_context import valid_source_box
    valid_box=valid_source_box(box)
    whole=[0,0,1000,1000]
    crop=({'source_id':owner,'source_sha256':panel_source['source_sha256'],'box':box}
          if valid_box and box!=whole and panel_source and panel_source.get('source_sha256') else None)
    if crop and owner==edit_id:
        selected=set(direction.get('measurement_ids') or ())
        def overlaps(a,b):
            return a[0]<b[2] and b[0]<a[2] and a[1]<b[3] and b[1]<a[3]
        wanted=[box];others=[]
        marks=panel_source.get('measurements',[])
        inside=[m for m in marks if valid_source_box(m.get('source_box')) and overlaps(m['source_box'],box)]
        for mark in marks:
            region=mark.get('source_box')
            if valid_source_box(region):
                # A second detached value for the same part and axis has no authority over this cell.
                competing=not overlaps(region,box) and any(m.get('axis_hint')==mark.get('axis_hint')
                    and _span_label(m)==_span_label(mark) and m['canonical_pair']!=mark['canonical_pair'] for m in inside)
                (wanted if not competing and owner+':'+mark['source_occurrence'] in selected else others).append(region)
        read=printed_weight_read(assessment,owner)
        if read:wanted.append(read['box'])
        wanted.extend(m['box'] for m in _product_measurement_marks(presentation))
        bounds=[min(b[0] for b in wanted),min(b[1] for b in wanted),
                max(b[2] for b in wanted),max(b[3] for b in wanted)]
        # Enclose selected inscriptions without crossing into another panel's readings.
        def includes_new_pixels(region):
            left,top=max(region[0],bounds[0]),max(region[1],bounds[1])
            right,bottom=min(region[2],bounds[2]),min(region[3],bounds[3])
            return left<right and top<bottom and (left<box[0] or top<box[1] or right>box[2] or bottom>box[3])
        if bounds!=box and not any(includes_new_pixels(b) for b in others):
            if bounds==whole:return whole,None
            box=bounds
            crop={**crop,'box':box}
    # An unbound rectangle is not a physical transformation of any attachment.
    # A normal uncropped primary diagram may describe its one complete product without a rectangle.
    instances = presentation.get('visible_instances') or []
    single_product = (diagram and box is None and not owner and presentation.get('scope')=='whole_product'
                      and (not instances or sum(v.get('depicts')=='independent_product' for v in instances if isinstance(v,dict))==1)
                      and not any(re.search(r'\b(?:collection|assortment|model comparison|compare models)\b',str(c.get('text','')),re.I)
                                  for c in diagram.get('claims',[])))
    panel=(box if crop and owner==edit_id else whole if box==whole or crop and diagram or single_product else None)
    return panel,crop


def panel_measurements(source, panel):
    marks=source.get('measurements',[])
    if panel==[0,0,1000,1000]:return marks
    return [m for m in marks if panel and (b:=m.get('source_box'))
            and panel[0]<=b[0]<b[2]<=panel[2] and panel[1]<=b[1]<b[3]<=panel[3]]


def measurement_authority(role, direction, sources, product_claims=(), *, original_diagram=None, assessment=None):
    """Select one explicit source kind; no missing-image fallback or invented endpoints."""
    family=role.split('_',1)[0];ids=direction.get('measurement_ids')
    if not isinstance(ids,list) or any(not isinstance(k,str) for k in ids) or len(ids)!=len(set(ids)):
        raise ValueError('measurement_ids must be unique child measurement identities')
    if family not in {'func','size'} and ids:raise ValueError('Main and scene do not render measurement labels')
    image={s['source_id']+':'+m['source_occurrence']:(s,m) for s in sources for m in s.get('measurements',[])}
    statements=statement_catalog(product_claims,role)
    if set(ids)-image.keys()-statements.keys():raise ValueError('Selected measurement has no current same-child source/permission')
    owner = measurement_source(direction,sources) if family=='size' else None
    edit_id = owner or next(iter(direction.get('product_sources') or ()),None)
    diagram = next((s for s in sources if owner and s['source_id']==owner),None)
    optional = optional_source_marks(role, edit_id, sources)
    if family=='size' and not ids and diagram is None:
        raise ValueError('Size needs selected, source-bound quantities')
    selected_statements=[statements[k] for k in ids if k in statements]
    if selected_statements and (family!='size' or len(selected_statements)!=len(ids)):
        raise ValueError('A statement size contract cannot mix statement and image measurements')
    panel,crop = original_measurement_panel(family,direction,sources,edit_id,diagram,assessment)
    whole_diagram = panel == [0,0,1000,1000]
    if diagram and whole_diagram and not selected_statements:
        ids=list(ids)
        for mark in diagram.get('measurements', []):
            key=edit_id+':'+mark['source_occurrence']
            if key in ids or not mark.get('axis_hint'):continue
            matched = _selected_image_value(diagram, mark, product_claims)
            if matched and matched[0]['canonical_pair'] != mark['canonical_pair']:ids.append(key)
    groups=[];annotation=None
    if selected_statements:
        annotations={row.get('annotation_mode') for row in selected_statements}
        if len(annotations)!=1 or not annotations<=ANNOTATION_MODES:raise ValueError('Select one explicit statement annotation mode')
        annotation=next(iter(annotations))
        for row in selected_statements:
            if row.get('origin_kind')!='product_statement':raise ValueError('Invalid statement source kind')
            quantity=_statement_quantity(row['source_value'])
            groups.append({'id':row['id'],'origin_kind':'product_statement','annotation_mode':annotation,
                'source_text':row['source_value'],'measured_part':row['label'],'axis':row['axis'],'subject':row['subject'],
                'evidence_type':'declared_product_specification','kind':'measurement','canonical_value':quantity['canonical_pair'],
                'render_text':row['render_text'],
                'measurement_role':'declared_dimension','statement_evidence':deepcopy(row)})
        mode='product_statement'
    else:
        grouped = set()
        for key in ids:
            source,row=image[key]
            box=row.get('source_box')
            bounds=crop['box'] if crop and source['source_id']==crop['source_id'] else None
            if (box and bounds and (box[2]<=bounds[0] or box[0]>=bounds[2] or box[3]<=bounds[1] or box[1]>=bounds[3])):
                continue
            aliases = []
            selected = _selected_image_value(source, row, product_claims)
            pair = _printed_unit_span(row['source_label']) if '/' in row['source_label'] or '(' in row['source_label'] else None
            if pair and not pair[2] and not selected:
                raise ValueError('Conflicting printed units on one original span: ' + row['source_label'])
            if pair and re.fullmatch(r'ocr_\d+_\d+', row['source_occurrence']):
                occurrence = row['source_occurrence'].rsplit('_',1)[0]
                same = [m for m in source['measurements'] if m['source_occurrence'].rsplit('_',1)[0]==occurrence
                        and m['source_label']==row['source_label'] and m['canonical_pair'] in pair[1]]
                if len(same)==2 and {m['canonical_pair'] for m in same}==pair[1]:
                    row=next(m for m in same if m['canonical_pair']==pair[0])
                    key=source['source_id']+':'+row['source_occurrence']
                    if key in grouped:continue
                    grouped.add(key)
                    aliases=[source['source_id']+':'+m['source_occurrence'] for m in same]
            groups.append({'id':key,'source_id':source['source_id'],'source_text':row['text'],
                **({'source_box':box} if box else {}),
                'measured_part':row['source_label'],'axis':row['axis_hint'],'evidence_type':row['evidence_type'],'kind':'measurement',
                'canonical_value':row['canonical_pair'],'render_text':row['source_label'] if aliases else row.get('raw_text') or row['text'],
                'confidence':row.get('confidence') or 'source_visible',
                'measurement_role':'load_capacity' if row['measurement_kind']=='capacity' else row['measurement_kind']})
            if aliases:groups[-1]['equivalent_source_ids']=aliases
            if selected:
                quantity, evidence = selected
                groups[-1].update(canonical_value=quantity['canonical_pair'], render_text=us_measurement_text(quantity['text']),
                                  fact_value_evidence=evidence)
        if diagram:
            from .copy_measurements import _axis
            bounds = crop['box'] if crop and crop['source_id'] == edit_id else [0,0,1000,1000]
            for mark in _product_measurement_marks(direction.get('presentation') or {}):
                box = mark['box']; part = str(mark.get('part') or '').strip(); literal = str(mark.get('text') or '').strip()
                if not (bounds[0]<=box[0]<box[2]<=bounds[2] and bounds[1]<=box[1]<box[3]<=bounds[3]):continue
                values = extract_measurements(literal)
                pair = _printed_unit_span(literal)
                if not values or any(v['kind']!='length_mm' or Decimal(v['canonical_value'])<=0 for v in values):continue
                if len(values)!=1 and not (pair and pair[2]):continue
                quantity = next((v for v in values if pair and v['canonical_pair']==pair[0]),values[0])
                value = ' / '.join(literal.splitlines()) if pair and '\n' in literal else literal
                axis = _axis(part)
                matches=[g for g in groups if g.get('source_id')==edit_id and g.get('source_box') and
                       g['canonical_value']==quantity['canonical_pair'] and (not axis or not g.get('axis') or g['axis']==axis) and
                       g['source_box'][0]<box[2] and box[0]<g['source_box'][2] and
                       g['source_box'][1]<box[3] and box[1]<g['source_box'][3]]
                if matches:
                    if len(matches)==1 and not matches[0].get('fact_value_evidence') and matches[0]['measured_part']==literal:
                        matches[0].update(source_box=box,measured_part=part,axis=axis)
                    continue
                selected = _selected_image_value(diagram, {'source_label':part,'source_box':box,'axis_hint':axis},product_claims)
                group={'id':edit_id+':visual_'+input_revision_id([box,part])[:16],'source_id':edit_id,'source_box':box,
                       'source_text':value,'measured_part':part,'axis':axis,'evidence_type':'printed_on_original',
                       'canonical_value':quantity['canonical_pair'],'render_text':value,'measurement_role':'dimension',
                       'confidence':'source_visible','kind':'measurement'}
                if selected:
                    quantity,evidence=selected
                    group.update(canonical_value=quantity['canonical_pair'],render_text=us_measurement_text(quantity['text']),fact_value_evidence=evidence)
                if not selected and len(values)==1:
                    partner=next((g for g in groups if g.get('source_id')==edit_id and g.get('evidence_type')=='printed_on_original'
                        and not g.get('fact_value_evidence') and g.get('axis')==axis and axis
                        and (b:=g.get('source_box')) and b[0]<box[2] and box[0]<b[2] and b[1]<box[3] and box[1]<b[3]
                        and (units:=_printed_unit_span(g['render_text']+' / '+literal)) and units[2]),None)
                    if partner:
                        partner['render_text']=partner['source_text']=partner['render_text']+' / '+literal
                        partner['equivalent_source_ids']=[partner['id'],group['id']]
                        partner['source_box']=[min(partner['source_box'][0],box[0]),min(partner['source_box'][1],box[1]),
                                               max(partner['source_box'][2],box[2]),max(partner['source_box'][3],box[3])]
                        continue
                groups.append(group)
        mode='source_image' if groups or diagram is not None else 'none'
    result = {'mode':mode,**({'annotation_mode':annotation} if annotation else {}),
        'render_text':list(dict.fromkeys(r['render_text'] for r in groups)),'measurement_groups':groups}
    if crop:result['reference_crop']=crop
    if family == 'func' and (optional or mode == 'source_image'):
        result['optional_source_marks'] = True
    elif family == 'size' and optional and mode == 'source_image' and not (
            diagram and whole_size_source(diagram) and whole_diagram and diagram.get('measurements') and
            all(edit_id+':'+m['source_occurrence'] in ids for m in diagram['measurements'])):
        result['optional_source_marks'] = True
    if diagram is not None and mode == 'source_image':
        # These are reading aids, never extra captions or an exhaustive transcription. Overlapping
        # crops can repeat a label or read just its edge. The original pixels bind every occurrence.
        evidence=diagram
        if (original_diagram and size_edit_source(original_diagram) and diagram.get('source_sha256')
                and original_diagram.get('source_sha256') == diagram['source_sha256']):
            evidence=original_diagram
        reading_panel = crop['box'] if crop and crop['source_id']==edit_id else panel
        visible = panel_measurements(evidence,reading_panel)
        spans = [m for m in visible if m['measurement_kind'] == 'dimension' and not optional]
        quantities = {m['text']: m.get('raw_text') or m['text'] for m in spans}
        assigned = {key for group in groups for key in group.get('equivalent_source_ids', [group['id']])}
        listed = {g['source_text'] for g in groups if g.get('source_id') == edit_id}
        unassigned = [m for m in spans if m['text'] not in listed and edit_id+':'+m['source_occurrence'] not in assigned]
        named = {m['text'] for m in unassigned if m.get('axis_hint')}
        lookup = []
        for value in sorted({m['text'] for m in unassigned}):
            number, _, unit = value.rpartition(' ')
            if value in named or not any(v != value and v.endswith(' ' + unit) and number in v.rpartition(' ')[0] for v in quantities):
                lookup.append(quantities[value])
        limits = list(dict.fromkeys(m['source_label'] for m in visible
                                    if m['measurement_kind']=='capacity' and edit_id+':'+m['source_occurrence'] not in assigned))
        result['source_annotations'] = {'source_id': edit_id, 'dimension_hints': lookup, 'load_labels': limits,
                                        'measurement_panel': panel}
        readings=[{'text':m.get('raw_text') or m['text'],'box':m['source_box']} for m in visible
                  if m['measurement_kind']=='printed_weight' and m.get('source_box')]
        if crop:
            # Paddle can locate a whole paragraph rather than the weight symbol.
            # A crossing block is a reading aid, never a measurement of a neighbouring variant.
            left,top,right,bottom=reading_panel
            crossing = [m['source_label'] for m in evidence.get('measurements', [])
                         if m not in visible and m['measurement_kind'] in {'capacity','printed_weight'}
                         and (b:=m.get('source_box')) and b[0]<right and left<b[2] and b[1]<bottom and top<b[3]]
            # A whole diagram can be transcribed as one image block without word coordinates.
            # Use its literals only inside the exact single product panel that Paddle read.
            ocr=evidence.get('ocr_evidence') or {}
            hints=[line for line in ocr.get('lines',[]) if line in crossing]
            hints.extend(line for line in dict.fromkeys(crossing) if line not in hints)
            regions=ocr.get('regions') or []
            if (ocr.get('available') and printed_weight_read(assessment,edit_id)
                    and len(regions)==1 and regions[0].get('box')==reading_panel
                    and not (ocr.get('prior_reads') or ocr.get('whole_image_job_id'))):
                lines=ocr.get('lines') or []
                for index,line in enumerate(lines):
                    context=' '.join(lines[max(0,index-1):index+1])
                    if re.search(r'\b(?:shipping|packag(?:e|ing)|carton|(?:body|human|item|net|gross) weight)\b',context,re.I):
                        continue
                    hints.extend(re.findall(r'(?<![\w.])\d+(?:[.,]\d+)?\s*(?:lbs?|pounds?|kg|kilograms?|oz|ounces?)\b',line,re.I))
            if hints:result['source_annotations']['panel_weight_hints']=hints
        read=printed_weight_read(assessment,edit_id)
        if read and (not crop or (crop['box'][0]<=read['box'][0] and crop['box'][1]<=read['box'][1]
                                  and crop['box'][2]>=read['box'][2] and crop['box'][3]>=read['box'][3])):
            box=read['box']
            if not any(m['measurement_kind'] in {'capacity','printed_weight'} and (b:=m.get('source_box')) and
                       b[0]<box[2] and b[2]>box[0] and b[1]<box[3] and b[3]>box[1] for m in visible):
                # A located visual reading binds digits and unit. Require the original OCR
                # to corroborate the inscription within that same region before typesetting it.
                spans=list(evidence.get('ocr_evidence',{}).get('text_positions') or [])
                spans.extend({'text':c['text'],'box':c.get('label_box')} for c in diagram.get('claims',[]))
                localized=[(s['text'].strip(),tuple(b)) for s in spans if (b:=s.get('box')) and b[0]<box[2] and b[2]>box[0]
                           and b[1]<box[3] and b[3]>box[1]]
                literal=read['text']
                fold=lambda text: re.sub(r'\s+','',text.casefold())
                single=re.fullmatch(r'([\d.,]+)\s*([a-z]+)',literal,re.I)
                number_boxes={b for t,b in localized if single and t==single[1]}
                unit_boxes={b for t,b in localized if single and
                            re.sub(r'^ib(s?)$',r'lb\1',t.casefold())==single[2].casefold()}
                contained=lambda b:box[0]<=b[0] and box[1]<=b[1] and box[2]>=b[2] and box[3]>=b[3]
                split_mark=number_boxes.intersection(unit_boxes) or any(map(contained,number_boxes)) and any(map(contained,unit_boxes))
                if any(fold(t)==fold(literal) for t,b in localized) or split_mark:
                    readings.append(read)
                else:
                    result['source_annotations']['printed_weight_region']=box
        # Multiple located marks can carry the same load on different shelves.
        presentation=direction.get('presentation') or {}
        located_weights=list(_product_measurement_marks(presentation)) if (presentation.get('measurement_panel_source') or edit_id)==edit_id else ()
        for mark in located_weights:
            literal=printed_weight_read({'status':'supported','read_text':{
                'source_id':edit_id,'rotation':0,'box':mark['box'],'printed_weight':mark['text']}},edit_id)
            if not literal or not reading_panel:continue
            left,top,right,bottom=reading_panel
            x,y,r,b=mark['box']
            if left<=x<r<=right and top<=y<b<=bottom:
                matched = [g for g in groups if g.get('source_id')==edit_id and g.get('measurement_role')=='load_capacity'
                           and measurement_values_match(g['render_text'],literal['text']) and (area:=g.get('source_box'))
                           and area[0]<=x<r<=area[2] and area[1]<=y<b<=area[3]]
                if len(matched)==1 and sum(
                        measurement_values_match(other['text'],literal['text']) and
                        matched[0]['source_box'][0]<=other['box'][0]<other['box'][2]<=matched[0]['source_box'][2] and
                        matched[0]['source_box'][1]<=other['box'][1]<other['box'][3]<=matched[0]['source_box'][3]
                        for other in located_weights)==1:
                    matched[0].update(source_box=mark['box'], located_subject=mark['part'])
                    continue
                # This is the planner's exact inscription on the selected diagram.
                located={**literal,'part':mark['part']}
                readings=[old for old in readings if old!=literal]
                if located not in readings:readings.append(located)
        if readings:result['source_annotations']['printed_weights']=readings
        title_spans = [f"{owner} {axis}: {us_measurement_text(matches[0][0]['text'])}"
                       for (owner,axis),matches in _title_measurements(product_claims).items()
                       if len({q['canonical_pair'] for q,_ in matches}) == 1]
        if title_spans:
            result['source_annotations']['title_spans'] = title_spans
    return result


def _raw_statement(raw,rule,field,facts):
    """Whole direct attributes or explicitly labelled axes, never title/variation inference."""
    from products.generic_extractors import detail_rows,norm_key
    direct={norm_key(k) for k in rule['source_fields']};tuples={norm_key(k) for k in rule.get('tuple_fields',[])}
    rows=[]
    for group,label,value in detail_rows(raw):
        if re.search(r'package|packaging|shipping|carton',label,re.I):continue
        if norm_key(label) in direct:projected=value
        elif norm_key(label) in tuples:projected=dimension_axes(value,source_field=label).get(field)
        else:continue
        if not projected:continue
        amount=_statement_quantity(projected)
        rows.append({'group':group,'field':label,'value':value,'projected':projected,'amount':amount})
    if not rows or len({r['amount']['canonical_pair'] for r in rows})!=1:
        raise ValueError('Statement needs consistent explicit same-child raw attributes: '+field)
    row=sorted(rows,key=lambda r:(norm_key(r['field']) not in direct,r['field'],r['group']))[0]
    value=facts.get('product.specs.'+field,'');unit=facts.get('product.specs.'+field+'_unit','')
    try:current=_statement_quantity(str(value)+(' '+str(unit) if unit and not extract_measurements(value) else ''))
    except ValueError:
        # Older extraction kept a unitless scalar AND the exact labelled tuple.
        # Only that same tuple can supply the unit; never borrow from another field.
        full={facts.get('product.specs.dimensions'),facts.get('product.specs.physical_dimensions')}
        if (row['value']==row['projected'] or row['value'] not in full or unit
                or not re.fullmatch(r'\d+(?:\.\d+)?',str(value))
                or _statement_quantity(str(value)+' '+row['amount']['unit'])['canonical_pair']!=row['amount']['canonical_pair']):
            raise ValueError('Current fact does not bind the explicit raw dimension: '+field)
        current=row['amount']
    if current['canonical_pair']!=row['amount']['canonical_pair']:raise ValueError('Current and raw dimension conflict: '+field)
    return row,rows


def _events(job):
    path=Path(job)/'job.json';metadata=read_json(path) if path.is_file() else {}
    rows=metadata.get('measurement_decisions',[])
    if not isinstance(rows,list) or any(not isinstance(r,dict) or r.get('schema')!='measurement-source-permission-v1' for r in rows):
        raise ValueError('Invalid measurement permission history')
    if len({r['decision_id'] for r in rows})!=len(rows):raise ValueError('Duplicate measurement decision ID')
    for row in rows:
        proof={'request':row['request'],'job_sha256':row['before_job_sha256'],'data':row['data']}
        if (input_revision_id(proof)!=row['proposal_sha256'] or row['request_fingerprint']!=input_revision_id({
                'request':row['request'],'proposal_sha256':row['proposal_sha256'],'reason':row['reason']})):
            raise ValueError('Measurement authorization identity changed')
    return rows


def _material(job,plugin,request):
    from .job import load_job
    from .product_family import read_product_family
    from .run_scope import read_run_scope
    from .final_source_intents import selected_task_source_intents
    from .image_reference_context import has_visible_product_evidence
    from .visual_semantics import source_fact_records
    from .source_fetch.apify_client import returned_asin
    metadata=load_job(job);child_id=request['child'];role=request['role']
    if (metadata['category_id']!=plugin.category_id or not re.fullmatch('[A-Z0-9]{10}',child_id)
            or child_id not in read_run_scope(job)['selected_children']):
        raise ValueError('Measurement permission is outside this category/child scope')
    family=read_product_family(job);child=next(c for c in family['family']['children'] if c['asin']==child_id)
    from .source_fetch.apify import raw_source_directory
    facts=source_fact_records(child);source=family['source']
    raw_path=raw_source_directory(job,metadata.get('marketplace','US'))/(child_id+'.json')
    raw_sha=source.get('raw_sha256',{}).get(child_id)
    if not raw_sha or file_sha256(raw_path)!=raw_sha:raise ValueError('Statement raw source is missing or changed')
    raw=read_json(raw_path)
    if returned_asin(raw)!=child_id:raise ValueError('Statement raw source belongs to another child')
    definitions=plugin.merged_config().get('image_generation',{}).get('statement_measurements',{})
    if not isinstance(definitions,dict):raise ValueError('Invalid statement field declarations')
    fields=request['fields']
    if (not isinstance(fields,list) or not fields or len(fields)>4
            or any(not isinstance(f,str) or f not in definitions or f not in _DIMENSION_AXES for f in fields)
            or len(set(fields))!=len(fields)):
        raise ValueError('Choose only explicitly declared structured dimension fields')
    labels=request.get('labels',{})
    if (not isinstance(labels,dict) or labels and (request.get('annotation_mode')!='declared_diagram' or set(labels)!=set(fields))):
        raise ValueError('Explicit diagram labels must cover exactly the selected dimension fields')
    images=selected_task_source_intents(job,plugin=plugin,child=child_id)
    matches=[s for s in images if f"source_{int(s['source_index']):02d}"==request['source_id']]
    if len(matches)!=1 or not has_visible_product_evidence(matches[0].get('visual_evidence') or {}):
        raise ValueError('Statement size still requires a usable same-child original product image')
    image=matches[0];image_path=resolve_job_owned_path(job,image['source_path'])
    if file_sha256(image_path)!=image['source_sha256']:raise ValueError('Statement coverage image changed')
    statements=[]
    for field in fields:
        rule=definitions[field]
        if (not isinstance(rule,dict) or set(rule)-{'subject','axis','label','source_fields','tuple_fields'}
                or not {'subject','axis','label','source_fields'}<=set(rule) or rule['subject']!='product'
                or rule['axis']!=_DIMENSION_AXES[field] or not isinstance(rule['label'],str)
                or not re.fullmatch(r'Declared [A-Za-z -]{1,60} '+rule['axis'],rule['label'])
                or not isinstance(rule['source_fields'],list) or not rule['source_fields']
                or any(not isinstance(k,str) or not k for k in rule['source_fields'])
                or not isinstance(rule.get('tuple_fields',[]),list)
                or any(not isinstance(k,str) or not k for k in rule.get('tuple_fields',[]))):raise ValueError('Invalid category statement declaration')
        fact_id='product.specs.'+field;value=facts.get(fact_id,'');source_row,evidence=_raw_statement(raw,rule,field,facts)
        render=statement_render_text(rule,source_row['projected'],request.get('annotation_mode','text_only'),labels.get(field))
        statements.append({'field_path':fact_id,'subject':rule['subject'],'axis':rule['axis'],'label':rule['label'],
            'source_field':source_row['field'],'source_value':source_row['projected'],'fact_value':value,
            'source_attribute_value':source_row['value'],'render_text':render,
            'source_attributes':[{k:r[k] for k in ('group','field','value','projected')} for r in evidence],
            'canonical_pair':source_row['amount']['canonical_pair'],'qualifiers':list(measurement_qualifiers(source_row['projected'])),
            'raw_source':{'path':raw_path.relative_to(job).as_posix(),'sha256':raw_sha},'child':child_id})
    return {'scope':{k:metadata.get(k) for k in ('created_at','seed_asin','category_id','brand','sku_prefix','marketplace')},
        'child':child_id,'role':role,'annotation_mode':request.get('annotation_mode','text_only'),
        'facts_revision':input_revision_id(facts),'statements':statements,
        'coverage':{'source_id':request['source_id'],'source_sha256':image['source_sha256'],'source_intent_revision_id':image['input_revision_id']}}


def configure_statement_measurements(job_dir,plugin,request,*,apply=False,proposal_sha256='',decision_id='',reason=''):
    """Explicit local job input, not a new fact, model call or approval."""
    from .status import job_run_lock
    from .visual_design_kit import require_current_plan_contract
    from .job import load_job
    job=Path(job_dir).resolve()
    if (not isinstance(request,dict) or request.get('action') not in {'authorize','revoke'}
            or set(request)-({'child','role','action','source_id','fields','annotation_mode','labels'} if request['action']=='authorize' else {'child','role','action'})
            or not ({'child','role','action','source_id','fields'} if request['action']=='authorize' else {'child','role','action'})<=set(request)
            or request.get('annotation_mode','text_only') not in ANNOTATION_MODES
            or not isinstance(request.get('child'),str) or not isinstance(request.get('role'),str)
            or not re.fullmatch(r'size(?:_\d{2,})?',request['role'])):raise ValueError('Explicit size-only measurement source request required')
    def prepare():
        require_current_plan_contract(job);metadata=load_job(job)
        from .run_scope import read_run_scope
        if metadata['category_id']!=plugin.category_id or request['child'] not in read_run_scope(job)['selected_children']:raise ValueError('Foreign measurement permission scope')
        data=_material(job,plugin,request) if request['action']=='authorize' else None
        if data:
            from .io import read_jsonl
            path=job/'reports/visual_design_kits_v21.jsonl'
            if path.is_file():
                child=next((r for r in read_jsonl(path) if r['child']==request['child']),None)
                if child:
                    slots=[s for s in child['output_inventory'] if s['role']==request['role']]
                    if len(slots)!=1 or slots[0]['source_id'] not in {'',request['source_id']}:raise ValueError('Permission cannot change or add a frozen role allocation')
            elif request['role']!='size':raise ValueError('An optional size role must already exist')
        proof={'request':request,'job_sha256':file_sha256(job/'job.json'),'data':data}
        return metadata,proof,input_revision_id(proof)
    if not apply:
        _,proof,digest=prepare();return {'status':'preview','proposal_sha256':digest,'permission':proof['data'],'requests_sent':0}
    if (not isinstance(decision_id,str) or not 1<=len(decision_id.strip())<=128
            or not isinstance(reason,str) or not 1<=len(reason.strip())<=2000
            or not isinstance(proposal_sha256,str) or not re.fullmatch('[0-9a-f]{64}',proposal_sha256)):
        raise ValueError('Apply requires decision ID, reason and current preview hash')
    with job_run_lock(job):
        fingerprint=input_revision_id({'request':request,'proposal_sha256':proposal_sha256,'reason':reason})
        existing=next((r for r in _events(job) if r['decision_id']==decision_id),None)
        if existing:
            if existing['request_fingerprint']!=fingerprint:raise ValueError('Measurement decision ID reused with different content')
            return {'status':'already_applied','requests_sent':0,'currentness_not_reasserted':True}
        metadata,proof,digest=prepare()
        if digest!=proposal_sha256:raise ValueError('Measurement proposal changed; refresh preview')
        event={'schema':'measurement-source-permission-v1','decision_id':decision_id,'request_fingerprint':fingerprint,
            'proposal_sha256':proposal_sha256,'before_job_sha256':proof['job_sha256'],
            'request':deepcopy(request),'data':proof['data'],'reason':reason,'at':utc_now()}
        metadata['measurement_decisions']=[*_events(job),event];write_json(job/'job.json',metadata,activation=True)
        return {'status':'applied','requests_sent':0,'decision_id':decision_id}


def statement_evidence(task):
    """Typed references for review and archival, never image-attachment identities."""
    authority=task.get('measurement_authority') or {};result={}
    if authority.get('mode')!='product_statement':return result
    for group in authority.get('measurement_groups',[]):
        evidence=group.get('statement_evidence') or {};identity=group.get('id')
        if (not isinstance(identity,str) or not identity.startswith('statement:') or identity in result
                or identity!=evidence.get('id') or evidence.get('child')!=task.get('child') or evidence.get('role')!=task.get('role')
                or group.get('annotation_mode') not in ANNOTATION_MODES or group.get('annotation_mode')!=evidence.get('annotation_mode')
                or authority.get('annotation_mode')!=group.get('annotation_mode') or group.get('origin_kind')!='product_statement'):
            raise ValueError('Statement identity/child/role binding changed')
        result[identity]=deepcopy(evidence)
    if not result:raise ValueError('Statement authority cannot be empty')
    return result


def current_statement_bindings(job_dir,child,category_id):
    from .plugin import load_plugin
    job=Path(job_dir).resolve();latest={}
    for event in _events(job):
        if event['request']['child']==child['asin']:latest[event['request']['role']]=event
    result=[]
    for role,event in latest.items():
        if event['request']['action']!='authorize':continue
        try:
            material=_material(job,load_plugin(category_id),event['request'])
            if material!=event['data']:continue
        except (ValueError,KeyError,OSError,StopIteration):continue  # Invalid permission grants no alternative authority.
        permission_id=input_revision_id({'decision_id':event['decision_id'],'data':material})
        for statement in material['statements']:
            result.append({**deepcopy(statement),'id':'statement:'+input_revision_id({'permission':permission_id,'field':statement['field_path']}),
                'origin_kind':'product_statement','annotation_mode':material['annotation_mode'],'role':role,'coverage':material['coverage'],
                'authorization':{'decision_id':event['decision_id'],'permission_id':permission_id}})
    return result
