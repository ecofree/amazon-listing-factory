"""End-to-end local roles, child style and image-model copy."""
from unittest import TestCase
from unittest.mock import patch
from tests.current_image_contract_fixture import current_product_feature
from tests.test_image_branch_v1 import classified_workspace,_Plugin
from core.image_tasks import build_image_tasks
from core.image_prompt_compiler import build_image_prompts
from core import visual_design_kit as kits
from core.io import read_jsonl,write_jsonl
def source(role='func', source_id='source_00'):
    return dict(source_id=source_id,source_index=int(source_id.split('_')[-1]),role=role,
        source_path='source.png',source_sha256='a'*64,input_revision_id='source-revision',
        shopping_intent='Explain the visible product',claims=[dict(evidence_id='local-four',text='Central compartment has four storage spaces')],measurements=[],
        observation=dict(status='success',product_extent='whole_view',reference_purposes=['appearance','feature'],
            objects=[dict(object_id='frame',kind='cabinet',sale_membership='product',visibility='visible',state='one cabinet',
                membership_evidence=[dict(fact_id='product.title',quote='Cabinet')])],
            product_features=[current_product_feature()],evidence=[],evidence_gaps=[],text_gaps=[],measurement_issues=[]))




class VisualFlowContractTests(TestCase):
    def test_setup_copy_follows_the_photos_and_keeps_factual_clues(self):
        from core.image_task_inputs import local_purpose
        from core.image_prompt_compiler import compile_task_prompt
        from tests.current_image_contract_fixture import current_image_task
        view=source()
        view['trusted_text']=['Connect the legs','Adjust the feet']
        task=current_image_task('func')
        for lines, guide in [(['1','Connect the legs','2','Adjust the feet','3','Connect the legs'],True),
                             (['1','Connect the legs','2','Adjust the feet'],True),
                             (['1','Adjust the feet'],False)]:
            view['ocr_evidence']={'lines':lines}
            task['image_direction']=local_purpose(view,'func')
            prompt=compile_task_prompt(task=task)
            self.assertIn('Adjust the feet',prompt)
            self.assertNotIn('"Connect the legs":',prompt)
            self.assertEqual(guide,'finished item or its setting' in prompt)

        from core.image_tasks import _form_task,validate_image_task
        from core.image_task_inputs import task_specs
        from core.image_provider_transport import _panel_bytes
        from core.io import file_sha256
        from PIL import Image,ImageDraw
        from io import BytesIO
        from tempfile import TemporaryDirectory
        from pathlib import Path
        child=task['child']
        with TemporaryDirectory() as directory:
            job=Path(directory)
            photo=job/'pair.png'
            pair=Image.new('RGB',(180,100),'white')
            pair.paste('green',(5,5,85,95))
            pair.paste('blue',(95,5,175,95))
            pair.save(photo)
            subject=dict(view,child=child,source_path='pair.png',source_sha256=file_sha256(photo),
                         role='main',visual_evidence=view['observation'],signals={'complete_view_candidate':True})
            sheet=Image.new('RGB',(300,120),'white')
            spans=[]
            for i,color in enumerate(('brown','grey','blue')):
                left=i*100+5
                ImageDraw.Draw(sheet).rectangle((left,6,left+90,94),fill=color)
                spans.append(dict(text=str(i+1),box=[round(left*10/3),50,round((left+90)*10/3),780]))
            sheet.save(job/'guide.png')
            labels=[dict(text=text,box=[x,y,x+230,y+45]) for text,y,starts in
                    [('Hold for 3 seconds',870,[50,380]),('Connect the legs',810,[380,710])] for x in starts]
            guide=dict(view,child=child,source_path='guide.png',source_sha256=file_sha256(job/'guide.png'),
                       source_index=6,source_id='source_06',trusted_text=['Assembly guide','Hold for 3 seconds','Connect the legs'],
                       ocr_evidence={'text_positions':spans+labels},visual_evidence=dict(view['observation'],product_extent='unassessed'))
            inventory=[dict(role='func',source_id='source_06')]
            kit=dict(child=child,family_art_direction=task['family_art_direction'],family_design_id='test',product_claims=[])
            def form(primary,local):
                product=dict(asin=child,sold_unit_count=2,sold_unit_count_source='apify_explicit_pack_count')
                spec,=task_specs(product,[primary,local],inventory=inventory,subject_id='source_00')
                row=_form_task(job=job,plugin=_Plugin(),child=product,spec=spec,prior_rows={},
                               design_kit=kit,image_policy={},product_type='bathroom_cabinet')
                self.assertEqual('ready',row['formation_status'],row['formation_reason'])
                validate_image_task(row)
                return row
            selected=form(subject,guide)
            refs=selected['generation_references']
            self.assertEqual(['source_00']+['source_06']*len(spans),[r['source_id'] for r in refs])
            self.assertIn('Hold for 3 seconds',compile_task_prompt(task=selected))
            self.assertNotIn('Connect the legs',compile_task_prompt(task=selected))
            self.assertEqual(2,selected['product_facts']['sold_unit_count'])
            with Image.open(BytesIO(_panel_bytes(photo.read_bytes(),refs[0]['detail_panel']))) as crop:
                colors={color for _,color in crop.getcolors()}
                self.assertIn((0,128,0),colors)
                self.assertNotIn((0,0,255),colors)
            for primary,local in [(dict(subject,child='other'),guide),(dict(subject,source_sha256='b'*64),guide),
                                  (subject,dict(guide,visual_evidence=view['observation'])),
                                  (subject,dict(guide,ocr_evidence={})),(subject,dict(guide,trusted_text=['Surface material']))]:
                refs=form(primary,local)['generation_references']
                self.assertEqual(['source_06'],[r['source_id'] for r in refs])
                self.assertNotIn('detail_panel',refs[0])

    def test_one_photo_and_one_style_survive_local_changes(self):
        with classified_workspace(extra_gallery=True) as (job,intents):
            def style(prompt,images,**kw):
                self.assertEqual(1,len(images))
                self.assertIn('"finish": "white"',prompt)
                self.assertIn('"product": "bathroom cabinet"',prompt)
                self.assertNotIn('Wall Mount',prompt)
                self.assertNotIn('Adjustable Shelf',prompt)
                self.assertEqual('visual_planning',kw['client_scope'])
                kw['attempt_observer']({'event':'request_count','physical_request_count':1})
                return 'Soft daylight with ink blue accents.'
            plugin=_Plugin()
            with patch.object(kits,'gemini_stream_generate',side_effect=style) as call:
                first=kits.build_visual_design_kits(job_dir=job,plugin=plugin)
                self.assertFalse(first['failures'],first['failures'])
                local=kits._intents_by_child(job,plugin)
                item=next(r for r in next(iter(local.values())) if r['role']=='func')
                item['trusted_text']=['Hinge detail']
                with patch.object(kits, '_intents_by_child',return_value=local):
                    changed=kits.build_visual_design_kits(job_dir=job,plugin=plugin)
                self.assertFalse(changed['failures'],changed['failures'])
                self.assertNotEqual(first['tasks'][0]['input_revision_id'],changed['tasks'][0]['input_revision_id'])
                again=kits.build_visual_design_kits(job_dir=job,plugin=plugin)
                self.assertFalse(again['failures'],again['failures'])
                self.assertEqual(1,call.call_count)
            tasks=build_image_tasks(job_dir=job,plugin=plugin,include_optional=True)['tasks']
            prompts=build_image_prompts(job_dir=job,plugin=plugin)['prompts']
            self.assertEqual(len(tasks),len(first['tasks'][0]['output_inventory']))
            self.assertTrue(all(t['formation_status']=='ready' and t['source_sha256']==t['edit_base_sha256'] for t in tasks))
            self.assertGreater(len(tasks),4)
            for item in prompts:
                self.assertIn('ink blue accents',item['prompt'])
                self.assertLess(item['prompt'].index('ink blue accents'),item['prompt'].index('"finish": "white"'))
                copy=item['prompt'].split('[TEXT]')[1].split('[OUTPUT]')[0]
                self.assertEqual(item['role_family'] in ('main','scene'),'No added text' in copy)
                if item['role_family']=='func':
                    self.assertNotIn('durability',copy)
            from tests.source_receipt_fixture import verify_corrected_gallery_slot
            verify_corrected_gallery_slot(self,job,again['tasks'][0])
            path=job/'reports'/kits.VISUAL_DESIGN_KIT_ARTIFACT
            rows=read_jsonl(path)
            # Corruption on another child cannot suppress a valid scoped preflight
            # or cause the writer to replace that child's record.
            from core.image_generation import preflight_generation_tasks
            other={**rows[0],'child':'B000000002'}
            write_jsonl(path,[other,*rows])
            child=rows[0]['child']
            with patch.object(kits,'gemini_stream_generate',side_effect=AssertionError('Do not repay for the same style')):
                rebuilt=kits.build_visual_design_kits(job_dir=job,plugin=plugin,work_children=(child,))
            self.assertFalse(rebuilt['failures'])
            self.assertIn(other,read_jsonl(path))
            with patch('core.asset_manager.download_artifacts_current',return_value=(True,[])):
                _,selected,_=preflight_generation_tasks(job,plugin,work_children=(child,))
            self.assertEqual(len(tasks),len(selected))
            self.assertTrue(all(t['formation_status']=='ready' for t in selected))
            write_jsonl(path,rows)
            from tests.recovery_contract_fixture import verify_explicit_candidate_adoption
            verify_explicit_candidate_adoption(self,job,plugin,tasks,prompts)
            rows[0]['family_art_direction']['style']='Changed after settlement'
            write_jsonl(path,rows)
            with self.assertRaises(kits.VisualDesignKitError):
                kits.read_visual_design_kits(job,plugin=plugin)

    def test_style_route_accounting_and_recovery(self):
        from tests.planning_route_recovery_fixture import verify_route_recovery,verify_transport_checkpoint
        verify_route_recovery(self)
        verify_transport_checkpoint(self)

    def test_declared_measurement_requires_matching_scope_and_authorization(self):
        from tests.statement_measurement_fixture import verify_statement_measurements
        verify_statement_measurements(self)
