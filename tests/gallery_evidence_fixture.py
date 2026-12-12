"""Exercise original gallery pixels, structured OCR blocks and the recorded planning response."""
import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from core import final_source_intents as classification
from core.image_prompt_compiler import compile_task_prompt
from core.image_role_ocr import _structured_lines, transcription_layout
from core.image_task_inputs import initial_output_inventory, task_specs
from core.image_tasks import _form_task, validate_image_task
from core.io import file_sha256
from core.plugin import load_plugin
from core.required_role_policy import compiled_image_policy
from core.status import input_revision_id
from core.visual_design_kit import _source_manifest, compact_product_claims, visual_design_kit_prompt
from core.visual_design_kit_compiler import bind_planner_response, compile_visual_design_kit_response, project_edit_brief


def verify_gallery_evidence(test):
    fixtures=Path(__file__).parent/'fixtures'
    originals=json.loads((fixtures/'gallery_ocr_records.json').read_text(encoding='utf-8'))
    diagrams=[]
    for name,record in originals.items():
        with test.subTest(original=name), TemporaryDirectory() as tmp:
            job=Path(tmp)
            image=job/(name+'.jpg')
            image.write_bytes((fixtures/image.name).read_bytes())
            test.assertEqual(record['source_sha256'],file_sha256(image))
            lines=_structured_lines(record['records']) if record['records'] else []
            ocr={'job_id':'saved-ocr','available':True,'lines':lines,'regions':record['regions'],
                 **transcription_layout(record['records'],lines,record['regions'],image)}
            if not record['records']:
                ocr.update(available=False,job_id='',error='')
            child={'asin':record['child'],'title':record['title'],'bullets':record.get('bullets',[])}
            download={'child':child['asin'],'index':record['index'],'source_sha256':file_sha256(image),'raw_path':image.name}
            plugin=load_plugin(record['category'])
            prepared=classification._prepare_source(job,plugin,download,child,None,None,None,
                                                     transcription=ocr,allow_submit=False)
            if name in {'bed_frame_chart','bed_mattress_fit'}:
                from core.measurement_sources import whole_size_source, diagram_attribute_fields
                row=classification._build_final_row(prepared)
                source,=_source_manifest([row],job=job)
                test.assertEqual('size',source['role'])
                diagrams.append(source)
                if name=='bed_mattress_fit':
                    test.assertFalse(whole_size_source(row))
                    test.assertFalse(whole_size_source(source))
                    test.assertNotIn('physical_dimensions',diagram_attribute_fields([source]))
                    continue
                test.assertEqual(['PRODUCT INFORMATION'],lines)
                test.assertFalse(source['measurements'])
                test.assertFalse(source['claims'])
                test.assertIn('measurement',source['observation']['reference_purposes'])
                for text in ([],[*lines,'78.3"','54.3"','71.9"','Weight Capacity: 800 lbs']):
                    variant=classification._prepare_source(job,plugin,download,child,None,None,None,
                        transcription={**ocr,'lines':text,'text_positions':[],'chart_without_text':not text},allow_submit=False)
                    test.assertEqual('size',variant['role'])
                    test.assertEqual(4 if text else 0,len(variant['measurements']))
                continue
            if name=='cabinet_maker_attribution':
                test.assertEqual('scene',prepared['role'])
                test.assertEqual(set(lines),set(prepared['ocr']['attribution_lines']))
                test.assertEqual([],classification._build_final_row(prepared)['claims'])
                continue
            if name=='cabinet_dimension_chart':
                test.assertTrue(prepared['ocr']['requested'])
                test.assertIn(prepared['role'],('size','review_required'))
                split=['2 doors','2 drawers']
                for other,excluded in (([20,50,250,300],True),([510,50,800,300],False),(None,False)):
                    positions=[{'text':s,'box':b} for s,b in zip(split,([20,50,250,300],other)) if b]
                    read={**ocr,'lines':split,'text_positions':positions,'available':True,'job_id':'saved-ocr'}
                    case=classification._prepare_source(job,plugin,download,{**child,'specs':{'number_of_doors':1}},
                        None,None,None,transcription=read,allow_submit=False)
                    row=classification._build_final_row(case)
                    classification._validate_row(row)
                    test.assertEqual(excluded,row['role']=='excluded_wrong_variant')
                continue
            test.assertEqual('func',prepared['role'])
            row=classification._build_final_row(prepared)
            sources=_source_manifest([row],job=job)
            if name=='bed_frame_feature':
                test.assertIn('PROTECTIVE PAD',[c['text'] for c in sources[0]['claims']])
                continue
            if name in {'mirror_mount_options','drawer_stop'}:
                source=sources[0]
                claims={c['text']:c['evidence_id'] for c in source['claims']}
                def binding(text,ids,target=None):
                    return {'text':text,'target':target,'evidence_ids':list(ids)}
                if name=='mirror_mount_options':
                    proposed=binding('Surface mounting is supported',[claims['SURFACE MOUNT']],
                        {'source_id':source['source_id'],'subject':'surface-mount option at the right',
                         'box':[845,358,985,529],'mark':'cross'})
                    original='SURFACE MOUNT'
                else:
                    ids=[claims[s] for s in ('Protect drawers from','accidentally falling off the','slides')]
                    proposed=binding('This stop allows drawers to fall off the slides',ids)
                    original='Protect drawers from accidentally falling off the slides'
                draft={'role':'func','source_id':source['source_id'],'image_direction':{'product_sources':[source['source_id']]},
                       'display_copy':{'title':binding('Cabinet top load capacity: 550 lb',proposed['evidence_ids']),
                                       'labels':[proposed]}}
                revised=project_edit_brief(draft,sources)['display_copy']
                test.assertIsNone(revised['title'])
                test.assertEqual([original],[r['text'] for r in revised['labels']])
                if name=='mirror_mount_options':
                    test.assertEqual(proposed['target'],revised['labels'][0]['target'])
                continue
            proposal=record['planner_reply']['image_briefs'][0]
            role=proposal['role']
            inventory=initial_output_inventory(sources,requested_roles=['func'])
            inventory[0]['role']=role
            policy=compiled_image_policy(plugin)
            claims=compact_product_claims(child)
            if name=='tree_care_labels':
                care={'No Watering','No Pruning','Mess-Free'}
                located=[c for c in sources[0]['claims'] if c['text'] in care]
                test.assertEqual(care,{c['text'] for c in located})
                test.assertEqual(3,len({tuple(c['label_box']) for c in located}))
                repeated=deepcopy(row)
                repeated['ocr_evidence']['text_positions'].append({'text':'No Watering','box':[20,700,130,745]})
                claims=_source_manifest([repeated],job=job)[0]['claims']
                test.assertEqual(2,len({c['evidence_id'] for c in claims if c['text']=='No Watering'}))
                request=visual_design_kit_prompt(plugin,child,policy,sources,output_inventory=inventory)
                for claim in located:
                    test.assertIn(claim['evidence_id'],request)
            received=bind_planner_response(record['planner_reply'],inventory,sources=sources)
            kit=compile_visual_design_kit_response(received,source_manifest=sources,output_inventory=inventory,
                                                  category_id=plugin.category_id,main_policy=policy['main_image_policy'],product_claims=claims)
            kit.update(source_references=sources,product_claims=claims,approved_design_references=[],
                       family_design_id=input_revision_id({'child':child['asin'],'art':kit['family_art_direction']}))
            spec=next(s for s in task_specs(child,sources,inventory=inventory,include_optional=True) if s['role']==role)
            task=_form_task(job=job,plugin=plugin,child=child,spec=spec,design_kit=kit,image_policy=policy,
                            product_type=plugin.product_type,prior_rows={})
            test.assertEqual('ready',task['formation_status'],task['formation_reason'])
            validate_image_task(task,job=job)
            prompt=compile_task_prompt(task=task)
            refs=task['generation_references']
            test.assertEqual({record['source_sha256']},{r['sha256'] for r in refs})
            labels=[b['text'] for b in proposal['display_copy']['labels']]
            for text in labels:
                test.assertIn(text,task['renderable_text_contract']['strings'])
                test.assertIn(text,prompt.split('[TEXT]',1)[1])
            if name=='cabinet_mount_steps':
                test.assertEqual(3,len(labels))
                test.assertEqual(3,len({tuple(ref['detail_panel']) for ref in refs if ref.get('detail_panel')}))
                continue
            if name=='mirror_glass_face':
                test.assertEqual(['High-strength tempered glass','Impact-resistant'],labels)
                crop,=refs
                test.assertLess(crop['detail_panel'][2],550)
                for regions in ([crop,crop],[{**crop,'detail_panel':[540,263,992,745]}]):
                    projection=project_edit_brief(received['image_briefs'][0],sources,claims,reference_regions=regions)
                    test.assertEqual([],projection['display_copy']['labels'])
                continue
            draft=received['image_briefs'][0]
            authorized=draft['display_copy']['labels'][-1]
            bad=deepcopy(draft)
            bad['display_copy']['title']={**authorized,'text':'550 lb capacity'}
            bad['display_copy']['labels']+=[{**authorized,'text':authorized['text'].upper()}]
            projected=project_edit_brief(bad,sources)
            test.assertIsNone(projected['display_copy']['title'])
            test.assertEqual(draft['display_copy']['labels'],projected['display_copy']['labels'])
            from core.image_prompt_compiler import planned_shot
            direction={**task['image_direction'],'visual_goal':'Place the tree across the upper third and omit the duplicate No Watering caption. Keep the trunk visible.',
                       'placement':'Remove the original caption backplates and inset borders.',
                       'supporting_view':'Render the capacity at 550 lb.'}
            shot=planned_shot({**task,'image_direction':direction})
            test.assertIn('upper third',shot)
            test.assertIn('trunk visible',shot)
            test.assertIn(direction['placement'],shot)
            test.assertNotIn('omit the duplicate',shot)
            test.assertNotIn('550 lb',shot)
    for previous in (None,{'output_inventory':[{'role':'size','source_id':'source_05'}]}):
        inventory=initial_output_inventory(diagrams,previous=previous)
        test.assertEqual({'size':'source_01','size_02':'source_05'},
                         {r['role']:r['source_id'] for r in inventory if r['role'].startswith('size')})
    settled=[{'role':'size','source_id':'source_05'},{'role':'size_02','source_id':'source_01'}]
    test.assertEqual(settled,initial_output_inventory(diagrams,previous={'output_inventory':settled}))
