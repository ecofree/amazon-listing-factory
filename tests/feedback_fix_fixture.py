"""Small behavior regressions from the 2026-10-13 freeze; synthetic, offline inputs."""
from copy import deepcopy
import json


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
