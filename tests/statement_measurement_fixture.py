"""Explicit text-only size declarations; no real model, original job, or quality claim."""
from contextlib import ExitStack,redirect_stdout
import json
from unittest.mock import patch
from io import StringIO


def verify_statement_measurements(test,*,annotation_mode='text_only'):
    from core.measurement_sources import configure_statement_measurements,measurement_authority
    from tests.test_image_branch_v1 import classified_workspace,_Plugin,_family,gallery_ocr
    from core import visual_design_kit as kits
    from core.final_source_intents import build_final_source_intents,read_final_source_intents
    from core.io import write_json,file_sha256
    with classified_workspace() as (job,_),ExitStack() as stack:
        family=_family();child=family['family']['children'][0];asin=child['asin']
        child['specs']['item_depth']='8 in'
        raw={'asin':asin,'title':child['title'],'productDetails':{'Item Depth':'8 inches','Color':'White','Material':'Painted engineered wood'}}
        raw_path=job/'source/apify_raw/US'/f'{asin}.json';write_json(raw_path,raw)
        family.update(category_id='bathroom_cabinet',source={'raw_dir':f'jobs/{job.name}/source/apify_raw/US','raw_sha256':{asin:file_sha256(raw_path)}})
        write_json(job/'job.json',{'protocol_version':'6.0','category_id':'bathroom_cabinet','product_type':'BATHROOM_CABINET',
            'seed_asin':asin,'brand':'Fixture','sku_prefix':'FIX','marketplace':'US','created_at':'fixture',
            'image_root':str(job/'images'),'r2_prefix':'fixture','design_inputs':{'brand_brief':{},'references':[]}})
        for module in ('core.product_family','core.final_source_intents','core.visual_design_kit','core.image_tasks'):
            stack.enter_context(patch(module+'.read_product_family',return_value=family))
        def ocr(path,**kwargs):
            return gallery_ocr(2 if path.stem.endswith('_02') else 0)
        with patch('core.final_source_intents.ocr_evidence_for_image',side_effect=ocr):
            test.assertFalse(build_final_source_intents(job_dir=job,plugin=_Plugin())['failures'])
        intents=read_final_source_intents(job,plugin=_Plugin())
        test.assertTrue(all(not row['measurements'] for row in intents))
        request={'child':asin,'role':'size','action':'authorize','source_id':'source_00','fields':['item_depth']}
        if annotation_mode=='declared_diagram':request.update(annotation_mode=annotation_mode,labels={'item_depth':'8"'})
        def files():return {p.relative_to(job).as_posix():file_sha256(p) for p in job.rglob('*') if p.is_file()}
        before=files();preview=configure_statement_measurements(job,_Plugin(),request)
        test.assertEqual('preview',preview['status']);test.assertEqual(before,files())
        from scripts.factory import build_parser,cmd_measurement_source
        input_path=job/'measurement-request.json';write_json(input_path,request)
        args=build_parser().parse_args(['configure-measurement-source','--job',str(job),'--input',str(input_path)])
        test.assertFalse(args.apply)
        cli_before=files()
        with redirect_stdout(StringIO()) as output:test.assertEqual(0,cmd_measurement_source(args))
        test.assertEqual(preview['proposal_sha256'],json.loads(output.getvalue())['proposal_sha256']);test.assertEqual(cli_before,files())
        original_raw=raw_path.read_bytes();original_sha=family['source']['raw_sha256'][asin]
        try:
            for invalid in ({**raw,'asin':'B999999999'},
                            {**raw,'productDetails':{'Package Depth':'8 inches'}},
                            {**raw,'productDetails':{},'title':child['title']+' Depth 8 inches'},
                            {**raw,'productDetails':{'Item Depth':'approximately 8 inches'}}):
                write_json(raw_path,invalid);family['source']['raw_sha256'][asin]=file_sha256(raw_path)
                with test.assertRaises(ValueError):configure_statement_measurements(job,_Plugin(),request)
        finally:raw_path.write_bytes(original_raw);family['source']['raw_sha256'][asin]=original_sha
        for bad in ({**request,'fields':['size']},{**request,'child':'B999999999'},{**request,'role':'main'}):
            with test.assertRaises(ValueError):configure_statement_measurements(job,_Plugin(),bad)
        with test.assertRaises(ValueError):configure_statement_measurements(job,_Plugin(),request,apply=True,
            proposal_sha256='0'*64,decision_id='spec-1',reason='Explicit text-only specification')
        applied=configure_statement_measurements(job,_Plugin(),request,apply=True,
            proposal_sha256=preview['proposal_sha256'],decision_id='spec-1',reason='Explicit text-only specification')
        recorded=files()
        configure_statement_measurements(job,_Plugin(),request,apply=True,
            proposal_sha256=preview['proposal_sha256'],decision_id='spec-1',reason='Explicit text-only specification')
        test.assertEqual(recorded,files())
        claims=kits.compact_product_claims(child,job=job,category_id='bathroom_cabinet')
        selected=[s for c in claims for s in c.get('measurement_statements',[]) if s['role']=='size']
        test.assertEqual(1,len(selected));statement=selected[0];test.assertTrue(statement['id'].startswith('statement:'))
        source=next(row for row in kits._source_manifest(intents) if int(row['source_index'])==0)
        auth=measurement_authority('size',source,claims)
        test.assertEqual('product_statement',auth['mode'])
        test.assertEqual(statement,auth['measurement_groups'][0]['statement_evidence'])
        with test.assertRaises(ValueError):measurement_authority('size_02',source,claims)
        revoke={'child':asin,'role':'size','action':'revoke'}
        preview=configure_statement_measurements(job,_Plugin(),revoke)
        configure_statement_measurements(job,_Plugin(),revoke,apply=True,
            proposal_sha256=preview['proposal_sha256'],decision_id='spec-revoke',reason='Withdraw permission')
        with test.assertRaises(ValueError):
            measurement_authority('size',source,kits.compact_product_claims(child,job=job,category_id='bathroom_cabinet'))
