"""Fresh fetch -> scope -> observation -> planner fixtures. Only external work is simulated."""
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import contextmanager
from unittest.mock import patch
from types import SimpleNamespace
from io import BytesIO
from functools import lru_cache
import json,urllib.error
from PIL import Image
from core.io import write_json,read_json


def raw_product(asin,asins):
    row={'asin':asin,'title':'Wall Mounted Bathroom Cabinet '+asin,
        'bulletPoints':['Package includes 1 bathroom cabinet.','Adjustable shelf provides three positions for different object heights.'],
        'description':'One white cabinet with an adjustable shelf for bathroom storage.',
        'productDetails':{'Color':'White','Material':'Painted engineered wood','Item Dimensions D x W x H':'8"D x 24"W x 30"H','Number of Items':'1'},
        'images':[f'https://fixture.invalid/{asin}/{i}.png' for i in range(4)]}
    if asin==asins[0]:row['variants']=[{'asin':a,'color':'White'} for a in asins]
    return row


@contextmanager
def fresh_family(count=2, *, missing=False, category='bathroom_cabinet', product=raw_product, **job_options):
    from core.job import create_job
    from core.plugin import load_plugin
    from core.source_fetch import apify
    with TemporaryDirectory(prefix='continuity-family-') as tmp:
        asins=[f'B{i:09d}' for i in range(1,count+1)]
        plugin=load_plugin(category)
        job=create_job(plugin=plugin,seed_asin=asins[0],brand=job_options.pop('brand','Fixture'),
                       sku_prefix='FLOW',seller_id='fixture',out_root=tmp,**job_options)
        class Client:
            def fetch_product(self,asin):
                raw=product(asin,asins)
                if missing and asin==asins[-1]:raw['images']=[]
                return raw
        with patch.object(apify,'load_env',return_value={'APIFY_TOKEN':'synthetic','APIFY_ACTOR_ID':'synthetic'}),patch.object(apify,'ApifyClient',return_value=Client()):
            family=apify.fetch_family(job_dir=job,plugin=plugin)
        yield job,plugin,family


@lru_cache(maxsize=16)
def _gallery_download(index):
    from tests.test_image_branch_v1 import gallery_fixture
    data=BytesIO()
    # Keep a full, downloadable 500px photograph and its labels. A small grayscale
    # palette avoids hashing random noise at 8 bits/pixel throughout the archive test.
    gallery_fixture(index,size=500).convert('L').quantize(colors=16).save(data,format='PNG',bits=4,compress_level=1)
    return data.getvalue()


@contextmanager
def gallery_services(job,plugin,family,work_children=(),*,on_initial_send=None):
    from contextlib import ExitStack
    from hashlib import sha256
    from core import final_source_intents as intents,visual_design_kit as kits
    from tests.test_image_branch_v1 import fixture_pixels,gallery_ocr,_planner_payload
    from tests.current_image_contract_fixture import planner_wire
    from tests.test_visual_flow_contract import accept_response
    class Response(BytesIO):
        def __init__(self,data):super().__init__(data);self.headers={'Content-Type':'image/png','Content-Length':str(len(data))}
    image_ids={}
    from core.asset_manager import read_download_manifest,DOWNLOAD_MANIFEST_ARTIFACT
    if (job/'images'/DOWNLOAD_MANIFEST_ARTIFACT).is_file():
        image_ids.update((r['source_sha256'],int(r['url'].rsplit('/',1)[1].split('.')[0]))
                         for r in read_download_manifest(job)['rows'] if r.get('source_sha256'))
    def download(request,**kwargs):
        index=int(request.full_url.rsplit('/',1)[1].split('.')[0]);data=_gallery_download(index)
        image_ids[sha256(data).hexdigest()]=index
        return Response(data)
    from core.planning_journal import journal_path
    children=[c for c in family['family']['children'] if not work_children or c['asin'] in work_children]
    def initial(prompt,images,**kw):
        request_id=kw['request_id'].removeprefix('visual-plan:')
        child,=(c for c in children if (journal:=journal_path(job,c['asin'])).is_file()
                and request_id in read_json(journal)['requests'])
        rows=intents.read_final_source_intents(job,children={child['asin']},require_current=False)
        from core.image_task_inputs import initial_output_inventory
        inventory=initial_output_inventory(rows)
        plan=_planner_payload(rows,inventory=inventory,child=child)
        text=json.dumps(planner_wire(plan));observer=kw['attempt_observer']
        observer({'event':'request_count','physical_request_count':1})
        if on_initial_send:on_initial_send(kw['request_id'].removeprefix('visual-plan:'),text)
        observer({'status':'success','provider':'synthetic','model':'synthetic','response_text':text})
        return text
    from core.io import file_sha256
    with ExitStack() as stack:
        stack.enter_context(patch.object(intents,'_source_pixels',new=fixture_pixels))
        stack.enter_context(patch('core.asset_manager.assert_public_http_url'))
        stack.enter_context(patch('core.asset_manager.urllib.request.build_opener',return_value=SimpleNamespace(open=download)))
        stack.enter_context(patch.object(intents,'ocr_evidence_for_image',side_effect=lambda path,**kw:gallery_ocr(image_ids[file_sha256(path)])))
        stack.enter_context(patch.object(kits,'gemini_stream_generate',side_effect=initial))
        stack.enter_context(patch('core.planning_feedback.gemini_stream_generate',side_effect=accept_response))
        yield


def form_images(job,plugin,family, *, work_children=()):
    from core import asset_manager as assets,final_source_intents as intents,visual_design_kit as kits
    from core.run_scope import ensure_run_scope
    from core.image_tasks import build_image_tasks
    from core.image_prompt_compiler import build_image_prompts
    ensure_run_scope(job_dir=job,production=True)
    work={'work_children':work_children} if work_children else {}
    with gallery_services(job,plugin,family,work_children):
        for step in (lambda:assets.download_reference_images(job_dir=job,plugin=plugin,workers=1,**work),
                     lambda:intents.build_final_source_intents(job_dir=job,plugin=plugin,workers=1,**work),
                     lambda:kits.build_visual_design_kits(job_dir=job,plugin=plugin,workers=1,**work)):
            result=step()
            assert not result['failures'],result['failures']
    tasks=build_image_tasks(job_dir=job,plugin=plugin,include_optional=True,**work)['tasks']
    prompts=build_image_prompts(job_dir=job,plugin=plugin,**work)['prompts']
    assert all(t['formation_status']=='ready' for t in tasks if not work_children or t['child'] in work_children),[(t['child'],t['role'],t.get('formation_reason')) for t in tasks]
    return tasks,prompts


def verify_partial_scope(test):
    from core.run_scope import ensure_run_scope,read_run_scope,scoped_family_children
    from core.release_manifest import build_release_manifest,release_submit_ready
    with fresh_family(missing=True) as (job,plugin,family):
        scope=ensure_run_scope(job_dir=job,production=True)
        test.assertEqual(2,scope['family_child_count'])
        test.assertEqual(['B000000001','B000000002'],scope['selected_children'])
        test.assertEqual([],scope['selected_sources']['B000000002'])
        failed=family['source']['child_fetch_errors']
        test.assertEqual(['B000000002'],[row['asin'] for row in failed])
        test.assertIn('reference_images',failed[0]['error'])
        test.assertEqual(1,len(scoped_family_children(family,job)))
        tasks,prompts=form_images(job,plugin,family)
        test.assertEqual(4,len(tasks))
        release=build_release_manifest(job_dir=job,plugin=plugin)
        test.assertEqual(set(scope['selected_children']),set(release['children']))
        test.assertFalse(release_submit_ready(release))
        test.assertEqual(scope,read_run_scope(job))
        from core.planning_identity import journal_scope
        before=journal_scope(job,'B000000001')
        from core.source_fetch import apify
        corrected=raw_product('B000000002',scope['selected_children'])
        write_json(job/'source/apify_raw/US/B000000002.json',corrected)
        with patch.object(apify,'ApifyClient',side_effect=AssertionError('All confirmed raw evidence is already local')):
            recovered=apify.fetch_family(job_dir=job,plugin=plugin)
        completed=ensure_run_scope(job_dir=job,production=True)
        test.assertEqual([0,1,2,3],completed['selected_sources']['B000000002'])
        test.assertEqual(before,journal_scope(job,'B000000001'))
        from core.image_generation import preflight_generation_tasks
        first=next(task for task in tasks if task['role']=='main')
        preflight_generation_tasks(job,plugin,[{k:first[k] for k in ('child','role','task_fingerprint')}])


def verify_download_recheck(test):
    from core import asset_manager as assets
    from core.run_scope import ensure_run_scope
    from core.production import JobRunRequest,_run_stage
    with fresh_family(count=1) as (job,plugin,family):
        ensure_run_scope(job_dir=job);calls=[];tint=220
        class Response(BytesIO):
            def __init__(self,data):super().__init__(data);self.headers={'Content-Type':'image/png','Content-Length':str(len(data))}
        def download(request,**kwargs):
            index=int(request.full_url.rsplit('/',1)[1].split('.')[0]);calls.append(index)
            if index==3:raise urllib.error.HTTPError(request.full_url,404,'Synthetic missing source',{},None)
            raw=BytesIO();Image.new('RGB',(500,500),(200-index*10,tint,240)).save(raw,format='PNG');return Response(raw.getvalue())
        with patch.object(assets,'assert_public_http_url'),patch.object(assets.urllib.request,'build_opener',return_value=SimpleNamespace(open=download)):
            first=assets.download_reference_images(job_dir=job,plugin=plugin,workers=1)
            test.assertEqual(1,len(first['failures']))
            assets.download_reference_images(job_dir=job,plugin=plugin,workers=1)
            test.assertEqual([0,1,2,3],calls)
            targets=[{'child':'B000000001','index':3}]
            grant=assets.authorize_download_recheck(job,targets,decision_id='one-get',reason='Operator selected only failed source')
            _run_stage('download',request=JobRunRequest(job_dir=job,plugin=plugin,workers=1))
            test.assertEqual([0,1,2,3,3],calls)
            test.assertEqual(2,next(r for r in assets.read_download_manifest(job)['rows'] if r['index']==3)['attempts'])
            assets.download_reference_images(job_dir=job,plugin=plugin,workers=1)
            test.assertEqual(5,len(calls))
            with test.assertRaises(ValueError):assets.authorize_download_recheck(job,[{'child':'B000000001','index':0}],decision_id='not-a-failure',reason='Cannot force successful sources')
            pinned=next(r for r in first['tasks'] if r['index']==0)
            raw=job/pinned['raw_path'];original=raw.read_bytes();raw.unlink();tint=100
            changed=assets.download_reference_images(job_dir=job,plugin=plugin,workers=1)
            target=next(r for r in changed['tasks'] if r['index']==0)
            test.assertEqual(('failed',pinned['source_sha256']),(target['status'],target['source_sha256']))
            test.assertFalse(raw.exists());test.assertEqual([0,1,2,3,3,0],calls)
            test.assertEqual([1,2],[r['index'] for r in changed['tasks'] if r['status']=='ok'])
            raw.write_bytes(original)
            restored=assets.download_reference_images(job_dir=job,plugin=plugin,workers=1)
            test.assertEqual(pinned['source_sha256'],restored['tasks'][0]['source_sha256'])
            test.assertEqual('ok',restored['tasks'][0]['status']);test.assertEqual(6,len(calls))

    shared_url='https://fixture.invalid/shared/0.png'
    def shared_product(asin,asins):return {**raw_product(asin,asins),'images':[shared_url]}
    with fresh_family(product=shared_product) as (job,plugin,family):
        from hashlib import sha256
        from core.io import file_sha256
        ensure_run_scope(job_dir=job);calls=[];tint=220
        with patch.object(assets,'assert_public_http_url'),patch.object(assets.urllib.request,'build_opener',return_value=SimpleNamespace(open=download)):
            first=assets.download_reference_images(job_dir=job,plugin=plugin,workers=1)
            a,b=first['tasks'];test.assertEqual([0],calls)
            saved=assets.read_download_manifest(job)
            next_raw=BytesIO();Image.new('RGB',(500,500),(200,100,240)).save(next_raw,format='PNG')
            other_pin=sha256(next_raw.getvalue()).hexdigest()
            saved['rows'][1].update(status='failed',raw_path='',source_sha256=other_pin,retryable=True,error='Original bytes missing')
            write_json(job/'images'/assets.DOWNLOAD_MANIFEST_ARTIFACT,saved)
            mismatch=assets.download_reference_images(job_dir=job,plugin=plugin,workers=2)
            test.assertEqual({a['child']:('ok',a['source_sha256']),b['child']:('failed',other_pin)},
                             {r['child']:(r['status'],r['source_sha256']) for r in mismatch['tasks']})
            tint=100
            assets.authorize_download_recheck(job,[{'child':b['child'],'index':0}],decision_id='original-returned',reason='Original source is available')
            result=assets.download_reference_images(job_dir=job,plugin=plugin,work_children=(b['child'],))
            recovered,=result['tasks']
            test.assertEqual(('ok',other_pin),(recovered['status'],file_sha256(job/recovered['raw_path'])))
            test.assertEqual(a['source_sha256'],file_sha256(job/a['raw_path']))
            test.assertEqual([0,0,0],calls)


def verify_sibling_currentness(test):
    from core.image_generation import preflight_generation_tasks
    from core.image_prompt_compiler import ImagePromptError
    from core.image_task_inputs import initial_output_inventory
    from core.run_scope import image_role_selection
    view={'source_index':4,'source_sha256':'white-A','role':'reference_only','signals':{'white_background':True,'isolated_product_view':True},
          'visual_evidence':{'status':'success','product_extent':'whole_view','product_features':[],
                             'objects':[{'visibility':'visible','sale_membership':'product','membership_evidence':[{'fact_id':'gallery.child'}]}],
                             'reference_purposes':['appearance']}}
    main={**view,'role':'main','source_index':0,'source_sha256':'primary'}
    sources=[main,view,{**view,'source_index':5,'source_sha256':'white-B'},{**view,'source_index':6},
             {**view,'source_index':7,'source_sha256':'package','claims':[{'text':'Packaging only'}]}]
    all_slots=initial_output_inventory(sources)
    views=[s for s in all_slots if s['role'].startswith('main_')]
    test.assertEqual([{'role':'main_02','source_id':'source_04'},{'role':'main_03','source_id':'source_05'}],views)
    test.assertEqual(views,initial_output_inventory(sources,requested_roles=image_role_selection(['main_03','main_02'])))
    old={'output_inventory':[s for s in all_slots if s not in views],
         'source_references':[{'source_id':f"source_{s['source_index']:02d}",'role':s['role']} for s in sources]}
    test.assertEqual(old['output_inventory'],initial_output_inventory(sources,previous=old))
    old['source_references'][1]['role']='review_required'
    test.assertEqual(old['output_inventory']+[views[0]],initial_output_inventory(sources,previous=old))
    old['output_inventory'][1]={'role':'scene','source_id':'source_04'}
    test.assertEqual(old['output_inventory'],initial_output_inventory(sources,previous=old))
    with fresh_family() as (job,plugin,family):
        first,second=family['family']['children']
        tasks,prompts=form_images(job,plugin,family,work_children=(first['asin'],))
        original={row['role']:row['task_fingerprint'] for row in tasks}
        from core.release_manifest import build_release_manifest,release_submit_ready
        unit=build_release_manifest(job_dir=job,plugin=plugin,work_children=(first['asin'],))
        test.assertTrue(unit['execution_view']);test.assertEqual(2,len(unit['goal_children']))
        test.assertFalse(release_submit_ready({**unit,'status':'success','production_task_completion':{'status':'success'}}))
        more,more_prompts=form_images(job,plugin,family,work_children=(second['asin'],))
        from core.image_tasks import read_image_tasks
        from core.image_prompt_compiler import read_image_prompts
        all_rows=read_image_tasks(job)['tasks']
        test.assertEqual(8,len(all_rows));test.assertEqual(original,{r['role']:r['task_fingerprint'] for r in all_rows if r['child']==first['asin']})
        all_prompts=read_image_prompts(job)['prompts'];test.assertEqual(8,len(all_prompts))
        test.assertEqual({r['role']:r['prompt_sha256'] for r in prompts},{r['role']:r['prompt_sha256'] for r in all_prompts if r['child']==first['asin']})
        task=next(t for t in tasks if t['child']==first['asin'] and t['role']=='main')
        selection=[{k:task[k] for k in ('child','role','task_fingerprint')}]
        from core.source_fetch.apify import SourceEvidenceError, family_current, fetch_family
        from core.source_fetch import apify
        from core.category_guard import assert_family_matches_plugin
        from core.image_prompt_compiler import image_branch_currentness
        identity = dict(family['source']['request_identity'], extractor_sha256='b'*64)
        with patch.object(apify,'fetch_identity',return_value=identity):
            test.assertTrue(family_current(job,plugin))
            snapshot = job/'source/product_family_v3.json'
            unchanged = snapshot.read_bytes()
            altered_child = dict(second, title='A different product in the stored projection')
            try:
                write_json(snapshot,{**family,'family':{**family['family'],'children':[first,altered_child]}})
                test.assertFalse(family_current(job,plugin,source_children=[second['asin']]))
                test.assertTrue(family_current(job,plugin,source_children=[first['asin']]))
            finally:
                snapshot.write_bytes(unchanged)
        raw=job/'source/apify_raw/US'/f"{second['asin']}.json"
        original=raw.read_bytes()
        altered=json.loads(original);altered['productDetails']['Color']='Black';write_json(raw,altered)
        try:
            test.assertFalse(family_current(job,plugin))
            test.assertTrue(image_branch_currentness(job,plugin,task_keys={(first['asin'],'main')})[0])
            test.assertFalse(image_branch_currentness(job,plugin,task_keys={(second['asin'],'main')})[0])
            with test.assertRaises(SourceEvidenceError):assert_family_matches_plugin(job,plugin,work_children=(second['asin'],))
            with test.assertRaises(SourceEvidenceError):fetch_family(job_dir=job,plugin=plugin)
            healthy=fetch_family(job_dir=job,plugin=plugin,work_children=(first['asin'],))
            test.assertEqual(family['source']['raw_sha256'],healthy['source']['raw_sha256'])
        finally:
            raw.write_bytes(original)
        # A damaged sibling, a repeated slot and an interrupted JSONL write cannot erase a verified task.
        from core.image_tasks import IMAGE_TASK_ARTIFACT
        from core.io import write_jsonl
        path=job/'reports'/IMAGE_TASK_ARTIFACT
        original_rows=path.read_bytes()
        other=next(r for r in read_image_tasks(job)['tasks'] if r['child']==second['asin'])
        damaged=json.dumps({**other,'diagnostic':'broken sibling'}).encode()+b'\n'+b'{"child":"\xff'
        try:
            path.write_bytes(original_rows+b'\n'+damaged)
            selected=read_image_tasks(job,task_keys={(task['child'],task['role'])})
            test.assertEqual([task['task_fingerprint']],[r['task_fingerprint'] for r in selected['tasks']])
            test.assertEqual([''],[e['child'] for e in selected['issues']])
            inventory=read_image_tasks(job)
            test.assertEqual({second['asin'],''},{r['child'] for r in inventory['issues']})
            scoped=build_release_manifest(job_dir=job,plugin=plugin,work_children=(first['asin'],),read_only=True)
            test.assertIn(task['role'],[r['role'] for r in scoped['rows']])
            write_jsonl(path,[r for r in inventory['tasks'] if r['child']==first['asin']],replace_children={first['asin']})
            test.assertIn(damaged,path.read_bytes())
        finally:
            path.write_bytes(original_rows)
        sibling=next(r for r in all_prompts if r['child']==first['asin'] and r['role']=='func')
        trace=job/sibling['prompt_path']
        original_trace=trace.read_bytes()
        trace.unlink()
        try:
            _,healthy,_=preflight_generation_tasks(job,plugin,selection)
            test.assertEqual([task['task_fingerprint']],[r['task_fingerprint'] for r in healthy])
            with test.assertRaises(ImagePromptError):
                preflight_generation_tasks(job,plugin,[{k:sibling[k] for k in ('child','role','task_fingerprint')}])
        finally:
            trace.write_bytes(original_trace)
        # The measured pixels and unrelated pixels have different owners even within one child.
        source=job/task['source_path']
        actual=source.read_bytes()
        source.write_bytes(b'changed physical source')
        try:
            with test.assertRaises(ImagePromptError):preflight_generation_tasks(job,plugin,selection)
        finally:
            source.write_bytes(actual)
        second['description']+=' B-only changed fact.';write_json(job/'source/product_family_v3.json',family)
        _,selected,_=preflight_generation_tasks(job,plugin,selection)
        test.assertEqual([task['task_fingerprint']],[t['task_fingerprint'] for t in selected])
        _,all_tasks,_=preflight_generation_tasks(job,plugin)
        test.assertTrue(all(t['formation_status']=='ready' for t in all_tasks if t['child']==first['asin']))
        test.assertTrue(all(t['formation_status']=='blocked' for t in all_tasks if t['child']==second['asin']))
        first['description']+=' Actual consumed child fact changed.';write_json(job/'source/product_family_v3.json',family)
        with test.assertRaises(ImagePromptError):preflight_generation_tasks(job,plugin,selection)
