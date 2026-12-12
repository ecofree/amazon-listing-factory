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
from tests.current_image_contract_fixture import (current_art_direction,current_image_direction,current_image_task,
    planner_wire)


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


def _planner_payload(intents, *, inventory=None, child=None):
    rows=[]
    for spec in task_specs(child or _child(),intents,inventory=inventory or initial_output_inventory(intents),include_optional=True):
        source=spec['source']
        if source is None:continue
        family=spec['role'].split('_')[0];identity=f"source_{source['source_index']:02d}"
        row=dict(role=spec['role'],source_id=identity,image_direction=current_image_direction(source_id=identity,
            environment='graphic_canvas' if family=='size' else 'designed_environment'),
            evidence_assessment=dict(status='supported',reason='Synthetic fixture binds the plan to the observed product evidence.'),
            retained_object_ids=[obj['object_id'] for obj in source['visual_evidence']['objects'] if obj['sale_membership']=='product'])
        if family in {'func','size'}:
            row['image_direction']['presentation'].update(scope='detail_only',state='Use the visible reference detail')
        # Real planner replies include this explicit empty declaration for main/scene too.
        row['display_copy']={'title':None,'labels':[]}
        if family=='func':
            row['display_copy']['labels']=[dict(text='Adjustable Shelf',evidence_ids=[source['claims'][0]['evidence_id']],target=None)]
        if family=='size':
            row['image_direction']['measurement_ids']=[identity+':'+m['source_occurrence'] for m in source['measurements']]
        rows.append(row)
    return {'family_art_direction':current_art_direction(),'image_briefs':rows}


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
        stack.enter_context(patch('core.visual_design_kit.gemini_scope_identity',return_value=[{'provider':'fixture','model':'fixture'}]))
        stack.enter_context(patch('core.visual_design_kit.approved_design_references',return_value=[]))
        stack.enter_context(patch('core.visual_design_kit.brand_design_brief',return_value={}))
        if structured_ocr_source:
            yield job, []  # This caller exercises classification through the OCR transport.
            return
        with patch('core.vision_gemini_client.gemini_stream_generate',side_effect=AssertionError('Classification must be offline')) as model:
            build_final_source_intents(job_dir=job,plugin=_Plugin())
            model.assert_not_called()
        yield job,read_final_source_intents(job,plugin=_Plugin())


class ImageBranchCurrentBehaviorTests(unittest.TestCase):
    def test_production_gallery_adds_distinct_verified_sources_and_reuses_sealed_roles(self):
        from core import visual_design_kit as kits
        from core.image_tasks import build_image_tasks
        from tests.test_visual_flow_contract import accept_response,feedback_payload

        with classified_workspace(extra_gallery=True) as (job,intents),ExitStack() as stack:
            plugin=_Plugin()
            raw=_planner_payload(intents)
            raw['family_art_direction']['graphic_direction'].update(line_style='Fine solid strokes for necessary leaders.',icon_style='Use artistic judgement.')
            def initial(prompt,images,**kwargs):
                gallery=json.loads(prompt.split('\n',1)[1])
                self.assertTrue({s['coverage_anchor'] for s in gallery['output_inventory']} <=
                                {s['source_id'] for s in gallery['attachment_map']})
                text=json.dumps(planner_wire(raw))
                observe=kwargs['attempt_observer']
                observe({'event':'request_count','physical_request_count':1})
                observe({'status':'success','provider':'fixture','model':'fixture','response_text':text})
                return text
            with patch.object(kits,'gemini_stream_generate',side_effect=initial),patch(
                    'core.planning_feedback.gemini_stream_generate',side_effect=accept_response):
                planned=kits.build_visual_design_kits(job_dir=job,plugin=plugin,workers=1)
                self.assertFalse(planned['failures'],planned['failures'])
                before=planned['tasks'][0]
                self.assertEqual('fine',before['family_art_direction']['graphic_direction']['line_style'])
                self.assertNotIn('icon_style',before['family_art_direction']['graphic_direction'])
            brief = next(b for b in before['image_briefs'] if b['role']=='size')
            from core.planning_feedback import prepare_tool_request
            alt=next(s for s in before['source_references'] if s['source_id']!=brief['source_id'])
            other_view={**brief,'image_direction':{**brief['image_direction'],'product_sources':[brief['source_id']]}}
            packet=prepare_tool_request([{'role':'size','work_kind':'confirm_policy','draft':other_view,
                'revision_note':f"Check {alt['source_id']} and the original; source_999 is absent."}],
                job=job,child=before['child'],source_manifest=before['source_references'],
                product_claims=before['product_claims'],shared_design=before['family_art_direction'])
            images=json.loads(packet['prompt'].split('\n',1)[1])['roles'][0]['edit_sources']
            self.assertEqual({alt['source_id'],brief['source_id']},{s['source_id'] for s in images})
            for entry in images:
                expected=next(s['source_sha256'] for s in before['source_references'] if s['source_id']==entry['source_id'])
                self.assertEqual(expected,file_sha256(packet['images'][entry['attachment']-1]))
            consumed = kits.consumed_source_ids(brief,before['source_references'])
            selection = [{'child':before['child'],'role':'size','visual_design_kit_id':before['visual_design_kit_id']}]
            review = [{**selection[0], 'revision_note':'Include the newly transcribed pot height from the same original.'}]
            for used in (False, True):
                catalog = deepcopy(before['source_references'])
                next(s for s in catalog if (s['source_id'] in consumed)==used)['source_sha256'] = '1'*64
                with patch.object(kits,'_source_manifest',return_value=catalog):
                    if used:
                        with self.assertRaisesRegex(ValueError,'consumed'):kits.preflight_planning_tasks(job,plugin,selection)
                        with self.assertRaisesRegex(ValueError,'consumed'):kits.preflight_planning_tasks(job,plugin,review)
                    else:self.assertEqual({before['child']:{'size'}},kits.preflight_planning_tasks(job,plugin,selection))
            from core.final_source_intents import _local_measurements
            catalog=deepcopy(before['source_references'])
            anchor=next(s for s in catalog if s['source_id']==brief['source_id'])
            added=_local_measurements(['Pot height 13 in'])[0]
            anchor['measurements'].append({**added,'source_occurrence':'ocr_8_0'})
            with patch.object(kits,'_source_manifest',return_value=catalog):
                self.assertEqual({before['child']:{'size'}},kits.preflight_planning_tasks(job,plugin,review))
            stack.enter_context(patch.object(kits,'gemini_stream_generate',side_effect=AssertionError('Reuse the existing plan')))
            func=next(b for b in before['image_briefs'] if b['role']=='func')
            sources=deepcopy(before['source_references'])
            source=next(s for s in sources if s['source_id']==func['source_id'])
            source['measurements']+=_local_measurements(['Overall height 48 in'])
            source['observation']['reference_purposes'].append('measurement')
            self.assertIsNotNone(kits._recovered_ready_role(job,before,func,sources=sources))
            source['source_sha256']='b'*64
            self.assertIsNone(kits._recovered_ready_role(job,before,func,sources=sources))
            self.assertTrue(kits.production_gallery_current(job,plugin,before['child']))
            allocated=kits.build_visual_design_kits(job_dir=job,plugin=plugin,workers=1,required_only=True)['tasks'][0]
            self.assertEqual(before['output_inventory'],allocated['output_inventory'])
            self.assertEqual({'scene_02':'source_06','func_02':'source_05'},
                             {s['role']:s['source_id'] for s in allocated['output_inventory'][4:]})
            self.assertEqual(before['planner']['role_origins'],allocated['planner']['role_origins'])
            from tests.source_receipt_fixture import verify_corrected_gallery_slot
            verify_corrected_gallery_slot(self,job,allocated)
            from core.image_task_inputs import output_inventory_extends
            catalog=deepcopy(allocated['source_references']);next(s for s in catalog if s['source_id']=='source_06')['role']='func'
            first=allocated['output_inventory'][:4];all_slots=allocated['output_inventory']
            self.assertTrue(output_inventory_extends(first,all_slots,catalog))
            diagram=next(s for s in catalog if s['source_id']=='source_06')
            diagram.update(role='size',measurements=_local_measurements(['Tree height 7 ft']))
            smaller=initial_output_inventory(catalog,previous=allocated,job=job,requested_counts={'scene':1})
            self.assertNotIn('scene_02',{s['role'] for s in smaller})
            self.assertIn({'role':'size_02','source_id':'source_06'},smaller)
            self.assertTrue(output_inventory_extends(all_slots,smaller,catalog,superseded={'scene_02'}))
            required = initial_output_inventory(catalog,previous=allocated,job=job,requested_counts={'scene':2})
            self.assertNotEqual('source_06',next(s['source_id'] for s in required if s['role']=='scene_02'))
            for invalid in ({'role':'scene_03','source_id':'source_06'},{'role':'scene_99','source_id':'source_02'},
                            {'role':'func_03','source_id':'missing'}):
                self.assertFalse(output_inventory_extends(first,[*all_slots,invalid],catalog))
            self.assertTrue(kits.production_gallery_current(job,plugin,before['child']))

            drafts={row['role']:row for row in planner_wire(
                _planner_payload(intents,inventory=allocated['output_inventory']))['image_briefs']}
            def supply(prompt,images,**kwargs):
                return json.dumps({'decisions':[
                    {'role':item['role'],'action':'supply_plan','image_brief':drafts[item['role']]}
                    if item['work_kind']=='create_draft' else
                    {'role':item['role'],'action':'accept','reason':'Verified source-backed fixture plan'}
                    for item in feedback_payload(prompt)['roles']]})
            with patch('core.planning_feedback.gemini_stream_generate',side_effect=supply):
                result=kits.build_visual_design_kits(job_dir=job,plugin=plugin,workers=1,
                                                     work_roles=('scene_02','func_02'))
            self.assertFalse(result['failures'],result['failures'])
            tasks=build_image_tasks(job_dir=job,plugin=plugin,include_optional=True)['tasks']
            self.assertEqual(6,len(tasks))
            from core.release_manifest import source_inventory_coverage,_production_task_completion
            from core.batch_ledger import order_identity
            seed={'purpose':'image_test','seed_asin':before['child'],'marketplace':'US','child_ids':[before['child']]}
            self.assertNotEqual(order_identity(seed),order_identity({**seed,'image_roles':['func_02']}))
            picked=initial_output_inventory(before['source_references'],previous=before,requested_roles=['func_02'])
            self.assertEqual([{'role':'func_02','source_id':'source_05'}],picked)
            rest=[task for task in tasks if task['role']!='func_02']
            from core.final_source_intents import read_download_manifest
            with patch('core.release_manifest.read_download_manifest',return_value=read_download_manifest(job)):
                coverage=source_inventory_coverage(job_path=job,plugin=plugin,tasks=rest)
            self.assertEqual(['source_05','source_07'],[r['source_id'] for r in coverage['rows'] if r['status']=='output_missing'])
            with patch('core.release_manifest.read_download_manifest',return_value=read_download_manifest(job)):
                unseen=source_inventory_coverage(job_path=job,plugin=plugin,tasks=[])
            self.assertEqual({s['role'] for s in all_slots},{s['role'] for s in unseen['unformed_slots']})
            self.assertFalse(coverage['unformed_slots'])
            from core.image_response import RESPONSE_SCHEMA
            from core.io import write_json
            missing=next(t for t in tasks if t['role']=='func_02')
            digest=missing['source_sha256']; source_id=f"source_{missing['source_index']:02}"
            receipt=job/'reports/image_responses'/('a'*64)/(('b'*32)+'.json')
            receipt.parent.mkdir(parents=True,exist_ok=True)
            audit={'logical_task_id':missing['logical_task_id'],'task_fingerprint':missing['task_fingerprint'],
                   'response_binding':receipt.parent.name,'attempt_id':receipt.stem,
                   'references':[{'kind':'edit_base','source_id':source_id,'sha256':digest,'attachment_number':1}],
                   'inputs':[{'original_sha256':digest,'sent_sha256':digest}]}
            for phase,code,ack in [('local_submission_started',None,0),('gateway_result_unknown',524,1)]:
                if code:audit['http_status']=code
                write_json(receipt,dict(schema=RESPONSE_SCHEMA,binding=receipt.parent.name,status='submitted',
                                        submitted_at='2026-11-29T00:00:00Z',request_audit=audit))
                original=receipt.read_bytes()
                for _ in range(2):
                    with patch('core.release_manifest.read_download_manifest',return_value=read_download_manifest(job)):
                        checked=source_inventory_coverage(job_path=job,plugin=plugin,tasks=tasks,delivered_bindings={})
                    line=next(r for r in checked['rows'] if r['source_id']==source_id)
                    self.assertEqual((phase,ack,0),(line['status'],checked['submitted_source_count'],checked['covered_count']))
                self.assertEqual(original,receipt.read_bytes())
            from core.final_source_intents import read_final_source_intents
            reviewed=[{**r,'role':'review_required'} if r['source_sha256']==digest else r for r in read_final_source_intents(job,plugin=plugin)]
            for committed,expected in [(False,'review_required'),(True,'covered')]:
                binding={}
                if committed:
                    write_json(receipt,dict(schema=RESPONSE_SCHEMA,binding=receipt.parent.name,status='finalized',
                                           raw_sha256='d'*64,request_audit=audit))
                    binding[(missing['child'],missing['role'])]=(receipt.parent.name,receipt.stem)
                with patch('core.release_manifest.read_download_manifest',return_value=read_download_manifest(job)), patch(
                        'core.release_manifest.read_final_source_intents',return_value=reviewed):
                    checked=source_inventory_coverage(job_path=job,plugin=plugin,tasks=tasks,delivered_bindings=binding)
                self.assertEqual(expected,next(r['status'] for r in checked['rows'] if r['source_id']==source_id))
            delivered=[{'child':t['child'],'role':t['role'],'required_slot':t['role'] in ('main','scene','func','size'),
                        'final_decision':'approved'} for t in rest]
            completion=_production_task_completion(delivered,expected_required=4,source_coverage=coverage,
                frozen={before['child']:['main','scene','func','size']})
            self.assertEqual('success',completion['required']['status'])
            self.assertFalse(completion['full_image_delivery_complete'])
            self.assertEqual([],[(task['role'],task['formation_reason']) for task in tasks if task['formation_status']!='ready'])
            from core.image_prompt_compiler import compile_task_prompt
            scene=compile_task_prompt(task=next(t for t in tasks if t['role']=='scene'))
            self.assertIn('follow the scene lighting in ROLE',scene)
            self.assertIn('a partial view stays partial',scene)
            self.assertNotIn('lighting = soft_daylight',scene)
            from core.image_tasks import IMAGE_TASK_ARTIFACT,_task_fingerprint
            from core.image_prompt_compiler import compile_image_prompts,refresh_reviewed_slot
            from core.image_response import response_directory
            from core.io import write_jsonl
            from core import image_prompt_compiler as compiler
            from core.image_tasks import read_image_tasks
            # Issue one request under the photographed baseline's on-disk contract.
            # A later layout change must reach its unsent sibling on the normal entry.
            submitted=deepcopy(next(t for t in tasks if t['role']=='func'))
            submitted['policy_version']='output-evidence-child-direction-v58-original-photo-selection'
            submitted['input_revision_id']=submitted['task_fingerprint']=_task_fingerprint(submitted)
            stored=[submitted if t['role']=='func' else t for t in tasks]
            write_jsonl(job/'reports'/IMAGE_TASK_ARTIFACT,stored)
            with patch.object(compiler,'IMAGE_PROMPT_POLICY_VERSION','faithful-art-direction-projection-v94-selected-measurement-values'):
                prior_prompts=compile_image_prompts(job,stored,write=True)
            sent=next(p for p in prior_prompts if p['role']=='func')
            receipt_dir=response_directory({**submitted,'job_dir':str(job),'candidate_revision':0,'prompt':sent['prompt']})
            receipt=receipt_dir/'issued-layout.json'
            write_json(receipt,dict(schema=RESPONSE_SCHEMA,binding=receipt_dir.name,status='submitted',submitted_at='2026-12-03T00:00:00Z'))
            original_bytes=receipt.read_bytes()
            with patch.object(compiler,'DEMONSTRATION_LAYOUT',compiler.DEMONSTRATION_LAYOUT+' Place the caption immediately below the photograph.'):
                self.assertFalse(read_image_tasks(job)['issues'])
                self.assertFalse(compiler.read_image_prompts(job)['issues'])
                rebuilt=build_image_tasks(job_dir=job,plugin=plugin,include_optional=True)['tasks']
                actual={p['role']:p for p in compile_image_prompts(job,rebuilt,write=False)}
                self.assertEqual((sent['task_fingerprint'],sent['prompt_sha256']),(actual['func']['task_fingerprint'],actual['func']['prompt_sha256']))
                self.assertIn('Place the caption immediately below',actual['func_02']['prompt'])
            self.assertEqual(original_bytes,receipt.read_bytes())
            receipt.unlink()
            current=next(t for t in tasks if t['role']=='scene')
            original=deepcopy(current)
            original['image_direction']['visual_goal']='Frame the existing cabinet tightly against the original wall.'
            original['input_revision_id']=original['task_fingerprint']=_task_fingerprint(original)
            issued=[original if t['role']=='scene' else t for t in tasks]
            write_jsonl(job/'reports'/IMAGE_TASK_ARTIFACT,issued)
            prior_prompt=next(p['prompt'] for p in compile_image_prompts(job,issued,write=True) if p['role']=='scene')
            binding=response_directory({**original,'job_dir':str(job),'candidate_revision':0,'prompt':prior_prompt})
            binding.mkdir(parents=True,exist_ok=True)
            note={'child':current['child'],'role':'scene','visual_design_kit_id':result['tasks'][0]['visual_design_kit_id'],
                  'revision_note':'Use the accepted new room layout on this slot.'}
            with patch('core.planning_feedback.gemini_stream_generate',side_effect=accept_response):
                approved=kits.build_visual_design_kits(job_dir=job,plugin=plugin,workers=1,planning_tasks=[note])
            self.assertFalse(approved['failures'],approved['failures'])
            reviewed=approved['tasks'][0]
            revised_scene=next(b for b in reviewed['image_briefs'] if b['role']=='scene')
            later=deepcopy(reviewed['source_references'])
            edit=next(s for s in later if s['source_id']==revised_scene['source_id'])
            edit['claims'].append({'evidence_id':'late-caption','text':'Adjustable shelf','type':'source_visible'})
            old_file=job/'reports/candidate_manifests'/current['child']/'scene'/original['task_fingerprint']/'candidate0.json'
            write_json(old_file,{'task_fingerprint':original['task_fingerprint']})
            self.assertIsNotNone(kits._recovered_ready_role(job,reviewed,revised_scene,sources=later))
            edit['source_sha256']='f'*64
            self.assertIsNone(kits._recovered_ready_role(job,reviewed,revised_scene,sources=later))
            old_file.unlink()
            for status,expected in [('submitted',original),('finalized',current)]:
                write_json(binding/'original.json',dict(schema=RESPONSE_SCHEMA,binding=binding.name,status=status,submitted_at='2026-11-25T00:00:00Z'))
                picked=refresh_reviewed_slot(job,plugin,current['child'],'scene')
                self.assertEqual(expected['image_direction'],picked['image_direction'])
            from core.image_reference_context import project_reference_uses, require_assigned_edit_original, resolve_edit_references
            originals=allocated['source_references']
            assigned=next(s for s in originals if s['role']=='func')
            anchor=assigned['source_id']
            other=next(s['source_id'] for s in originals if s['role']=='main')
            draft={'role':'func_02','source_id':anchor,'image_direction':{'product_sources':[other,anchor],
                'presentation':{'scope':'whole_product'},'design_transfer':[]},'retained_object_ids':[]}
            with self.assertRaises(ValueError):require_assigned_edit_original(draft,assigned)
            self.assertEqual([other],project_reference_uses(draft['image_direction'])['product_sources'])
            crops=[[15,20,300,410],[570,190,880,690]]
            draft['image_direction']['reference_uses']=[{'source_id':anchor,'use':'state_independent',
                'subject':'Visible feature in shared photograph','box':box} for box in crops]
            refs=resolve_edit_references(draft,originals,job=job,child=allocated['child'],measurements={})
            self.assertEqual([(other,None),*( (anchor,box) for box in crops)],
                             [(r['source_id'],r.get('detail_panel')) for r in refs])
            for ref in refs:self.assertEqual(ref['sha256'],file_sha256(job/ref['path']))

        for production,expected in [(False,('func_02',)),(True,('main','scene','func','size','func_02'))]:
            with classified_workspace(extra_gallery=True,image_roles=('func_02',),production=production) as (job,intents):
                def select_one(prompt,images,**kwargs):
                    payload=json.loads(prompt.split('\n',1)[1]);slots=payload['output_inventory']
                    self.assertEqual(set(expected),{slot['role'] for slot in slots})
                    self.assertIn('source_05',[a['source_id'] for a in payload['attachment_map']])
                    text=json.dumps(planner_wire(_planner_payload(intents,inventory=[r for r in initial_output_inventory(intents) if r['role'] in expected])))
                    observe=kwargs['attempt_observer']
                    observe({'event':'request_count','physical_request_count':1})
                    observe({'status':'success','provider':'fixture','model':'fixture','response_text':text})
                    return text
                with patch.object(kits,'gemini_stream_generate',side_effect=select_one),patch(
                        'core.planning_feedback.gemini_stream_generate',side_effect=accept_response):
                    built=kits.build_visual_design_kits(job_dir=job,plugin=plugin,workers=1)
                self.assertFalse(built['failures'],built['failures'])
                self.assertEqual(set(expected),{s['role'] for s in build_image_tasks(job_dir=job,plugin=plugin)['tasks']})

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
            from core.final_source_intents import _prepare_source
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
            from core.final_source_intents import _local_measurements, demonstration_captions, _read_layout_text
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
            for expected in ('Cited source text saved for the affected role',''):
                self.assertEqual(expected,read_requested_source_text(job,'bed_frame',func['child'],'size',citation,None))
            proof=next(r for r in read_jsonl(path) if r['child']==func['child'] and r['source_index']==1)['ocr_evidence']
            self.assertIn({'box':citation['box'],'rotation':0},proof['regions'])
            for x,y in ((0,0),(1000,0),(0,1000),(1000,1000)):
                self.assertTrue(any(a<=x<=c and b<=y<=d for a,b,c,d in (r['box'] for r in proof['regions'])))
            self.assertEqual((4,4),(post.call_count,get_result.call_count))
            gemini.assert_not_called()

    def test_current_artifact_chain_has_one_fact_authority_and_typed_references(self):
        from tests.continuity_flow_fixture import verify_sibling_currentness
        verify_sibling_currentness(self)
        from core.visual_design_kit import build_visual_design_kits,read_visual_design_kits,_planner_trace_current
        from core.image_tasks import build_image_tasks
        from core.image_prompt_compiler import build_image_prompts,image_prompts_current
        from core.final_source_intents import build_final_source_intents,read_final_source_intents
        from core.image_task_inputs import visual_product_color,visual_variation_values
        from core.io import read_json
        from tests.test_visual_flow_contract import accept_response
        with classified_workspace(uncertain=True) as (job,intents):
            rebuilt=build_final_source_intents(job_dir=job,plugin=_Plugin())
            self.assertFalse(rebuilt['failures'])
            self.assertEqual([4],[r['source_index'] for r in rebuilt['reviews']])
            self.assertEqual(intents,rebuilt['tasks'])
            self.assertEqual(['main','scene','func','size','review_required'],[r['role'] for r in intents])
            raw=_planner_payload(intents)
            calls=[]
            def initial(prompt,images,**kwargs):
                calls.append('plan');self.assertEqual('planning_gallery',Path(images[-1]).parent.name)
                self.assertTrue(all(Path(p).is_file() for p in images))
                observer=kwargs['attempt_observer'];observer(dict(event='request_count',physical_request_count=1))
                wire=planner_wire(raw)
                wire['display_copy']='extra explanation'
                wire['image_briefs']=['notes',*wire['image_briefs'],'end of notes']
                text=json.dumps(wire)
                observer(dict(status='success',provider='fixture',model='fixture',response_text=text))
                return text
            def after_received(*args,**kwargs):
                initial(*args,**kwargs);raise KeyboardInterrupt()
            with patch('core.visual_design_kit.gemini_stream_generate',side_effect=after_received):
                with self.assertRaises(KeyboardInterrupt):build_visual_design_kits(job_dir=job,plugin=_Plugin(),workers=1)
            with patch('core.visual_design_kit.gemini_stream_generate', side_effect=AssertionError('Recovered initial response')), patch('core.planning_feedback.gemini_stream_generate',side_effect=accept_response) as feedback:
                result=build_visual_design_kits(job_dir=job,plugin=_Plugin(),workers=1)
                self.assertFalse(result['failures'],result['failures'])
                kit=read_visual_design_kits(job,plugin=_Plugin())['tasks'][0]
                self.assertTrue(all(b['status']=='ready' for b in kit['image_briefs']),kit['image_briefs'])
                self.assertEqual(0,feedback.call_count)
                tasks=build_image_tasks(job_dir=job,plugin=_Plugin(),include_optional=True)
                self.assertFalse(tasks['failures'],tasks['failures']);self.assertEqual(4,len(tasks['tasks']))
                prompts=build_image_prompts(job_dir=job,plugin=_Plugin());self.assertFalse(prompts['failures'],prompts['failures'])
                catalog={s['source_id']:s['observation'] for s in kit['source_references']}
                for t,p in zip(tasks['tasks'],prompts['prompts']):
                    observed=[catalog[r['source_id']] for r in t['generation_references'] if r['source_id'] in catalog]
                    actual=any(o.get('evidence_origin')!='local_gallery' and any(v['sale_membership'] in
                               {'product','included_accessory','unknown'} for v in o.get('objects',[])) for o in observed)
                    self.assertEqual(actual,'registered instances' in p['prompt'])
                    self.assertIn(t['generation_references'][0]['source_id'],p['prompt'])
                self.assertTrue(image_prompts_current(job,_Plugin()))
                from core import image_tasks as task_owner
                from core.image_prompt_compiler import image_branch_currentness
                with patch('core.asset_manager.download_artifacts_current',return_value=(True,[])),patch.object(
                        task_owner,'_expected_rows',wraps=task_owner._expected_rows) as projected:
                    self.assertEqual((True,''),image_branch_currentness(job,_Plugin()))
                    self.assertEqual(1,projected.call_count,'Validate tasks once within a branch check')
                again=build_visual_design_kits(job_dir=job,plugin=_Plugin(),workers=1)
                self.assertFalse(again['failures']);self.assertEqual(['plan'],calls);self.assertEqual(0,feedback.call_count)
            from core.visual_design_kit import preflight_planning_tasks
            choice=[{'child':kit['child'],'role':'main','visual_design_kit_id':kit['visual_design_kit_id']}]
            before={p.relative_to(job).as_posix():file_sha256(p) for p in job.rglob('*') if p.is_file()}
            self.assertEqual({kit['child']:{'main'}},preflight_planning_tasks(job,_Plugin(),choice))
            for bad in (choice*2,[{**choice[0],'visual_design_kit_id':'0'*64}],[{**choice[0],'role':'foreign'}]):
                with self.assertRaises(ValueError):preflight_planning_tasks(job,_Plugin(),bad)
            with patch('core.visual_design_kit.gemini_stream_generate',side_effect=AssertionError('No full replan')):
                limited=build_visual_design_kits(job_dir=job,plugin=_Plugin(),planning_tasks=choice,workers=1)
            self.assertFalse(limited['failures'])
            self.assertEqual(before,{p.relative_to(job).as_posix():file_sha256(p) for p in job.rglob('*') if p.is_file()})
            from tests.audit_planning_fixture import verify_recovery_dependencies
            verify_recovery_dependencies(self,job,kit,tasks['tasks'],prompts['prompts'])
            from core.image_tasks import _expected_rows
            changed_sources=deepcopy(intents)
            changed_sources[2]['visual_evidence']['objects'][0]['state']='A changed source-bound subject'
            with patch('core.image_tasks.selected_task_source_intents',return_value=changed_sources):
                partial=_expected_rows(job,_Plugin(),include_optional=True)
            self.assertEqual(['func'],[r['role'] for r in partial if r['formation_status']=='blocked'])
            self.assertEqual(3,sum(r['formation_status']=='ready' for r in partial))
            self.assertEqual(kit,read_visual_design_kits(job,plugin=_Plugin())['tasks'][0],
                             'Role-local execution failure must not rewrite the sealed plan')
            from core.io import read_jsonl,write_jsonl
            from core.visual_design_kit import VisualDesignKitError
            plan_path=job/'reports/visual_design_kits_v21.jsonl';saved=read_jsonl(plan_path)
            tampered=deepcopy(saved);tampered[0]['image_briefs'][0]['status']='pending'
            try:
                write_jsonl(plan_path,tampered)
                with self.assertRaises(VisualDesignKitError):read_visual_design_kits(job,plugin=_Plugin())
            finally:write_jsonl(plan_path,saved)
            func=next(t for t in tasks['tasks'] if t['role']=='func')
            self.assertEqual(['edit_base'],[ref['kind'] for ref in func['generation_references']])
            self.assertEqual(func['source_sha256'],func['generation_references'][0]['sha256'])
            self.assertNotIn('claim_reviews',kit['image_briefs'][2]);self.assertNotIn('design_review',kit['image_briefs'][2])
            import shutil
            with tempfile.TemporaryDirectory() as moved:
                shutil.copytree(job,Path(moved)/'copied');self.assertTrue(_planner_trace_current(Path(moved)/'copied',kit))
            changed=deepcopy(kit);changed['image_briefs'][0]['image_direction']['visual_goal']='An unapproved replacement'
            self.assertFalse(_planner_trace_current(job,changed))
            initial=read_json(job/kit['planner']['initial_origin']['path'])
            original=job/initial['raw_path'];original.write_text('{}',encoding='utf-8')
            self.assertFalse(_planner_trace_current(job,kit))
            from core.final_source_intents import final_source_intents_current, read_download_manifest
            downloads=deepcopy(read_download_manifest(job));changed=downloads['rows'][1]
            gallery_fixture(4).save(job/changed['raw_path'])
            changed['source_sha256']=file_sha256(job/changed['raw_path'])
            with patch('core.final_source_intents.read_download_manifest',return_value=downloads):
                self.assertFalse(final_source_intents_current(job,_Plugin())[0])
                build_final_source_intents(job_dir=job,plugin=_Plugin())
                self.assertEqual('review_required',read_final_source_intents(job,plugin=_Plugin())[1]['role'])
        variation={'specs':{'color':'Grey'},'normalized_facts':{'variation':{'color':'Grey Full Over Full with Trundle'}}}
        before=deepcopy(variation);self.assertEqual('Grey',visual_product_color(variation));self.assertEqual({'color':'Grey'},visual_variation_values(variation));self.assertEqual(before,variation)

    def test_compiled_prompt_preserves_design_facts_units_and_authorized_text(self):
        from core.image_prompt_compiler import compile_task_prompt
        from core.image_task_inputs import build_display_copy_contract
        from core.plugin import discover_plugins
        from core.required_role_policy import compiled_image_policy
        from core.image_tasks import _edit_contract
        from core.design_reference_library import UNFRAMED_TEXT
        from tests.four_category_fixture import verify_policy_domains
        from tests.role_policy_fixture import verify_role_policy_scope
        verify_policy_domains(self);verify_role_policy_scope(self)
        from core.visual_design_kit_compiler import compile_visual_design_kit_response
        from tests.test_visual_flow_contract import source,draft,role_row
        for category,plugin in discover_plugins().items():
            if category=='office_chair':continue
            policy=compiled_image_policy(plugin)
            for role in ('main','scene','func','size'):
                task=current_image_task(role,category_id=category);task['category_image_policy']=policy
                task['edit_contract']=_edit_contract(role,task['measurement_authority'],policy)
                before=deepcopy(task);prompt=compile_task_prompt(task=task)
                from core.design_reference_library import DEMONSTRATION_LAYOUT, PHOTO_COMPOSITION, MEASUREMENT_LAYOUT
                self.assertEqual(role == 'func', DEMONSTRATION_LAYOUT in prompt)
                self.assertEqual(role == 'size', MEASUREMENT_LAYOUT in prompt)
                self.assertNotIn(PHOTO_COMPOSITION.rstrip('.'),prompt)
                if role=='main':
                    isolated=deepcopy(task)
                    isolated['image_direction']['presentation']['state']='The unit stands on its square foot; remove the temporary display block.'
                    self.assertIn('remove the temporary display block',compile_task_prompt(task=isolated))
                if role == 'scene':
                    for mode in ('source_setting','designed_environment'):
                        edit=_edit_contract(role,task['measurement_authority'],policy,environment_mode=mode)
                        self.assertEqual(mode=='designed_environment','Build the planned new room' in ' '.join(edit['replace']))
                    partial=deepcopy(task)
                    partial['image_direction']['presentation']['scope']='detail_only'
                    self.assertNotIn('Frame the complete evidenced silhouette',compile_task_prompt(task=partial))
                    self.assertIn('Frame the complete evidenced silhouette',prompt)
                if category == 'bed_frame' and role in {'main','scene'}:
                    self.assertNotIn(policy['role_visual_direction'][role][0].rstrip('.'), prompt)
                self.assertNotIn('including their current visible extent',prompt)
                self.assertEqual(before,task)
                # The shared functional layout and close-up contracts are independent of category.
                if role=='func' and category=='bed_frame':
                    macro=deepcopy(task);presentation=macro['image_direction']['presentation']
                    presentation['state']='Press the release lever. The right inset enlarges the surface finish.'
                    macro['image_direction']['visual_goal']='Preserve the hand action. Convert the circular magnifier into a borderless close photograph.'
                    target=compile_task_prompt(task=macro)
                    self.assertIn('Press the release lever.',target)
                    self.assertIn('surface finish',target)
                    self.assertIn('Preserve the hand action',target)
                    self.assertIn('Use straight joins or open edges',target)
                    presentation.update(state='A graphic pointer at the button locates the release.',
                        detail_panel={'source_id':macro['generation_references'][0]['source_id'],'box':[120,310,330,490],'use':'locator'})
                    macro['image_direction']['supporting_view']='Keep the tap symbol on the same button and preserve the visible physical markings.'
                    control=compile_task_prompt(task=macro)
                    self.assertNotIn('tap symbol',control)
                    self.assertIn('on the same button',control)
                    self.assertIn('physical markings',control)
                    presentation.update(state='The control is identified by source artwork, with no physical hand contact.')
                    presentation['detail_panel']['use']='standalone_photo'
                    controller=compile_task_prompt(task=macro)
                    self.assertNotIn('Keep the tap symbol',controller)
                    self.assertNotIn('photographed hands demonstrating contact',controller)
                    self.assertIn('no physical hand contact',controller)
                    installation=deepcopy(macro)
                    installation['image_direction']['presentation'].update(state='Two numbered joint ends with a turn arrow.',
                        matched_joints=[{'source_id':installation['generation_references'][0]['source_id'],'mark':'2',
                            'box':[120,310,330,490],'action':'rotate'}])
                    installation['image_direction']['placement']='Show both ends in a circular inset with numbered step circles. Show the shaping hands in a circular inset.'
                    for repair in (False,True):
                        assembled=compile_task_prompt(task=installation,targeted_edit=repair)
                        bound=assembled.split('[REFERENCE]')[1].split('[STYLE]')[0]
                        self.assertEqual(not repair,'only this joint detail may use a circular installation close-up' in bound)
                        self.assertIn('First end 2 mates with second end 2',bound)
                        self.assertNotIn('in a circular inset',assembled)
                    installation['image_direction']['presentation']['matched_joints']=[]
                    self.assertNotIn('circular installation close-up',compile_task_prompt(task=installation))
                if role == 'func':
                    self.assertNotIn('Edit attachment 1 directly',prompt)
                    self.assertIn('ROLE sets the focal view',prompt)
                else:
                    self.assertIn('first attachment',prompt.lower())
                self.assertIn('visible',prompt.lower())
                self.assertNotIn('Attachment 2',prompt)
                if role in {'func', 'size'}:
                    self.assertIn(UNFRAMED_TEXT,prompt)
                    self.assertIn(task['image_direction']['visual_goal'],prompt)
                    self.assertIn('Keep the visible part count and placement',prompt)
                    if category=='bed_frame':
                        task['image_direction']['presentation']['scope']='detail_only'
                        detail=compile_task_prompt(task=task)
                        self.assertIn('keeping any unseen surfaces out of view', detail)
                        self.assertNotIn('body_style',compile_task_prompt(task={**task,'display_copy_contract':{'mode':'none','title':'','labels':[],'bindings':[]},'renderable_text_contract':{'mode':'none','strings':[]}}))
        for role in ('func','size'):
            task=current_image_task(role)
            task['family_art_direction']['graphic_direction']['backing_color'] = '#FFFFEE'
            task['family_art_direction']['typography_direction']['body_style'] = 'Use small local backing.'
            task['image_direction'].update(visual_goal='Show both sliding directions. Use rounded cards for the hinge details.',
                placement='Move the hinges to the right, remove the original captions.',
                supporting_view='Set the tree at left, with two incidental bystanders beside a toy train.')
            task['image_direction']['presentation']['state']='Mount the lens in a circular frame. Keep the rounded box under the bed. A woman in the original clothing pulls the drawer by its handle. A different adult in eucalyptus green bends to touch the box lid at its near corner.'
            for targeted in (False,True):
                sent=compile_task_prompt(task=task,targeted_edit=targeted)
                self.assertEqual(not targeted,UNFRAMED_TEXT in sent)
                if targeted:
                    self.assertIn('change only the selected caption',sent)
                elif role=='size' and task['measurement_authority'].get('mode')=='source_image':
                    self.assertIn('specifications printed in the source footer',sent.split('[TEXT]')[1])
                    self.assertNotIn('Discard the original caption strip',sent)
                else:
                    self.assertIn('Discard the original caption strip',sent)
                self.assertEqual(not targeted,'Use straight joins or open edges for the planned photographs.' in sent)
                self.assertEqual(not targeted,'Keep curved hardware, contacts and motion arrows intact.' in sent)
                self.assertEqual(role == 'func' and not targeted, DEMONSTRATION_LAYOUT in sent)
                self.assertEqual(not targeted,'Show both sliding directions' in sent)
                self.assertEqual(not targeted,'Move the hinges to the right' in sent)
                self.assertNotIn('remove the original captions',sent)
                self.assertNotIn('rounded cards',sent)
                if role=='func' and not targeted:
                    self.assertNotIn('toy train',sent)
                    self.assertNotIn('original clothing',sent)
                    self.assertIn('pulls the drawer by its handle',sent)
                    self.assertIn('in eucalyptus green bends to touch the box lid at its near corner',sent)
                    self.assertIn('Mount the lens in a circular frame.',sent)
                    self.assertIn('Keep the rounded box under the bed.',sent)
                for retired in ('backing_color','small local backing','Put captions in white rounded boxes'):
                    self.assertNotIn(retired,sent)
        task=current_image_task('func');story=task['display_copy_contract']
        task['display_copy_contract']={**story,'labels':[],'bindings':story['bindings'][:1]}
        task['renderable_text_contract']={'mode':'exact','strings':[story['title']]}
        direction=task['image_direction'];direction['environment_mode']='designed_environment'
        direction['presentation'].update(scope='whole_product',state='Only the original four rooms, without inserted products.')
        direction['visual_goal']='Show these four placement ideas with their labels.'
        usage=compile_task_prompt(task=task)
        self.assertIn('four placement ideas with their labels',usage)
        self.assertIn('without inserted products',usage)
        self.assertNotIn('Use attachment 1 as the shot list',usage)
        self.assertEqual(story['title'],build_display_copy_contract([],{'display_copy_contract':story},product_claims=[dict(evidence_id='title',text='Flexible Shelf Storage'),dict(evidence_id='label-1',text='Adjustable Shelf'),dict(evidence_id='label-2',text='Open Storage Access')])['title'])
        original=source();planned=draft();planned['image_direction']['product_sources']=['foreign']
        result=compile_visual_design_kit_response(dict(family_art_direction=current_art_direction(),image_briefs=[planned]),source_manifest=[original],output_inventory=initial_output_inventory([original]))
        self.assertEqual('pending',role_row(result)['status'])


if __name__=='__main__':
    unittest.main()
