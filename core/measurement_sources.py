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


def statement_catalog(claims,role):
    return {s['id']:s for c in claims or () for s in c.get(STATEMENT_FIELD,[]) if s.get('role')==role}


def statement_anchors(claims):
    result={}
    for claim in claims or ():
        for row in claim.get(STATEMENT_FIELD,[]):
            anchor=row['coverage']['source_id'];prior=result.setdefault(row['role'],anchor)
            if prior!=anchor:raise ValueError('Statement coverage is ambiguous')
    return result


def cutout_measurements(source,claims):
    """Read a cutout schedule by its product-size column, never by OCR box order."""
    lines=[c for c in source.get('claims',()) if c.get('type')=='source_visible' and '|' in c.get('text','')]
    owner=next((c for c in lines if re.search(r'\b(?:cut[ -]?out|wall opening)\b',c['text'],re.I)),None)
    if not owner:return None
    # Multiple lines can share one box. A row can have more heading cells than its neighbours.
    rows=[[s.strip() for s in c['text'].split('|')] for c in lines if c.get('label_box')==owner.get('label_box')]
    size=r'(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)'
    headers=[r for r in rows if sum(bool(re.fullmatch(size,v,re.I)) for v in r)>1]
    if not headers:return None
    if len(headers)!=1:return {}
    header=headers[0]
    sizes=[re.fullmatch(size,v,re.I) for v in header]
    sizes=sizes[next(i for i,v in enumerate(sizes) if v):]
    if not all(sizes) or not re.search(r'\bin(?:ch(?:es)?)?\b',' '.join(header),re.I):return {}
    candidates={tuple(map(Decimal,m.groups())) for c in claims
                if c.get('field_path') in {'product.title','product.specs.size'}
                for m in re.finditer(r'(?<![\d.])'+size+r'\s*(?:in(?:ch(?:es)?)?\b|")',c['text'],re.I)}
    indices=[i for i,m in enumerate(sizes) if tuple(map(Decimal,m.groups())) in candidates]
    if len(indices)!=1:return {}
    column=indices[0];model=sizes[column][0]
    result={}
    for cells in rows:
        axis=next((i for i,v in enumerate(cells) if re.fullmatch(r'(?:width|height|depth)\s*\(\s*in(?:ch(?:es)?)?\s*\)',v,re.I)),None)
        if axis is None or len(cells)-axis-1!=len(sizes):continue
        # A second named owner must not donate a width to the opening.
        if axis and not re.search(r'\b(?:cut[ -]?out|wall opening)\b',' '.join(cells[:axis]),re.I):continue
        label=re.match(r'\w+',cells[axis])[0].lower()
        value=cells[axis+1+column]
        if not re.fullmatch(r'\d+(?:\.\d+)?',value) or not Decimal(value):continue
        literal=value+' in'
        parsed=extract_measurements(literal)
        if len(parsed)!=1:continue
        qty=parsed[0]
        occurrence='cutout_'+label+'_'+input_revision_id([header,cells,column])[:16]
        key=source['source_id']+':'+occurrence
        result[key]={'source_occurrence':occurrence,'source_label':'Cutout '+label,'axis_hint':label,
            'source_box':owner.get('label_box'),'view':model,'text':model+' / cutout '+label+' / '+literal,
            'canonical_pair':qty['canonical_pair'],'raw_text':'Cutout '+label+': '+literal,
            'evidence_type':'ocr_text_label','measurement_kind':'dimension'}
    return {k:m for k,m in result.items() if sum(x['axis_hint']==m['axis_hint'] for x in result.values())==1}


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


def diagram_context(child, source, authority):
    """Describe what can be named without changing any selected reading."""
    from .product_family import fact_resolutions
    # Match the printed unit as well as the amount. A 6 ft height and
    # a 72 in spread are numerically equivalent, but describe different spans.
    printed={m.get('text') for m in source.get('measurements', ())
             if m.get('measurement_kind')=='dimension' and _span_owner(source,m)=='product'
             and not m.get('axis_hint')}
    axes={}
    for record in fact_resolutions(child).get('dimensions',{}).get('evidence',()):
        field=record.get('field','')
        if record.get('owner')!='product' or re.search(r'package|shipping|carton',field,re.I):
            continue
        for name,value in dimension_axes(record.get('value',''),source_field=field).items():
            if name not in _DIMENSION_AXES:
                continue
            try:
                key=_statement_quantity(value)['canonical_pair']
            except ValueError:
                continue
            axes.setdefault(_DIMENSION_AXES[name],{})[key]=value
    overall={axis:value for axis,values in axes.items() if len(values)==1
             for key,value in values.items() if value in printed and sum(key in v for v in axes.values())==1}
    context={'overall_axes':overall} if overall else {}
    unnamed=[]
    for mark in authority['measurement_groups']:
        if (mark['measurement_role']!='dimension' or mark.get('axis') or mark.get('fact_value_evidence')
                or mark['source_text'] in overall.values() or mark['source_text'] not in printed):
            continue
        if not _span_label({'source_label':mark['measured_part']}):
            unnamed.append(mark['render_text'])
    if unnamed:
        context['position_only']=list(dict.fromkeys(unnamed))
    return context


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


def dimension_inscription(literal):
    """Read a physical span as a unit. A tolerance belongs to its nominal dimension."""
    def readings(text):
        values=extract_measurements(text)
        if not values or any(v['kind']!='length_mm' or Decimal(v['canonical_value'])<=0 for v in values):
            return []
        if len(values)==1:
            return values if '±' not in literal or normalize_text(text)==normalize_text(values[0]['raw_text']) else []
        pair=_printed_unit_span(text)
        if not pair or not pair[2]:return []
        return sorted(values,key=lambda v:v['canonical_pair']!=pair[0])
    if '±' not in literal:return readings(literal)
    pattern=r'(?<![\d.])(\d+(?:\.\d+)?)\s*±\s*(\d+(?:\.\d+)?)'
    nominal=readings(re.sub(pattern,r'\1',literal))
    tolerance=readings(re.sub(pattern,r'\2',literal))
    if literal.count('±')==len(nominal)==len(tolerance) and len(re.findall(pattern,literal))==len(nominal):
        return nominal
    return []


def title_measurements(claims):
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
    matches = title_measurements(claims).get((owner,axis), [])
    if len({q['canonical_pair'] for q,_ in matches}) > 1:
        return None  # No unique title value for this span. Keep the legible original.
    if matches:
        quantity, claim = matches[0]
        return quantity, {k: claim[k] for k in ('evidence_id','field_path','text')}
    # The selected original already supplies this span. Lower-ranked
    # attributes and variant selectors cannot overwrite its visible label.
    return None



def measurement_authority(role, source, product_claims=()):
    """Project the bound photograph. Only explicit child statements can supply a separate scale."""
    family=role.partition('_')[0]
    sid=source['source_id']
    statements=statement_catalog(product_claims,role) if family=='size' else {}
    selected_statements=[st for st in statements.values() if st['coverage']['source_id']==sid]
    if family=='size' and not selected_statements and not size_edit_source(source):
        raise ValueError('Size needs its diagram or an approved same-child measurement')
    table=cutout_measurements(source,product_claims) or {} if family=='func' else {}
    table_ids=set(table)
    marks=source.get('measurements') or [] if family in {'func','size'} else []
    image={sid+':'+row['source_occurrence']:(source,row) for row in marks}
    image.update({key:(source,m) for key,m in table.items()})
    ids=list(image)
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
            aliases = []
            selected = None if key in table_ids else _selected_image_value(source, row, product_claims)
            pair = _printed_unit_span(row['source_label']) if '/' in row['source_label'] or '(' in row['source_label'] else None
            if pair and not pair[2] and not selected:
                continue  # Contradictory transcription cannot override the photographed span.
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
            if key in table_ids:groups[-1]['view']=row['view']
            if aliases:groups[-1]['equivalent_source_ids']=aliases
            if selected:
                quantity, evidence = selected
                groups[-1].update(canonical_value=quantity['canonical_pair'], render_text=us_measurement_text(quantity['text']),
                                  fact_value_evidence=evidence)

        mode='source_image' if family=='size' else 'optional'
    return {'mode':mode,'annotation_mode':annotation,'measurement_groups':groups}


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


def _field_statement(raw,raw_path,raw_sha,child_id,field,rule,facts,mode,label=None):
    if (not isinstance(rule,dict) or set(rule)-{'subject','axis','label','source_fields','tuple_fields'}
            or not {'subject','axis','label','source_fields'}<=set(rule) or rule['subject']!='product'
            or rule['axis']!=_DIMENSION_AXES[field] or not isinstance(rule['label'],str)
            or not re.fullmatch(r'Declared [A-Za-z -]{1,60} '+rule['axis'],rule['label'])
            or not isinstance(rule['source_fields'],list) or not rule['source_fields']
            or any(not isinstance(k,str) or not k for k in rule['source_fields'])
            or not isinstance(rule.get('tuple_fields',[]),list)
            or any(not isinstance(k,str) or not k for k in rule.get('tuple_fields',[]))):raise ValueError('Invalid category statement declaration')
    fact_id='product.specs.'+field;value=facts.get(fact_id,'');source_row,evidence=_raw_statement(raw,rule,field,facts)
    render=statement_render_text(rule,source_row['projected'],mode,label)
    return {'field_path':fact_id,'subject':rule['subject'],'axis':rule['axis'],'label':rule['label'],
        'source_field':source_row['field'],'source_value':source_row['projected'],'fact_value':value,
        'source_attribute_value':source_row['value'],'render_text':render,
        'source_attributes':[{k:r[k] for k in ('group','field','value','projected')} for r in evidence],
        'canonical_pair':source_row['amount']['canonical_pair'],'qualifiers':list(measurement_qualifiers(source_row['projected'])),
        'raw_source':{'path':raw_path,'sha256':raw_sha},'child':child_id}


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
    statements=[_field_statement(raw,raw_path.relative_to(job).as_posix(),raw_sha,child_id,field,definitions[field],
                   facts,request.get('annotation_mode','text_only'),labels.get(field)) for field in fields]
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
            from .visual_design_kit import VISUAL_DESIGN_KIT_ARTIFACT, _read_previous
            path=job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT
            if path.is_file():
                child=_read_previous(job,plugin.category_id,children={request['child']}).get(request['child'])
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


def current_statement_bindings(job_dir,child,category_id,*,sources=(),verified_raw=None,facts=None):
    from .plugin import load_plugin
    job=Path(job_dir).resolve();latest={}
    for event in _events(job):
        if event['request']['child']==child['asin']:latest[event['request']['role']]=event
    result=[]
    # A verified field can label a product photograph, never create a ruler or override a diagram.
    if verified_raw and 'size' not in latest and sources and not any(map(size_edit_source,sources)):
        from .image_task_inputs import _role_sources
        image=next((s for s in _role_sources(sources,'main') if not s['observation'].get('shared_across_configurations')),None)
        if image:
            coverage={'source_id':image['source_id'],'source_sha256':image['source_sha256'],
                      'source_intent_revision_id':image['input_revision_id']}
            declarations=load_plugin(category_id).merged_config()['image_generation'].get('statement_measurements',{})
            title=title_measurements([{'field_path':'product.title','text':facts.get('product.title','')}])
            for field,rule in declarations.items():
                if field not in _DIMENSION_AXES or not facts.get('product.specs.'+field):continue
                try:entry=_field_statement(*verified_raw,child['asin'],field,rule,facts,'text_only')
                except ValueError:continue
                if any(not measurement_values_match(v['raw_text'],entry['source_value'])
                       for v,_ in title.get(('product',entry['axis']),())):continue
                entry.update(origin_kind='product_statement',annotation_mode='text_only',role='size',coverage=coverage)
                result.append({**entry,'id':'statement:'+input_revision_id(entry)})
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
