"""Offline regressions for actual production failures; original jobs are never inputs."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.io import read_json, write_json, file_sha256


def verify_order_scope_and_standalone_workbook(test):
    from tests.continuity_flow_fixture import fresh_family
    from core.run_scope import ensure_run_scope
    from core import template_engine as template,copy_polish as copy
    from core.product_family import family_variation_issues
    for standalone in (False,True):
        with test.subTest(standalone=standalone),fresh_family(count=1 if standalone else 10) as (job,plugin,family):
            from core.source_fetch.apify import raw_source_directory
            from core.template_field_values import sourced_template_attributes
            raw=raw_source_directory(job,family['family']['marketplace'])/'B000000001.json'
            packet=read_json(raw)
            packet['productDetails'].update({'Assembly Required':'No','Door Style':'Slab','Part Number':'Fixture-1'})
            write_json(raw,packet);family['source']['raw_sha256']['B000000001']=file_sha256(raw)
            write_json(job/'source/product_family_v3.json',family)
            mapped=sourced_template_attributes(job,family,family['family']['children'][0])
            test.assertEqual('No',mapped['assembly_required']);test.assertEqual('Slab',mapped['door_style'])
            test.assertEqual('Fixture-1',mapped['part_number'])
            if standalone:
                family['family'].update(variation_dimensions=[],variation_theme='')
                family['family']['children'][0]['variation_values']={}
                write_json(job/'source/product_family_v3.json',family)
            scope=ensure_run_scope(job_dir=job,production=True,child_ids=('B000000001',))
            selected=scope['selected_children']
            test.assertEqual(['B000000001'],selected)
            test.assertEqual(selected,[c['asin'] for c in template._template_scope_children(job,family,mode='submit_ready')])
            if standalone:test.assertEqual([],family_variation_issues(family['family']))
            env={'DEEPSEEK_API_KEY':'synthetic','COPY_AI_MODEL':'fixture','COPY_AI_BASE_URL':'https://fixture.invalid/v1'}
            def rewrite(**kwargs):
                return {'title':'White Wall Mounted Cabinet','bullets':['Wall mounted bathroom storage'],
                    'description':'A wall mounted white cabinet with an adjustable shelf.',
                    'item_highlights':[],
                    'provider':'https://fixture.invalid/v1','model':'fixture','request_fingerprint':kwargs['expected_request_fingerprint']}
            with patch.object(copy,'load_template_env',return_value=env),patch.object(template,'load_template_env',return_value=env), \
                 patch.object(copy,'_rewrite_group',side_effect=rewrite) as writer:
                copied=copy.run_copy_polish(job_dir=job,plugin=plugin)
                test.assertFalse(copied['failures']);test.assertEqual(1 if standalone else 2,writer.call_count)
                test.assertTrue(copy.copy_artifact_current(job_dir=job,plugin=plugin))
                plan=template.build_template_plan(job_dir=job,plugin=plugin,template_mode='draft',write_excel=True)
                if standalone:
                    from argparse import Namespace
                    from contextlib import redirect_stdout
                    from io import StringIO
                    from scripts.factory import cmd_validate_template
                    from core.template_contract import template_plan_current
                    snapshot=lambda:{p.relative_to(job):file_sha256(p) for p in job.rglob('*') if p.is_file()}
                    before=snapshot()
                    args=Namespace(job=str(job),plan='',category=plugin.category_id,template_mode='draft',config='',rebuild=True)
                    output=StringIO()
                    with redirect_stdout(output):cmd_validate_template(args)
                    test.assertEqual('plan_only',json.loads(output.getvalue())['validation_scope'])
                    test.assertEqual(before,snapshot())
                    with patch('core.template_contract.load_template_env',return_value=env):
                        test.assertTrue(template_plan_current(job_dir=job,plugin=plugin,mode='draft',write_excel=True))
                    package=read_json(job/'template/listing_data.json')
                    test.assertFalse(package['audit'] and any(e['severity']=='error' for e in package['audit']),package['audit'])
                    from core import listing_data
                    test.assertIn('parent',{r['field'] for r in listing_data.validate({**package,'variation_theme':'COLOR'},require_main_image=False)})
            test.assertEqual(1 if standalone else 2,len(plan['rows']))
            test.assertTrue(Path(plan['output_path']).is_file())
            child_rows=[r for r in plan['rows'] if r['row_type']=='Child']
            test.assertEqual(['B000000001'],[r['source_asin'] for r in child_rows])
            test.assertEqual('No',child_rows[0]['field_values'][template.FIELD_ALIASES['assembly_required'][0]])
            if standalone:
                values=child_rows[0]['field_values']
                test.assertFalse(values.get(template.FIELD_ALIASES['parentage'][0]))
                test.assertFalse(values.get(template.FIELD_ALIASES['parent_sku'][0]))
                test.assertNotIn('__parent__',read_json(job/'reports/copy_v1.json')['rows'])
            else:
                broken=deepcopy(family);broken['family']['children']=broken['family']['children'][1:]
                with test.assertRaisesRegex(template.TemplateEngineError,'Authorized order children'):
                    template._template_scope_children(job,broken,mode='submit_ready')


def verify_heartbeat_progress_deadline(test):
    from tests.offline_guard import mock_transport_loop
    from core.vision_gemini_client import _read_vision_body
    class Heartbeats:
        headers={'content-type':'text/event-stream'}
        async def aiter_bytes(self):
            for _ in range(20):
                yield b'data: {"candidates":[]}\n\n'
                await asyncio.sleep(.01)
    audit={}
    with mock_transport_loop(), test.assertRaises(TimeoutError):
        asyncio.run(_read_vision_body(Heartbeats(), audit, progress_timeout=.03))
    test.assertGreater(audit['empty_stream_events'],0)
    test.assertFalse(audit['semantic_progress']);test.assertGreater(audit['response_bytes'],0)


def verify_local_failure_waits_for_change(test):
    from datetime import datetime,timezone
    from types import SimpleNamespace
    import time
    from core.production_batch import _settle
    with TemporaryDirectory() as tmp:
        job=Path(tmp);now=time.time();settled=[]
        write_json(job/'reports/production_summary_v3.json',{'snapshot_at':datetime.now(timezone.utc).isoformat(),
            'workflow_status':'partial_success','error':'Current template evidence missing'})
        write_json(job/'job_state.json',{'tasks':{
            'old':{'status':'retryable','owner_stage':'generate','updated_at':'2020-01-01T00:00:00+00:00','error':'OLD admission error'},
            'new':{'status':'blocked','owner_stage':'template','updated_at':datetime.now(timezone.utc).isoformat(),'error':'Current template evidence missing'}}})
        ledger=SimpleNamespace(settings=lambda:{'policy':{'max_attempts':3}},revision_intents=lambda key,**kw:[],
                               complete=lambda row,**kw:settled.append(kw))
        row={'id':'fixture-order','path':str(job),'started':now,'spec':'{}','resume_stages':None,'attempt':1,'automatic_retries':0,'lease':'fixture'}
        with patch('core.production_batch.review_revision',return_value='fixture'):
            _settle(ledger,row)
        test.assertEqual('exception',settled[0]['state'])
        test.assertIn('Current template evidence missing',settled[0]['reason'])
        test.assertNotIn('OLD admission error',settled[0]['reason'])
        test.assertIn('Historical unresolved tasks retained: 1',settled[0]['reason'])
    from core.status import exception_recovery,automatic_retry_allowed
    from core.batch_ledger import AdmissionDenied
    for reason in ('configuration_failure','execution_source_changed','receipt_invalid','admission_denied'):
        error=AdmissionDenied('Synthetic local prerequisite',reason)
        status,recovery=exception_recovery(error,'generate')
        test.assertFalse(automatic_retry_allowed({'status':status,**recovery}))
        test.assertEqual('not_sent',recovery['request_outcome'])
    test.assertTrue(automatic_retry_allowed({'status':'retryable','reason_code':'provider_cooldown','request_outcome':'rejected'}))
    test.assertFalse(automatic_retry_allowed({'status':'retryable','request_outcome':'unknown'}))
