"""Current single-owner planning contracts; no independent pre-generation judges."""
from tests.reliability_fixture import registered_calls
from copy import deepcopy
from contextlib import contextmanager
import json
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.image_task_inputs import initial_output_inventory
from core.visual_design_kit_compiler import compile_visual_design_kit_response
from tests.current_image_contract_fixture import current_art_direction, current_image_direction, current_product_feature


def source(role='func', source_id='source_00'):
    return dict(source_id=source_id,source_index=int(source_id.split('_')[-1]),role=role,
        source_path='source.png',source_sha256='a'*64,input_revision_id='source-revision',
        shopping_intent='Explain the visible product',claims=[dict(evidence_id='local-four',text='Central compartment has four storage spaces')],measurements=[],
        observation=dict(status='success',product_extent='whole_view',reference_purposes=['appearance','feature'],
            objects=[dict(object_id='frame',kind='cabinet',sale_membership='product',visibility='visible',state='one cabinet',
                membership_evidence=[dict(fact_id='product.title',quote='Cabinet')])],
            product_features=[current_product_feature()],evidence=[],evidence_gaps=[],text_gaps=[],measurement_issues=[]))


def draft(role='func', source_id='source_00'):
    row=dict(role=role,source_id=source_id,image_direction=current_image_direction(source_id=source_id),
        evidence_assessment=dict(status='supported',reason='The selected source directly supports this local product statement.'),
        retained_object_ids=['frame'])
    if role.split('_')[0] in {'func','size'}:
        row['display_copy']=dict(title=None,labels=[dict(text='Four interior storage compartments',evidence_ids=['local-four'],target=None)])
    return row


def compile_one(row=None, sources=None, **kwargs):
    sources=sources or [source()]
    return compile_visual_design_kit_response(dict(family_art_direction=current_art_direction(),image_briefs=[row or draft()]),
        source_manifest=sources,output_inventory=initial_output_inventory(sources),**kwargs)


def role_row(kit, role='func'):
    return next(row for row in kit['image_briefs'] if row['role']==role)


class VisualFlowContractTests(unittest.TestCase):
    def test_function_demonstrations_and_brand_copy_follow_the_assigned_original(self):
        from tests.gallery_evidence_fixture import verify_gallery_evidence
        verify_gallery_evidence(self)
        from core.image_prompt_compiler import _copy_associations
        from core.image_reference_context import AttachmentRegionMissing
        glass={'source_id':'source_02','subject':'the impact on the glass','box':[34,282,524,622]}
        attachment={'kind':'edit_base','source_id':'source_02','detail_panel':[35,204,554,686]}
        def compile_locator(target):
            return _copy_associations(dict(role_family='func',generation_references=[attachment],
                display_copy_contract={'title':None,'bindings':[{'text':'Glass surface','target':target}]}))
        self.assertIn('attachment 1',compile_locator(glass))
        self.assertIn('TEXT item 1 belongs to the impact on the glass',compile_locator(glass))
        self.assertNotIn('"Glass surface"',compile_locator(glass))
        self.assertIn('visible part without a connector',compile_locator(glass))
        for invalid in ({**glass,'source_id':'source_03'},{**glass,'box':[4,282,524,622]}):
            with self.assertRaises(AttachmentRegionMissing):compile_locator(invalid)
        from core.visual_design_kit_compiler import scoped_source_claims,project_edit_brief
        printed=['Insert pin','Fold out','Twist to lock','Blue: Turn OFF','White: Turn ON','Brightness','10%','50%','100%']
        edit=source();edit['source_sha256']='a'*64
        edit['ocr_evidence']={'lines':printed,'text_positions':[{'text':s,'box':[20,i*55,220,i*55+35]} for i,s in enumerate(printed)]}
        edit['claims']=scoped_source_claims(edit,'Generic')
        proposed=draft();proposed['display_copy']={'title':None,'labels':[]}
        proposed['image_direction']['presentation']['scope']='whole_product'
        actual=project_edit_brief(proposed,[edit])
        self.assertEqual([],actual['display_copy']['labels'])
        self.assertEqual(actual,project_edit_brief(actual,[edit]))
        feature_photo=source()
        text='Extra Under-bed Storage Space'
        feature_photo['claims']=[{'evidence_id':str(i),'text':label,'type':'source_visible'}
                                 for i,label in enumerate((text,'Storage Box'))]
        copy={'title':{'text':text,'evidence_ids':['0'],'target':None},
              'labels':[{'text':'Storage Box','evidence_ids':['1'],'target':None}]}
        self.assertEqual(copy,project_edit_brief({**proposed,'display_copy':copy},[feature_photo])['display_copy'])
        for lines,caption,expected,boxes in (
            (['✓ High-strength','✓ Impact-resistant'],'High-Strength, Impact-Resistant Glass','High-strength · Impact-resistant',
             [[73,821,308,859],[73,865,343,902]]),
            (['Brighter without flickering','More evenly distributed'],'Bright, Even Illumination Without Flickering',
             'Brighter without flickering · More evenly distributed',[[616,280,968,413]]*2),
            (['Reserved Space','>3"'],'Reserved Space >3"','Reserved Space >3"',[[0,80,999,970]]*2),
            (['Stepless Dimming','50%','100%','10%'],'Stepless Dimming: 100% · 50% · 10%','Stepless Dimming · 100% · 50% · 10%',
             [[42,888,333,925],[341,959,389,982],[63,959,121,980],[618,961,663,981]]),
        ):
            photo={**source(),'claims':[]}
            photo['ocr_evidence']={'lines':lines,'text_positions':[{'text':s,'box':box} for s,box in zip(lines,boxes)]}
            photo['claims']=[dict(text=t,evidence_id=str(i),type='source_visible') for i,t in enumerate(lines)]
            photo['claims']=scoped_source_claims(photo,'Generic')
            facts=[dict(evidence_id='material',text='Tempered glass mirror')] if caption.endswith('Glass') else []
            refs=[v['evidence_id'] for v in photo['claims']+facts]
            for order in (refs,refs[::-1]):
                for text in {caption,caption.replace(', ',' and '),caption.replace(', ',' / ')}:
                    label=dict(text=text,evidence_ids=order,target=None)
                    revised=project_edit_brief({**proposed,'display_copy':dict(title=None,labels=[label])},[photo],facts)
                    self.assertEqual([expected],[v['text'] for v in revised['display_copy']['labels']],(text,order))
                    self.assertEqual(revised,project_edit_brief(revised,[photo],facts))
            if '%' in caption:
                from core.image_reference_context import edit_regions,source_attachment
                photo['source_id']='source_01'
                direction={**proposed['image_direction'],'product_sources':['source_00','source_01'],
                           'reference_uses':[dict(source_id='source_01',use='state_comparison',subject='Light',box=[10,20,600,550])]}
                entries=[dict(text=t,evidence_ids=[k],target=dict(source_id='source_01',subject='Mark',box=[l,928,r,950]))
                         for t,k,(l,_,r,_) in zip(lines[1:],refs[1:],boxes[1:])]
                wanted={**proposed,'image_direction':direction,'display_copy':dict(title=None,labels=entries)}
                revised=project_edit_brief(wanted,[edit,photo])
                self.assertEqual(entries,revised['display_copy']['labels'])
                views=edit_regions(revised)
                self.assertEqual(1,len({source_attachment('source_01',views,box=b) for b in boxes[1:]}))
                self.assertEqual(revised,project_edit_brief(revised,[edit,photo]))
                cropped={**wanted,'image_direction':{**direction,'product_sources':['source_01'],
                    'presentation':{'scope':'detail_only','detail_panel':dict(source_id='source_01',
                        box=[0,0,990,560],use='selected_product')}}}
                self.assertEqual([],project_edit_brief(cropped,[photo])['display_copy']['labels'])
                # Check and cross are a selected pair, even where a product view cuts through the table.
                pair=[dict(text=t,evidence_ids=[k],target=dict(source_id='source_01',subject=t,mark=mark,box=b))
                      for t,k,b,mark in [('Razor','A',[180,224,270,313],'check'),('Hair dryer','B',[174,342,276,434],'cross')]]
                photo['claims']=[dict(evidence_id=v['evidence_ids'][0],text=v['text'],type='source_visible') for v in pair]
                cropped['image_direction']['presentation']['detail_panel']['box']=[87,274,933,774]
                cropped['display_copy']['labels']=pair
                paired=project_edit_brief(cropped,[photo])
                self.assertEqual(pair,paired['display_copy']['labels'])
                self.assertEqual(paired,project_edit_brief(paired,[photo]))
                self.assertEqual([87,274,933,774],edit_regions(paired)[0]['detail_panel'])
            if '>' in caption:
                label=dict(text=caption.replace('>','<'),evidence_ids=refs,target=None)
                revised=project_edit_brief({**proposed,'display_copy':dict(title=None,labels=[label])},[photo],facts)
                self.assertNotIn(label['text'],[v['text'] for v in revised['display_copy']['labels']])
        clearance=[dict(evidence_id='height',text='Convenient height with storage. The 8-inch clearance from the floor makes storage easy.'),
                   dict(evidence_id='span',text='Clearance: 8 inches')]
        for wording,expected in [('8" Height Off the Ground',['8"']),('8" Width',[]),('9" Height',[]),('>8" Height',[])]:
            span=dict(text=wording,evidence_ids=['height','span'],
                      target=dict(source_id='source_00',subject='Floor clearance beneath the rail',box=[20,300,120,610]))
            planned={**proposed,'display_copy':dict(title=None,labels=[span])}
            final=project_edit_brief(planned,[edit],clearance)
            self.assertEqual(expected,[v['text']for v in final['display_copy']['labels']])
            self.assertEqual(final,project_edit_brief(final,[edit],clearance))
        for wording,expected in [('8" Height Off the Ground','Clearance: 8 inches'),('8" Width',''),('9" Height Off the Ground','')]:
            planned={**proposed,'display_copy':dict(title=dict(text=wording,evidence_ids=['span'],target=None),labels=[])}
            title=project_edit_brief(planned,[edit],clearance)['display_copy']['title']
            self.assertEqual(expected,(title or {}).get('text',''))
        controls={**edit,'claims':[dict(text='Stepless dimming',evidence_id='word',type='source_visible')]}
        setting=dict(text='Stepless dimming · 10% / 50%',evidence_ids=['word','bullets'],
                     target=dict(source_id='source_00',box=[5,4,94,66],subject='Control'))
        chosen=project_edit_brief({**proposed,'display_copy':dict(title=None,labels=[setting])},[controls],
                                  [dict(evidence_id='bullets',text='Dimmable illumination')])
        self.assertEqual(['Stepless dimming'],[v['text']for v in chosen['display_copy']['labels']])
        included={'text':'White planter included','evidence_ids':['package','appearance'],'target':None}
        proposal={**proposed,'display_copy':{'title':None,'labels':[included]}}
        for claim,expected in [('No need to purchase additional flower pots, Come with thoughtfully designed planter.',[included]),
                               ('Planter sold separately. Comes with white gloves.',[])]:
            claims=[{'text':claim,'evidence_id':'package'},{'text':'10.25 inch White Planter','evidence_id':'appearance'}]
            self.assertEqual(expected,project_edit_brief(proposal,[edit],claims)['display_copy']['labels'])
        pot={'text':'Included pot','evidence_ids':['part'],'target':None}
        proposal={**proposed,'display_copy':{'title':None,'labels':[pot]}}
        for field,value,expected in [('Included Components','Pot',[pot]),('Finish','Pot',[]),
                                     ('Included Components','Pot sold separately',[])]:
            claims=[{'field_path':'product.raw.attributes.'+field,'text':value,'evidence_id':'part'}]
            self.assertEqual(expected,project_edit_brief(proposal,[edit],claims)['display_copy']['labels'])
        import json
        gold={'field_path':'product.fact_resolutions.color','evidence_id':'identity',
              'text':json.dumps({'status':'confirmed','value':'Gold'})}
        photo={'text':'Hinge configurations shown in black','target':None,'evidence_ids':['palette']}
        claims=[gold,{'text':'Available colors (Black, Gold)','evidence_id':'palette'}]
        proposal={**proposed,'image_direction':{**proposed['image_direction'],
                  'visual_goal':'Compare the hinge positions. Keep their black finish visibly unchanged. Retain the white shelves.'},
                  'display_copy':{'title':None,'labels':[photo]}}
        projected=project_edit_brief(proposal,[edit],claims)
        self.assertEqual([],projected['display_copy']['labels'])
        self.assertEqual("Compare the hinge positions. Use the current child's Gold finish. Retain the white shelves.",projected['image_direction']['visual_goal'])
        proposed['image_direction']['presentation']['scope']='detail_only'
        captions=['Grade P2 wood','Damp-proof','Rust-resistant']
        edit['ocr_evidence']={'lines':[*captions,'co2','Large'],'text_positions':[{'text':s,'box':[i*300,850,i*300+210,900]} for i,s in enumerate(captions)]+[{'text':'co2','box':[2,2,45,45]}]}
        edit['claims']=scoped_source_claims(edit,'Generic')
        from core.planning_contract import role_requirements
        question=role_requirements('func',edit['source_id'],[edit])['required_source_question']
        action={**edit,'observation':{**edit.get('observation',{}),'reference_purposes':['demonstration']}}
        self.assertEqual(question,role_requirements('func',action['source_id'],[action])['required_source_question'])
        self.assertIn('static views for static parts',question)
        self.assertIn('each visible action',question)
        from core.image_reference_context import edit_regions
        use={'source_id':'source_05','use':'same_state','box':[185,122,1000,579],
             'subject':'Closed-mirror grooming action: foreground adult and child with their corresponding reflected faces and raised toothbrushes; use the action, not the split mirror.'}
        self.assertEqual(use['box'],edit_regions({'role':'func','image_direction':{'product_sources':['source_00'],'reference_uses':[use]}})[1]['detail_panel'])
        owner=use['source_id']
        from core.image_reference_context import reference_prompt
        base='source_00'
        crop=use['box']
        detail=dict(source_id=owner,box=crop,use='standalone_photo')
        direction=dict(product_sources=[base,owner],presentation={'detail_panel':detail})
        extra=edit_regions(dict(role='func',image_direction=direction))
        self.assertEqual([(base,None),(owner,crop)],[(r['source_id'],r.get('detail_panel')) for r in extra])
        self.assertIn('independent detail',reference_prompt(extra,design_transfer=[],detail=detail).splitlines()[1])
        direction['reference_uses']=[dict(source_id=owner,box=crop,use='conflicting_state',subject='different assembly')]
        self.assertEqual([extra[0]],edit_regions(dict(role='func',image_direction=direction)))
        whole={'source_id':owner,'use':'state_comparison','subject':'Both supported states'}
        inset={'source_id':owner,'use':'standalone_photo','box':use['box']}
        view={'scope':'detail_only','visible_instances':[{'location':'contact','depicts':'detail_of_product'}],'detail_panel':inset}
        for base in (owner,'source_00'):
            refs=edit_regions({'role':'func','image_direction':{'product_sources':[base],'reference_uses':[whole],'presentation':view}})
            self.assertEqual([None,use['box']],[r.get('detail_panel') for r in refs if r['source_id']==owner])
        from core.image_reference_context import source_attachment
        joint=[440,690,504,900]
        for comparison in ([0,0,1000,1000],[10,20,990,980]):
            refs=edit_regions({'role':'func','image_direction':{'product_sources':[owner],'reference_uses':[{**whole,'box':comparison}],
                'presentation':{**view,'matched_joints':[{'source_id':owner,'box':joint}]}}})
            self.assertNotIn([0,0,1000,1000],[r.get('detail_panel') for r in refs])
            self.assertEqual(joint,refs[source_attachment(owner,refs,box=joint)-1].get('detail_panel'))
        # A detail and a joint on its own photograph together cover the claims.
        visible = [{**view['visible_instances'][0], 'location': name} for name in ('shelf', 'hinge')]
        for lead, expected in ((crop, [crop, joint]), ([400,600,600,960], [[400,600,600,960]])):
            panel={**inset,'box':lead}
            selected={**view,'detail_panel':panel,'visible_instances':[*visible[:len(expected)],dict(depicts='staging',location='shelf items')],
                      'matched_joints':[dict(source_id=owner,box=joint)]}
            refs=edit_regions(dict(role='func',image_direction={'product_sources':[owner],'presentation':selected},
                              display_copy={'labels':[dict(target=dict(source_id=owner,box=joint))]}))
            self.assertEqual(expected, [r.get('detail_panel') for r in refs])
            self.assertEqual(len(expected),source_attachment(owner,refs,box=joint))
        for text in captions[1:]:
            self.assertIn(text,question)
        selected={c['text']:c for c in edit['claims']}
        proposed['display_copy']['labels']=[{'text':s,'evidence_ids':[selected[s]['evidence_id']],'target':None} for s in captions]
        self.assertEqual(captions,[row['text'] for row in project_edit_brief(proposed,[edit])['display_copy']['labels']])
        proposed['image_direction']['presentation']['scope']='whole_product'
        proposed['display_copy']['labels']=proposed['display_copy']['labels'][:1]
        self.assertEqual([captions[0]],[row['text'] for row in project_edit_brief(proposed,[edit])['display_copy']['labels']])
        feature=source();feature['claims'].append({'evidence_id':'new-ocr','text':'ADJUSTABLE SHELF','type':'source_visible'})
        caption=draft();title={'text':'Adjustable shelf','evidence_ids':['child-fact'],'target':None}
        caption['display_copy']['title']=title
        facts=[{'evidence_id':'child-fact','field_path':'product.description','text':'The adjustable shelf has three settings.'}]
        self.assertEqual(title,project_edit_brief(caption,[feature],facts)['display_copy']['title'])
        installation=draft()
        text='Cabinet can be installed in reverse'
        feature['claims'].append({'evidence_id':'printed-install','text':text,'type':'source_visible'})
        installation['display_copy']['labels']=[{'text':text,'evidence_ids':['catalog'],'target':None}]
        catalog=[{'evidence_id':'catalog','text':'Can not only be wall mounted but also be recessed.'}]
        selected=project_edit_brief(installation,[feature],catalog)['display_copy']['labels']
        self.assertEqual([(text,['printed-install'])],[(v['text'],v['evidence_ids']) for v in selected])
        from core.final_source_intents import _local_measurements
        from core.final_source_intents import _cabinet_configuration_conflict, _incidental_digits
        drawer_poster=['Large Storage','2 large drawers and 1 cabinet neatly store various items']
        current={'product.title':'Forest Green Cabinet with 4 Doors','product.specs.number_of_doors':'4',
                 'product.bullets.0':'An upper and a lower cabinet provide storage.'}
        for category in ('bathroom_cabinet', 'medicine_cabinet'):
            for separator in (' and ', ' & ', ', ', ' + '):
                poster=[line.replace(' and ',separator) for line in drawer_poster]
                self.assertTrue(_cabinet_configuration_conflict(category,poster,current))
            self.assertFalse(_cabinet_configuration_conflict(category, drawer_poster, {'product.title':'Cabinet with 2 drawers and 2 doors'}))
            self.assertFalse(_cabinet_configuration_conflict(category, ['Upper cabinet: 2 doors and 2 drawers'], current))
            self.assertFalse(_cabinet_configuration_conflict(category, ['1 door and 2 drawers', '4 doors and 2 drawers'], current))
        self.assertFalse(_cabinet_configuration_conflict('bed_frame', drawer_poster, {**current, 'product.title':'Bed with storage cabinet'}))
        photo={'photo_detail':True,'white_background':True}
        self.assertTrue(_incidental_digits(photo,{'available':True,'lines':['2023']}))
        self.assertFalse(_incidental_digits({**photo,'capped_rulers':[{'box':[10,10,50,80]}]},{'available':True,'lines':['2023']}))
        pair='300 lb (136 kg)'
        marks=_local_measurements([pair],diagram=True,positions=[{'text':pair,'box':[0,77,1000,918]}])
        self.assertEqual([('printed_weight',pair)],[(m['measurement_kind'],m['raw_text']) for m in marks])
        self.assertFalse(_local_measurements(['Shipping weight',pair],diagram=True,
                        positions=[{'text':pair,'box':[0,77,1000,918]}]))
        positions=[{'text':'88lb','box':[3,90,99,170]}]
        self.assertEqual('printed_weight',_local_measurements(['88lb'],positions=positions,diagram=True)[0]['measurement_kind'])
        for heading in ('Package Weight','Human weight'):
            self.assertEqual([],_local_measurements([heading,'88lb'],positions=positions,diagram=True))
        from core.measurement_sources import measurement_authority
        from core.image_task_inputs import build_renderable_text_contract
        diagram={'source_id':'source_01','role':'size','source_sha256':'b'*64,'measurements':[]}
        direction={'product_sources':['source_01'],'measurement_ids':[],
                   'presentation':{'measurement_panel':[0,0,1000,1000]}}
        from core.visual_design_kit_compiler import project_edit_brief
        literal='5.9"'
        mark=_local_measurements([literal],positions=[{'text':literal,'box':[0,0,800,1000]}],diagram=True)[0]
        traced={**diagram,'measurements':[mark],'claims':[{'evidence_id':'pot-width','text':literal}]}
        target={'source_id':'source_01','subject':'pot width','box':[304,925,460,958]}
        size_draft={'role':'size','source_id':'source_01','image_direction':{**direction,
            'measurement_ids':['source_01:'+mark['source_occurrence']]},'display_copy':{'title':None,
            'labels':[{'text':literal,'target':target,'evidence_ids':['pot-width']}]}}
        projected=project_edit_brief(size_draft,[traced])
        self.assertEqual([],projected['display_copy']['labels'])
        group,=measurement_authority('size',projected['image_direction'],[traced])['measurement_groups']
        self.assertEqual((literal,target['box'],'pot width'),(group['render_text'],group['source_box'],group['measured_part']))
        lifting='Capacity for Lifting Up to 136 lb'
        readings=[lifting,'Weight Capacity 800 lb']
        boxes=[[23,84,999,780],[772,911,851,942]]
        marks=_local_measurements(readings,diagram=True,positions=[{'text':t,'box':b} for t,b in zip(readings,boxes)])
        owner={**diagram,'measurements':marks,'claims':[{'type':'source_visible','evidence_id':'lift','text':lifting,'label_box':boxes[0]}]}
        raised={'source_id':'source_01','subject':'Raised platform','box':[103,285,218,378]}
        original={**size_draft,'image_direction':{**direction,'measurement_ids':['source_01:'+m['source_occurrence'] for m in marks]},
                  'display_copy':{'title':None,'labels':[{'text':lifting,'target':raised,'evidence_ids':['lift']}]}}
        projected=project_edit_brief(original,[owner])
        self.assertFalse(projected['display_copy']['labels'])
        values=measurement_authority('size',projected['image_direction'],[owner])['measurement_groups']
        self.assertEqual([(lifting,raised['box']),('Weight Capacity 800 lb',boxes[1])],
                         [(g['measured_part'],g['source_box']) for g in values])
        for inscription,caption in [(lifting,lifting),('Underneath Height 10.8 In','Underneath Height 10.8 In'),
                                    ('84.25" x 62.99" x 44.49"','84.25" × 62.99" × 44.49"')]:
            marks=_local_measurements([inscription],diagram=True,positions=[{'text':inscription,'box':boxes[0]}])
            owner={**diagram,'measurements':marks,'claims':[{'type':'source_visible','evidence_id':'diagram','text':inscription}]}
            heading={'text':caption,'target':{'source_id':'source_01','subject':'Printed diagram caption'},'evidence_ids':['diagram']}
            scoped={**original,'display_copy':{'title':None,'labels':[heading]},'image_direction':{
                **direction,'measurement_ids':['source_01:'+m['source_occurrence'] for m in marks]}}
            projected=project_edit_brief(scoped,[owner])
            self.assertFalse(projected['display_copy']['labels'])
            self.assertEqual(scoped['image_direction']['measurement_ids'],projected['image_direction']['measurement_ids'])
        reading={'source_id':'source_01','box':positions[0]['box'],'rotation':0,'printed_weight':'88 lb'}
        panel=[0,0,640,1000]
        detail={**direction,'presentation':{'measurement_panel':panel,'measurement_panel_source':'source_01'}}
        text={'available':True,'lines':['22"-88LB-12"','11LB','33LB','Package weight','900 LB'],'regions':[{'box':panel,'rotation':0}]}
        for box,expected in ((panel,['88LB','11LB','33LB']),([640,0,1000,1000],[])):
            grouped={**diagram,'ocr_evidence':{**text,'regions':[{'box':box,'rotation':0}]}}
            marks=measurement_authority('size',detail,[grouped],assessment={'status':'supported','read_text':reading})['source_annotations']
            self.assertEqual(expected,marks.get('panel_weight_hints',[]))
        literal='15 LBS'
        crossing=_local_measurements([literal],diagram=True,positions=[{'text':literal,'box':[0,0,1000,1000]}])
        grouped={**diagram,'measurements':crossing,'ocr_evidence':{'available':True,'lines':[literal,literal]}}
        authority=measurement_authority('size',detail,[grouped])
        self.assertEqual([literal,literal],authority['source_annotations']['panel_weight_hints'])
        empty_copy={'mode':'source_claims','title':None,'labels':[],'bindings':[]}
        def typeset(source, read, role='size', others=()):
            authority=measurement_authority(role,direction,[source,*others],assessment={'status':'supported','read_text':read})
            return build_renderable_text_contract('size',authority,display_copy=empty_copy)['strings']
        for literal in ('88 lb','880 lb'):
            assessment={'status':'supported','read_text':{**reading,'printed_weight':literal}}
            evidence=measurement_authority('size',direction,[diagram],assessment=assessment)
            self.assertEqual(positions[0]['box'],evidence['source_annotations']['printed_weight_region'])
            self.assertEqual([],typeset(diagram,assessment['read_text']))
        badge=[52,202,151,307]
        area=[0,108,999,705]
        evidence={**diagram,'claims':[{'text':t,'label_box':area} for t in ('900','LBS')]}
        queen={**reading,'box':badge,'printed_weight':'900 LBS'}
        self.assertEqual(['900 LBS'],typeset(evidence,queen))
        stacked={**diagram,'claims':[{'text':t,'label_box':area} for t in ('700','Ibs')]}
        self.assertEqual(['700 lbs'],typeset(stacked,{**queen,'printed_weight':'lbs 700'}))
        self.assertFalse(typeset(stacked,{**queen,'printed_weight':'lbs 900'}))
        other={'source_id':'source_05','role':'func','source_sha256':'d'*64,'measurements':[]}
        secondary={**direction,'product_sources':['source_05','source_01'],
                   'presentation':{**direction['presentation'],'measurement_panel_source':'source_01'}}
        authority=measurement_authority('size',secondary,[other,evidence],assessment={'status':'supported','read_text':queen})
        self.assertEqual('source_01',authority['source_annotations']['source_id'])
        self.assertIn('900 LBS',build_renderable_text_contract('size',authority,display_copy=empty_copy)['strings'])
        from core.final_source_intents import _unread_diagram
        pointers=[{'box':[0,21,266,150]},{'box':[432,89,562,384]}]
        photo={'capped_rulers':pointers,'dimension_regions':pointers,'caption_regions':pointers*3,
               'whole_image_caption':True,'photo_detail':True}
        self.assertFalse(_unread_diagram(photo,{'available':False},False))
        self.assertTrue(_unread_diagram(photo,{'available':False},True))
        from core.final_source_intents import diagram_feature_caption,_read_layout_text
        photo={**photo,'capped_rulers':[]}
        original={'job_id':'paid-whole','lines':['Suitable for 20"-26" Vanity'],'available':True}
        def read_fit(text):
            return _read_layout_text(None,photo,None,None,original=None,transcription=text,
                                     settings={},allow_submit=False,replace_failed=False)
        next_read=read_fit(original)['next_read']
        self.assertEqual('paid-whole',next_read['after'])
        self.assertEqual(4,len(next_read['regions']))
        self.assertNotIn('next_read',read_fit({**original,'regions':next_read['regions'],'whole_image_job_id':'paid-whole'}))
        for heading in ('SIZE: INCH','Measurements (cm)','Dimensions in inches','Unit: mm'):
            self.assertFalse(diagram_feature_caption(heading))
        self.assertTrue(diagram_feature_caption('Adjustable shelf'))
        from core.visual_design_kit_compiler import _printed_capacity
        caption={'text':'Max Capacity: 800 lb','evidence_ids':['current-capacity'],'target':None}
        weight={'evidence_id':'current-capacity','field_path':'product.specs.weight_capacity','text':'800 pounds'}
        self.assertTrue(_printed_capacity(caption,[weight]))
        self.assertFalse(_printed_capacity(caption,[{**weight,'text':'800 pounds per shelf'}]))
        self.assertFalse(_printed_capacity(caption,[{**weight,'text':'110 pounds'}]))
        self.assertEqual([],typeset(evidence,{**queen,'printed_weight':'700 LBS'}))
        from core.visual_design_kit_compiler import _printed_size_caption
        table={'claims':[{'type':'source_visible','evidence_id':'q','text':'Queen | 84" x 68" x 39" | 3"-10"'},
                         {'type':'source_visible','evidence_id':'f','text':'Full | 79" x 62" x 35" | 3"-10"'}]}
        title=[{'field_path':'product.title','text':'Upholstered Queen Size Bed Frame'}]
        cell={'text':'3"–10"','target':None,'evidence_ids':['q']}
        self.assertTrue(_printed_size_caption(cell,table,title))
        self.assertFalse(_printed_size_caption({**cell,'evidence_ids':['f']},table,title))
        from core.text_evidence import extract_measurements
        heading = {'type':'source_visible','evidence_id':'h','text':'QUEEN L x W x H | INSIDE','label_box':[25,0,975,121]}
        values = {**heading,'evidence_id':'v','text':'80.6"x59.2"x41.5" | 80"x 59"'}
        self.assertEqual([m['canonical_pair'] for m in extract_measurements('80.6" 59.2" 41.5" 80" 59"')],
                         [m['canonical_pair'] for m in extract_measurements(values['text'])])
        self.assertTrue(_printed_size_caption({'text':'Inside: 80″ × 59″','target':None,'evidence_ids':['v']},
                                             {'claims':[heading,values]},title))
        self.assertFalse(_printed_size_caption({'text':'Inside: 80″ × 60″','target':None,'evidence_ids':['v']},
                                              {'claims':[heading,values]},title))
        configuration={'source_id':'source_06','claims':[{'type':'source_visible','evidence_id':'m','text':'Only Mattress: 8-12"'}]}
        label={'text':'Only Mattress: 8–12″','target':{'source_id':'source_06','subject':'Single mattress'},'evidence_ids':['m']}
        self.assertTrue(_printed_size_caption(label,configuration,title))
        self.assertFalse(_printed_size_caption({**label,'text':'Box spring: 8–12″'},configuration,title))
        from core.image_prompt_compiler import assert_prompt_contract, PROMPT_CONTRACT_VERSION, _render_text_block
        for literal in ('88.0 lb','88.5 lb'):
            box=[{'text':literal,'box':positions[0]['box']}]
            s={**diagram,'measurements':_local_measurements([literal],positions=box,diagram=True)}
            strings=typeset(s,reading)
            self.assertEqual([literal],strings)
            prompt=f'IMAGE EDIT BRIEF {PROMPT_CONTRACT_VERSION}\n[ROLE] [REFERENCE] [STYLE] [TEXT] [OUTPUT]\n'+_render_text_block(strings)
            assert_prompt_contract(prompt,role='size',renderable_text=strings)
        measured={**diagram,'measurements':_local_measurements(['88lb'],positions=positions,diagram=True)}
        self.assertEqual(['88lb'],typeset(measured,reading))
        for bad in ({'source_id':'source_03'},{'printed_weight':'0 lbs'},{'box':[300,20,100,60]}):
            self.assertEqual([],typeset(diagram,{**reading,**bad}))
        primary={**diagram,'source_id':'source_02','source_sha256':'c'*64,'measurements':_local_measurements(['32.7 in'])}
        self.assertEqual([],typeset(diagram,reading,'size_02',(primary,)))
        direction['presentation']['visual_measurements']=[
            {'part':part,'text':'19.49 in','box':box} for part,box in
            [('flange height',[25,420,75,610]),('opening width',[320,680,505,720])]]
        selected=measurement_authority('size_03',direction,[diagram,primary])
        self.assertEqual(['flange height','opening width'],[g['measured_part'] for g in selected['measurement_groups']])
        self.assertEqual(['19.49 in'],build_renderable_text_contract('size',selected,display_copy=empty_copy)['strings'])
        del direction['presentation']['visual_measurements']
        for heading in ('Package Weight','Human weight'):
            marked={**diagram,'ocr_evidence':{'text_positions':[{'text':heading,'box':[0,52,100,88]}]}}
            self.assertEqual([],typeset(marked,reading))
        from tempfile import TemporaryDirectory
        from PIL import Image
        from core.io import file_sha256,write_json
        from core.visual_design_kit import _source_manifest
        from core.image_tasks import _form_task
        from core.image_prompt_compiler import compile_task_prompt
        from core.required_role_policy import compiled_image_policy
        from tests.test_image_branch_v1 import _Plugin
        labels=['Unfold','Press & hold','3K Soft Light','Realistic texture design leaves and fruits']
        survey='97% of users recommend Example to family and friends'
        credit='Data sourced from Example global statistics, as of May 2025.'
        spec='97% recycled material'
        with TemporaryDirectory() as tmp:
            job=Path(tmp);plugin=_Plugin();model=draft()
            rows=[]
            for i,role in enumerate(('func','main')):
                path=job/f'source{i}.png';Image.new('RGB',(120,90),('blue','red')[i]).save(path)
                raw=source(role,f'source_{i:02}');sha=file_sha256(path)
                claims=[dict(evidence_id=str(n),text=t,type='source_visible',confidence='source_visible',source_sha256=sha)
                        for n,t in enumerate((survey,credit,spec))] if i==0 else []
                rows.append({**raw,'source_sha256':sha,'source_path':path.name,'status':'success',
                    'visual_evidence':raw['observation'],'claims':claims,
                    'ocr_evidence':{'lines':[survey,credit,spec,*labels,'Logo','JP','2025'],
                        'text_positions':[{'text':t,'box':[30+n*220,820,135+n*220,854]} for n,t in enumerate(labels)]
                        +[{'text':'Logo','box':[5,30,115,80]},{'text':'JP','box':[670,150,773,252]}]} if i==0 else {}})
            model['image_direction']['visual_goal']='Keep the hand pressing the switch and remove the text backplate.'
            model['image_direction']['presentation']['state']='Retain fingertip contact; do not insert a product into the room photographs.'
            def caption(text,key):return {'text':text,'target':None,'evidence_ids':[key]}
            model['display_copy']={'title':caption('Recommended by our buyers','0'),'labels':[caption(credit,'1'),caption(spec,'2')]}
            for brand,own in [('Generic',False),('Different',False),('Example',True)]:
                write_json(job/'job.json',{'brand':brand})
                catalog=_source_manifest(rows,job=job)
                support={'evidence_id':'description-light','field_path':'product.description.statement_0','text':'The light responds to touch'}
                attribute={'evidence_id':'attribute-light','field_path':'product.attributes.brightness','text':'Adjustable brightness'}
                case=deepcopy(model)
                observed_ids={c['text']:c['evidence_id'] for c in catalog[0]['claims']}
                observed=observed_ids['Press & hold']
                planned=[caption('Unfold',observed_ids['Unfold']),{'text':'Press and hold','target':None,'evidence_ids':[observed,support['evidence_id']]},
                         caption('3K Soft Light',observed_ids['3K Soft Light'])]
                case['display_copy']['labels'][:0]=planned
                case['display_copy']['labels'].append({'text':'Adjustable brightness','target':None,'evidence_ids':[observed,'attribute-light']})
                kit=compile_one(case,catalog,product_claims=[support,attribute]);brief=role_row(kit)
                self.assertEqual('ready',brief['status'],brief.get('error'))
                task=_form_task(job=job,plugin=plugin,child={'asin':'B1'},spec={'role':'func','source':rows[0]},
                    design_kit={**kit,'source_references':catalog,'product_claims':[support,attribute],'approved_design_references':[]},
                    image_policy=compiled_image_policy(plugin),product_type='BED_FRAME',prior_rows={})
                self.assertEqual('ready',task['formation_status'],task['formation_reason'])
                self.assertEqual(['source_00'],[r['source_id'] for r in task['generation_references']])
                self.assertEqual([row['text'] for row in planned]+([credit] if own else [])+[spec,'Adjustable brightness'],task['display_copy_contract']['labels'])
                self.assertEqual(own,bool(task['display_copy_contract']['title']))
                prompt=compile_task_prompt(task=task)
                self.assertIn('Keep the hand pressing the switch',prompt)
                self.assertIn('do not insert a product into the room photographs',prompt)
                for label in planned:
                    self.assertIn(label['text'],prompt)
                self.assertEqual(own,credit in prompt)
                from core.image_tasks import revision_edit_task
                kit.update(source_references=catalog,product_claims=[support,attribute])
                copy=deepcopy(case['display_copy'])
                missing=labels[-1]
                copy['labels'].append(caption(missing,observed_ids[missing]))
                with patch('core.image_tasks.read_visual_design_kits',return_value={'children':{'B1':kit}}),patch('core.image_tasks._recorded_task_prompt',return_value=False):
                    revised=revision_edit_task(job,plugin,task,display_copy=copy)
                self.assertNotIn(missing,task['renderable_text_contract']['strings'])
                self.assertIn(missing,revised['renderable_text_contract']['strings'])
                self.assertIn(missing,compile_task_prompt(task=revised).split('[TEXT]',1)[1])
                self.assertEqual(task['image_direction'],revised['image_direction'])
            from core.visual_design_kit_compiler import scoped_source_claims, cleaned_source_claims
            spans = [('Threaded connector',[20,50,190,90]), ('Ours',[90,620,190,660]),
                     ('Ours',[10,600,990,850]), ('Commons',[10,600,990,850]),
                     ('Commons',[630,720,760,760]), ('Shatter proof',[85,890,225,940]), ('Breaks',[635,890,720,940])]
            comparison={**rows[0],'claims':[],'ocr_evidence':{'lines':[t for t,_ in spans],
                'text_positions':[{'text':t,'box':b} for t,b in spans]}}
            allowed=cleaned_source_claims({'claims':scoped_source_claims(comparison,'Generic')})
            self.assertEqual(['Threaded connector'],[claim['text'] for claim in allowed])

    def test_unknown_correction_leaves_other_role_executable(self):
        from core.io import read_json
        with workspace() as (job,sources,raw):
            drafts={b['role']:{k:v for k,v in b.items() if k!='source_id'} for b in raw['image_briefs']}
            raw['image_briefs']=[]
            def respond(prompt,images,**options):
                roles=feedback_payload(prompt)['roles']
                self.assertEqual(1,len(roles))
                role=roles[0]['role']
                options['attempt_observer']({'event':'request_count','physical_request_count':1})
                if role=='main':raise TimeoutError('Original POST sent, no response')
                return json.dumps({'decisions':[{'role':role,'action':'supply_plan','image_brief':drafts[role]}]})
            with patch('core.planning_feedback.gemini_stream_generate',side_effect=respond):
                result=finish(job,sources,raw,role_selection={'main','func'})
            self.assertEqual('ready',role_row(result,'func')['status'])
            self.assertEqual('pending',role_row(result,'main')['status'])
            requests=read_json(job/'attempt_budget.json')['requests'].values()
            self.assertEqual({('func',):'received',('main',):'unknown'},
                {tuple(r['context']['roles']):r['status'] for r in requests})

    def test_function_alternate_base_keeps_supported_plan_and_repairs_only_missing_evidence(self):
        from PIL import Image
        from core.io import file_sha256
        from core.image_reference_context import resolve_edit_references
        with workspace() as (job,sources,raw):
            other=source('scene','source_01')
            Image.new('RGB',(100,100),'red').save(job/'other.png')
            other.update(source_path='other.png',source_sha256=file_sha256(job/'other.png'))
            sources.append(other)
            function=role_row(raw)
            alternate=deepcopy(function)
            use=dict(source_id='source_00',use='state_independent',subject='Same cabinet shelf detail',box=[40,50,640,840])
            alternate['image_direction'].update(product_sources=['source_01','source_00'],reference_uses=[use],
                                                visual_goal='Show storage with the alternate cabinet photograph.')
            with patch('core.planning_feedback.gemini_stream_generate') as calls:
                supported=finish(job,sources,{**raw,'image_briefs':[alternate]},role_selection={'func'})
            calls.assert_not_called()
            brief=role_row(supported)
            self.assertEqual('ready',brief['status'])
            refs=resolve_edit_references(brief,sources,job=job,measurements={},child='B1')
            self.assertEqual([('source_01',None),('source_00',use['box'])],[(r['source_id'],r.get('detail_panel')) for r in refs])
            from core.visual_design_kit_compiler import product_selection_issues
            shelf = [500,500,850,850]
            label = dict(text='Adjustable shelf', evidence_ids=['shelf'], target=dict(
                source_id='source_01',subject='Adjustable shelf',box=[570,530,710,590]))
            other['claims'] = [dict(evidence_id='shelf',text='Adjustable shelf',type='source_visible',label_box=label['target']['box'])]
            planned = deepcopy(function)
            placed = planned['image_direction']
            placed.update(product_sources=['source_00','source_01'], reference_uses=[
                dict(source_id='source_01',use='state_independent',subject='Hinge',box=[50,50,350,350])])
            placed['presentation']['detail_panel'] = dict(source_id='source_01',use='standalone_photo',box=shelf)
            planned['display_copy']['labels'].append(label)
            for duplicate in (False, True):
                if duplicate:
                    placed['reference_uses'].append(dict(source_id='source_01',use='state_independent',subject='Shelf',box=shelf))
                current = role_row(compile_one(planned,sources))
                self.assertEqual(current['status'],'ready',current.get('error'))
                self.assertIn(label['text'],current['display_copy_contract']['labels'])
                sent = resolve_edit_references(current,sources,job=job,child='B1',measurements={})
                self.assertEqual([(r['source_id'],r.get('detail_panel')) for r in sent],
                                 [('source_00',None),('source_01',[50,50,350,350]),('source_01',shelf)])
            placed['presentation']['state'] = 'Two-door cabinet. Exclude the other single-door variant.'
            self.assertFalse(product_selection_issues(planned,sources,[dict(field_path='product.title',text='Two door cabinet')]))
            # The mounting sheet is shared. Only the separate same-child photo
            # shows this cabinet's complete wall junction.
            shared=deepcopy(sources[0])
            shared['observation'].update(shared_across_configurations=True,reference_purposes=['demonstration'])
            from core.planning_contract import role_requirements
            shared_use=role_requirements('func',shared['source_id'],[shared,other])['required_source_question']
            self.assertIn('reflected action',shared_use)
            self.assertIn('whole product from this child',shared_use)
            self.assertIn('common mechanism or demonstrated states',shared_use)
            shared['claims']=[dict(evidence_id='mount',text='Surface Mounting',type='source_visible')]
            fit=deepcopy(function)
            fit['display_copy']['labels']=[dict(text='Surface Mounting',evidence_ids=['mount'],target=dict(
                source_id='source_01',subject='Left side at the wall',box=[114,43,163,681]))]
            shot=fit['image_direction']
            shot.update(product_sources=['source_01'],reference_uses=[])
            shot['presentation'].update(scope='detail_only',detail_panel=dict(
                source_id='source_01',box=[87,39,321,685],use='selected_product'))
            result=role_row(compile_one(fit,[shared,other]))
            self.assertEqual('ready',result['status'],result.get('error'))
            self.assertEqual(['Surface Mounting'],result['display_copy_contract']['labels'])
            shot['presentation']['detail_panel']['box']=[430,39,720,685]
            self.assertNotEqual('ready',role_row(compile_one(fit,[shared,other]))['status'])
        with workspace() as (job,sources,raw):
            other=source('scene','source_01')
            Image.new('RGB',(100,100),'red').save(job/'other.png')
            other.update(source_path='other.png',source_sha256=file_sha256(job/'other.png'))
            sources.append(other)
            function=role_row(raw)
            function['image_direction'].update(product_sources=['source_01'],visual_goal='Show the visible storage details.',
                reference_uses=[dict(source_id='source_01',use='state_independent',subject='Wall',box=[0,0,50,50])])
            def answer(prompt,images,**options):
                item,=feedback_payload(prompt)['roles']
                self.assertEqual(('func','repair_contract'),(item['role'],item['work_kind']))
                self.assertEqual('Show the visible storage details.',item['draft']['image_direction']['visual_goal'])
                source_number=next(entry['attachment'] for entry in item['edit_sources'] if entry['source_id']=='source_00')
                self.assertEqual(file_sha256(job/'source.png'),file_sha256(images[source_number-1]))
                return json.dumps({'decisions':[dict(role='func',action='patch_plan',field_updates={'product_sources':['source_00'],'reference_uses':[]})]})
            with patch('core.planning_feedback.gemini_stream_generate',side_effect=answer) as calls:
                result=finish(job,sources,raw,role_selection={'func'})
            self.assertEqual(1,calls.call_count)
            brief=role_row(result)
            self.assertEqual('ready',brief['status'],brief.get('error'))
            self.assertEqual(['source_00'],brief['image_direction']['product_sources'])
            self.assertEqual('Show the visible storage details.',brief['image_direction']['visual_goal'])
            scene = draft('scene', 'source_01')
            scene['image_direction']['product_sources'] = ['source_00']
            references = resolve_edit_references(scene,sources,job=job,measurements={},child='B1')
            self.assertEqual([('edit_base','source_00')],[(r['kind'],r['source_id']) for r in references])
            scene['image_direction']['product_sources'].append('source_01')
            for use,count in [('conflicting_state',1),('state_comparison',2),('state_independent',2)]:
                scene['image_direction']['reference_uses']=[dict(source_id='source_01',use=use,subject='position of the drawer')]
                refs=resolve_edit_references(scene,sources,job=job,measurements={},child='B1')
                self.assertEqual(count,len(refs))
                if count==2:self.assertIn('position of the drawer',refs[1]['purpose'])
            from core.image_reference_context import unrepresented_scene_original
            scene['image_direction']['reference_uses'][0]['use']='conflicting_state'
            unused_main=draft('main','source_01')
            unused_main['image_direction']['product_sources']=['source_00']
            self.assertTrue(unrepresented_scene_original('scene',[scene,unused_main],other))
            another=draft('scene_02','source_01')
            self.assertFalse(unrepresented_scene_original('scene',[scene,another],other))
        with workspace() as (job,sources,raw):
            other=source('scene','source_01')
            Image.new('RGB',(100,100),'green').save(job/'room.png')
            other.update(source_path='room.png',source_sha256=file_sha256(job/'room.png'))
            sources.append(other)
            unserved=draft('scene','source_01')
            unserved['image_direction']['product_sources']=['source_00']
            inventory=[{'role':'func','source_id':'source_00'},{'role':'scene','source_id':'source_01'}]
            raw['image_briefs']=[draft(),unserved]
            def use_room(prompt,images,**kwargs):
                item,=feedback_payload(prompt)['roles']
                self.assertEqual('scene',item['role'])
                self.assertIn('reference_uses',str(item))
                return json.dumps({'decisions':[{'role':'scene','action':'patch_plan','field_updates':{
                    'product_sources':['source_01']}}]})
            with patch('core.planning_feedback.gemini_stream_generate',side_effect=use_room) as calls:
                revised=finish(job,sources,raw,inventory=inventory)
            self.assertEqual(1,calls.call_count)
            self.assertEqual('ready',role_row(revised,'func')['status'])
            self.assertEqual(['source_01'],role_row(revised,'scene')['image_direction']['product_sources'])

    def test_complete_plan_releases_each_role_without_followup(self):
        from core.io import read_json
        with workspace() as (job,sources,raw):
            from core.visual_design_kit import _initial_directions
            from core.planning_provenance import seal_initial,initial_draft
            from core.io import file_sha256
            inventory=initial_output_inventory(sources)
            from core.visual_design_kit_compiler import bind_planner_response
            from core.image_task_inputs import _misclassified_gallery_roles
            scene={**sources[0],'role':'scene','claims':[],
                   'observation':{**sources[0]['observation'],'product_features':[],'reference_purposes':['appearance']}}
            function=deepcopy(next(b for b in raw['image_briefs'] if b['role']=='func'))
            function.pop('source_id',None)
            function['image_direction']['product_sources']=[scene['source_id']]
            vacant=[{'role':'func','source_id':''}]
            bound=bind_planner_response({'image_briefs':[function]},vacant,sources=[scene])['image_briefs'][0]
            self.assertEqual(scene['source_id'],bound['source_id'])
            self.assertFalse(_misclassified_gallery_roles([bound],[scene]))
            unresolved={**function,'evidence_assessment':{'status':'unresolved','reason':'The operation cannot be seen'}}
            self.assertEqual('',bind_planner_response({'image_briefs':[unresolved]},vacant,sources=sources)['image_briefs'][0]['source_id'])
            self.assertEqual('',bind_planner_response({'image_briefs':[function]},vacant,sources=[])['image_briefs'][0]['source_id'])
            original={'family_art_direction':{'staging_palette':{'product.finish':'#999999'}},
                      'image_briefs':[{'role':'main','retained_object_ids':['frame']},{'role':'func'}]}
            prior=job/'original-briefs.json';prior.write_text(json.dumps(original),encoding='utf8')
            retained={'path':prior.name,'sha256':file_sha256(prior)}
            fix=job/'palette-only.json'
            fix.write_text(json.dumps({'family_art_direction':{**raw['family_art_direction'],'staging_palette':raw['family_art_direction']['palette_direction']}}),encoding='utf8')
            repaired=_initial_directions(fix.read_text(encoding='utf8'),{'sources':sources,'inventory':inventory},
                                          'bed_frame',job=job,briefs_receipt=retained)
            self.assertEqual(['main','func'],[b['role'] for b in repaired['image_briefs']])
            receipt=seal_initial(job,job/'combined-seal.json',fix,{},inventory,briefs_receipt=retained)
            self.assertEqual(['frame'],initial_draft(job,receipt,'main')[0]['retained_object_ids'])
            from core.planning_contract import FUNCTION_VIEW_RULE
            from core.plugin import load_plugin
            from core.required_role_policy import compiled_image_policy
            from core.visual_design_kit import visual_design_kit_prompt
            plugin=load_plugin('bed_frame')
            instructions,payload=visual_design_kit_prompt(plugin,{},compiled_image_policy(plugin),sources,
                output_inventory=initial_output_inventory(sources)).split('\n',1)
            purposes=json.loads(payload)['role_purposes']
            self.assertNotIn(FUNCTION_VIEW_RULE,instructions)
            for role,purpose in purposes.items():self.assertEqual(role=='func',FUNCTION_VIEW_RULE in purpose)
            from core.visual_design_kit_compiler import project_edit_brief
            # The supplier can put its visual choices in the child concept and per-role directions.
            from core.visual_design_kit import _initial_directions
            wire=deepcopy(raw)
            for field in ('photography_direction','typography_direction','graphic_direction'):
                wire['family_art_direction'].pop(field)
            for brief in wire['image_briefs']:
                brief.pop('source_id', None)
            raw=_initial_directions(json.dumps(wire),{'sources':sources,'inventory':initial_output_inventory(sources)},'bed_frame')
            sample=deepcopy(next(b for b in raw['image_briefs'] if b['role']=='func'))
            anchor=deepcopy(next(s for s in sources if s['source_id']==sample['source_id']))
            anchor['claims']=[{'evidence_id':str(i),'text':t,'type':{0:'excluded_comparison',3:'source_visible'}.get(i,'demonstration_label')}
                              for i,t in enumerate(('Switchable dynamic lighting','No Sunlight','Needed','EP','No watering'))]
            labels=[{'text':'No sunlight needed','target':None,'evidence_ids':['1','2']},
                    {'text':'No watering','target':None,'evidence_ids':['4']}]
            sample['display_copy']={'title':{'text':'Switchable dynamic lighting','target':None,'evidence_ids':['0']},'labels':labels}
            self.assertEqual({'title':None,'labels':labels},project_edit_brief(sample,[anchor])['display_copy'])
            sample['display_copy']={'title':{'text':'No sunlight needed','target':None,'evidence_ids':['1','2']},'labels':[labels[1]]}
            self.assertEqual(sample['display_copy'],project_edit_brief(sample,[anchor])['display_copy'])
            label={'text':'No watering needed','target':None,'evidence_ids':['bullet']}
            sample['display_copy']={'title':None,'labels':[label]}
            for text,fact,preserve in [('No watering needed','This item requires no sunlight, watering, or pruning-ever.',True),
                                       ('No watering or pruning','This item requires no sunlight, watering, or pruning-ever.',True),
                                       ('No watering needed','If sheltered, this item requires no watering.',False),
                                       ('No watering or feeding','This item requires no watering.',False)]:
                label['text']=text
                product=[{'evidence_id':'bullet','field_path':'product.bullets.0','text':fact}]
                self.assertEqual(preserve,project_edit_brief(sample,[anchor],product)['display_copy']['labels']==[label])
            with patch('core.planning_feedback.gemini_stream_generate',side_effect=AssertionError('Unexpected follow-up')):
                first=finish(job,sources,raw)
                resumed=finish(job,sources,raw,cached=first)
            self.assertEqual(first,resumed)
            self.assertEqual(['ready']*3,[row['status'] for row in first['image_briefs'] if row['role'] in {'main','scene','func'}])
            self.assertEqual(0,registered_calls(read_json(job/'attempt_budget.json'),'tool_calls'))
            from tests.image_boundary_fixture import verify_instance_projection
            from tests.test_image_branch_v1 import _Plugin
            verify_instance_projection(self,job,sources[0],role_row(first),{**first,'input_revision_id':'f'*64,
                'product_claims':[],'approved_design_references':[]},_Plugin())

    def test_one_planner_owns_evidence_without_a_second_claim_judge(self):
        from tests.reliability_fixture import verify_field_transactions
        from tests.feedback_fix_fixture import verify_joint_repair_fields
        verify_field_transactions(self)
        verify_joint_repair_fields(self)
        from tests.feedback_fix_fixture import verify_scene_quantity
        verify_scene_quantity(self)
        from tests.reliability_fixture import verify_partial_protocol,verify_scoped_identity
        verify_partial_protocol(self);verify_scoped_identity(self)
        from tests.reliability_fixture import verify_journal,verify_source_and_geometry
        verify_journal(self);verify_source_and_geometry(self)
        row=role_row(compile_one())
        self.assertEqual('ready',row['status'],row.get('error'))
        numbered=draft()
        numbered['display_copy']['labels'][0]['text']='4 interior storage compartments'
        self.assertEqual(row['display_copy_contract'],role_row(compile_one(numbered))['display_copy_contract'])
        self.assertNotIn('claim_reviews',row)
        self.assertNotIn('design_review',row)
        unresolved=draft();unresolved['evidence_assessment']['status']='unresolved'
        from core.visual_design_kit_compiler import collect_brief_issues
        from core.planning_contract import writable_fields
        questions=collect_brief_issues(unresolved,source(),current_art_direction(),[source()])
        self.assertIn('evidence_question',[i['code'] for i in questions])
        self.assertIn('product_sources',writable_fields(questions))
        with workspace() as (job,sources,raw):
            ordinary=next(b for b in raw['image_briefs'] if b['role']=='func')
            ordinary['evidence_assessment']={**unresolved['evidence_assessment'],
                'read_text':{'source_id':'source_00','box':[100,20,900,160],'rotation':0}}
            def clarify(prompt,images,**kw):
                roles=feedback_payload(prompt)['roles']
                self.assertEqual(['func'],[r['role'] for r in roles])
                self.assertTrue(images)
                return json.dumps({'decisions':[{'action':'patch_plan','role':'func','field_updates':{
                    'evidence_assessment':{'status':'supported','reason':'Original supports storage with the uncertain shelf count omitted.'},
                    'display_copy':{'title':None,'labels':[]}}}]})
            with patch('core.final_source_intents.read_requested_source_text',side_effect=[
                    'Cited source text saved for the affected role','']), \
                    patch('core.planning_feedback.gemini_stream_generate',side_effect=clarify) as calls:
                pending=finish(job,sources,raw)
                self.assertEqual('pending',role_row(pending)['status'])
                calls.assert_not_called()
                resolved=finish(job,sources,raw,cached=pending)
            self.assertEqual(1,calls.call_count);self.assertEqual('ready',role_row(resolved)['status'])
        foreign=draft();foreign['display_copy']['labels'][0]['evidence_ids']=['foreign-child-fact']
        self.assertEqual('pending',role_row(compile_one(foreign))['status'])
        # A supported local count is not a whole-product total inferred by regex.
        local=draft();local['display_copy']['labels'][0]['text']='Central section: four shelves'
        original=source();original['claims'][0]['text']='Four shelves in the central section'
        totals=[dict(type='fact_resolution',field_path='product.fact_resolutions.number_of_shelves',
            evidence_id='whole-nine',text=json.dumps(dict(status='confirmed',value=9)))]
        self.assertEqual('ready',role_row(compile_one(local,[original],product_claims=totals))['status'])
        from core.visual_design_kit_compiler import compile_visual_design_kit_response
        extra=deepcopy(original);extra['observation']['objects'].append({**extra['observation']['objects'][0],'object_id':'second'})
        too_many=draft('main');too_many['retained_object_ids'].append('second')
        count=[dict(type='fact_resolution',field_path='product.fact_resolutions.sold_unit_count',evidence_id='sold-one',text=json.dumps(dict(status='confirmed',value=1)))]
        rejected=compile_one(too_many,[extra],product_claims=count)
        self.assertIn('exceed',role_row(rejected,'main')['error'])
        local=source('main');local['observation'].update(evidence_origin='local_gallery',product_extent='unassessed',product_features=[],reference_purposes=['appearance'])
        local['observation']['objects'][0].update(object_id='product')
        pair=[{**count[0],'text':json.dumps({'status':'confirmed','value':2})}]
        main=draft('main');main['retained_object_ids']=['product']
        self.assertEqual('pending',role_row(compile_one(main,[local],product_claims=pair),'main')['status'])
        main['image_direction']['presentation']['visible_instances']=[{'location':'left plant','depicts':'independent_product'},{'location':'right plant','depicts':'independent_product'}]
        self.assertEqual('ready',role_row(compile_one(main,[local],product_claims=pair),'main')['status'])
        scene=deepcopy(main);scene['role']='scene'
        shown=scene['image_direction']['presentation']['visible_instances']
        shown.append({'location':'Middle plant on the walkway','depicts':'independent_product'})
        from core.visual_design_kit_compiler import collect_brief_issues
        from core.planning_contract import writable_fields
        issues=collect_brief_issues(scene,local,current_art_direction(),[local],product_claims=pair)
        self.assertIn('visible_instances',writable_fields(issues))
        shown.pop();self.assertEqual('ready',role_row(compile_one(scene,[local],product_claims=pair),'scene')['status'])
        instances=main['image_direction']['presentation']['visible_instances']
        instances[1]={'location':'detail inset at right','depicts':'detail_of_product'}
        self.assertEqual('pending',role_row(compile_one(main,[local],product_claims=pair),'main')['status'])
        instances[1]={'location':' LEFT PLANT ','depicts':'independent_product'}
        self.assertEqual('pending',role_row(compile_one(main,[local],product_claims=pair),'main')['status'])
        local['observation']['variant_identity']={'status':'contradiction'}
        self.assertEqual('pending',role_row(compile_one(main,[local],product_claims=pair),'main')['status'])


    def test_plan_revision_does_not_rejudge_ready_siblings(self):
        from core.planning_provenance import effective_decision
        from core.planning_contract import FIELD_PATHS
        before={'image_direction':{'product_sources':['studio'],'visual_goal':'Display the bare frame.',
                'placement':'Close studio framing.','supporting_view':'Light the exposed slats.'}}
        edits={'product_sources':['porch'],'visual_goal':'Place the closed carton beside the door.'}
        fields={k:{'path':FIELD_PATHS[k],'schema':{}} for k in (*edits,'placement')}
        saved={'role':'scene','draft':before,'writable_fields':list(fields),'field_specs':fields}
        def revise(changes):
            return effective_decision(saved,{'action':'patch_plan','field_updates':changes},{})['image_direction']
        self.assertEqual(edits,revise(edits))
        self.assertEqual('New framing.',revise({**edits,'placement':'New framing.'})['placement'])
        self.assertEqual(before['image_direction']['supporting_view'],revise({'visual_goal':'Change the lighting.'})['supporting_view'])
        from core.planning_identity import design_context,scoped_design_context,work_design_context
        from core.planning_contract import planner_guidance
        from core.plugin import load_plugin
        from core.required_role_policy import compiled_image_policy
        policy=compiled_image_policy(load_plugin('medicine_cabinet'))
        original=design_context(policy,{})
        with patch('core.planning_contract.GRAPHIC_COMPOSITION','Independent test phrasing.'):
            current=design_context(policy,{})
            self.assertIn('Independent test phrasing.', ' '.join(planner_guidance('medicine_cabinet',['func'],'white_background')))
        issued=deepcopy(original)
        issued['policy'].setdefault('role_visual_direction',{})
        issued['policy']['role_visual_direction']=deepcopy(issued['policy']['role_visual_direction'] or {})
        issued['policy']['role_visual_direction']['func']=[
            "Choose a new reading order and relative placement for the buyer's question. Move and scale each intact "
            "photograph without changing its visible compartments, part count, action or endpoints. Reserve open space for its text. "
            "Use one child-wide typography and graphic ink system."]
        self.assertEqual(original,current)
        self.assertEqual(scoped_design_context(issued,['func']),scoped_design_context(current,['func']))
        self.assertEqual(issued,work_design_context(current,issued,'func'))
        policy['role_visual_direction']={'func':['Preserve the operating switch.']}
        changed=design_context(policy,{})
        self.assertNotEqual(scoped_design_context(changed,['func']),scoped_design_context(original,['func']))
        self.assertEqual(scoped_design_context(changed,['size']),scoped_design_context(original,['size']))

        from tests.role_restore_fixture import verify_pending_role_restore
        verify_pending_role_restore(self)
        from tests.audit_planning_fixture import verify_brand_and_context_replan
        verify_brand_and_context_replan(self)
        with workspace() as (job,sources,raw):
            initial=finish(job,sources,raw)
            with patch('core.planning_feedback.gemini_stream_generate', side_effect=AssertionError('Other roles must not dispatch')):
                current=finish(job,sources,raw,cached=initial,role_selection={'main'},
                    preserved_briefs={b['role']:b for b in initial['image_briefs'] if b['role']!='main'})
            self.assertEqual(initial['image_briefs'],current['image_briefs'])
    def test_planning_accepts_classified_siblings_without_a_main_anchor(self):
        from tests.test_image_branch_v1 import classified_workspace, _Plugin, _planner_payload
        from tests.current_image_contract_fixture import planner_wire
        from core.visual_design_kit import build_visual_design_kits
        from core.production import _stage_has_usable_output
        from core.final_source_intents import build_final_source_intents
        with classified_workspace(no_appearance=True) as (job,intents):
            self.assertEqual(['review_required','review_required','func','size'],[r['role'] for r in intents])
            classified=build_final_source_intents(job_dir=job,plugin=_Plugin())
            self.assertTrue(_stage_has_usable_output('classify',classified))
            raw=_planner_payload(intents)
            def plan(prompt,images,**kwargs):
                self.assertEqual(['source_02.png','source_03.png'],[p.name for p in images[:-1]])
                self.assertEqual('planning_gallery',images[-1].parent.name)
                value=json.dumps(planner_wire(raw))
                observer=kwargs['attempt_observer']
                observer({'event':'request_count','physical_request_count':1})
                observer({'status':'success','provider':'fixture','model':'fixture','response_text':value})
                return value
            with patch('core.visual_design_kit.gemini_stream_generate',side_effect=plan) as model:
                result=build_visual_design_kits(job_dir=job,plugin=_Plugin(),workers=1)
            self.assertEqual(1,model.call_count)
            rows=result['tasks'][0]['image_briefs']
            self.assertEqual({'main':'pending','scene':'pending','func':'ready','size':'ready'},
                             {row['role']:row['status'] for row in rows})
        from core.planning_journal import PlanningJournal
        from core.planning_provenance import seal_initial
        from core.visual_design_kit import _finish_image_briefs
        from core.visual_design_kit_compiler import plan_key
        with workspace() as (job,sources,raw):
            main=sources[0]
            size={**deepcopy(main),'source_id':'source_01','source_index':1,'role':'size'}
            size['observation']['reference_purposes']=['measurement']
            current=[main,size]
            old=[main,{**size,'observation':{**size['observation'],'status':'unresolved'}}]
            invalid_size={'role':'size','source_id':'source_01',
                          'evidence_assessment':{'status':'unresolved','reason':'No usable source measurement yet'}}
            current_drafts=[*raw['image_briefs'],invalid_size]
            old_drafts=[{k:v for k,v in row.items() if k!='source_id'} for row in current_drafts]
            raw_path=job/'initial-response.json'
            raw_path.write_text(json.dumps({**raw,'image_briefs':old_drafts}),encoding='utf-8')
            anchors={'main':'source_00','scene':'source_00','size':'source_01','func':'source_00'}
            inventory=[dict(role=role,source_id=sid) for role,sid in anchors.items()]
            basis={'art':raw['family_art_direction'],'sources':old,'claims':[],
                   'design_references':[],'main_policy':'','design_context':{}}
            origin=seal_initial(job,job/'initial-seal.json',raw_path,basis,
                                [{**row,'source_id':''} if row['role']=='main' else row for row in inventory])
            journal=PlanningJournal(job/'attempt_budget.json',child='B1',scope_key='fixture')
            journal.save_roles({
                'main':{'phase':'ready','draft':current_drafts[0],'protocol_failures':{},
                        'origin':{**origin,'content_id':plan_key(current_drafts[0],basis['art'],current)}},
                'size':{'phase':'blocked_evidence','draft':invalid_size,'protocol_failures':{},
                        'blocked_work':'earlier-incomplete-source'},
            },[])
            observed={}
            def defer(prompt,images,**kwargs):
                roles = feedback_payload(prompt)['roles']
                for row in roles:
                    from core.planning_contract import FUNCTION_VIEW_RULE
                    self.assertNotIn(FUNCTION_VIEW_RULE,prompt.split('\n',1)[0])
                    self.assertEqual(row['role'].split('_')[0]=='func',FUNCTION_VIEW_RULE in row['slot_requirements']['purpose'])
                    observed[row['role']]=(row['work_kind'],row['slot_requirements']['coverage_anchor'])
                return json.dumps({'decisions':[{'role':row['role'],'action':'blocked','issue_type':'unsupported_goal',
                    'source_ids':[row['slot_requirements']['coverage_anchor']],'reason':'Fixture defers the new draft'} for row in roles]})
            preview=compile_visual_design_kit_response({**raw,'image_briefs':current_drafts},
                source_manifest=current,output_inventory=inventory,category_id='bed_frame')
            with patch('core.planning_feedback.gemini_stream_generate',side_effect=defer):
                kit=_finish_image_briefs({**raw,'image_briefs':current_drafts},source_manifest=current,
                    category_id='bed_frame',output_inventory=inventory,job=job,child='B1',trace_dir=job/'repair',
                    deadline_monotonic=time.monotonic()+30,journal=journal,initial_origin=origin,
                    role_selection={'main','size'},preserved_briefs={r['role']:r for r in preview['image_briefs'] if r['role'] in {'scene','func'}})
            self.assertEqual({'main':('create_draft','source_00'),'size':('create_draft','source_01')},observed)
            self.assertEqual(['pending','pending'],[role_row(kit,role)['status'] for role in ('main','size')])


def feedback_payload(prompt):
    return json.loads(prompt.split('\n',1)[1])


def accept_response(prompt,images,**kwargs):
    return json.dumps({'decisions':[dict(role=row['role'],action='accept',reason='Original source supports the current plan') for row in feedback_payload(prompt)['roles']]})


@contextmanager
def workspace():
    from PIL import Image
    from core.io import file_sha256
    with tempfile.TemporaryDirectory() as tmp:
        job=Path(tmp);Image.new('RGB',(100,100),'blue').save(job/'source.png')
        item=source();item['source_sha256']=file_sha256(job/'source.png');item['claims'][0]['source_sha256']=item['source_sha256']
        raw=dict(family_art_direction=current_art_direction(),image_briefs=[draft('main'),draft('scene'),draft()])
        yield job,[item],raw


def finish(job,sources,raw,**kwargs):
    from core.visual_design_kit import _finish_image_briefs
    from core.planning_journal import PlanningJournal
    from core.planning_provenance import seal_initial
    from core.visual_design_kit_compiler import brief_draft
    inventory = kwargs.pop('inventory', None) or initial_output_inventory(sources)
    original=deepcopy(raw);wire=deepcopy(raw)
    for row in wire['image_briefs']:row.pop('source_id',None)
    origin=kwargs.pop('initial_origin',None)
    if not origin:
        raw_path=job/'initial.txt';raw_path.write_text(json.dumps(wire),encoding='utf-8')
        origin=seal_initial(job,job/'initial.json',raw_path,{'art':raw['family_art_direction'],'sources':sources,'claims':[],
            'design_references':[],'main_policy':''},inventory)
    cached=kwargs.pop('cached',None)
    if cached:original={'family_art_direction':cached['family_art_direction'],'image_briefs':[brief_draft(r) for r in cached['image_briefs']]}
    return _finish_image_briefs(original,source_manifest=sources,category_id='bed_frame',output_inventory=inventory,
        job=job,child='B1',trace_dir=job/'trace',deadline_monotonic=time.monotonic()+60,
        journal=PlanningJournal(job/'attempt_budget.json',child='B1',scope_key='test'),initial_origin=origin,**kwargs)
