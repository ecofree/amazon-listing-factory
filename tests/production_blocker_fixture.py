"""Production failures reproduced at existing owners with offline transports."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from tests.offline_guard import mock_transport_loop
from unittest.mock import patch


def verify_category_dimensions(test):
    from core.category_guard import check_family_matches_plugin, guess_category_from_raw
    from core.plugin import load_plugin
    from core.copy_measurements import copy_measurement_issues
    from core.source_fetch.apify import _resolve_structured_facts
    for category in ('medicine_cabinet','bathroom_cabinet'):
        plugin=load_plugin(category)
        facts=plugin.load_extractors().extract_specs({'attributes':{'Room Type':'Bathroom, Kitchen, Laundry Room','Recommended Uses For Product':'Medicine, Toiletry, Towels'}})
        resolved=_resolve_structured_facts(title='Cabinet',bullets=[],description='',specs=facts,specific=facts,variation={})
        test.assertEqual('confirmed',resolved['room_type']['status'])
        test.assertEqual('Bathroom, Kitchen, Laundry Room',resolved['room_type']['value'])
    titles = {
        'artificial_tree': '2 Pack Artificial Locust Flower Trees, Fake Evergreen Shrubs, Faux Silk Plants',
        'medicine_cabinet': 'Wall Mounted Medicine Cabinets - Above Toilet Bathroom Cabinet, Over The Toilet Space Saver',
    }
    for category,title in titles.items():
        plugin=load_plugin(category)
        result=check_family_matches_plugin({'family':{'children':[{'title':title}]}},plugin)
        test.assertTrue(result.positive_hits);test.assertFalse(result.negative_hits)
        test.assertEqual(category,guess_category_from_raw({'title':title}).category_id)
    for title in ('Unidentified item', 'Artificial plantation decor', 'Bed Frames with Artificial Trees'):
        test.assertEqual('',guess_category_from_raw({'title':title}).category_id)
    for raw,expected in [
        ({'title':'Unknown design','productType':'MEDICINE_CABINET'},'medicine_cabinet'),
        ({'title':'Unlisted reversible design','browseNodeId':'3734891'},'bed_frame'),
        ({'title':'Unnamed','breadcrumbs':[{'name':'Furniture'},{'name':'Artificial Trees'}]},'artificial_tree'),
        ({'title':'Bed Frames','productType':'ARTIFICIAL_TREE'},'')]:
        test.assertEqual(expected,guess_category_from_raw(raw).category_id)
    for raw,expected in [
        ({'title':'Wall Cabinet With Picture Door','attributes':{'Item Type Name':'Medicine Cabinet'},
          'breadCrumbs':'Home & Kitchen > Bath > Medicine Cabinets'},'medicine_cabinet'),
        ({'title':'Reversible loft','breadCrumbs':'Home > Furniture > Bedroom Furniture > Beds, Frames & Bases > Adjustable Bases'},'bed_frame'),
        ({'title':'Drawer Cabinet','attributes':{'Room Type':'Bathroom, Laundry'}},'bathroom_cabinet'),
        ({'title':'Wall Brackets','breadCrumbs':'Home > Furniture > Bedroom Furniture > Beds, Frames & Bases > Replacement Brackets'},'')]:
        test.assertEqual(expected,guess_category_from_raw(raw).category_id)
    from core.production import run_job, JobRunRequest
    from core.asset_manager import read_download_manifest
    from tests.continuity_flow_fixture import fresh_family,raw_product,gallery_services
    def mixed(asin,asins):
        source=raw_product(asin,asins)
        if asin==asins[-1]:
            source.update(title='Artificial Tree',productType='ARTIFICIAL_TREE')
        return source
    with fresh_family(product=mixed) as (job,plugin,family),gallery_services(job,plugin,family):
        all_children=tuple(row['asin'] for row in family['family']['children'])
        result=run_job(JobRunRequest(job,plugin,child_ids=all_children,execution_policy='progressive'),stages=['download'])
        test.assertEqual('partial_success',result['workflow_status'])
        inventory=read_download_manifest(job)['rows']
        test.assertEqual({all_children[0]},{r['child'] for r in inventory if r['status']=='ok'})
        test.assertTrue(all(r['status']=='deferred' and not r.get('attempts') for r in inventory if r['child']==all_children[1]))
    from core.product_family import _bed_size_names
    for name in ('Queen','King'):
        test.assertEqual([name],_bed_size_names(name+' Hydraulic Lift Up Storage Bed Frame',origin='title'))
    test.assertEqual([],_bed_size_names('Queen sheets for a bed frame',origin='title'))
    from core.final_source_intents import _local_measurements
    marks=_local_measurements(['Max Lifting Capacity','165 lb','Weight Capacity','750 lb','Net weight','49 lb'])
    test.assertEqual(['Max Lifting Capacity 165 lb','Weight Capacity 750 lb'],[m['source_label'] for m in marks])
    result=check_family_matches_plugin({'family':{'children':[{'title':'Unidentified item'}]}},load_plugin('artificial_tree'))
    test.assertEqual('',result.suggested_category)
    wrong=check_family_matches_plugin({'family':{'children':[{'title':'Bed Frames'}]}},load_plugin('medicine_cabinet'))
    test.assertTrue(wrong.negative_hits)
    # The real actor returns both of these fields; the unlabelled duplicate
    # must not discard the explicit D/W/H labels or invent L/W/H ordering.
    raw={'attributes':{'Item Dimensions D x W x H':'18"D x 8"W x 45"H',
                       'Item Dimensions':'18 x 8 x 45 inches','Item Depth':'18 inches'}}
    for category in ('bed_frame','artificial_tree','medicine_cabinet','bathroom_cabinet'):
        plugin=load_plugin(category);facts=plugin.load_extractors().extract_specs(raw)
        test.assertEqual('8 in',facts['width']);test.assertEqual('45',facts['height'])
        test.assertEqual([],copy_measurement_issues(['18 inches deep, 8 inches wide, 45 inches high'],facts))
        test.assertTrue(copy_measurement_issues(['18 inches wide, 8 inches deep, 45 inches high'],facts))
        test.assertTrue(copy_measurement_issues(['18 x 8 x 45 inches'],facts))
        resolved=_resolve_structured_facts(title='Cabinet',bullets=[],description='',specs=facts,specific=facts,variation={})
        test.assertEqual('confirmed',resolved['dimensions']['status'])
        test.assertIn('"D',resolved['dimensions']['value'])
        mismatch=plugin.load_extractors().extract_specs({'attributes':{**raw['attributes'],'Item Dimensions':'18 x 8 x 46 inches'}})
        conflict=_resolve_structured_facts(title='Cabinet',bullets=[],description='',specs=mismatch,specific=mismatch,variation={})
        test.assertEqual('conflicted',conflict['dimensions']['status'])
        bad={'attributes':{**raw['attributes'],'Product Dimensions':'19"D x 8"W x 45"H'}}
        conflict=plugin.load_extractors().extract_specs(bad)
        resolved=_resolve_structured_facts(title='Cabinet',bullets=[],description='',specs=conflict,specific=conflict,variation={})
        test.assertEqual('conflicted',resolved['item_depth']['status'])
        test.assertEqual('conflicted',resolved['dimensions']['status'])
        equivalent=plugin.load_extractors().extract_specs({'attributes':{'Product Dimensions':'20"D x 10"W x 5"H',
                                                                     'Item Dimensions':'50.8 cm D x 25.4 cm W x 12.7 cm H'}})
        test.assertIn('item_depth',equivalent)

    from core.copy_writer import CopyWriterError, _parse_copy_response
    nominal={'size':'16x24 In','dimensions':'4.4"D x 16"W x 24"H'}
    body={'title':'16x24 Inch Medicine Cabinet with Mirror','item_highlights':[],
          'bullets':['A mirrored front for daily use.'],'description':'A medicine cabinet with a mirror.'}
    def response(data):
        return json.dumps({'choices':[{'message':{'content':json.dumps(data)}}]})
    test.assertEqual('16 in W x 24 in H Medicine Cabinet with Mirror',
        _parse_copy_response(response(body),product_specific=nominal,category='Medicine Cabinet')['title'])
    with test.assertRaises(CopyWriterError):
        _parse_copy_response(response({**body,'title':'24x16 Inch Medicine Cabinet with Mirror'}),
            product_specific=nominal,category='Medicine Cabinet')


def verify_copy_repair_contract(test):
    from core.copy_writer import CopyWriterConfig, CopyWriterError, _rewrite_listing_copy_with_openai, _parse_copy_response
    from core.copy_polish import _task_failure
    from core.status import exception_recovery
    body=lambda obj:json.dumps({'choices':[{'message':{'content':json.dumps(obj)}}]})
    facts={'item_depth':'18 inches','width':'8 inches','height':'45 inches'}
    invalid={'title':'Slim Bathroom Cabinet with Open Shelves',
        'item_highlights':['Slim 18 x 8 x 45 inch profile','Open shelf storage','Slide-out bottom cart'],
        'bullets':['Small Footprint: Fits narrow bathroom spaces','Open Shelves: Keep toiletries within reach',
                   'Slide-Out Cart: Access items stored at the bottom','Hidden Storage: Keep smaller items out of sight',
                   'Simple Access: Reach daily supplies easily'],
        'description':'The cabinet measures 18 x 8 x 45 inches.'}
    repair={'item_highlights':['Slim cabinet profile','Open shelf storage','Slide-out bottom cart'],
            'description':'The cabinet is 18 inches deep, 8 inches wide, and 45 inches high.'}
    config=CopyWriterConfig(enabled=True,api_key='fixture',base_url='https://fixture.invalid/v1',model='fixture',timeout=5)
    def rewrite():return _rewrite_listing_copy_with_openai(config=config,category='bathroom_cabinet',brand='fixture',row_type='child',
        source_title='Slim Bathroom Cabinet',source_bullets=[],source_description='',product_specific=facts)
    with patch('core.copy_writer._post_chat_completion',side_effect=[body(invalid),body(repair)]) as post:
        result=rewrite()
    test.assertEqual(invalid['bullets'],result['bullets']);test.assertEqual(invalid['title'],result['title'])
    test.assertEqual(repair['description'],result['description']);test.assertEqual(2,post.call_count)
    request=json.loads(post.call_args_list[1].args[1]['messages'][1]['content'])
    test.assertEqual({'depth','width','height'},{r['axis'] for r in request['measurement_repair_contract']['evidence']})
    test.assertTrue(request['measurement_repair_contract']['issues_by_field']['description'])
    test.assertEqual(repair['item_highlights'],result['item_highlights'])
    with patch('core.copy_writer._post_chat_completion',return_value=body(invalid)) as post:
        with test.assertRaises(CopyWriterError) as caught:rewrite()
    test.assertEqual(3,post.call_count)
    error=caught.exception;test.assertFalse(error.retryable)
    status,recovery=exception_recovery(error,'copy')
    test.assertEqual('blocked',status);test.assertEqual('received',recovery['request_outcome'])
    test.assertFalse(recovery['remote_request_allowed'])
    failure=_task_failure('B000000001','fingerprint',str(error),retryable=error.retryable,exception=error)
    test.assertEqual('blocked',failure['task_status'])
    with test.assertRaises(CopyWriterError):
        _parse_copy_response(body({**invalid,**repair,'description':'The cabinet is 18 inches wide and 8 inches deep.'}),product_specific=facts)


def verify_stream_completion(test):
    import httpx
    from core import vision_gemini_client as vision, service_response as service
    from core.io import read_json
    client_class=httpx.AsyncClient
    with TemporaryDirectory() as temp:
        root=Path(temp);requests=[];mode=['native'];audit={}
        native=('data: '+json.dumps({'candidates':[{'index':0,'content':{'parts':[{'text':'{"answer":"已完成"}'}]}}]},ensure_ascii=False)+'\r\n\r\n'
                +'data: '+json.dumps({'candidates':[{'index':0,'finishReason':'STOP'}]})+'\r\n\r\n').encode()
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                if mode[0]=='native':
                    for start in range(0,len(native),7):yield native[start:start+7]
                elif mode[0]=='done':yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
                elif mode[0]=='responses':yield b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
                else:
                    yield b'data: {"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}\n\n'
                    if mode[0]=='eof':return
                    raise TimeoutError('Fixture read interrupted after partial bytes')
                raise AssertionError('Read past protocol completion while gateway keeps connection open')
        def respond(request):
            requests.append(mode[0])
            return httpx.Response(200,stream=Stream(),headers={'content-type':'text/event-stream; charset=utf-8'})
        def send():return vision._post_json_once('https://fixture.invalid/stream',{}, {},timeout_seconds=2,audit=audit).encode()
        with mock_transport_loop(), patch.object(vision.httpx,'AsyncClient',side_effect=lambda **kw:client_class(**kw,transport=httpx.MockTransport(respond))):
            for case in ('native','done','responses'):
                mode[0]=case
                body=service.perform_request(root,[case],{'operation':'stream-test'},send)
                count=len(requests)
                test.assertEqual(body,service.perform_request(root,[case],{'operation':'stream-test'},send))
                test.assertEqual(count,len(requests));test.assertTrue(audit['response_complete'])
                if case=='native':test.assertEqual(['{"answer":"已完成"}'],vision._parse_sse_text_candidates(body.decode()))
            for case in ('timeout','eof'):
                mode[0]=case
                with test.assertRaises(service.ServiceOutcomeUnknown):service.perform_request(root,[case],{'operation':'stream-test'},send)
                test.assertFalse(audit['response_complete']);test.assertIn('partial',audit['_response_body'])
                count=len(requests)
                with test.assertRaises(service.ServiceOutcomeUnknown):service.perform_request(root,[case],{'operation':'changed'},send)
                test.assertEqual(count,len(requests))
            rows=[read_json(p) for p in root.glob('*.json')]
            test.assertEqual(3,sum(r['status']=='received' for r in rows));test.assertEqual(2,sum(r['status']=='unknown' for r in rows))
