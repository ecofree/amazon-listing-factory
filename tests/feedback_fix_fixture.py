"""Small behavior regressions from the 2026-10-13 freeze; synthetic, offline inputs."""
from copy import deepcopy
import json


def verify_nested_patch(test):
    from core.planning_contract import apply_updates, obj, text
    draft={'role':'scene_04','evidence_assessment':{'status':'supported','reason':'One selected cabinet','extra':'diagnostic'},'sibling':'untouched'}
    context={'role':'scene_04','writable_fields':['assessment'],'field_specs':{
        'assessment':{'path':['evidence_assessment'],'schema':obj({'status':{'const':'supported'},'reason':text()})}},
        'removable_fields':{'drop_extra':['evidence_assessment','extra'],'drop_parent':['evidence_assessment'],'absent':['evidence_assessment','absent']}}
    replacement={'status':'supported','reason':'One selected cabinet'};before=deepcopy(draft)
    both=apply_updates(draft,{'assessment':replacement},context,['drop_extra'])
    test.assertEqual(apply_updates(draft,{'assessment':replacement},context),both)
    test.assertEqual(apply_updates(draft,{},context,['drop_extra']),both)
    test.assertEqual(before,draft);test.assertEqual('untouched',both['sibling'])
    for removal in ('absent','unknown','drop_parent'):
        with test.subTest(removal=removal),test.assertRaises(ValueError):
            apply_updates(draft,{'assessment':replacement},context,[removal])
        test.assertEqual(before,draft)
    # A replacement cannot resurrect the explicitly removed field, even with a permissive field schema.
    permissive=deepcopy(context);permissive['field_specs']['assessment']['schema']={'type':'object'}
    with test.assertRaises(ValueError):apply_updates(draft,{'assessment':draft['evidence_assessment']},permissive,['drop_extra'])
    child=deepcopy(context);child['writable_fields']=['reason'];child['field_specs']={'reason':{'path':['evidence_assessment','reason'],'schema':text()}}
    with test.assertRaises(ValueError):apply_updates(draft,{'reason':'changed'},child,['drop_parent'])
    with test.assertRaises(ValueError):apply_updates(draft,{'assessment':replacement},context,['drop_extra','absent'])
    test.assertEqual(before,draft)


def verify_function_compound(test):
    from core.text_evidence import extract_measurements
    from core.copy_measurements import copy_measurement_issues
    for phrase in ('Cabinet and mirror 2-in-1','3 in 1 storage','A 2\u2011in\u20111 design','2-in-one cabinet'):
        with test.subTest(phrase=phrase):
            test.assertEqual([],extract_measurements(phrase))
            test.assertEqual([],copy_measurement_issues([phrase],{}))
    for phrase in ('2 inches deep','2-in shelf thickness','Width is 2 in.','Depth is 2 in; 1 shelf included','2 in - 1 in'):
        with test.subTest(phrase=phrase):test.assertTrue(extract_measurements(phrase))
    for phrase in ('2 in 1.5 in', '2 in 1/2 in'):
        with test.subTest(adjacent_measurements=phrase):test.assertEqual(2,len(extract_measurements(phrase)))
    test.assertEqual(['3'],[r['number'] for r in extract_measurements('2-in-1 cabinet, 3 in deep')])
    test.assertTrue(copy_measurement_issues(['2-in-1 cabinet, 3 in deep'],{}))
    test.assertEqual([],copy_measurement_issues(['2-in-1 cabinet, 3 in deep'],{'depth':'3 inches'}))


def verify_parent_count(test):
    from core.copy_polish import _family_common_specific
    from core.product_family import fact_statement_issues
    from core.copy_writer import _parse_copy_response,CopyWriterError
    def child(asin,color,count):
        return {'asin':asin,'specs':{'material':'Wood'},'sold_unit_count':count,'sold_unit_count_source':'apify_explicit_pack_count',
            'normalized_facts':{'sold_unit_count':count,'package_quantity':1,'resolved_facts':{
                'color':{'status':'confirmed','value':color,'candidates':[color]},
                'material':{'status':'confirmed','value':'Wood','candidates':['Wood'],'evidence':[{'source':asin,'value':'Wood'}]},
                'sold_unit_count':{'status':'confirmed','value':count,'candidates':[count],'evidence':[{'source':asin,'value':count}]}}}}
    children=[child('B1','White',2),child('B2','Blue',2)];before=deepcopy(children)
    facts=_family_common_specific(children)
    test.assertEqual(2,facts['sold_unit_count']);test.assertEqual(1,facts['package_quantity'])
    test.assertEqual('confirmed',facts.get('_fact_resolutions',{}).get('sold_unit_count',{}).get('status'))
    test.assertNotIn('color',facts.get('_fact_resolutions',{}))
    test.assertEqual({'B1','B2'},{row['source'] for row in facts['_fact_resolutions']['material']['evidence']})
    test.assertEqual(before,children)
    same=_family_common_specific([children[0]]);test.assertEqual(same,_family_common_specific([children[0],deepcopy(children[0])]))
    mixed=_family_common_specific([children[0],child('B3','Black',1)])
    test.assertNotIn('sold_unit_count',mixed)
    test.assertNotEqual('confirmed',mixed.get('_fact_resolutions',{}).get('sold_unit_count',{}).get('status'))
    payload={'title':'Artificial Trees for Home Decor','item_highlights':[],
        'bullets':['Foliage creates a green accent.','Use them beside an entryway.','Place a tree in a planter.','Arrange one tree beside a sofa.','Each package includes one tree.'],
        'description':'A set of decorative artificial trees for the home.'}
    body=lambda data:json.dumps({'choices':[{'message':{'content':json.dumps(data)}}]})
    for phrase in ('Each package includes one tree.','One artificial tree arrives per package.','1 artificial tree per package.','Every pack contains one artificial tree.'):
        with test.subTest(phrase=phrase),test.assertRaises(CopyWriterError):
            _parse_copy_response(body({**payload,'bullets':payload['bullets'][:4]+[phrase]}),row_type='Parent',category='Artificial Tree',product_specific=facts)
    facts['included_components']='Two ground spikes per package.'
    for phrase in ('Each package includes two trees.','Two artificial trees arrive per package.','Show one tree beside a sofa.','Two ground spikes per package.'):
        with test.subTest(phrase=phrase):
            _parse_copy_response(body({**payload,'bullets':payload['bullets'][:4]+[phrase]}),row_type='Parent',category='Artificial Tree',product_specific=facts)
    test.assertEqual(['sold_unit_count'],fact_statement_issues('Each package includes one tree.',facts['_fact_resolutions']))
    for quantity in ('one','two'):
        with test.subTest(mixed_family=quantity),test.assertRaises(CopyWriterError):
            _parse_copy_response(body({**payload,'bullets':payload['bullets'][:4]+[f'Each package includes {quantity} artificial trees.']}),row_type='Parent',category='Artificial Tree',product_specific=mixed)
    cabinet_facts={'sold_unit_count':1,'included_components':'Two mirrors per package.',
        '_fact_resolutions':{'sold_unit_count':{'status':'confirmed','value':1}}}
    cabinet={**payload,'title':'Medicine Cabinet for Bathroom Storage','description':'Cabinet storage for daily essentials.',
        'bullets':['Two mirrors per package.','Mount the cabinet on a wall.','Reflective doors aid daily use.','Interior storage keeps items tidy.','One cabinet arrives per package.']}
    # Revalidation invalidates the local fragment, not the paid model-request identity.
    from unittest.mock import patch
    from types import SimpleNamespace
    from core import copy_polish
    with patch.object(copy_polish,'load_copy_writer_config',return_value=None),patch.object(copy_polish,'copy_request_identity',return_value={'model':'same'}):
        args=dict(env={},plugin=SimpleNamespace(category_id='artificial_tree'),job={},group_key='parent',source={},facts=facts,row_type='Parent',model_request_fingerprint='paid-once')
        prior=copy_polish._group_request_fingerprint(**args)
        with patch.object(copy_polish,'COPY_VALIDATION_POLICY_VERSION','changed-validator'):
            test.assertNotEqual(prior,copy_polish._group_request_fingerprint(**args))
    for category in ('Medicine Cabinet', 'BATHROOM_CABINET'):
        _parse_copy_response(body(cabinet),category=category,row_type='Parent',product_specific=cabinet_facts)
        with test.subTest(category=category),test.assertRaises(CopyWriterError):
            _parse_copy_response(body({**cabinet,'bullets':cabinet['bullets'][:4]+['Each package includes two cabinets.']}),category=category,row_type='Parent',product_specific=cabinet_facts)


def verify_scene_quantity(test):
    from tests.test_visual_flow_contract import source,draft
    from tests.current_image_contract_fixture import current_art_direction,current_image_task
    from core.visual_design_kit_compiler import collect_brief_issues
    from core.image_prompt_compiler import compile_task_prompt
    s=source('scene');p=draft('scene');art=current_art_direction()
    claims=[{'type':'fact_resolution','field_path':'product.fact_resolutions.sold_unit_count','text':json.dumps({'status':'confirmed','value':1})}]
    def issues(plan,base=s,category='bathroom_cabinet',facts=claims):return collect_brief_issues(plan,base,art,[base],category,product_claims=facts)
    for phrase in ('Two tall cabinets arranged side by side.','Showcase a pair of cabinets placed side by side.'):
        for field in ('state','visual_goal'):
            row=deepcopy(p)
            if field=='state':row['image_direction']['presentation']['state']=phrase
            else:row['image_direction']['visual_goal']=phrase
            with test.subTest(phrase=phrase,field=field):test.assertTrue(issues(row),'Contradictory count must return to the original planner')
    for phrase in ('One cabinet with two doors and three shelves.','Room with two chairs around the cabinet.',
                   'One cabinet, not two cabinets.','A pair of cabinet doors kept closed.',
                   'Two cabinet views show the same unit.','Do not arrange two cabinets side by side.',
                   'Avoid showing two cabinets.','A cabinet with a truthful wiping demonstration.',
                   'Keep one cabinet; do not generate two cabinets.',
                   'Preserve one cabinet; never create two cabinets.',
                   'Do not create a pair of cabinets; keep one cabinet.',
                   'One cabinet instead of two cabinets.'):
        row=deepcopy(p);row['image_direction']['presentation']['state']=phrase
        with test.subTest(phrase=phrase):test.assertFalse(issues(row),issues(row))
    unknown=deepcopy(s);unknown['observation']['objects'].append({**deepcopy(s['observation']['objects'][0]),'object_id':'second','sale_membership':'unknown','membership_evidence':[]})
    test.assertTrue(issues(p,unknown),'Unknown additional primary instance cannot vanish from disposition')
    unknown['observation']['objects'][-1]['kind']='disputed installation accessory'
    test.assertFalse(issues(p,unknown),'Do not turn every unknown accessory into a primary-count veto')
    for phrase in ('Do not change the room; show two cabinets.',
                   'Do not create duplicates, but show two cabinets.',
                   'Not only two cabinets but also their decor.'):
        row=deepcopy(p);row['image_direction']['visual_goal']=phrase
        test.assertTrue(issues(row),'An affirmative count after a negative clause still needs validation')
    # Selecting an alternate edit base must permit its physical target in the same transaction.
    from core.planning_contract import field_specs,writable_fields,apply_updates
    unknown['observation']['objects'][-1]['kind']='cabinet'
    alternate=source('scene','source_01')
    alternate['observation']['objects'][0]['object_id']='alternate_cabinet'
    alternate['observation']['product_features'][0]['object_id']='alternate_cabinet'
    catalog=[unknown,alternate]
    errors=collect_brief_issues(p,unknown,art,catalog,'bathroom_cabinet',product_claims=claims)
    allowed=writable_fields(errors);test.assertEqual(['product_sources','retained_object_ids'],allowed)
    specs=field_specs('scene',catalog,art,claims)
    context={'role':'scene','draft':deepcopy(p),'writable_fields':allowed,
             'field_specs':{key:specs[key] for key in allowed},'removable_fields':{}}
    updates={'product_sources':['source_01'],'retained_object_ids':['alternate_cabinet']}
    after=apply_updates(p,updates,context)
    test.assertFalse(collect_brief_issues(after,unknown,art,catalog,'bathroom_cabinet',product_claims=claims))
    with test.assertRaises(ValueError):apply_updates(p,{**updates,'visual_goal':'Unauthorized change'},context)
    # Legal two-piece set and representative one-unit scene remain possible.
    trees=deepcopy(s);trees['observation']['objects'][0]['kind']='tree'
    trees['observation']['objects'].append({**deepcopy(trees['observation']['objects'][0]),'object_id':'second'})
    row=deepcopy(p);row['retained_object_ids'].append('second')
    row['image_direction']['presentation']['state']='Two artificial trees positioned side by side.'
    tree_claims=[{**claims[0],'text':json.dumps({'status':'confirmed','value':2})},
                 {'field_path':'product.title','text':'2 Pack Artificial Rose Flower Trees'}]
    test.assertFalse(issues(row,trees,'artificial_tree',tree_claims))
    row['retained_object_ids']=row['retained_object_ids'][:1]
    row['image_direction']['presentation']['state']='Show one tree from the set of two trees beside a sofa.'
    test.assertFalse(issues(row,trees,'artificial_tree',tree_claims))
    # Func compares depicted independent units, never package quantity or number of views.
    func=deepcopy(row);func['role']='func';func['display_copy']={'title':None,'labels':[]}
    test.assertFalse(issues(func,trees,'artificial_tree',tree_claims))
    func['image_direction']['presentation']['state']='Two artificial trees positioned side by side.'
    mismatch=issues(func,trees,'artificial_tree',tree_claims)
    test.assertTrue(mismatch)
    test.assertEqual({'product_state','retained_object_ids'},set(writable_fields(mismatch)))
    func['image_direction']['presentation']['state']='Two artificial rose trees showing attached ground spikes ready for outdoor soil or planter installation.'
    func['image_direction']['visual_goal']='Highlight the ground spike attachment system supporting both tree units.'
    mismatch=issues(func,trees,'artificial_tree',tree_claims)
    test.assertTrue(mismatch,'The actual WhiteRose goal must not escape the quantity check')
    test.assertIn('retained_object_ids',writable_fields(mismatch))
    test.assertIn('product_state',writable_fields(mismatch),'Catalog name modifiers must preserve the explicit state count')
    func['retained_object_ids'].append('second')
    test.assertFalse(issues(func,trees,'artificial_tree',tree_claims))
    func['retained_object_ids']=func['retained_object_ids'][:1]
    func['image_direction']['visual_goal']='Explain the selected functional view.'
    for state in ('Two tree views show the same unit.','One tree from the two-tree set demonstrates the spike.',
                  'One tree shown in three installation steps.','Both tree views show the same unit.','Both tree branches remain visible.'):
        func['image_direction']['presentation']['state']=state
        test.assertFalse(issues(func,trees,'artificial_tree',tree_claims),state)
    # Several physical features can share the root; only an explicit wrong owner is a mismatch.
    owned=deepcopy(trees);feature=owned['observation']['product_features'][0]
    func['display_copy']['labels']=[{'text':'Four interior storage compartments','evidence_ids':['local-four'],
                                   'target':{'source_id':owned['source_id'],'feature_id':feature['feature_id']}}]
    test.assertFalse(issues(func,owned,'artificial_tree',tree_claims))
    feature['object_id']='second'
    mismatch=issues(func,owned,'artificial_tree',tree_claims)
    test.assertEqual({'display_copy','retained_object_ids'},set(writable_fields(mismatch)))
    func['display_copy']['labels'][0]['target']=None
    test.assertFalse(issues(func,owned,'artificial_tree',tree_claims),'Standalone heading has no region obligation')
    task=current_image_task('scene');task['product_facts']['product_type']='BATHROOM_CABINET'
    task['edit_contract']['product_selection']={'source_id':'source_00','selected':[{'object_id':'frame','sale_membership':'product'}],'excluded':[]}
    task['image_direction']['presentation']['state']='Two tall cabinets arranged adjacent along the wall.'
    with test.assertRaises(ValueError):compile_task_prompt(task=task)

def verify_joint_repair_fields(test):
    from tests.test_visual_flow_contract import source,draft,current_art_direction
    from core.visual_design_kit_compiler import collect_brief_issues
    from core.planning_contract import writable_fields
    item=source();plan=draft('scene')
    item['observation']['product_extent']='detail'
    errors=collect_brief_issues(plan,item,current_art_direction(),[item],category_id='artificial_tree')
    coupled=[e for e in errors if e['message'].startswith('Whole-product output')]
    test.assertTrue(coupled)
    test.assertIn('presentation_scope', writable_fields(coupled))
    from core.planning_contract import brief_schema,schema_issues
    wire=deepcopy(plan);wire.pop('source_id');wire['image_direction']['presentation']['components']=[]
    schema=brief_schema('scene',[item],art=current_art_direction())
    test.assertTrue(schema_issues(wire,schema))
    wire['image_direction']['presentation']['scope']='detail_only'
    test.assertFalse(schema_issues(wire,schema))
