"""One declarative wire contract for initial plans, field repair and local validation."""
from __future__ import annotations
from copy import deepcopy
from functools import lru_cache
import json
from jsonschema import Draft202012Validator

from .design_reference_library import DEMONSTRATION_LAYOUT, GRAPHIC_COMPOSITION, MEASUREMENT_LAYOUT, PHOTO_COMPOSITION, PEOPLE_DIRECTION, STAGING, UNFRAMED_TEXT
from .image_reference_context import assigned_edit_original
from .measurement_sources import MEASUREMENT_PRECEDENCE, OPTIONAL_SOURCE_MARKS, SOURCE_ANNOTATION_RULE, optional_source_marks
WIRE_VERSION='planning-work-v11'
FUNCTION_VIEW_RULE=(
    'For function images, read the main view and each inset separately. Plan each visible demonstration '
    'with its contact and corresponding reflection, including a second action shown only in a detail. Preserve actions without OCR. Never stage a test for a printed property. '
    'Bind each supported property and action separately in display_copy. In a comparison, read all claims on the depicted child’s side, keeping its individual benefits without the competing side or verdict. Cite their evidence, '
    'joining wrapped words and keeping limits, units, step numbers and instructions together. Evidence IDs are citations, '
    'not reading order. Include the complete control scale in reference_uses, preserving its physical order. '
    'Bind each part, action or comparison option to its visible subject on the source. Its box locates the part, not new type. '
    'Include physical:source:feature:index facts for indexed parts. Use target:null for headings and whole-item claims. '
    'Keep checks and crosses with their options. Label visible working parts in an unlettered use view using confirmed facts. '
    'Distinguish a detail or material sample from a sold unit. Keep visible connections and gaps as photographed, '
    'even when the next step describes engagement. Never complete cropped parts.')


FIELD_PATHS={
    'presentation_components':('image_direction','presentation','components'),
    'presentation_scope':('image_direction','presentation','scope'),
    'visible_instances':('image_direction','presentation','visible_instances'),
    'matched_joints':('image_direction','presentation','matched_joints'),
    'measurement_panel':('image_direction','presentation','measurement_panel'),
    'measurement_panel_source':('image_direction','presentation','measurement_panel_source'),
    'measurement_panel_content':('image_direction','presentation','measurement_panel_content'),
    'visual_measurements':('image_direction','presentation','visual_measurements'),
    'detail_panel':('image_direction','presentation','detail_panel'),
    'product_state':('image_direction','presentation','state'),
    'visual_goal':('image_direction','visual_goal'),
    'placement':('image_direction','placement'),
    'supporting_view':('image_direction','supporting_view'),
    'reference_uses':('image_direction','reference_uses'),
    'product_sources':('image_direction','product_sources'),
    'measurement_ids':('image_direction','measurement_ids'),
    'environment_mode':('image_direction','environment_mode'),
    'design_transfer':('image_direction','design_transfer'),
    'display_copy':('display_copy',), 'retained_object_ids':('retained_object_ids',),
    'evidence_assessment':('evidence_assessment',),
}
DESIGN_FIELD_SCHEMAS={
    'photography_direction':{'lighting':{'enum':['role','source','soft_daylight','diffuse_studio']},'exposure':{'enum':['source','balanced']}},
    'typography_direction':{k:{'type':'string','minLength':1,'maxLength':2200} for k in ('font_family','title_style','body_style','numeric_style')},
    'graphic_direction':{**{k:{'type':'string','minLength':1,'maxLength':2200} for k in ('text_color','line_color','icon_color')},
        'icon_style':{'enum':['outline','filled']},'line_style':{'enum':['fine','medium']}},
}
ART_FIELDS={'audience_and_market','palette_direction',*DESIGN_FIELD_SCHEMAS}


def text(maximum=600):return {'type':'string','minLength':1,'maxLength':maximum}
def obj(properties,required=None):return {'type':'object','properties':properties,'required':list(properties) if required is None else list(required),'additionalProperties':False}
def array(items,minimum=0,maximum=100,unique=False):
    return {'type':'array','items':items,'minItems':minimum,'maxItems':maximum,**({'uniqueItems':True} if unique else {})}
def choices(values):return {'type':'string','enum':list(dict.fromkeys(values))}


def planner_guidance(category_id,roles,main_policy):
    """Advice for uncompleted planner work; never a retrospective design mandate."""
    from .plugin import load_plugin
    policy = load_plugin(category_id).merged_config().get('image_generation', {}) if category_id else {}
    families={role.split('_',1)[0] for role in roles}
    targets={r['target_id'] for r in policy.get('replaceable_staging',())}
    guidance=[*policy.get('planning_guidance', []), PEOPLE_DIRECTION,
              "Coordinate the palette within this child. Use visual_goal for the buyer's question and presentation.state "
              "for the observed product, action and contact. Plan the destination in placement, secondary styling in "
              "supporting_view and source coordinates only in reference fields. Choose the lead view for the demonstrated "
              "use. When a prop obscures how the product is built or supported, use a clear same-child view of that "
              "junction in reference_uses. Keep display props separate from what the buyer receives."]
    if families & {'main','scene','func'}:
        guidance.append(STAGING)
        if 'cabinet.contents' in targets:
            guidance.append("Restyle the furnished top and each occupied compartment, including in feature photos. "
                            "Keep each furnished with visibly different items and arrangements suited to its use. "
                            "The item type can recur. Preserve dividers, door travel and demonstrated capacity.")
        if 'bedding.textiles' in targets:
            guidance.append("When showing a furnished room, even in a feature comparison, use designed_environment. Restyle the pillows, layers and drape in supporting_view. "
                            "Preserve the photographed fabric samples, frame edges, openings and supports.")
    if 'main' in families and main_policy=='product_first_lifestyle':
        guidance.append('For lifestyle main views: ' + PHOTO_COMPOSITION)
    if families & {'func','size'}:
        guidance.extend([GRAPHIC_COMPOSITION, UNFRAMED_TEXT,
                         'Only display_copy selects printed strings. Write a factual headline or omit it. Preserve '
                         'qualifications and avoid stronger promises. Omit uncertain optional claims. If an unverified '
                         'limit is the sole purpose, mark just that view unresolved.'])
    return guidance


def retained_objects_schema(sources):
    owners = {o['object_id'] for s in sources for o in s['observation'].get('objects', [])
              if o.get('sale_membership') in {'product', 'included_accessory'}}
    owners.update(f['object_id'] for s in sources for f in s['observation'].get('product_features', []))
    return array(choices(sorted(owners)), unique=True)

def direction_schema(sources,art,design_references=(),staging_targets=(),*,role='',product_claims=()):
    from .measurement_sources import measurement_ids
    source_ids=[s['source_id'] for s in sources]
    measurements=measurement_ids(sources,product_claims,role)
    components=[f'{g}.{p}' for g,parts in (art or {}).get('palette_direction',{}).items() for p in parts]
    component_schema=choices(components if art is not None else staging_targets)
    refs=[r['source_id'] for r in design_references or []]
    instance={'location':text(140),'depicts':{'enum':['independent_product','detail_of_product','staging','included_accessory']}}
    if role.split('_',1)[0]=='scene':
        instance['contact']={'description':'Name the visible supports and the parts they join or touch. Use location only to find the unit on the original.'}
    placement={
        'main':'Show the verified product silhouette with breathing room in the permitted setting.',
        'scene':'Name the new large foreground and background elements and their positions relative to the product. Preserve the evidenced side by its visible joints and supports.',
        'func':'Recompose the photographs around the most informative action or part. Change which view dominates and the arrangement of supporting views. Preserve step order and paired comparisons.',
        'size':'Give measured parts, their endpoints and readings clear space. Keep the clearest supported viewing angle.'
    }
    return obj({'visual_goal':{'type':'string','minLength':1,'description':'Which product fact or operation does this view add to the gallery?'},
        'placement':{**text(450),'description':placement.get(role.split('_',1)[0],'Describe the new position and scale of each subject.')},
        'supporting_view':{**text(450),'description':'Describe lighting, loose contents and any needed change of demonstrator and wardrobe for the planned views. Keep typography in display_copy.'},
        'reference_uses':{**array(obj({'source_id':choices(source_ids),
            'use':{'enum':['same_state','state_independent','state_comparison','conflicting_state']},
            'subject':{'type':'string','minLength':1}, 'box':array({'type':'integer','minimum':0,'maximum':1000},4,4)},
            required=('source_id','use','subject')),0,32),
            'description':'Bind each supporting subject, action or state to its own original and complete area. For before/after use state_comparison on a photo showing both states, or separate regions for each. For every detail, choose clean rectangular bounds inside decorative borders when all contacts, hands, supports, endpoints, readings and arrows fit. Otherwise preserve the wider evidence and leave the decorative surround out of the new layout.'},
        'presentation':obj({'scope':{'enum':['whole_product','detail_only']},'state':{**text(600),'description':'Name the sold part, where it attaches on the product, and what it contacts or does. Record evidenced faces, assembly and visible extent. Include category parts only when evidenced. Describe the physical action and actual operated part. Source artwork belongs only in original-image locators. Future uses are not depicted actions.'},
                            'measurement_panel':({**array({'type':'integer','minimum':0,'maximum':1000},4,4),
                                'description':'Coordinates [left,top,right,bottom] in thousandths of measurement_panel_source. On that comparison original only, include all evidenced states of this child and their endpoints, excluding other variants. For disjoint states use their selected markings and identified subjects on the full reference rather than cropping through a different variant. Keep single-product diagrams whole.'}
                                if role.split('_',1)[0]=='size' else {'type':'null'}),
                            'measurement_panel_source':({**choices(source_ids),'description':'Exact original containing this panel. Its ID and crop select the measurement attachment directly.'}
                                if role.split('_',1)[0]=='size' else {'type':'null'}),
                            'measurement_panel_content':{'enum':['complete_product','measurement_only',None],
                                'description':'For a partial crop say complete_product only when the cropped panel itself shows the current product and its marks. A table cell or a label without the product is measurement_only.'},
                            'detail_panel':{'anyOf':[obj({'source_id':choices(source_ids),
                                'box':array({'type':'integer','minimum':0,'maximum':1000},4,4),
                                'use':{'enum':(['selected_product'] if role.split('_',1)[0] in {'main','scene'} else ['standalone_photo','locator','selected_product'])}},required=['source_id','box']),{'type':'null'}],
                                'description':'Use selected_product on the edit base to isolate a single item and action from a comparison or series. Use reference_uses for paired states. For the lead close-up choose standalone_photo, retaining its complete physical evidence within straight photo bounds where possible. Its caption box is separate. Only add an overview when it locates a different surface or action. Use locator for an object remaining in its surrounding photograph. A cursor may locate a control but cannot demonstrate physical contact.'} if not role or role.split('_',1)[0] in {'main','scene','func'} else {'type':'null'},
                            'matched_joints':({**array(obj({'source_id':choices(source_ids),'box':array({'type':'integer','minimum':0,'maximum':1000},4,4),
                                'mark':text(12),'action':text(160)},required=['source_id','box','action']),0,32),
                                'description':'For a photographed pair of mating ends, box both ends together including their faces, shaft, labels and arrow. An assembled hinge or single fitting belongs in the ordinary detail photograph. Describe which end carries the shaft and the motion. Transcribe mark only when the same character can be read on both ends, including rotated labels. An unreadable character leaves the photograph and action intact.'} if role.split('_',1)[0]=='func' else {'type':'null'}),
                            'visual_measurements':({**array(obj({'text':text(40),'part':text(120),
                                'box':array({'type':'integer','minimum':0,'maximum':1000},4,4)}),0,32),
                                'description':'Locate each clearly printed size or load whose part or position is missing from the measurement IDs. Give its exact number, unit, part and box on this child. Register repeated loads separately at each marked shelf or surface. Omit unclear figures.'}
                                if role.split('_',1)[0]=='size' else {'type':'null'}),
                            'components':array(component_schema,0,64,True),
                            'visible_instances':{**array(obj(instance,required=['location','depicts']),1,100,True),'description':'Locate each instance retained in the output on the edit base. The list contains the selected units and their details. Describe any excluded source instances in state only. Count each independent retained unit once.'}},required=['scope','state','components']),
        'product_sources':{**array(choices(source_ids),1,max(1,len(source_ids)),True),
                           'description':'First select the edit photograph supporting the intended product view. A whole-item locator can establish identity while a supplemental photograph supplies the dominant detail. Assign each photograph its subject and visible use.'},
        'measurement_ids':array(choices(measurements),0,max(1,len(measurements)),True),
        'design_transfer':array(obj({'reference_id':choices(refs),'inherit':text(350),'adapt':text(350)}),0,max(1,len(refs))),
        'environment_mode':{'enum':['designed_environment','graphic_canvas','source_setting']}},
        required=['visual_goal','presentation','product_sources','measurement_ids','design_transfer','environment_mode'])


def copy_schema(sources,claims=()):
    from .visual_design_kit_compiler import _available_claims
    from .image_reference_context import has_visible_product_evidence
    available=_available_claims(sources,claims)
    targets=[obj({'source_id':{'const':s['source_id']},'feature_id':choices([f['feature_id'] for f in s['observation']['product_features']])})
             for s in sources if has_visible_product_evidence(s['observation']) and s['observation'].get('product_features')]
    photos = [s['source_id'] for s in sources if has_visible_product_evidence(s['observation'])]
    if photos:
        visible = obj({'source_id':choices(photos), 'subject':text(160),
                       'box':array({'type':'integer','minimum':0,'maximum':1000},4,4),
                       'mark':{'enum':['check','cross']}}, required=['source_id','subject'])
        visible['dependentRequired'] = {'mark':['box']}
        targets.append(visible)
    binding=obj({'text':text(240),'evidence_ids':array(choices(available),1,max(1,len(available)),True),
                 'target':{'anyOf':[{'type':'null'},*targets]}})
    return obj({'title':{'anyOf':[{'type':'null'},binding]},'labels':array(binding,0,32)})


def brief_schema(role,sources,art,claims=(),design_references=(),*,bound=False,staging_targets=(),anchor=''):
    properties={'role':{'const':role},'image_direction':direction_schema(sources,art,design_references,staging_targets,role=role,product_claims=claims),
        'evidence_assessment':obj({'status':{'enum':['supported','unresolved']},'reason':text(600),
            **({'read_text':obj({'source_id':choices([s['source_id'] for s in sources]),
                'box':array({'type':'integer','minimum':0,'maximum':1000},4,4),
                'rotation':{'enum':[0,90,270]},
                **({'printed_weight':{**text(32),'description':'Exact positive number and unit on a legible standalone product weight symbol in this box, even when OCR missed it. Exclude packaging, item mass, people, and other variants.'}}
                   if role.split('_',1)[0]=='size' else {})},required=['source_id','box','rotation'])} if role.split('_',1)[0] in {'size','func'} else {})},
            required=['status','reason']),
        'retained_object_ids':retained_objects_schema(sources)}
    required=list(properties)
    if role.split('_',1)[0] in {'func','size'}:
        properties['display_copy']=copy_schema(sources,claims);required.append('display_copy')
    else:
        properties['display_copy']={'const':{'title':None,'labels':[]}}
    if role.split('_',1)[0]=='func':
        properties={'role':properties.pop('role'),'display_copy':properties.pop('display_copy'),**properties}
    if bound:
        properties['source_id']=choices(s['source_id'] for s in sources);required.append('source_id')
    result=obj(properties,required)
    family=role.split('_',1)[0]
    if family=='size' and any(s['source_id']==anchor and assigned_edit_original(role,s) for s in sources):
        properties['image_direction']['properties']['product_sources']['prefixItems']=[{'const':anchor}]
    if bound:return result
    # Project the compiler's existing relations into the model's choices, before it writes a draft.
    def props(**fields):return {'properties':fields}
    def base_is(ids):return props(image_direction=props(product_sources={'prefixItems':[choices(ids)]}))
    rules=[]
    partial=[s['source_id'] for s in sources if s['observation'].get('product_extent') in {'detail','none'}]
    if partial:
        rules.append({'if':base_is(partial),'then':props(image_direction=props(presentation=props(scope={'const':'detail_only'})))})
    if family=='main':properties['image_direction']['properties']['presentation']['properties']['scope']={'const':'whole_product'}
    if family in {'main','scene'}:
        rules.append({'if':props(image_direction=props(presentation=props(scope={'const':'whole_product'}))),
            'then':props(retained_object_ids={'minItems':1})})
    if family=='func':
        for s in sources:
            features=s['observation'].get('product_features',[]);sid=s['source_id']
            for owner in sorted({f['object_id'] for f in features}):
                target={'type':'object',**props(source_id={'const':sid},feature_id=choices(f['feature_id'] for f in features if f['object_id']==owner))}
                caption={'type':'object',**props(target=target)}
                bindings={'anyOf':[props(title=caption),props(labels={'contains':caption})]}
                rules.append({'if':{**base_is([sid]),'allOf':[props(display_copy=bindings)]},
                    'then':props(retained_object_ids={'contains':{'const':owner}})})
    if rules:result['allOf']=rules
    return result


def art_schema(staging_targets=()):
    groups={}
    for identity in staging_targets:
        group,part=identity.split('.')
        groups.setdefault(group,{})[part]={'type':'string','pattern':'^#[0-9A-Fa-f]{6}$'}
    palette=obj({group:{**obj(parts,required=[]),'minProperties':1} for group,parts in groups.items()},required=[])
    return obj({'audience_and_market':{**text(2200),'description':"The current child's buyer and gallery concept: how light, materials, contrast and the sequence of shots present this product. Use the child palette for its individual views; assign positions only in placement."},'palette_direction':palette,
                **{name:obj(fields,required=[]) for name,fields in DESIGN_FIELD_SCHEMAS.items()}},required=['audience_and_market','palette_direction'])


@lru_cache(maxsize=128)
def _validator(serialized):return Draft202012Validator(json.loads(serialized))


def duplicate_issues(value,role='',path=''):
    errors=[{'kind':'contract','code':'duplicate_field','role':role,'path':path+'/'+str(key),'actual':key,
        'message':'Repeated JSON field is ambiguous'} for key in getattr(value,'repeated_keys',[])]
    entries=value.items() if isinstance(value,dict) else enumerate(value) if isinstance(value,list) else []
    for key,item in entries:errors.extend(duplicate_issues(item,role,path+'/'+str(key)))
    return errors


def schema_issues(value,schema,*,role='',prefix=''):
    errors=duplicate_issues(value,role,prefix)
    for error in sorted(_validator(json.dumps(schema,sort_keys=True)).iter_errors(value),key=lambda e:str(list(e.absolute_path))):
        path=prefix+'/'+ '/'.join(str(k).replace('~','~0').replace('/','~1') for k in error.absolute_path)
        actual=error.instance
        item={'kind':'contract','code':str(error.validator),'role':role,'path':path.rstrip('/') or '/',
            'actual':deepcopy(actual),'message':error.message[:1200]}
        if error.validator in {'enum','const'}:item['allowed_values']=error.validator_value if error.validator=='enum' else [error.validator_value]
        if error.validator=='additionalProperties' and isinstance(actual,dict):
            item['removable_paths']=[list(error.absolute_path)+[key] for key in actual if key not in error.schema.get('properties',{}) and key not in {'role','source_id','_wire_error'}]
        errors.append(item)
    return errors


def field_specs(role,sources,art,claims=(),refs=()):
    schema=brief_schema(role,sources,art,claims,refs,bound=True)
    result={}
    for identity,path in FIELD_PATHS.items():
        cursor=schema
        for field in path:cursor=cursor['properties'][field]
        result[identity]={'path':list(path),'schema':cursor}
    return result


def writable_fields(issues,*,semantic=False):
    if semantic:return list(FIELD_PATHS)
    selected=set()
    for issue in issues:
        for path in [issue.get('path','/'),*issue.get('related_paths',[])]:
            for identity,parts in FIELD_PATHS.items():
                base='/'+'/'.join(parts)
                if path=='/' or path==base or path.startswith(base+'/') or base.startswith(path.rstrip('/')+'/'):
                    selected.add(identity)
    if 'product_sources' in selected:selected.add('retained_object_ids')
    return sorted(selected)


def apply_updates(draft,updates,context,remove_fields=()):
    if not isinstance(updates,dict) or not (updates or remove_fields):raise ValueError('Field transaction must be nonempty')
    allowed=context.get('writable_fields',[]);specs=context.get('field_specs',{})
    if set(updates)-set(allowed):raise ValueError('Field update exceeds its allowed write set')
    missing=object()
    def at(value,path):
        try:
            for part in path:value=value[part]
        except (KeyError,IndexError,TypeError):return missing
        return value
    replacements=[]
    for identity,value in updates.items():
        if identity not in specs:raise ValueError('Unknown field update ID')
        errors=schema_issues(value,specs[identity]['schema'],role=context['role'])
        if errors:raise ValueError(json.dumps(errors,ensure_ascii=False))
        replacements.append((list(specs[identity]['path']),value))
    removals=[]
    for identity in remove_fields:
        parts=context.get('removable_fields',{}).get(identity)
        if not parts:raise ValueError('Removal exceeds the supplied write set')
        parts=list(parts)
        if at(draft,parts) is missing:raise ValueError('Removal no longer matches current content')
        for target,value in replacements:
            if target[:len(parts)]==parts or (parts[:len(target)]==target and at(value,parts[len(target):]) is not missing):
                raise ValueError('Conflicting replacement and removal')
        if parts not in removals:removals.append(parts)
    # All preconditions belong to the same before-snapshot. A parent replacement
    # may already omit an authorized child deletion; it must not resurrect it.
    result=deepcopy(draft)
    for parts in sorted(removals,key=len,reverse=True):
        parent=at(result,parts[:-1]);del parent[parts[-1]]
    for parts,value in replacements:
        parent=result
        for key in parts[:-1]:
            if not isinstance(parent.get(key),dict):parent[key]={}
            parent=parent[key]
        parent[parts[-1]]=deepcopy(value)
    return result


def response_row_schema(context):
    role=context['role'];base={'role':{'const':role},'reason':{'type':'string'}}
    rows=[]
    work=context.get('work_kind')
    if work=='create_draft':
        rows.append(obj({**base,'action':{'const':'supply_plan'},'image_brief':context['brief_schema']},['role','action','image_brief']))
    elif not context.get('issues'):
        rows.append(obj({**base,'action':{'const':'accept'}},['role','action']))
    if context.get('writable_fields') or context.get('removable_fields'):
        updates=obj({key:context['field_specs'][key]['schema'] for key in context['writable_fields']},[])
        patch=obj({**base,'action':{'const':'patch_plan'},'field_updates':updates,
            'remove_fields':array(choices(context.get('removable_fields',{})),0,64,True)},
            ['role','action','field_updates'])
        patch['anyOf']=[{'properties':{'field_updates':{'minProperties':1}}},{'required':['remove_fields'],'properties':{'remove_fields':{'minItems':1}}}]
        rows.append(patch)
    rows.append(obj({**base,'action':{'const':'blocked'},
        'issue_type':{'enum':['source_missing','contradiction','unsupported_goal']},
        'source_ids':array(choices(context.get('source_ids',[])),1,32,True)},['role','action','reason','issue_type','source_ids']))
    return {'anyOf':rows}


def role_requirements(role,anchor,sources,product_claims=()):
    """Read-only slot purpose and evidence obligation from the existing inventory."""
    family=role.split('_',1)[0];source=next((s for s in sources if s['source_id']==anchor),{})
    purposes={'main':('Show the verified sold unit and count without captions. Keep a clear source angle when it best shows the product. '
                      'For a white-background main remove the room, preserve the assigned product state and restyle authorized furnished surfaces. '
                      'Check same-child views before declaring the product impossible to show. Respect real occlusions and leave hidden hardware '
                      'or unseen accessories out of view. Preserve material reflections and transmission even against white.'),
        'scene':('Preserve the sold structure, visible faces, installation and use contacts. Design a fresh setting for the use. '
                 'In placement change the surrounding fixtures and foreground relationships even if the camera angle suits the product. '
                 'Rebuild reflections, lighting and props for this setting. Keep the photograph free of text.'),
        'func':'Lead with the demonstrated benefit of this child. Preserve structure, finish, fit, settings, paired states and supporting claims. Borrow an action only for the same mechanism. ' + FUNCTION_VIEW_RULE + ' ' + DEMONSTRATION_LAYOUT + (' ' + OPTIONAL_SOURCE_MARKS if family=='func' and optional_source_marks(role, anchor, sources) else ''),
        'size':MEASUREMENT_PRECEDENCE + ' ' + (OPTIONAL_SOURCE_MARKS if optional_source_marks(role, anchor, sources) else SOURCE_ANNOTATION_RULE)
        + ' ' + MEASUREMENT_LAYOUT + ' Preserve the measured view, each value, its part and its operating state. For a separable comparison supply measurement_panel, measurement_panel_source and measurement_panel_content for the crop. Keep the full product photograph when a cell supplies only figures. Identify attachment 1 subjects in visible_instances. Auxiliary panel locations belong only to that attachment.'}
    from .measurement_sources import statement_catalog
    statements=statement_catalog(product_claims,role)
    features=[r['feature_id'] for r in source.get('observation',{}).get('product_features',[]) if isinstance(r,dict) and 'feature_id' in r]
    question=source.get('shopping_intent','')
    from .visual_design_kit_compiler import cleaned_source_claims
    eligible=cleaned_source_claims(source)
    if family=='func':
        from .image_reference_context import function_views
        if source.get('observation',{}).get('shared_across_configurations'):
            question += (f' {anchor} is shared by different configurations. Crop its common mechanism or demonstrated states. '
                         f'Choose any whole product from this child: {function_views(source,sources)}. Keep each fit label at its visible junction.')
        if not anchor or source.get('role')=='scene':
            question += ' Inspect the gallery for visible operation or fit even without text. Choose a photograph showing that use.'
        from .final_source_intents import diagram_feature_caption
        printed = [r['text'] for r in eligible if len(r['text'].split())<=8 and diagram_feature_caption(r['text'])]
        question=' '.join(filter(None,[question,
            'Candidate labels to verify against the photograph: '+' | '.join(dict.fromkeys(printed)) if printed else '',
            f"What can the buyer verify using {anchor or 'this gallery'}? Identify each visible action and its state on the photograph, "
            "including any reflected action, even when a different photo establishes product identity. Use static views for static parts. "
            "Match each short name to the actual part before composing the page. Disregard prop text, branding, icon noise and "
            "unsupported comparisons. Do not infer fit or clearance from props. Use read_text on a specific region for missing "
            "printed evidence. Proceed with a supported view when optional wording is uncertain.",
            ' | '.join(features)]))
    purpose = purposes[family]
    if role != family and family in {'main','scene'}:
        purpose += ' Compare this slot with the primary and other planned shots of this child. Choose another supported use, view or framing. When two shots need the same product photograph, assign them visibly different canvas occupancy and placement. Keep the sold geometry and any required white background.'
    return {'role':role,'coverage_anchor':anchor,'purpose':purpose,
        'statement_measurement_ids':list(statements),'statement_rule':'Follow each authorized statement annotation_mode: text_only forbids dimension arrows; declared_diagram permits schematic arrows on visible product extents only, not calibrated measurements, rulers, hidden endpoints or inferred values',
        'required_source_question':question,
        'source_claim_ids':[r['evidence_id'] for r in eligible],
        'source_feature_ids':features,
        'source_measurement_ids':[anchor+':'+r['source_occurrence'] for r in source.get('measurements',[])],
        'alternate_base_rule':('Edit the assigned diagram as attachment 1; other originals supply supplementary evidence.'
            if family=='size' and assigned_edit_original(role,source) else
            'Name the edit original first. Identify the lead detail independently of any whole view used for identity. Bind separate supporting photos, actions and locators to their own originals. Keep full legible fit ranges, separations and any evidenced cord length relevant to the use.'
            if family=='func' and assigned_edit_original(role,source) else
            'Use the assigned original to establish product identity and the demonstrated use. Choose the destination framing independently. A compatible scene can supply another view. Name the edit base first; identify each supplemental subject and state in reference_uses.')}


def batch_schema(contexts):
    # Required role coverage is separately settled per row, preserving valid siblings.
    return {**obj({'decisions':array({'anyOf':[{'$ref':'#/$defs/'+c['role']} for c in contexts]},len(contexts),len(contexts))}),
        '$defs':{c['role']:response_row_schema(c) for c in contexts}}


def compact_schema(schema):
    """Factor repeated schema nodes into root-local $defs without changing validation."""
    from collections import Counter
    maps={'properties','patternProperties','$defs','dependentSchemas'}
    arrays={'allOf','anyOf','oneOf','prefixItems'}
    single={'items','additionalProperties','unevaluatedProperties','contains','not','if','then','else','propertyNames'}
    counts=Counter();nodes={}
    def key(node):return json.dumps(node,sort_keys=True,ensure_ascii=False,separators=(',',':'))
    def visit(node,transform):
        if not isinstance(node,dict):return deepcopy(node)
        out={}
        for name,value in node.items():
            if name in maps:out[name]={k:transform(v) for k,v in value.items()}
            elif name in arrays:out[name]=[transform(v) for v in value]
            elif name in single:out[name]=transform(value)
            else:out[name]=deepcopy(value)
        return out
    def count(node):
        if isinstance(node,dict):
            identity=key(node);counts[identity]+=1;nodes[identity]=node
            visit(node,count)
    count(schema)
    existing=set(schema.get('$defs',{}));names={}
    for identity,counted in counts.items():
        if counted>1 and len(identity)>=160:
            name=f'_shared_schema_{len(names)}'
            while name in existing:name+='x'
            names[identity]=name;existing.add(name)
    used=set()
    def render(node,*,defining=''):
        identity=key(node) if isinstance(node,dict) else ''
        if identity in names and identity!=defining:
            used.add(identity);return {'$ref':'#/$defs/'+names[identity]}
        return visit(node,render)
    result=render(schema,defining=key(schema));shared={}
    while used-set(shared):
        for identity in sorted(used-set(shared)):
            shared[identity]=render(nodes[identity],defining=identity)
    if shared:result['$defs']={**result.get('$defs',{}),**{names[k]:v for k,v in shared.items()}}
    return result
