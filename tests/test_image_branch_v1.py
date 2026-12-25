"""Current classify -> single-owner plan -> immutable task/prompt integration."""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw
from core.io import file_sha256
from core.image_task_inputs import initial_output_inventory, task_specs


class _Plugin:
    category_id='bathroom_cabinet'
    display_name='Bathroom Cabinet'
    product_type='BATHROOM_CABINET'
    root=Path('products/bathroom_cabinet')
    @staticmethod
    def merged_config():
        from core.plugin import load_plugin
        return load_plugin('bathroom_cabinet').merged_config()
    @staticmethod
    def load_extractors():
        from core.plugin import load_plugin
        return load_plugin('bathroom_cabinet').load_extractors()


def _child():
    return dict(asin='B000000001',title='White Bathroom Storage Cabinet with Adjustable Shelf',
        bullets=['Adjustable interior shelf organizes tall and short toiletries.',
            'Wall-mounted storage keeps bathroom essentials within reach.','Painted engineered wood surface wipes clean.'],
        description='A compact white cabinet for organized bathroom storage.',
        specs={'Material':'Painted engineered wood','Product Dimensions':'24 W x 8 D x 30 H in','Mounting Type':'Wall Mount'},
        normalized_facts={'color':'white','style':'shaker','variation':{'Color':'White'},'sold_unit_count':1},
        sold_unit_count=1,reference_images=[{'url':f'https://example.com/source_{i:02d}.png','source':'test'} for i in range(4)])


def _family():
    return {'family':{'parent_asin':'B000000001','product_type':'BATHROOM_CABINET','children':[_child()]}}


def _scope():
    return {'mode':'production','selected_children':['B000000001'],'selected_sources':{'B000000001':[0,1,2,3]}}


@lru_cache(maxsize=24)
def _gallery_grays(index, size):
    from random import Random
    # Match randrange(40, 220) byte for byte: each draw takes the high byte of
    # one MT word and rejects draws >= 180. Batch the same draws in native code.
    rng=Random(index);count=size*size;pixels=bytearray()
    tones=bytes((i+40)%256 for i in range(256))
    while len(pixels)<count:
        words=rng.randbytes(4*((count-len(pixels))*3//2+32))
        pixels.extend(words[3::4].translate(tones,bytes(range(180,256))))
    return bytes(pixels[:count])


def gallery_fixture(index, *, size=320):
    from PIL import ImageFont
    if index == 4:
        return Image.new('RGB', (size, size), 'white')
    image=Image.frombytes('L',(size,size),_gallery_grays(index,size)).convert('RGB')
    draw=ImageDraw.Draw(image)
    for y in range(0,size,30):
        draw.line((0,y,size,y),fill='black',width=3)
    if index == 0:
        # The cabinet's primary catalog photograph has an isolated product on white.
        canvas=Image.new('RGB',(size,size),'white')
        canvas.paste(image.resize((size*3//5,size*4//5)),(size//5,size//10))
        return canvas
    if index in {2,3,5,9}:
        caption = 'Product Dimensions' if index==3 else 'Adjustable Shelf'
        draw.rectangle((0,0,size-1,size//6),fill='white')
        draw.text((size//12,size//24),caption,fill='black',font=ImageFont.load_default(size=size//12))
    return image


def gallery_ocr(index):
    lines={2:['Adjustable Shelf'],3:['Width 24 in','Height 30 in']}
    return {'available':True,'lines':lines.get(index,[]),'error':''}


@lru_cache(maxsize=24)
def gallery_png(index):
    from io import BytesIO
    buffer=BytesIO()
    gallery_fixture(index).save(buffer,format='PNG')
    return buffer.getvalue()


_fixture_observations={}


def fixture_pixels(path, verified_sha):
    from core.image_pixel_evidence import inspect_image_pixel_evidence
    if verified_sha not in _fixture_observations:
        _fixture_observations[verified_sha]=inspect_image_pixel_evidence(path)
    return deepcopy(_fixture_observations[verified_sha])


@contextmanager
def classified_workspace(*, uncertain=False, no_appearance=False, extra_gallery=False,
                         image_roles=(), production=False, structured_ocr_source=None):
    from core.final_source_intents import build_final_source_intents,read_final_source_intents
    with tempfile.TemporaryDirectory() as tmp,ExitStack() as stack:
        job=Path(tmp);rows=[]
        stack.enter_context(patch('core.final_source_intents._source_pixels',new=fixture_pixels))
        for i in range(8 if extra_gallery else 5 if uncertain else 4):
            path=job/'images/source'/f'source_{i:02d}.png';path.parent.mkdir(parents=True,exist_ok=True)
            pixels = 4 if no_appearance and i in {0,1} else 5 if extra_gallery and i==7 else 9 if structured_ocr_source and i==4 else i
            if i == 3 and structured_ocr_source:
                from shutil import copyfile
                path = path.with_suffix(structured_ocr_source.suffix)
                copyfile(structured_ocr_source, path)
            else:
                path.write_bytes(gallery_png(pixels))
            rows.append(dict(child='B000000001',index=i,url=f'https://example.com/{i}.png',status='ok',raw_path=path.relative_to(job).as_posix(),source_sha256=file_sha256(path)))
        for name,value in [('ensure_run_scope',None),('download_artifacts_current',(True,[])),
                ('read_download_manifest',{'schema_version':'download-manifest-v2','rows':rows}),('row_in_scope',True)]:
            stack.enter_context(patch('core.final_source_intents.'+name,return_value=value))
        def ocr(path, **kwargs):
            index=int(path.stem.rsplit('_',1)[1])
            return gallery_ocr(2 if extra_gallery and index in {5,7} else index)
        stack.enter_context(patch('core.final_source_intents.ocr_evidence_for_image',side_effect=ocr))
        for module in ('core.final_source_intents','core.visual_design_kit','core.image_tasks'):
            stack.enter_context(patch(module+'.read_product_family',return_value=_family()))
        for module in ('core.final_source_intents','core.visual_design_kit','core.image_tasks','core.run_scope'):
            stack.enter_context(patch(module+'.read_run_scope',return_value={**_scope(),**({'mode':'production' if production else 'debug','image_roles':list(image_roles)} if image_roles else {}),'selected_sources':{'B000000001':[r['index'] for r in rows]}}))
        stack.enter_context(patch('core.visual_design_kit.journal_scope',return_value='fixture-owned-scope'))
        stack.enter_context(patch('core.visual_design_kit.brand_design_brief',return_value={}))
        if structured_ocr_source:
            yield job, []  # This caller exercises classification through the OCR transport.
            return
        with patch('core.vision_gemini_client.gemini_stream_generate',side_effect=AssertionError('Classification must be offline')) as model:
            build_final_source_intents(job_dir=job,plugin=_Plugin())
            model.assert_not_called()
        yield job,read_final_source_intents(job,plugin=_Plugin())


class ImageBranchCurrentBehaviorTests(unittest.TestCase):
    def test_paddleocr_structured_text_drives_local_roles_and_isolates_a_failed_source(self):
        from requests import Response
        from core.final_source_intents import build_final_source_intents
        from core.image_role_ocr import ocr_evidence_for_image
        from core.final_source_intents import _local_measurements
        printed_set = _local_measurements(['4FT + 6FT + 8FT Set'])
        self.assertEqual([(m['text'],m['axis_hint']) for m in printed_set], [('4 ft',''),('6 ft',''),('8 ft','')])
        lines=['55 in','WEIGHT: 12 lb','1. Unpack the carton.','2. Fit the legs.','18 in']
        boxes=[[10,80,60,120],[10,200,80,220],[250,10,950,35],[250,150,950,175],[400,200,480,230]]
        spans=_local_measurements(lines,positions=[{'text':line,'box':box} for line,box in zip(lines,boxes)])
        self.assertEqual(['18 in'],[m['text'] for m in spans])

        def response(payload):
            result = Response()
            result.status_code = 200
            result._content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            result._content_consumed = True
            return result

        def submit(_url, *, files, data, **kwargs):
            index = int(Path(files["file"][0]).stem.rsplit("_", 1)[1])
            self.assertEqual("PaddleOCR-VL-1.6", data["model"])
            self.assertTrue(json.loads(data["optionalPayload"])["useOcrForImageBlock"])
            return response({"code": 0, "data": {"jobId": f"ocrjob-{index}"}})

        def status(url, **kwargs):
            job_id = url.rsplit("/", 1)[1]
            return response({"code": 0, "data": {"state": "done",
                "resultUrl": {"jsonUrl": f"https://fixture.invalid/{job_id}.jsonl"}}})

        def result(method, url, **kwargs):
            self.assertEqual("GET", method)
            self.assertNotIn("headers", kwargs)
            index = int(Path(url).stem.rsplit("-", 1)[1])
            blocks = {
                1: [{"block_label": "text", "block_content": "7 ft\n5 in\n6 in"}],
                2: [{"block_label": "footer", "block_content": "Adjustable Shelf\nNo Sliding\nLift Up\nT o\nUnder-bed clearance: 12 in"}],
                3: [{"block_label": "formula", "block_content":
                        r"$$ 79.5^{\prime \prime}\times43^{\prime \prime}\times39^{\prime \prime} $$"},
                    {"block_label": "table", "block_content": "<table><tr><td>Queen</td><td>≤ 6&quot;</td></tr></table>"},
                    {"block_label": "figure_title", "block_content": "Rounded Edges"}],
            }
            if Path(url).stem == 'late-3':
                blocks[3] = [
                    {'block_label': 'image', 'block_content': 'American Style\nLOVE OF NINT'},
                    {'block_label': 'image', 'block_content': '6 $ _ft $\n5 $ _in $\n6 $ _in $'},
                ]
            page = {"markdown": {"text": "Embedded image"}}
            if index != 4:
                page["prunedResult"] = {"parsing_res_list": blocks.get(index, [])}
            return response({"result": {"layoutParsingResults": [page]}})

        # Unlettered repeated action marks can establish a demonstration without a transcription.
        from core.image_pixel_evidence import inspect_image_pixel_evidence
        from PIL import Image, ImageDraw
        from core.image_pixel_evidence import _diagram_and_label_regions
        detail = inspect_image_pixel_evidence(Path(__file__).parent/'fixtures'/'cropped_product_demo.jpg')
        self.assertTrue(detail['cropped_detail'])
        self.assertFalse(detail['has_callout_text'])
        chart=Image.new('RGB',(400,400),'white')
        pen=ImageDraw.Draw(chart)
        pen.line((370,40,370,360),fill='black',width=2)
        self.assertFalse(_diagram_and_label_regions(chart)[1])
        for y in (40,360):
            pen.line((364,y,376,y),fill='black',width=2)
        self.assertTrue(_diagram_and_label_regions(chart)[1])
        with tempfile.TemporaryDirectory() as temp:
            image=Image.new('RGB',(400,400),'white')
            draw=ImageDraw.Draw(image)
            path=Path(temp)/'instruction.png'
            for y in (60,220):
                draw.polygon([(35,y+4),(67,y+4),(67,y),(78,y+9),(67,y+18),(67,y+13),(35,y+13)], fill='red')
                draw.rectangle((25,y+25,170,y+48),fill='#c3a787')
            image.save(path)
            self.assertTrue(inspect_image_pixel_evidence(path)['demonstration_regions'])
            # Repeated colours in a connected product silhouette are not standalone arrows.
            draw.line((50,67,50,230),fill='navy',width=4)
            image.save(path)
            self.assertFalse(inspect_image_pixel_evidence(path)['demonstration_regions'])
            draw.rectangle((33,220,80,240),fill='white')
            image.save(path)
            self.assertFalse(inspect_image_pixel_evidence(path)['demonstration_regions'])
        import time
        diagram = Path(__file__).parent/'fixtures'/'olive_tree_dimension.jpg'
        with classified_workspace(uncertain=True, structured_ocr_source=diagram) as (job, _), patch.dict("os.environ", {
            "PADDLEOCR_ENABLED": "true", "PADDLEOCR_API_TOKEN": "fixture-token",
            "PADDLEOCR_API_URL": "https://fixture.invalid/jobs", "PADDLEOCR_MODEL": "PP-OCRv5",
        }), patch("core.final_source_intents.ocr_evidence_for_image", side_effect=ocr_evidence_for_image), patch(
            "core.image_role_ocr.assert_public_http_url"), patch("core.image_role_ocr.assert_response_peer_public"), patch(
            "core.image_role_ocr.admit_paid_request"), patch("core.image_role_ocr.requests.post", side_effect=submit) as post, patch(
            "core.image_role_ocr.requests.get", side_effect=status), patch(
            "core.image_role_ocr.request_public_url", side_effect=result) as get_result, patch(
            "core.vision_gemini_client.gemini_stream_generate", side_effect=AssertionError("No Gemini during classification")) as gemini, patch(
            "core.image_role_ocr.time", wraps=time) as ocr_clock:
            # Both reads are before the poll deadline, regardless of local CPU and disk contention.
            ocr_clock.time.return_value = time.time()
            report = build_final_source_intents(job_dir=job, plugin=_Plugin())
            self.assertEqual(["main", "scene", "func", "size", "review_required"], [row["role"] for row in report["tasks"]], [row["classification_reason"] for row in report["tasks"]])
            self.assertEqual("Adjustable Shelf", report["tasks"][2]["claims"][0]["text"])
            captions={c['text'] for c in report["tasks"][2]["claims"]}
            self.assertTrue({'No Sliding','Lift Up'} <= captions)
            self.assertNotIn('T o',captions)
            dimensions = report["tasks"][3]["measurements"]
            self.assertEqual(["79.5 in", "43 in", "39 in"], [m["text"] for m in dimensions])
            self.assertTrue(all(not m["axis_hint"] for m in dimensions))
            self.assertIn('Queen | ≤ 6"', report["tasks"][3]["ocr_evidence"]["lines"])
            self.assertNotIn('feature', report["tasks"][3]["visual_evidence"]["reference_purposes"])
            self.assertIn('Rounded Edges', [c['text'] for c in report['tasks'][3]['claims']])
            from core.final_source_intents import _prepare_source, _finalize_child
            # Same pieces, loose or connected. Ordering alone should not decide
            # the style source, and both views must reach the edit inventory.
            grid=Image.new('RGB',(320,320),'silver')
            pen=ImageDraw.Draw(grid)
            for x in (20,175):
                for y in (30,175):
                    pen.rectangle((x,y,x+119,y+109),outline='black',width=6)
                    for offset in (20,60,100):
                        pen.line((x+offset,y,x+offset,y+109),fill='black',width=6)
            pair=[]
            for index in (0,1):
                if index:pen.rectangle((72,72,248,248),outline='black',width=10)
                path=job/f'grid-{index}.png'
                grid.save(path)
                item=dict(index=index,child=report['tasks'][0]['child'],raw_path=path.name,source_sha256=file_sha256(path))
                pair.append(_prepare_source(job,_Plugin(),item,{},None,None,None,allow_submit=False))
            views=_finalize_child(pair)
            inventory=initial_output_inventory(views)
            self.assertEqual('source_01',next(r['source_id'] for r in inventory if r['role']=='main'))
            self.assertIn({'role':'scene','source_id':'source_00'},inventory)
            from core.image_task_inputs import local_purpose
            from core.image_prompt_compiler import compile_task_prompt
            for index,view in enumerate(views):
                direction=local_purpose({'observation':view['visual_evidence']},'scene')
                brief=compile_task_prompt(task={'formation_status':'ready','role_family':'scene','image_direction':direction,'product_facts':{},
                    'family_art_direction':{'style':'Soft light'},'measurement_authority':{'measurement_groups':[]}})
                self.assertEqual(index==0,'unassembled' in brief)
            row = report['tasks'][3]
            pixels={**row['signals'],'photo_detail':True,'has_callout_text':False,'capped_rulers':False,
                    'caption_regions':[],'dimension_regions':[{'box':[20,100,160,800],'rotation':0}]}
            empty={'available':True,'job_id':'chart-on-original','error':'','lines':[],'regions':[],'chart_without_text':True}
            download={'raw_path':row['source_path'],'source_sha256':row['source_sha256'],'index':3,'child':row['child']}
            with patch('core.final_source_intents._source_pixels',return_value=pixels):
                unresolved=_prepare_source(job,_Plugin(),download,{},None,None,None,transcription=empty,allow_submit=False)
            self.assertEqual('review_required',unresolved['role'])
            self.assertEqual(pixels['dimension_regions'],unresolved['ocr']['next_read']['regions'])
            broad=[{'box':[i,0,i+400,500],'rotation':0} for i in range(12)]
            diagram_pixels={**pixels,'white_background':True,'dimension_regions':broad[:6]}
            with patch('core.final_source_intents._source_pixels',return_value=diagram_pixels):
                for lines in ([],['QUEEN SIZE']):
                    reread=_prepare_source(job,_Plugin(),download,{},None,None,None,allow_submit=False,
                                           transcription={**empty,'lines':lines,'regions':broad})
                    self.assertEqual(('size',[],[]),(reread['role'],reread['measurements'],reread['ocr']['next_read']['regions']))
            narrow = {'box':[80,500,165,547],'rotation':0}
            global_layout={**pixels,'has_callout_text':True,'whole_image_caption':True,'dimension_regions':[],'caption_regions':[narrow]}
            partial={**empty,'chart_without_text':False,'lines':['34.5'],'regions':[narrow]}
            with patch('core.final_source_intents._source_pixels',return_value=global_layout):
                next_read=_prepare_source(job,_Plugin(),download,{},None,None,None,transcription=partial,allow_submit=False)
                self.assertEqual('review_required',next_read['role'])
                frame={'box':[0,0,1000,1000],'rotation':0}
                self.assertIn(frame,next_read['ocr']['next_read']['regions'])
                complete={**partial,'lines':['Product Dimensions','34.5 in'],'regions':[frame,narrow]}
                self.assertEqual('size',_prepare_source(job,_Plugin(),download,{},None,None,None,transcription=complete,allow_submit=False)['role'])
            # A measured headline is usable while an independent read looks for smaller marked spans.
            caption={**empty,'chart_without_text':False,'lines':['18-INCH UNDER-DESK SPACE','Room for storage.',
                    'The image is too blurry to recognize any text content.']}
            with patch('core.final_source_intents._source_pixels',return_value={**pixels,'dimension_regions':[],'has_callout_text':True}):
                clearance=_prepare_source(job,_Plugin(),download,{},None,None,None,transcription=caption,allow_submit=False)
            self.assertEqual(('size',['18 in']), (clearance['role'],[m['text'] for m in clearance['measurements']]))
            self.assertNotIn(caption['lines'][-1],clearance['trusted'])
            self.assertEqual(4,len(clearance['ocr']['next_read']['regions']))
            from core.image_role_ocr import transcription_layout
            local_regions = [{'box':[400,0,900,300], 'rotation':0}]
            decoration = ['Music Anthology','Volume Three']
            block = dict(block_label='image',block_content='\n'.join(decoration),block_bbox=[170,140,560,300])
            page = dict(width=1100,height=780,parsing_res_list=[block])
            layout = transcription_layout([{'result':{'layoutParsingResults':[{'prunedResult':page}]}}],decoration,local_regions)
            whole=transcription_layout([{'result':{'layoutParsingResults':[{'prunedResult':page}]}}],decoration,[])
            self.assertEqual([155,179,509,385],whole['text_positions'][0]['box'])
            from core.image_role_ocr import _original_box
            self.assertEqual([0,0,100,50],_original_box([80,0,100,50],(0,0,100,100),
                {'box':[0,0,200,250],'rotation':270}))
            with patch('core.final_source_intents._source_pixels',return_value={**pixels,'has_callout_text':True,
                    'dimension_regions':[], 'demonstration_regions':[], 'studio_labels':[], 'caption_regions':local_regions,
                    'white_background':False}):
                photo = _prepare_source(job,_Plugin(),download,{},None,None,None,allow_submit=False,
                                        transcription={**empty,**layout,'lines':decoration,'regions':local_regions})
                self.assertEqual('scene',photo['role'])
                header = _prepare_source(job,_Plugin(),download,{},None,None,None,allow_submit=False,
                        transcription={**empty,'chart_without_text':False,'lines':['Adjustable shelves','1.3"','1.3"'],'regions':local_regions})
                self.assertEqual(('func',['1.3 in','1.3 in']), (header['role'],[m['text'] for m in header['measurements']]))
                self.assertEqual(2,len({m['source_occurrence'] for m in header['measurements']}))
            room={**pixels,'has_callout_text':True,'whole_image_caption':True,'photo_detail':True,
                  'caption_regions':[],'studio_labels':[],'demonstration_regions':[],'dimension_regions':[],
                  'capped_rulers':False,'cropped_detail':False,'white_background':False}
            with patch('core.final_source_intents._source_pixels',return_value=room):
                for words,box,role in [('New York City',[0,0,999,1000],'scene'),
                                       ('Easy to clean and store',[541,927,969,969],'func')]:
                    text={**empty,'chart_without_text':False,'lines':[words],'regions':[],
                          'text_positions':[dict(text=words,box=box)]}
                    view=_prepare_source(job,_Plugin(),download,{},None,None,None,transcription=text,allow_submit=False)
                    self.assertEqual(role,view['role'])
                    self.assertEqual(role=='func',words in view['feature_lines'])
            from core.final_source_intents import _local_measurements, demonstration_captions, _read_layout_text, _build_final_row
            words='Easy to clean and store'
            region={'box':[540,920,972,972],'rotation':0}
            text={**empty,'chart_without_text':False,'lines':[words],'text_positions':[dict(text=words,box=region['box'])]}
            appearance={**room,'caption_regions':[region],'has_callout_text':False}
            with patch('core.final_source_intents._source_pixels',return_value=appearance),patch(
                    'core.final_source_intents.ocr_evidence_for_image',return_value=text) as local:
                primary=_build_final_row(_prepare_source(job,_Plugin(),{**download,'index':0},{},None,None,None))
                self.assertIn(region,local.call_args.kwargs['regions'])
                self.assertIn(primary['role'],{'main','scene'})
                from core.image_reference_context import has_visible_product_evidence
                self.assertTrue(has_visible_product_evidence(primary['visual_evidence']))
                self.assertIn(words,[claim['text'] for claim in primary['claims']])
                self.assertIn(words,primary['trusted_text'])
            single={'lines':['Strong traction'],'text_positions':[{'text':'Strong traction','box':[680,810,885,850]}]}
            self.assertEqual(['Strong traction'],demonstration_captions(single))
            with patch('core.final_source_intents.ocr_evidence_for_image',return_value={'available':False}) as read:
                _read_layout_text('source',{'caption_regions':[narrow],'dimension_regions':pixels['dimension_regions']},
                                  None,None,original=None,transcription=None,replace_failed=False,settings=None,allow_submit=True)
                self.assertIn({'box':[0,0,1000,1000],'rotation':0},read.call_args.kwargs['regions'])
                ruler_photo={**global_layout,'caption_regions':[],'dimension_regions':[narrow, *pixels['dimension_regions']]}
                _read_layout_text('source',ruler_photo,None,None,original=None,transcription=None,replace_failed=False,settings=None,allow_submit=True)
                self.assertEqual([],read.call_args.kwargs['regions'])
            with patch('core.final_source_intents._source_pixels',return_value=ruler_photo):
                old_crop={**empty,'chart_without_text':False,'regions':[narrow]}
                waiting=_prepare_source(job,_Plugin(),download,{},None,None,None,transcription=old_crop,allow_submit=False)
                self.assertEqual(('review_required',[]),(waiting['role'],waiting['ocr']['next_read']['regions']))
                for lines,expected in [([], 'review_required'), (['QUEEN SIZE','Width 60 in'], 'size')]:
                    current=_prepare_source(job,_Plugin(),download,{},None,None,None,transcription={**old_crop,'lines':lines,'regions':[]},allow_submit=False)
                    self.assertEqual(expected,current['role'])
            self.assertEqual(['18 in','18 in','16 in'],[m['text'] for m in _local_measurements([caption['lines'][0],'18" 16"'])])
            self.assertIn("incomplete structured page", report["reviews"][0]["classification_reason"])
            self.assertFalse(report["failures"])
            self.assertEqual(report, build_final_source_intents(job_dir=job, plugin=_Plugin()))
            self.assertEqual({2,3,4}, {int(Path(call.kwargs['files']['file'][0]).stem.rsplit('_',1)[1])
                                      for call in post.call_args_list})
            self.assertEqual(3, post.call_count)
            self.assertEqual(3, get_result.call_count)  # A second local pass honors the stored GET due time.
            from core.final_source_intents import read_final_source_intents, FINAL_SOURCE_INTENT_ARTIFACT
            from core.image_role_ocr import PADDLEOCR_RECEIPTS
            from core.io import read_jsonl, write_jsonl
            from core.product_family import _size_decisions
            func = report['tasks'][2]
            with patch.dict('os.environ', {'PADDLEOCR_API_TOKEN':'', 'PADDLEOCR_ENABLED':'false'}):
                saved = ocr_evidence_for_image(job / func['source_path'], receipt_root=job / PADDLEOCR_RECEIPTS)
            self.assertEqual(func['ocr_evidence']['lines'], saved['lines'])
            from core.image_role_ocr import combined_transcription
            extra={**saved,'job_id':'supplement-02','whole_image_job_id':saved['job_id']}
            self.assertEqual([*saved['lines'],'Isolated region'],combined_transcription(
                job/PADDLEOCR_RECEIPTS,func['source_sha256'],extra,['Isolated region']))
            chart={'job_id':saved['job_id'],'source_sha256':func['source_sha256'],'lines':[],'structured_result':[
                {'result':{'layoutParsingResults':[{'prunedResult':{'parsing_res_list':[{'block_label':'chart','block_content':''}]}}]}}]}
            cropped={**extra,'chart_without_text':False}
            with patch('core.image_role_ocr._saved_transcription',return_value=chart):
                self.assertEqual([],combined_transcription(job/PADDLEOCR_RECEIPTS,func['source_sha256'],cropped,[],image=job/func['source_path']))
            self.assertTrue(cropped['chart_without_text'])
            from core.image_role_ocr import source_transcription_matches
            waiting={**extra,'available':False}
            self.assertTrue(source_transcription_matches(job,{**func,'ocr_evidence':waiting}))
            self.assertFalse(source_transcription_matches(job,{**func,'ocr_evidence':{**waiting,'lines':['Unverified size 60 in']}}))
            with self.assertRaises((ValueError,RuntimeError,OSError)):
                combined_transcription(job/PADDLEOCR_RECEIPTS,'0'*64,extra,['Isolated region'])
            def net_clearance():
                images = read_final_source_intents(job, dimension_evidence_only=True)
                return _size_decisions({}, 'bed_frame', images).get('clearance', {}).get('value')
            self.assertEqual('12 in', net_clearance())
            from tests.source_receipt_fixture import verify_late_ocr
            with tempfile.TemporaryDirectory() as new_order:
                from shutil import copytree
                copytree(job/'images',Path(new_order)/'images')
                verify_late_ocr(self,Path(new_order),_Plugin(),response,result)
            path = job / 'reports' / FINAL_SOURCE_INTENT_ARTIFACT
            rows = read_jsonl(path)
            other = {**rows[0], 'child':'B000000002','policy_version':'expired'}
            write_jsonl(path, [*rows, other])
            self.assertEqual(len(rows),len(read_final_source_intents(job, children={func['child']})))
            from core.production_batch import review_revision
            from core.image_tasks import IMAGE_TASK_ARTIFACT
            from core.final_source_intents import SourceIntentPolicyStale
            with self.assertRaises(SourceIntentPolicyStale):
                read_final_source_intents(job,children={other['child']})
            wait={'authority':'ocr','child':other['child'],'role':'func','source_index':other['source_index'],
                  'source_sha256':other['source_sha256'],'source_revision':other['input_revision_id'],
                  'wait':{'evidence':'original-wait'}}
            (job/'job.json').write_text(json.dumps({'category_id':_Plugin.category_id}),encoding='utf-8')
            write_jsonl(job/'reports'/IMAGE_TASK_ARTIFACT,[])
            self.assertEqual('original-wait',review_revision(job,target=wait))
            next(r for r in rows if r['source_index']==2)['ocr_evidence']['lines'] = ['Under-bed clearance: 24 in']
            write_jsonl(path, rows)
            self.assertIsNone(net_clearance())
            self.assertEqual((3,3),(post.call_count,get_result.call_count))
            from core.final_source_intents import read_requested_source_text
            citation={'source_id':'source_01','box':[860,430,980,550],'rotation':0}
            updated=read_requested_source_text(job,'bed_frame',func['child'],'size',citation,None)
            self.assertEqual((func['child'],1,True),(updated['child'],updated['source_index'],updated['ocr_evidence']['available']))
            self.assertEqual(updated,read_requested_source_text(job,'bed_frame',func['child'],'size',citation,None))
            proof=next(r for r in read_jsonl(path) if r['child']==func['child'] and r['source_index']==1)['ocr_evidence']
            self.assertIn({'box':citation['box'],'rotation':0},proof['regions'])
            for x,y in ((0,0),(1000,0),(0,1000),(1000,1000)):
                self.assertTrue(any(a<=x<=c and b<=y<=d for a,b,c,d in (r['box'] for r in proof['regions'])))
            self.assertEqual((4,4),(post.call_count,get_result.call_count))
            second={**citation,'box':[15,20,100,105]}
            empty_page={'result':{'layoutParsingResults':[{'prunedResult':{'parsing_res_list':[]}}]}}
            post.side_effect=lambda *a,**kw:response({'data':{'jobId':'second-region-1'}})
            with patch('core.image_role_ocr.request_public_url',return_value=response(empty_page)):
                for _ in range(2):
                    self.assertIn('no readable text',read_requested_source_text(job,'bed_frame',func['child'],'size',second,None))
            empty=next(r for r in read_jsonl(path) if r['child']==func['child'] and r['source_index']==1)['ocr_evidence']
            self.assertTrue(empty['empty_result'] and empty['lines'])
            self.assertEqual(5,post.call_count)
            gemini.assert_not_called()
