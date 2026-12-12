"""Current source, transport, style and delivery boundaries after planner-loop replacement."""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from core.io import read_json,file_sha256,write_json
from tests.current_image_contract_fixture import (current_art_direction,current_image_task,current_product_feature,
    current_measurement_rows)


class VisualDesignRemediationTests(unittest.TestCase):
    def test_original_references_and_execution_permissions_remain_bound(self):
        from tests.convergence_fixture import verify_gateway_admission,verify_recovery_and_binding
        from tests.generation_selection_fixture import verify_execution_selection
        verify_gateway_admission(self);verify_recovery_and_binding(self);verify_execution_selection(self)
        from core.image_tasks import _task_fingerprint, validate_image_task
        from core.image_prompt_compiler import compile_task_prompt, compile_image_prompts
        from core.image_response import response_directory, RESPONSE_SCHEMA
        from core.design_reference_library import UNFRAMED_TEXT
        for role,rule in [('func',UNFRAMED_TEXT),('scene','ROLE defines the new composition.')]:
            with tempfile.TemporaryDirectory() as tmp:
                job=Path(tmp);fresh=current_image_task(role);task=deepcopy(fresh)
                current_prompt=compile_task_prompt(task=task)
                if role=='scene':
                    located=deepcopy(fresh)
                    located['image_direction']['presentation']['state']='The source doorway separates the two units. A right-side hook and lower bar are bare.'
                    edit=located['edit_contract']
                    edit['create'] += '\nKeep these selected instances from attachment 1: original doorway locator.'
                    selection=edit['product_selection']={'selected':[{'instance_id':'unit_1'}],'excluded':[]}
                    sent=compile_task_prompt(task=located)
                    self.assertNotIn('doorway',sent)
                    self.assertIn('right-side hook and lower bar',sent)
                    located['image_direction']['presentation']['state'] += (
                        ' Preserve its visible end framing and bracing, including both triangular gussets.'
                        ' Exclude the smaller assembly, the adjacent unit and its stand.')
                    self.assertIn('visible end framing and bracing, including both triangular gussets',
                                  compile_task_prompt(task=located))
                    self.assertIn('Exclude the smaller assembly, the adjacent unit and its stand',
                                  compile_task_prompt(task=located))
                    located['image_direction']['presentation']['visible_instances']=[
                        {'depicts':'independent_product','location':'original doorway','contact':'The pawl pivots inside its collar.'}]
                    self.assertIn('The pawl pivots inside its collar',compile_task_prompt(task=located))
                    located['image_direction'].update(visual_goal='Use exactly the same camera position and move the lamp to the left wall.',
                        placement='High three-quarter camera overlooking the room.',
                        supporting_view='Let broad, soft daylight arrive from camera right and fill from the pale wall.')
                    sent=compile_task_prompt(task=located)
                    self.assertIn('move the lamp to the left wall',sent)
                    self.assertIn(located['image_direction']['supporting_view'],sent)
                    self.assertIn('High three-quarter camera',sent)
                    self.assertNotIn('same camera position',sent)
                    selection['selected'].append({'instance_id':'unit_2'})
                    self.assertIn('original doorway locator',compile_task_prompt(task=located))
                else:
                    empty=deepcopy(fresh)
                    empty['renderable_text_contract']['strings']=[]
                    empty['display_copy_contract'].update(title=None,labels=[],bindings=[])
                    empty['image_direction'].update(placement='Keep the aligned parts. Set the two source captions beneath their subjects.',
                        supporting_view='Keep each positive check with its own caption.')
                    sent=compile_task_prompt(task=empty)
                    self.assertIn('Keep the aligned parts',sent)
                    self.assertNotIn('source captions beneath',sent)
                    self.assertNotIn('positive check with',sent)
                    self.assertNotIn('Typography:',sent)
                old_prompt=current_prompt.replace(rule,'Original issued layout instructions.')
                task['input_revision_id']=task['task_fingerprint']=_task_fingerprint(task,compiled_prompt=old_prompt)
                path=job/'reports/image_prompts'/task['child']/task['role']/(task['task_fingerprint']+'.prompt.txt')
                path.parent.mkdir(parents=True);path.write_bytes(old_prompt.encode())
                validate_image_task(task,job=job)
                binding=response_directory({**task,'job_dir':str(job),'candidate_revision':0,'prompt':old_prompt})
                binding.mkdir(parents=True)
                for status in ('prepared','submitted','received','finalized','resend_authorized','known_failure'):
                    write_json(binding/'original.json',dict(schema=RESPONSE_SCHEMA,binding=binding.name,status=status,
                        submitted_at=None if status=='prepared' else '2026-11-25T00:00:00Z'))
                    saved=compile_image_prompts(job,[task],write=False)[0]
                    if status in ('submitted','received','finalized','resend_authorized'):
                        self.assertEqual(old_prompt,saved['prompt'])
                    else:
                        self.assertEqual('blocked',saved['status'])  # Only the freshly formed task may dispatch.
                        ready=compile_image_prompts(job,[fresh],write=False)[0]
                        self.assertEqual('ready',ready['status']);self.assertIn(rule,ready['prompt'])
                    self.assertEqual(old_prompt,path.read_text('utf8'))
                    self.assertNotIn(rule,compile_task_prompt(task=task,targeted_edit=True))
        from tests.generation_selection_fixture import _workspace,_snapshot
        from core.visual_design_kit import require_current_plan_contract, VisualDesignKitError
        with _workspace() as (job,plugin,tasks):
            (job/'reports/visual_design_kits_v16.jsonl').write_text('{}\n',encoding='utf-8')
            pending=job/'reports/visual_design_kit_traces/B1/attempt_budget.json'
            pending.parent.mkdir(parents=True,exist_ok=True)
            pending.write_text('{"restorations":{"original":{"status":"prepared"}}}',encoding='utf-8')
            before=_snapshot(job)
            require_current_plan_contract(job,children={'B2'})
            with self.assertRaisesRegex(VisualDesignKitError,'Unfinished local role restoration'):
                require_current_plan_contract(job,children={'B1'})
            self.assertEqual(before,_snapshot(job))
        from PIL import Image
        from core.image_reference_context import prepare_planning_references
        from tests.test_visual_flow_contract import source
        with tempfile.TemporaryDirectory() as tmp:
            job=Path(tmp);Image.new('RGB',(1000,1500),'white').save(job/'source.png')
            row=source();row['source_sha256']=file_sha256(job/'source.png')
            self.assertEqual([job/'source.png'],prepare_planning_references(job,[row],job/'trace'))
            other=deepcopy(row);other['source_id']='source_01'
            self.assertEqual([job/'source.png'],prepare_planning_references(job,[row,other],job/'shared'))
            self.assertEqual([1,1],[r['attachment_number'] for r in read_json(job/'shared/manifest.json')['attachments']])
            other['role']='review_required'
            other['observation'].update(product_extent='unassessed',reference_purposes=[],product_features=[])
            self.assertEqual([job/'source.png'],prepare_planning_references(job,[row,other],job/'selected',anchors={row['source_id']}))
            self.assertEqual(['source_00','source_01'],[r['source_id'] for r in read_json(job/'selected/manifest.json')['attachments']])
            from io import BytesIO
            from types import SimpleNamespace
            from hashlib import sha256
            from core import image_provider_transport as transport
            from core.image_reference_context import resolve_edit_references
            from tests.test_visual_flow_contract import draft
            photo=Image.new('RGB',(100,80),'black')
            photo.paste('white',(20,20,80,60))
            photo.save(job/'source.png');row['source_sha256']=file_sha256(job/'source.png')
            brief=draft();view=brief['image_direction']['presentation']
            view.update(scope='detail_only',detail_panel={'source_id':row['source_id'],'box':[200,250,800,750]})
            view['visible_instances']=[{'depicts':'detail_of_product','location':'the single selected joint'}]
            refs=resolve_edit_references(brief,[row],job=job,measurements={},child='B000000001')
            audit={'references':refs};spec=SimpleNamespace(api_type='openai_images_edit',model='fixture',protocol_profile={})
            with patch.object(transport,'_image_provider_spec',return_value=spec),patch.object(transport,'_provider_url',return_value='https://fixture.invalid'),patch.object(transport,'_generate_with_openai_images_edit',side_effect=lambda **kw:kw['image_inputs'][0]):
                data=transport.generate_with_registry_image_provider(provider_name='fixture',image_inputs=[(job/'source.png').read_bytes()],prompt='fixture',request_audit=audit)
            sent,=audit['inputs'];self.assertEqual(('detail_panel',row['source_id'],row['source_sha256'],sha256(data).hexdigest(),view['detail_panel']['box']),
                (sent['transform'],sent['source_id'],sent['original_sha256'],sent['sent_sha256'],sent['detail_panel']))
            with Image.open(BytesIO(data)) as image:
                self.assertEqual(((60,40),((255,255),)*3),(image.size,image.getextrema()))
            view['visible_instances'] = [{'depicts':'detail_of_product','location':location}
                                         for location in ('separated joint at left','assembled joint in inset')]
            refs = resolve_edit_references(brief,[row],job=job,measurements={},child='B000000001')
            from core.image_reference_context import validate_reference_set
            validate_reference_set(refs,child='B000000001',edit_base_sha256=row['source_sha256'])
            self.assertEqual([('edit_base',None),('product_evidence',view['detail_panel']['box'])],
                             [(ref['kind'],ref.get('detail_panel')) for ref in refs])
            audit = {'references':refs}
            original = (job/'source.png').read_bytes()
            with patch.object(transport,'_image_provider_spec',return_value=spec),patch.object(transport,'_provider_url',return_value='https://fixture.invalid'), \
                 patch.object(transport.api_registry,'image_provider_supports_multiple_references',return_value=True), \
                 patch.object(transport,'_generate_with_openai_images_edit',side_effect=lambda **kw:kw['image_inputs']):
                actual = transport.generate_with_registry_image_provider(provider_name='fixture',image_inputs=[original,original],prompt='fixture',request_audit=audit)
            self.assertEqual([original,data],list(actual))
            self.assertEqual([row['source_sha256']]*2,[item['original_sha256'] for item in audit['inputs']])
            view['scope']='whole_product'
            self.assertEqual(1,len(resolve_edit_references(brief,[row],job=job,measurements={},child='B000000001')))
            view['matched_joints']=[dict(source_id=row['source_id'],box=[120,330,240,460],mark='A',action='insert')]
            joint_views=resolve_edit_references(brief,[row],job=job,measurements={},child='B000000001')
            self.assertEqual([(row['source_id'],None),(row['source_id'],[120,330,240,460])],
                             [(ref['source_id'],ref.get('detail_panel')) for ref in joint_views])
            from core.visual_design_kit_compiler import project_edit_brief
            from core.image_prompt_compiler import _joint_reference_notes
            joint=view['matched_joints'][0]
            for mark,expected in [('3 ','3'),('3/3',None),('?',None),(None,None)]:
                if mark is None:joint.pop('mark',None)
                else:joint['mark']=mark
                projected=project_edit_brief(brief,[row])
                projected_refs=resolve_edit_references(projected,[row],job=job,measurements={},child='B000000001')
                self.assertEqual(joint_views,projected_refs)
                sent=_joint_reference_notes({**projected,'generation_references':projected_refs})
                self.assertIn('Pictured action: insert',sent)
                self.assertEqual(bool(expected),'First end 3 mates with second end 3' in sent)
                self.assertEqual(bool(expected),'circular installation close-up' in sent)
                if not expected:self.assertIn('photographed markings',sent)
            joint['box']=[120,330,0,460]
            self.assertNotIn('matched_joints',project_edit_brief(brief,[row])['image_direction']['presentation'])
            del view['matched_joints']
            view['detail_panel']['use']='standalone_photo'
            whole=resolve_edit_references(brief,[row],job=job,measurements={},child='B000000001')
            self.assertEqual(refs,whole)
            from core.visual_design_kit_compiler import product_selection_issues
            row['claims'].append({'evidence_id':'gallery','text':'Our collection'})
            view['state']='Keep the selected cabinet and exclude the other models'
            self.assertIn('/image_direction/presentation/detail_panel',[e['path'] for e in product_selection_issues(brief,[row])])
            view['state']='The selected cabinet is closed'
            view['visible_instances']=[{'depicts':'independent_product','location':'right of window'}]
            row['claims'] += [{'evidence_id':str(i),'type':'demonstration_label','text':text,'label_box':box}
                              for i,(text,box) in enumerate([('Arched pantry with shelves',[100,910,330,950]),
                                                            ('Arched pantry with drawers',[600,910,890,950])])]
            self.assertIn('/image_direction/presentation/detail_panel',[e['path'] for e in product_selection_issues(brief,[row])])
            view['detail_panel']['use']='selected_product'
            self.assertNotIn('/image_direction/presentation/detail_panel',[e['path'] for e in product_selection_issues(brief,[row])])
            selected,=resolve_edit_references(brief,[row],job=job,measurements={},child='B000000001')
            self.assertEqual(('edit_base',view['detail_panel']['box']),(selected['kind'],selected['detail_panel']))
            self.assertEqual([row['source_sha256'],sha256(data).hexdigest()],[item['sent_sha256'] for item in audit['inputs']])
            row['source_sha256']='0'*64
            with self.assertRaisesRegex(ValueError,'Source changed'):
                prepare_planning_references(job,[row,other],job/'stale')

    def test_measurement_contract_preserves_distinct_objects_and_deduplicates_rendered_text(self):
        from core.measurement_sources import measurement_authority
        from core.visual_design_kit_compiler import project_edit_brief
        source=dict(source_id='source_00',role='size')
        same=current_measurement_rows()[0]
        source['measurements']=[dict(same,source_occurrence='upper'),dict(same,source_occurrence='lower')]
        selected=measurement_authority('func',{'measurement_ids':['source_00:upper','source_00:lower']},[source])
        self.assertEqual(2,len(selected['measurement_groups']));self.assertEqual(1,len(selected['render_text']))
        duplicate = {'text': selected['render_text'][0], 'evidence_ids': ['measurement:source_00:0'], 'target': None}
        conflict = {**duplicate, 'text': '999 in'}
        wrong_occurrence = {**duplicate, 'evidence_ids': ['measurement:source_00:1']}
        foreign = {**duplicate, 'evidence_ids': ['measurement:other:0']}
        draft = {'role': 'size', 'image_direction': {'measurement_ids': ['source_00:upper']},
                 'display_copy': {'title': None, 'labels': [duplicate, conflict, wrong_occurrence, foreign]}}
        clean = project_edit_brief(draft, [source])
        self.assertEqual([foreign], clean['display_copy']['labels'])
        self.assertEqual(4, len(draft['display_copy']['labels']))
        heading={**duplicate,'text':'Adjustable Shelf Width','evidence_ids':['shelf','measurement:source_00:0']}
        size_view={**draft,'display_copy':{'title':heading,'labels':[]}}
        for statement,expected in [
                ('The inside adjustable shelf has three height settings. Cabinet width is fixed.', 'Adjustable Shelf'),
                ('The adjustable shelf width can be adjusted to fit the opening.', 'Adjustable Shelf Width'),
                ('A storage shelf that can adjust its width to fit the cabinet.', 'Adjustable Shelf Width')]:
            with self.subTest(statement=statement):
                brief=project_edit_brief(size_view,[source],[{'evidence_id':'shelf','text':statement}])
                self.assertEqual(expected,brief['display_copy']['title']['text'])
                self.assertEqual(size_view['image_direction']['measurement_ids'],brief['image_direction']['measurement_ids'])
        from core.final_source_intents import _local_measurements
        from core.measurement_sources import original_measurement_panel
        span={**_local_measurements(['5 ft'])[0],'source_box':[370,75,925,905]}
        tree={**source,'measurements':[span]}
        ids=['source_00:'+span['source_occurrence']]
        title={'evidence_id':'child-height','text':'5 ft Artificial Tree','field_path':'product.title'}
        label={'text':'5ft','evidence_ids':['measurement:source_00:0','child-height'],
               'target':{'source_id':'source_00','subject':'Overall height','box':[827,85,911,900]}}
        direction={'product_sources':['source_00'],'presentation':{'scope':'whole_product'},'measurement_ids':ids}
        projected=project_edit_brief({**draft,'image_direction':direction,'display_copy':{'title':None,'labels':[label]}},[tree],[title])
        self.assertEqual([],projected['display_copy']['labels'])
        self.assertEqual(ids,projected['image_direction']['measurement_ids'])
        self.assertEqual([label['target']['box']], [m['box'] for m in projected['image_direction']['presentation']['visual_measurements']])
        marks=_local_measurements(['5ft/60in','5in','6in'])
        measures=['source_00:'+m['source_occurrence'] for m in marks]
        mixed={**draft,'role':'func','image_direction':{**direction,'measurement_ids':measures}}
        captions=[{**label,'text':value,'evidence_ids':['measurement:source_00:'+str(j) for j in indices]}
                  for value,indices in [('5ft/60in',[0,1]),('5in',[2]),('6in',[3])]]
        failed=[{**captions[1],'text':'6in'},{**captions[2],'text':'>6in'}]
        mixed['display_copy']={'title':None,'labels':captions+failed}
        brief=project_edit_brief(mixed,[{**tree,'measurements':marks}])
        self.assertEqual(measures,brief['image_direction']['measurement_ids'])
        self.assertFalse(any(v in brief['display_copy']['labels'] for v in captions))
        self.assertNotIn('>6in',[v['text'] for v in brief['display_copy']['labels']])
        from core.image_prompt_compiler import _measurement_content
        reading='47.2 inches'
        note='The power cord length is approximately '+reading
        span=dict(source_id='source_00',axis='length',measured_part=note,render_text=reading)
        prompt=_measurement_content({'measurement_groups':[span]},[dict(source_id='source_00',kind='edit_base')])
        self.assertIn(note,prompt)
        self.assertEqual(1,prompt.count(reading))
        footer=_local_measurements(['Wall cut out: WIDTH 13.74" HEIGHT 18.30" DEPTH 3.25"'])
        self.assertEqual(['width','height','depth'],[m['axis_hint'] for m in footer])
        diagram={**source,'source_sha256':'a'*64,'measurements':[{**m,'source_box':[197,906,865,1000]} for m in footer]}
        direction={'product_sources':['source_00'],'presentation':{'measurement_panel':[145,158,271,743],
                   'measurement_panel_source':'source_00'},'measurement_ids':['source_00:'+m['source_occurrence'] for m in footer]}
        corrected,crop=original_measurement_panel('size',direction,[diagram],'source_00',diagram)
        self.assertEqual([145,158,865,1000],corrected)
        self.assertEqual(corrected,crop['box'])
        direction['measurement_ids'].pop()
        self.assertEqual([145,158,271,743],original_measurement_panel('size',direction,[diagram],'source_00',diagram)[1]['box'])
        marks = _local_measurements(['Recommend mattress thickness: 8" - 12"'])
        range_source = {**source, 'measurements': marks}
        range_ids = ['source_00:' + m['source_occurrence'] for m in marks]
        caption = {**duplicate, 'evidence_ids': ['measurement:source_00:0', 'measurement:source_00:1']}
        for text in ('Recommended mattress thickness: 8–12 in','Recommended mattress thickness: 12–8 in',
                     'Recommended shelf thickness: 8–12 in','Recommended mattress height: 8–12 in'):
            label = {**caption, 'text': text}
            proposed = {**draft, 'image_direction': {'measurement_ids': range_ids},
                        'display_copy': {'title': None, 'labels': [label]}}
            projected = project_edit_brief(proposed, [range_source])
            self.assertEqual([], projected['display_copy']['labels'], text)
            self.assertEqual(range_ids, projected['image_direction']['measurement_ids'])
        from core.text_evidence import measurement_qualifiers
        from core.image_prompt_compiler import _measurement_content
        from core.measurement_sources import measurement_authority
        inscription = 'Recommend Height: 10"~14"'
        self.assertEqual(('range',),measurement_qualifiers(inscription))
        self.assertEqual(('approximate',),measurement_qualifiers('~14 in'))
        marks = [{**m,'source_box':[180,448,830,507]} for m in _local_measurements([inscription])]
        original = {**source,'measurements':marks}
        label = {**caption,'text':'Recommended mattress thickness: 10″–14″'}
        brief = {**draft,'image_direction':{'measurement_ids':range_ids},
                 'display_copy':{'title':None,'labels':[label]}}
        self.assertEqual([],project_edit_brief(brief,[original])['display_copy']['labels'])
        auth=measurement_authority('size',brief['image_direction'],[original])
        refs=[{'kind':'edit_base','source_id':original['source_id']}]
        self.assertIn('complete range | '+inscription,_measurement_content(auth,refs,source_diagram=True))
        partial={**auth,'measurement_groups':auth['measurement_groups'][:1]}
        self.assertNotIn('complete range |',_measurement_content(partial,refs,source_diagram=True))
        self.assertEqual(['39.37 in'],[r['text'] for r in _local_measurements(['39.3 39.37"'])])
        repeated = [{'text':'12 in','box':box} for box in ([8,5,32,18],[9,5,32,19],[70,60,98,75])]
        self.assertEqual([repeated[0]['box'],repeated[2]['box']],
                         [r['source_box'] for r in _local_measurements(['12 in'],positions=repeated)])
        from core.text_evidence import extract_measurements
        from core.image_prompt_compiler import compile_task_prompt
        from core.measurement_sources import SOURCE_ANNOTATION_RULE
        printed = ['TWIN SIZE','39.3 39.37"','4.50"','4.50"','78.45"','26.37"','4.3"','4.3"',
                   '11.01"','350 LBS','4.37"','4.37"','1"','13"','28.35"','36.69"']
        known = {extract_measurements('350 pounds')[0]['canonical_pair']}
        original_marks = _local_measurements(printed, capacity_values=known)
        diagram = {'source_id':'source_00','source_sha256':'a'*64,'role':'size','measurements':original_marks}
        task = current_image_task('size')
        direction = task['image_direction']
        direction.update(measurement_ids=[f'source_00:ocr_{i}_0' for i in (1,4,8,15)],
                         visual_goal='Preserve the wooden headboard and the diagonal camera view. '
                                     'Separate the load rating from the frame measurements. Show customer ratings above the diagram.')
        direction['presentation']['state'] = 'Keep four labels only.'
        direction['presentation']['measurement_panel'] = [0,0,1000,1000]
        task['measurement_authority'] = measurement_authority('size',direction,[diagram])
        actual = compile_task_prompt(task=task)
        self.assertIn('Separate the load rating from the frame measurements.',actual)
        self.assertNotIn('Show customer ratings',actual)
        self.assertEqual(['350 LBS'],task['measurement_authority']['source_annotations']['load_labels'])
        limit_index=next(i for i,m in enumerate(original_marks) if m['measurement_kind']=='capacity')
        repeated_limit={'text':'350 lb','evidence_ids':[f'measurement:source_00:{limit_index}'],'target':None}
        self.assertEqual([],project_edit_brief({'role':'size','image_direction':direction,
            'display_copy':{'title':None,'labels':[repeated_limit]}},[diagram])['display_copy']['labels'])
        for label in ('39.37"','4.50"','78.45"','26.37"','11.01"','4.37"','13"','28.35"','36.69"'):
            self.assertIn(label,actual)
        self.assertIn('wooden headboard and the diagonal camera view',actual)
        self.assertIn('every clearly legible measurement and load marking',actual)
        for fragment in ('4.3 in,',' 1 in,'):
            self.assertNotIn(fragment, actual)
        self.assertIn(SOURCE_ANNOTATION_RULE,actual)
        uncropped=deepcopy(direction)
        del uncropped['presentation']['measurement_panel']
        uncropped['presentation'].update(scope='whole_product',visible_instances=[{'depicts':'independent_product','location':'Single assembled product'}])
        self.assertEqual(task['measurement_authority']['source_annotations'],measurement_authority('size',uncropped,[diagram])['source_annotations'])
        uncropped['presentation']['visible_instances']*=2
        self.assertIsNone(measurement_authority('size',uncropped,[diagram])['source_annotations']['measurement_panel'])
        direction['measurement_ids'] = []
        diagram['measurements'] = _local_measurements(['7 ft','6 in','Human height 65 in','Shipping weight 350 lb',
                                                       'Item weight 350 lb','Max load 25 kg per shelf'])
        no_selection=measurement_authority('size',direction,[diagram])
        self.assertEqual(['Max load 25 kg per shelf'],no_selection['source_annotations']['load_labels'])
        self.assertEqual({'7 ft','6 in'},set(no_selection['source_annotations']['dimension_hints']))
        self.assertNotIn('5 in',str(no_selection))  # A legible untranscribed planter label stays on the original.
        task['measurement_authority']=no_selection
        self.assertIn('including small labels absent from OCR',compile_task_prompt(task=task))
        from core.measurement_sources import OPTIONAL_SOURCE_MARKS
        from core.planning_contract import role_requirements
        for slot, catalog, optional in (
                ('func', [diagram], True), ('size_02', [diagram], False),
                ('size_02', [diagram, {**diagram, 'source_id':'source_01','source_sha256':'b'*64}], True)):
            task_copy = current_image_task(slot.split('_')[0])
            task_copy['role'] = slot
            task_copy['measurement_authority'] = measurement_authority(slot, direction, catalog)
            self.assertEqual(optional, OPTIONAL_SOURCE_MARKS in role_requirements(slot,'source_00',catalog)['purpose'])
            for revised in (False, True):
                compiled = compile_task_prompt(task=task_copy, targeted_edit=revised)
                self.assertEqual(optional and not revised, OPTIONAL_SOURCE_MARKS in compiled)
                if revised:self.assertNotIn(SOURCE_ANNOTATION_RULE,compiled)
                self.assertNotIn('no source dimensions or measurement arrows', compiled)
                if optional:self.assertNotIn(SOURCE_ANNOTATION_RULE, compiled)
        diagram['measurements'] = _local_measurements(['5.7FT','5FT','6FT','7FT'])
        direction['measurement_ids'] = ['source_00:ocr_3_0']
        direction['presentation']['measurement_panel'] = [735,15,1000,970]
        direction['presentation']['measurement_panel_source']='source_00'
        task['measurement_authority'] = measurement_authority('size',direction,[diagram])
        owned = compile_task_prompt(task=task)
        self.assertIn('7FT', owned)
        for foreign in ('5.7FT','5FT','6FT','5.7 ft','6 ft'):
            self.assertNotIn(foreign,owned)
        from core.image_provider_transport import _panel_bytes
        from PIL import Image
        from io import BytesIO
        chart=Image.new('RGB',(100,100),'red')
        chart.paste('blue',(73,0,100,100))
        wire=BytesIO()
        chart.save(wire,format='PNG')
        with Image.open(BytesIO(_panel_bytes(wire.getvalue(),direction['presentation']['measurement_panel']))) as target:
            self.assertEqual((27,96),target.size)
            self.assertEqual([(27*96,(0,0,255))],target.getcolors())
        self.assertEqual([], _local_measurements(['350 LBS','Package weight 350 lb','Net weight 350 lb']))
        from core.visual_design_kit_compiler import collect_brief_issues
        from tests.test_visual_flow_contract import source as original,draft as role_draft
        from tests.current_image_contract_fixture import current_art_direction
        image=original('size')
        image['measurements']=_local_measurements(['Cabinet width 17 in','Cabinet height 30 in'])
        keys=['source_00:'+m['source_occurrence'] for m in image['measurements']]
        brief=role_draft('size');brief['image_direction']['measurement_ids']=keys
        caption={'text':'17 in cabinet width','target':None,'evidence_ids':['measurement:source_00:0','local-four']}
        brief['display_copy']={'title':None,'labels':[caption]}
        captured=project_edit_brief(brief,[image])
        self.assertEqual('cabinet width',captured['display_copy']['labels'][0]['text'])
        caption['text']='17 in cabinet height'
        self.assertTrue(any(i['path']=='/display_copy' for i in collect_brief_issues(brief,image,current_art_direction(),[image])))
        facts=[{'evidence_id':'attr','field_path':'product.specs.width','text':'width: 20 in'}]
        self.assertEqual('17 in',measurement_authority('size',brief['image_direction'],[image],facts)['render_text'][0])
        from core.measurement_sources import diagram_attribute_fields, diagram_planning_claims
        facts.append({'evidence_id':'part','field_path':'product.specs.shelf_width','text':'shelf width 8 in'})
        filtered = diagram_planning_claims(facts, diagram_attribute_fields([image]))
        self.assertEqual(['part'], [c['evidence_id'] for c in filtered])
        self.assertEqual(facts, diagram_planning_claims(facts, set()))
        facts.append({'evidence_id':'title','field_path':'product.title','text':'Cabinet with overall width 18 in'})
        self.assertEqual('18 in',measurement_authority('size',brief['image_direction'],[image],facts)['render_text'][0])
        ambiguous = {**facts[-1], 'text':'Cabinet width 18 in and cabinet width 21 in. Shelf height 0 in.'}
        self.assertEqual('17 in',measurement_authority('size',brief['image_direction'],[image],[ambiguous])['render_text'][0])
        diagram_copy = {**brief,'display_copy':{'title':{'text':'Cabinet height','target':None,
                        'evidence_ids':['measurement:source_00:1']},'labels':[]}}
        self.assertIsNone(project_edit_brief(diagram_copy,[image],facts)['display_copy']['title'])
        parts = {**image, 'measurements': _local_measurements(['Pot diameter 7 in', 'Shelf thickness 0.5 in'])}
        title = {**facts[-1], 'text':'Pot diameter 8 in with shelf thickness 0.6 in'}
        self.assertEqual(['8 in', '0.6 in'],measurement_authority('size',{'measurement_ids':keys},[parts],[title])['render_text'])
        image['measurements']+=_local_measurements(['Cabinet width 23 in'])
        image['measurements'][-1]['source_occurrence']='second-width'
        self.assertIn('17 in',measurement_authority('size',brief['image_direction'],[image])['render_text'])
        other=['Height 12"','Height 18"']
        positions=[{'text':other[0],'box':[50,50,130,130]},{'text':other[1],'box':[760,50,890,130]}]
        compare={**image,'measurements':_local_measurements(other,positions=positions)}
        panel={'product_sources':['source_00'],'measurement_ids':keys,
               'presentation':{'measurement_panel_source':'source_00','measurement_panel':[0,0,500,1000]}}
        self.assertEqual(['12"'],measurement_authority('size',panel,[compare])['render_text'])
        from core.image_reference_context import resolve_edit_references
        from core import image_provider_transport as transport
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            job=Path(tmp)
            Image.new('RGB',(90,80),'green').save(job/'source.png')
            chart.save(job/'comparison.png')
            base={**image,'source_sha256':file_sha256(job/'source.png')}
            second={**compare,'source_id':'source_01','source_path':'comparison.png','source_sha256':file_sha256(job/'comparison.png')}
            brief=role_draft('size');d=brief['image_direction'];d['product_sources']=['source_00','source_01']
            d['presentation'].update(measurement_panel=[735,15,1000,970],measurement_panel_source='source_01')
            refs=resolve_edit_references(brief,[base,second],job=job,measurements=measurement_authority(brief['role'],d,[base,second]),child='C',design_references=[])
            audit={'references':refs}
            spec=SimpleNamespace(url='https://test.invalid',model='image',protocol_profile={},api_type='openai_images_edit')
            images=[(job/r['path']).read_bytes() for r in refs]
            with patch.object(transport,'_image_provider_spec',return_value=spec),patch.object(
                    transport.api_registry,'image_provider_supports_multiple_references',return_value=True),patch.object(
                    transport,'_generate_with_openai_images_edit',return_value=b'ok') as send:
                transport.generate_with_registry_image_provider(provider_name='test',image_inputs=images,prompt='edit',request_audit=audit)
                sent=send.call_args.kwargs['image_inputs']
                self.assertEqual(images[0],sent[0])
                with Image.open(BytesIO(sent[1])) as cropped:self.assertEqual([(27*96,(0,0,255))],cropped.getcolors())
                self.assertEqual(['unchanged','measurement_panel'],[r['transform'] for r in audit['inputs']])
                with self.assertRaises(transport.ProviderConfigurationError):
                    transport.generate_with_registry_image_provider(provider_name='test',image_inputs=images[::-1],prompt='edit',request_audit=audit)
                self.assertEqual(1,send.call_count)
            from core.image_reference_context import validate_reference_set, measurement_attachment
            local = {**second,'source_id':'source_00'}
            d['product_sources']=['source_00']
            d['measurement_ids']=[]
            d['presentation'].update(measurement_panel_source='source_00',measurement_panel_content='measurement_only')
            for content in ('measurement_only','complete_product',None):
                if content:d['presentation']['measurement_panel_content']=content
                else:d['presentation'].pop('measurement_panel_content')
                physical = resolve_edit_references(brief,[local],job=job,measurements=measurement_authority(brief['role'],d,[local]),child='C')
                validate_reference_set(physical,child='C',edit_base_sha256=local['source_sha256'])
                attachment = 1 if content=='complete_product' else 2
                self.assertEqual(attachment,len(physical))
                self.assertEqual(attachment,measurement_attachment({'source_id':'source_00'},physical))
                audit={'references':physical}
                with patch.object(transport,'_image_provider_spec',return_value=spec),patch.object(
                        transport.api_registry,'image_provider_supports_multiple_references',return_value=True),patch.object(
                        transport,'_generate_with_openai_images_edit',return_value=b'ok') as sent_request:
                    transport.generate_with_registry_image_provider(provider_name='test',image_inputs=[wire.getvalue()]*len(physical),prompt='edit',request_audit=audit)
                    actual = sent_request.call_args.kwargs['image_inputs']
                    if attachment==2:self.assertEqual(wire.getvalue(),actual[0])
                    with Image.open(BytesIO(actual[-1])) as cropped:self.assertEqual([(27*96,(0,0,255))],cropped.getcolors())
            d['presentation']['measurement_panel_content']='complete_product'
            measurement=measurement_authority(brief['role'],d,[local])
            for load_box in ([20,870,120,950],[700,200,830,360]):
                measurement['source_annotations']['printed_weight_region']=load_box
                physical=resolve_edit_references(brief,[local],job=job,measurements=measurement,child='C')
                self.assertEqual([load_box],[r.get('measurement_panel') for r in physical[1:]])
                self.assertEqual(2,measurement_attachment({'source_id':'source_00','source_box':load_box},physical))
            from core.image_role_ocr import _structured_lines, transcription_layout
            def read_blocks(*contents):
                blocks=[{'block_content':v} for v in contents]
                return _structured_lines([{'result':{'layoutParsingResults':[{'prunedResult':{'parsing_res_list':blocks}}]}}])
            self.assertEqual(['350 lb'],[r['text'] for r in _local_measurements(read_blocks('Ibs\n350\nCapacity'))])
            self.assertFalse(_local_measurements(read_blocks('Ibs','350','Capacity')))
            area_image=job/'padded-ocr.png'
            Image.new('RGB',(1492,1500),'white').save(area_image)
            regions=[dict(box=box,rotation=0) for box in ([0,0,1000,1000],[97,0,348,78],[692,656,823,736])]
            blocks=[dict(block_label='image',block_content='Ibs\n350\nCapacity',block_bbox=[21,155,913,900]),
                    dict(block_label='text',block_content='Other tile',block_bbox=[6,919,546,1247])]
            parsed=[dict(result={'layoutParsingResults':[dict(prunedResult=dict(width=923,height=1310,parsing_res_list=blocks))]})]
            positions=transcription_layout(parsed,['Capacity 350 lbs','Other tile'],regions,area_image)['text_positions']
            self.assertEqual([{'text':'Capacity 350 lbs','box':[0,159,1000,1000]}],positions)


            d['product_sources']=['source_00','source_01']
            del d['presentation']['measurement_panel_source']
            self.assertFalse(any('measurement_panel' in r for r in resolve_edit_references(
                brief,[base,second],job=job,measurements=measurement_authority(brief['role'],d,[base,second]),child='C',design_references=[])))
        equal_parts=_local_measurements(['Under-bed clearance 12"','Shelf width 12"'])
        self.assertEqual(2,len(equal_parts))
        self.assertEqual(['Weight Capacity 350 LBS'],[m['source_label'] for m in
            _local_measurements(['Weight Capacity','350 LBS','Package weight','90 LBS'])])
        layout=[{'text':t,'box':b} for t,b in [('Weight Capacity',[10,30,190,75]),
            ('Item weight',[750,30,920,75]),('17 lb',[790,80,880,130]),('350 lb',[30,80,160,125])]]
        self.assertEqual(['350 lb'],[m['text'] for m in _local_measurements(
            [s['text'] for s in layout],positions=layout)])
        shelf=['Max. Static Load','Capacity of Each Shelf','44 lb (20 kg)']
        layout=[{'text':t,'box':[25,y,300,y+25]} for t,y in zip(shelf,(50,80,110))]
        marks=_local_measurements(shelf,positions=layout)
        self.assertTrue(marks)
        self.assertEqual({'Max. Static Load Capacity of Each Shelf 44 lb (20 kg)'},{m['source_label'] for m in marks})
        for printed,unit in [(marks,'Max. Static Load Capacity of Each Shelf 44 lb (20 kg)'),
                             (_local_measurements(['31.5″ (80.2 cm)']),'31.5″ (80.2 cm)')]:
            selection={'measurement_ids':['source_00:'+m['source_occurrence'] for m in printed]}
            self.assertEqual([unit],measurement_authority('size',selection,[dict(source,measurements=printed)])['render_text'])
        from core.release_manifest import _assign_required_slots,_child_status
        primary={'child':'C','role':'size','role_prefix':'size','final_decision':'blocked_task','required_slot':False}
        addition={**primary,'role':'size_02','final_decision':'approved','optional_size_marks':True}
        for capable,expected in [(False,'size'),(True,'size_02')]:
            rows=[dict(primary),dict(addition,optional_size_marks=not capable)]
            _assign_required_slots(rows,{'size':1})
            self.assertEqual([expected],[r['role'] for r in rows if r['required_slot']])
            self.assertEqual(capable,_child_status(rows,{'size':1},['C'])['C']['status']=='approved')
        self.assertEqual(['30 in'],measurement_authority('size',{'measurement_ids':keys[1:]},[image])['render_text'])
        image['measurements']=_local_measurements(['11,5 cm / 4.5″'])
        brief['image_direction']['measurement_ids']=['source_00:'+m['source_occurrence'] for m in image['measurements']]
        brief['display_copy']={'title':None,'labels':[{'text':'11,5 cm / 4.5″','target':None,
            'evidence_ids':['measurement:source_00:0','measurement:source_00:1']}]}
        contract=measurement_authority('size',brief['image_direction'],[image])
        self.assertEqual(['11,5 cm / 4.5″'],contract['render_text'])
        self.assertEqual(1,len(contract['measurement_groups']))
        self.assertEqual([],project_edit_brief(brief,[image])['display_copy']['labels'])
        image['measurements']=_local_measurements(['42 cm / 60 in'])
        with self.assertRaisesRegex(ValueError,'Conflicting printed units'):
            measurement_authority('size',brief['image_direction'],[image])
        image['measurements']=_local_measurements(['Cabinet width 42 cm / 60 in'])
        self.assertEqual(['18 in'],measurement_authority('size',brief['image_direction'],[image],facts)['render_text'])
        image['measurements']=_local_measurements(['17.7 in','5.5 in','23.6 in'])
        brief['image_direction']['measurement_ids']=['source_00:'+m['source_occurrence'] for m in image['measurements']]
        summary={'text':'Overall dimensions: 17.7 x 5.5 x 23.6 in','target':None,
                 'evidence_ids':[f'measurement:source_00:{i}' for i in range(3)]}
        brief['display_copy']={'title':None,'labels':[summary]}
        self.assertEqual([],project_edit_brief(brief,[image])['display_copy']['labels'])
        summary['text']='Overall dimensions: 17.7 x 5.5 x 24 in'
        clean=project_edit_brief(brief,[image])
        self.assertEqual([],clean['display_copy']['labels'])
        self.assertEqual(['17.7 in','5.5 in','23.6 in'],measurement_authority('size',clean['image_direction'],[image])['render_text'])
        caption={'text':'Adjustable shelf','evidence_ids':['local-four'],'target':None}
        function={'role':'func','display_copy':{'title':caption,'labels':[caption]}}
        self.assertEqual({'title':caption,'labels':[]},project_edit_brief(function,[image])['display_copy'])

        graph={**image,'measurements':[],'claims':[{'evidence_id':'load-mark','text':'Weight Capacity','type':'source_visible'}]}
        load={'text':'Weight capacity 450 lbs','target':None,'evidence_ids':['load-mark']}
        read={'source_id':graph['source_id'],'box':[780,0,970,175],'rotation':0}
        marked={**brief,'display_copy':{'title':None,'labels':[load]},
                'evidence_assessment':{'status':'supported','reason':'Printed load mark','read_text':read}}
        full={'source_annotations':{'source_id':graph['source_id'],'measurement_panel':[0,0,1000,1000]}}
        edited=project_edit_brief(marked,[graph],authority=full)
        self.assertEqual('450 lbs',edited['evidence_assessment']['read_text']['printed_weight'])
        self.assertEqual([],edited['display_copy']['labels'])
        self.assertEqual(edited,project_edit_brief(edited,[graph],authority=full))
        read['source_id']='another_photo'
        self.assertNotIn('printed_weight',project_edit_brief(marked,[graph],authority=full)['evidence_assessment']['read_text'])

    def test_native_json_trace_and_complete_copy_repair_are_preserved(self):
        from core.vision_gemini_client import (_gemini_native_payload,_parse_sse_text_candidates,_parse_generate_content_candidates,
            _response_finish_reasons,_select_response_candidate,_response_failure_kind,_response_retry_prompt,_response_usage)
        from core.visual_semantics import _attempt_trace
        payload={'candidates':[{'content':{'parts':[{'thought':True,'text':'{"draft":1}'},{'text':'{"sources":[]}'}]},'finishReason':'STOP'}]}
        body=json.dumps(payload)
        self.assertEqual(['STOP'],_response_finish_reasons(body));self.assertEqual(['length'],_response_finish_reasons('data: {"choices":[{"finish_reason":"length"}]}'))
        self.assertEqual(['{"sources":[]}'],_parse_generate_content_candidates(body));self.assertEqual(['{"sources":[]}'],_parse_sse_text_candidates('data: '+body))
        config=_gemini_native_payload([],{'protocol':'google_gemini','max_output_tokens':'12000'})
        self.assertEqual('application/json',config['generationConfig']['responseMimeType']);self.assertEqual(12000,config['generationConfig']['maxOutputTokens'])
        limited=json.dumps({'candidates':[{'finishReason':'MAX_TOKENS'}],'usageMetadata':{'candidatesTokenCount':8192}})
        self.assertIsNone(_select_response_candidate(['{}'],lambda text:True,response_body=limited)[1])
        self.assertEqual('output_limit',_response_failure_kind(limited,'JSONDecodeError'))
        endpoint={'max_output_tokens':8192};self.assertEqual('original',_response_retry_prompt(endpoint,'original','cut','partial','output_limit'))
        self.assertEqual(16384,endpoint['max_output_tokens']);self.assertEqual({'candidatesTokenCount':8192},_response_usage(limited))
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'attempts.json';_,record=_attempt_trace(path)
            record(dict(status='validation_failure',response_text='{"sources":[',response_candidates=[{'validation_error':'incomplete object'}]))
            event=read_json(path)[0];self.assertEqual('{"sources":[',(path.parent/event['response_path']).read_text())
            self.assertEqual(['incomplete object'],event['validation_errors'])
            _,record=_attempt_trace(path);record(dict(status='success',response_text='{}'))
            self.assertEqual(2,len(read_json(path)));self.assertNotEqual(read_json(path)[0]['response_path'],read_json(path)[1]['response_path'])
        from core.planning_contract import compact_schema,obj,array,text
        from jsonschema import Draft202012Validator
        part=obj({'value':text(200),'fixed':{'const':{'nested':{'type':'literal data'}}},'tags':array({'enum':['one','two']},1,3)})
        schema=obj({'a':part,'b':part,'c':part});compressed=compact_schema(schema)
        Draft202012Validator.check_schema(compressed)
        self.assertLess(len(json.dumps(compressed)),len(json.dumps(schema)))
        valid={'value':'known fact','fixed':{'nested':{'type':'literal data'}},'tags':['one']}
        for value in ({'a':valid,'b':valid,'c':valid},{'a':valid,'b':valid},
                      {'a':{**valid,'tags':['other']},'b':valid,'c':valid},
                      {'a':{**valid,'fixed':{'nested':{'type':'wrong'}}},'b':valid,'c':valid}):
            self.assertEqual(Draft202012Validator(schema).is_valid(value),Draft202012Validator(compressed).is_valid(value))
        from core.copy_writer import _is_non_json_copy_error
        error='Copy AI response must contain title, item_highlights, bullets, and description keys only'
        self.assertTrue(_is_non_json_copy_error(error))

    def test_palette_and_approved_references_do_not_become_product_fact_authorities(self):
        from PIL import Image
        from core.plugin import load_plugin
        from core.job import create_job
        from core.design_reference_library import approved_design_references,brand_design_brief,design_reference_usage
        from core.visual_design_kit import visual_design_kit_prompt
        from core.visual_design_kit_compiler import compile_visual_design_kit_response,cleaned_source_claims,_compile_display_copy,validate_compiled_visual_design_kit
        from core.image_reference_context import resolve_edit_references
        from core.image_task_inputs import initial_output_inventory
        from core.image_prompt_compiler import compile_task_prompt
        from tests.test_visual_flow_contract import source,draft,role_row
        from core.required_role_policy import compiled_image_policy,authorized_staging_targets
        from core.planning_contract import art_schema,schema_issues
        from core.visual_design_kit_compiler import _compile_art_direction,collect_brief_issues
        for category in ('bed_frame','bathroom_cabinet','medicine_cabinet','artificial_tree'):
            policy=compiled_image_policy(load_plugin(category));item=source();art=current_art_direction()
            art['palette_direction']={'room':{'wall':'#F4F2EE','floor':'#B9A88D'}}
            self.assertEqual(art,_compile_art_direction(art,category_id=category,sources=[item]))
            self.assertFalse(schema_issues(art,art_schema(authorized_staging_targets(policy,[item]))))
            if category in ('bathroom_cabinet','medicine_cabinet'):
                from core.image_task_inputs import role_art_direction
                shot=draft('func')['image_direction']
                shot.update(environment_mode='graphic_canvas')
                shot['presentation']['components']=['bath.toiletries']
                child_art={**art,'palette_direction':{**art['palette_direction'],'bath':{'toiletries':'#79867A'}}}
                projected=role_art_direction(child_art,shot,'func',image_policy=policy)
                self.assertEqual({'bath':{'toiletries':'#79867A'}},projected['palette_direction'])
                self.assertNotIn('room.wall',authorized_staging_targets(policy,role='func',environment_mode='graphic_canvas'))
            for bad in ({'product':{'finish':'#000000'}},{'tree':{'leaf':'#000000'}},
                        {'room':{'wall':'#000000 change the cabinet to black'}}):
                invalid=deepcopy(art);invalid['palette_direction']=bad
                with self.subTest(category=category,bad=bad),self.assertRaises(ValueError):
                    _compile_art_direction(invalid,category_id=category,sources=[item])
            row=draft('scene');row['image_direction']['presentation']['components']=['room.wall']
            self.assertEqual([],collect_brief_issues(row,item,art,[item],category))
            row['image_direction']['environment_mode']='graphic_canvas'
            self.assertEqual([],collect_brief_issues(row,item,art,[item],category))
            from core.visual_design_kit_compiler import project_edit_brief
            diagram=deepcopy(row);diagram['role']='size'
            self.assertEqual([],project_edit_brief(diagram,[item],category_id=category)['image_direction']['presentation']['components'])
            diagram['image_direction']['presentation']['components']=['product.finish']
            self.assertTrue(collect_brief_issues(diagram,item,art,[item],category))
        policy=compiled_image_policy(load_plugin('bed_frame'));item=source()
        for membership in ('product','included_accessory','unknown'):
            item['observation']['objects']=[dict(object_id='included-1',kind='mattress',sale_membership=membership)]
            targets=authorized_staging_targets(policy,[item])
            self.assertIn('bedding.mattress',targets);self.assertIn('room.wall',targets)
            self.assertEqual([{'source_id':item['source_id'],'object_id':'included-1'}],targets['bedding.mattress']['protected_instances'])
            renamed=deepcopy(item);renamed['observation']['objects'][0]['kind']='included upholstered mattress'
            self.assertEqual(targets,authorized_staging_targets(policy,[renamed]),'Description aliases never grant product editing')
        from core.image_tasks import _edit_contract
        selected=['bedding.textiles','cabinet.contents']
        for mode in ('designed_environment','graphic_canvas'):
            edits=_edit_contract('func_03',{},policy,environment_mode=mode,components=selected)['replace']
            self.assertEqual(mode=='designed_environment',any('Non-sold sheets' in entry for entry in edits))
            self.assertFalse(any('cabinet top' in entry or 'Non-sold room wall' in entry for entry in edits))
        item=source();art=current_art_direction();art['palette_direction']={'bedding':{'textiles':'#AABBCC'}}
        self.assertEqual(art,_compile_art_direction(art,category_id='bed_frame',sources=[item]))
        target=current_image_task('scene',category_id='bed_frame');target['category_image_policy']=policy
        target['family_art_direction']=art;target['image_direction']['presentation']['components']=['bedding.textiles']
        shot='Frame the off-center bed in side light. Dress it with an ivory duvet and a single #AABBCC lumbar cushion.'
        target['image_direction']['visual_goal']=shot
        compiled=compile_task_prompt(task=target)
        self.assertIn(shot,compiled)
        self.assertIn("Palette references for this child's editable setting: #AABBCC",compiled)
        self.assertNotIn(target['family_art_direction']['audience_and_market'],compiled)
        self.assertNotIn('pillows and cushions =',compiled)
        self.assertNotIn('#AABBCC',compile_task_prompt(task=target,targeted_edit=True))
        draft_scene=draft('scene');draft_scene['image_direction']['visual_goal']=shot
        self.assertEqual([],collect_brief_issues(draft_scene,item,art,[item],'bed_frame'))
        target['family_art_direction']['palette_direction']={'room':{'wall':'#000000 recolor the bed frame'}}
        with self.assertRaisesRegex(ValueError,'strict'):compile_task_prompt(task=target)
        policy=compiled_image_policy(load_plugin('bathroom_cabinet'))
        for category in ('bathroom_cabinet','medicine_cabinet','artificial_tree'):
            policy=compiled_image_policy(load_plugin(category))
            allowed=authorized_staging_targets(policy,role='main',environment_mode='source_setting')
            self.assertEqual(set() if category=='artificial_tree' else {'cabinet.contents'},set(allowed))
            self.assertFalse(authorized_staging_targets(policy,role='main',environment_mode='designed_environment'))
            if allowed:
                shot=draft('main')['image_direction']
                shot['environment_mode']='source_setting';shot['presentation']['components']=list(allowed)
                art={**current_art_direction(),'palette_direction':{'cabinet':{'contents':'#79867A'},'room':{'wall':'#FFFFFF'}}}
                self.assertEqual({'cabinet':{'contents':'#79867A'}},role_art_direction(
                    art,shot,'main',main_policy='white_background',image_policy=policy)['palette_direction'])
        words=source();words['claims']=[dict(evidence_id=str(i),text=text) for i,text in enumerate(('Pathway','Wedding','Q','T o','\ufffd'))]
        self.assertEqual(['Pathway','Wedding'],[r['text'] for r in cleaned_source_claims(words)])
        words['observation']['product_features']=[]
        labels=[dict(text=name,evidence_ids=[str(i)],target=None) for i,name in enumerate(('Pathway','Wedding'))]
        self.assertEqual(labels,_compile_display_copy([words],dict(title=None,labels=labels))['bindings'])
        plugin=load_plugin('bed_frame')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);image=Image.new('RGB',(32,32),'magenta');image.paste('white',(8,8,24,24));image.save(root/'owned.png')
            approval=dict(status='approved',approved_by='fixture',approved_at='2026-09-11',allowed_uses=['image_generation_reference'],license_evidence='Test-generated pixels')
            visual={**approval,'product_clarity':'Clear field','information_hierarchy':'Test hierarchy','evidence_fit':'No new product geometry',
                'series_cohesion':'Shared typography','transfer_scope':'Only the central blank area'}
            asset=dict(asset_id='owned-layout',roles=['func'],children=['B1'],local_path='owned.png',sha256=file_sha256(root/'owned.png'),
                author='test',source_url='local-fixture',asset_license='test-owned',rights_review=approval,visual_review=visual,
                reference_region=[.25,.25,.75,.75],purpose='Asymmetric hierarchy and breathing room')
            write_json(root/'pack.json',dict(schema_version='design-pack-v4',pack_id='fixture',version='1',approval_scope='production',
                status='approved',production_ready=True,design_system='Test visual hierarchy',compatibility={'categories':['bed_frame']},assets=[asset]))
            write_json(root/'brief.json',{'positioning':'quiet modern residential'})
            job=create_job(plugin=plugin,seed_asin='B000000001',brand='safeplus',sku_prefix='test',out_root=root/'jobs',
                design_pack_path=str(root/'pack.json'),brand_brief_path=str(root/'brief.json'))
            refs=approved_design_references(job,'B1');self.assertEqual([],approved_design_references(job,'B2'))
            with Image.open(job/refs[0]['path']) as cropped:self.assertEqual((16,16),cropped.size);self.assertEqual({(255,255,255)},set(cropped.getdata()))
            item=source();Image.new('RGB',(100,100),'white').save(job/'source.png');item['source_sha256']=file_sha256(job/'source.png')
            row=draft();row['image_direction']['design_transfer']=[dict(reference_id='owned-layout',inherit='Use the approved hierarchy',adapt='Keep the existing product view')]
            kit=compile_visual_design_kit_response(dict(family_art_direction=current_art_direction(),image_briefs=[row]),source_manifest=[item],
                output_inventory=initial_output_inventory([item]),design_references=refs)
            brief=role_row(kit);self.assertEqual('ready',brief['status'],brief.get('error'))
            changed=deepcopy(refs);changed[0]['roles']=['scene']
            with self.assertRaisesRegex(ValueError,'not approved'):validate_compiled_visual_design_kit(kit,source_manifest=[item],design_references=changed)
            prompt=visual_design_kit_prompt(plugin,{},dict(main_image_policy='product_first_lifestyle'),[item],refs,brand_design_brief(job),output_inventory=initial_output_inventory([item]))
            self.assertIn('quiet modern residential',prompt);self.assertNotIn('license_evidence',prompt)
            self.assertIn('one child-wide typography and graphic ink system',prompt)
            from core.image_tasks import _edit_contract
            for category in ('bed_frame','bathroom_cabinet','medicine_cabinet','artificial_tree'):
                policy=compiled_image_policy(load_plugin(category))
                for role in ('scene','func','size'):
                    task=current_image_task(role,category_id=category)
                    task['edit_contract']=_edit_contract(role,task['measurement_authority'],policy)
                    sent=compile_task_prompt(task=task)
                    self.assertIn('Omit incidental people, their unrelated activity and human reflections',sent)
                    self.assertIn('movement arrows alone stay free of hands and people',sent)
                    self.assertIn('photographed human actions and contacts selected to demonstrate use of the sold product. Use a different person in different clothing',sent)
                    if role in ('func','size'):
                        self.assertIn('text_color = #303634',sent)
                        self.assertIn('Set lettering in text_color directly on the surrounding photograph or canvas.',sent)
                white=_edit_contract('main',{},compiled_image_policy(load_plugin('artificial_tree')))
                self.assertIn('remove people and reflected people',str(white))
            references=resolve_edit_references(brief,[item],job=job,measurements={},child='B1',design_references=refs)
            self.assertEqual(['edit_base','design_reference'],[r['kind'] for r in references])
            task=current_image_task('func');task['generation_references']=references;task['image_direction']['design_transfer']=row['image_direction']['design_transfer']
            compiled=compile_task_prompt(task=task);self.assertIn(visual['transfer_scope'],compiled)
            self.assertEqual(1,compiled.count('Use the approved hierarchy'))
            self.assertEqual('external_reference_selected',design_reference_usage(job,refs,[brief])['roles'][0]['status'])

    def test_vision_admission_and_request_bounds(self):
        from tests.audit_delivery_fixture import verify_safe_redirects
        verify_safe_redirects(self)
        _verify_transport_deadline(self)
        from core import vision_gemini_client as client
        from core.image_provider_common import ProviderQueueUnavailable
        events=[]
        @contextmanager
        def slot(*args,**kwargs):events.append('admitted');yield
        def payload():events.append('encoded');return {'text':'fixture'}
        endpoint=dict(name='primary',base_url='https://fixture.invalid/v1',api_key='fixture')
        def send(*args,on_submit,**kwargs):
            on_submit()
            return 'ok'
        with patch.object(client,'provider_concurrency_slot',side_effect=slot),patch.object(client,'_post_json_once',side_effect=send), \
             patch('core.batch_ledger.admit_paid_request',return_value='mock-network-admission'):
            self.assertEqual('ok',client._post_vision_request(endpoint,'https://fixture.invalid',payload,headers={},timeout_seconds=5,deadline=time.monotonic()+10,on_submit=lambda:events.append('submitted')))
        self.assertEqual(['admitted','encoded','submitted'],events)
        with patch.object(client,'provider_concurrency_slot',side_effect=ProviderQueueUnavailable('fixture','busy')),patch.object(client,'_post_json_once') as network:
            with self.assertRaises(ProviderQueueUnavailable):client._post_vision_request(endpoint,'https://fixture.invalid',payload,headers={},timeout_seconds=5,deadline=time.monotonic()+1,on_submit=lambda:events.append('submitted'))
            network.assert_not_called()
        self.assertEqual(['admitted','encoded','submitted'],events)
        with patch.object(client,'MAX_VISION_REQUEST_BYTES',8,create=True), \
             patch.object(client,'provider_concurrency_slot',side_effect=slot), \
             patch('core.batch_ledger.admit_paid_request') as paid, \
             patch.object(client,'_post_json_once') as network:
            with self.assertRaises(client.VisionRequestError) as rejected:
                client._post_vision_request(endpoint,'https://fixture.invalid',lambda:{'text':'x'*50},
                    headers={},timeout_seconds=5,deadline=time.monotonic()+10,on_submit=lambda:events.append('submitted'))
            self.assertEqual(0,rejected.exception.metadata['physical_request_count'])
            network.assert_not_called();paid.assert_not_called()
        with patch.object(client,'provider_concurrency_slot',side_effect=slot), \
             patch('core.batch_ledger.admit_paid_request',return_value='bounded-large-mock'), \
             patch.object(client,'_post_json_once',return_value='ok') as network:
            self.assertEqual('ok',client._post_vision_request(endpoint,'https://fixture.invalid',
                lambda:{'text':'x'*4_300_000},headers={},timeout_seconds=5,
                deadline=time.monotonic()+10,on_submit=lambda:None))
            self.assertGreater(network.call_args.args[1].__len__(),4*1024*1024)

def _assert_transport_deadlines(test, url):
    from http.client import IncompleteRead
    from core import vision_gemini_client as client
    audit={}
    test.assertEqual('{}',client._post_json_once(url+'/ok',{}, {},timeout_seconds=2,audit=audit))
    test.assertEqual('fixture-gateway-id',audit['response_headers']['x-request-id'])
    with test.assertRaises(IncompleteRead):client._post_json_once(url+'/truncated',{}, {},timeout_seconds=2)
    with test.assertRaises(client.urllib.error.HTTPError) as rejected:
        client._post_json_once(url+'/error',{}, {},timeout_seconds=2,audit=audit)
    test.assertEqual(402,rejected.exception.code)
    test.assertEqual(b'{}',rejected.exception.read())
    for route in ('error','balance'):
        audit={}
        with test.assertRaises(client.urllib.error.HTTPError):
            client._post_json_once(url+'/'+route,{}, {},timeout_seconds=2,audit=audit)
        test.assertTrue(audit['response_complete'])
        test.assertEqual('rejected' if route=='balance' else 'unknown',audit['request_outcome'])
        event=client._emit_attempt(None,request_id='fixture',client={'_transport':audit},model='fixture',protocol='test',
            attempt=1,status='transport_failure',started=time.monotonic())
        test.assertTrue(event['response_body_sha256']);test.assertIn('error' if route=='balance' else '{}',event['response_body'])
        test.assertNotIn('_response_body',event['transport'])
    for route in ('slow','headers','error-slow','upload'):
        started=time.monotonic()
        payload={'padding':'x'*3_000_000} if route=='upload' else {}
        with test.assertRaises(TimeoutError):
            client._post_json_once(url+'/'+route,payload,{},timeout_seconds=2,deadline=started+.15)
        test.assertLess(time.monotonic()-started,.6,route)


def verify_loopback_transport_deadlines(test):
    # Cold optional-backend imports can exceed this fixture's two-second wire
    # deadline on Windows. Warm imports only; request/deadline bounds stay unchanged.
    import anyio._backends._asyncio
    import httpcore._backends.anyio
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    from threading import Thread
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            if self.path=='/upload':time.sleep(.4);return
            self.rfile.read(int(self.headers.get('Content-Length','0')))
            if self.path=='/headers':time.sleep(.4)
            body=b'{"error":{"type":"insufficient_balance"}}' if self.path=='/balance' else b'{}'
            self.send_response(402 if self.path.startswith('/error') or self.path=='/balance' else 200)
            self.send_header('x-request-id','fixture-gateway-id')
            self.send_header('Content-Length',str(len(body)) if self.path in {'/ok','/error','/balance'} else '100');self.end_headers()
            try:
                if self.path in {'/ok','/truncated','/error','/balance'}:self.wfile.write(body)
                else:
                    for _ in range(20):self.wfile.write(b'x');self.wfile.flush();time.sleep(.04)
            except ConnectionError:pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=Thread(target=lambda:server.serve_forever(poll_interval=.01),daemon=True);thread.start()
    try:
        url=f'http://127.0.0.1:{server.server_port}'
        _assert_transport_deadlines(test, url)
    finally:
        server.shutdown();server.server_close();thread.join(timeout=1)


def _verify_transport_deadline(test):
    import asyncio
    import httpx
    from core import vision_gemini_client as client
    from tests.offline_guard import mock_transport_loop

    class Body(httpx.AsyncByteStream):
        def __init__(self, route):
            self.route = route

        async def __aiter__(self):
            if self.route in ('/slow', '/error-slow'):
                yield b'x'
                await asyncio.sleep(1)
            yield b'{"error":{"type":"insufficient_balance"}}' if self.route == '/balance' else b'{}'
            if self.route == '/truncated':
                raise httpx.RemoteProtocolError('incomplete fixture body')

    async def respond(request):
        route = request.url.path
        if route in ('/upload', '/headers'):
            await asyncio.sleep(1)
        status = 402 if route.startswith('/error') or route == '/balance' else 200
        return httpx.Response(status, stream=Body(route), headers={'x-request-id': 'fixture-gateway-id'})

    client_class = httpx.AsyncClient
    with mock_transport_loop(), patch.object(client.httpx, 'AsyncClient',
            side_effect=lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw)):
        _assert_transport_deadlines(test, 'https://fixture.invalid')
    endpoint=dict(name='primary',base_url='https://fixture.invalid/v1',api_key='fixture')
    alias={**endpoint,'name':'alias','model':'different-model'};other={**endpoint,'name':'other','base_url':'https://other.invalid/v1'}
    with patch.object(client,'gemini_clients',return_value=[endpoint,alias,other]),patch.object(client,'provider_concurrency_limit',return_value=1):
        test.assertEqual(client._vision_resource(endpoint)[1],client._vision_resource(alias)[1]);test.assertNotEqual(client._vision_resource(endpoint)[1],client._vision_resource(other)[1])


if __name__=='__main__':
    unittest.main()
