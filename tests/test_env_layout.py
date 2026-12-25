from __future__ import annotations

import unittest

from core import env_layout


def _spawn_image_admission(receipts, queue):
    """Actual Windows child, frozen env, image transport and original admission."""
    import io, os
    from unittest.mock import patch
    from PIL import Image
    from core.io import read_json
    from core.image_response import submit_response
    from core.image_provider_transport import _generate_with_openai_images_edit
    buffer=io.BytesIO();Image.new('RGB',(16,16),'white').save(buffer,format='PNG')
    for mutate,path in enumerate(receipts):
        record=read_json(path)
        audit={**record['request_audit'],'attempt_id':path.stem,'receipt_path':str(path)}
        if mutate:os.environ['AUDIT_NONEMPTY']='changed'
        with patch('urllib.request.urlopen',side_effect=RuntimeError('Synthetic transport boundary')) as network:
            try:
                _generate_with_openai_images_edit(provider_name='spawn_fixture', image_inputs=[buffer.getvalue()],
                    prompt='Synthetic image edit',request_audit=audit,request_observer=lambda value:submit_response(path,value))
            except Exception as exc:
                queue.put({'calls':network.call_count,'reason':getattr(exc,'reason_code',''),
                           'admission':bool(audit.get('admission_id')),'error':f'{type(exc).__name__}: {exc}'})


def _verify_spawn_admission(test):
    import os, json, multiprocessing, tempfile
    from pathlib import Path
    from unittest.mock import patch
    from core.paths import FACTORY_ROOT
    from core.batch_ledger import BatchLedger
    from core.production_batch import production_revision
    from core.image_response import begin_response
    from core.io import frozen_execution_environment
    test.assertTrue((FACTORY_ROOT/'sitecustomize.py').is_file(), 'Disposable source required')
    path=FACTORY_ROOT/'runtime/production.sqlite'
    test.assertFalse(path.exists(),'Never replace a production ledger')
    ledger=BatchLedger(path)
    with tempfile.TemporaryDirectory() as tmp:
        job=Path(tmp);config=job/'test.env';config.write_text('AUDIT_EMPTY=\nAUDIT_NONEMPTY=original\nCXK_FIXED_API_KEY=synthetic\n')
        registry={'providers':[{'name':'spawn_fixture','family':'image_generation','scope':'image_generation',
            'api_type':'openai_images_edit','base_url':'https://fixture.invalid/v1','key_env':'CXK_FIXED_API_KEY',
            'model':'gpt-image-2','allowed_roles':['main','scene','func','size'],'prompt_max_chars':30000,
            'capabilities':['image_edit','reference_image','square_output'],
            'protocol_profile':{'request_size':'1024x1024','output_contract':'square'}}]}
        ledger.create(policy={},source_revision=production_revision())
        row=ledger.enqueue({'seller_id':'fixture','seed_asin':'B000000001','category':'artificial_tree'},job)
        ledger.initialized(row['id']);row=ledger.claim(ttl=60)
        try:
            with patch.dict(os.environ,FACTORY_BATCH_DB=str(path),FACTORY_BATCH_JOB=row['id'],
                            FACTORY_BATCH_LEASE=row['lease'],AMAZON_FACTORY_API_REGISTRY=json.dumps(registry)):
                with frozen_execution_environment(config):
                    receipts=[]
                    for mutate in (False,True):
                        binding=('b' if mutate else 'a')*64
                        receipt=begin_response(job/'reports/image_responses'/binding,provider='spawn_fixture',
                            audit={'response_binding':binding,'logical_task_id':'generate:B000000001:'+str(mutate)})
                        receipts.append(receipt)
                    context=multiprocessing.get_context('spawn');queue=context.Queue()
                    child=context.Process(target=_spawn_image_admission,args=(receipts,queue))
                    child.start();child.join(15)
                    if child.is_alive():child.terminate();child.join();test.fail('Admission child stalled')
                    test.assertEqual(0,child.exitcode)
                    for mutate in (False,True):
                        result=queue.get(timeout=2)
                        test.assertEqual(0 if mutate else 1,result['calls'],result)
                        test.assertEqual('configuration_failure' if mutate else '',result['reason'],result)
                        test.assertEqual(not mutate,result['admission'],result)
                    queue.close();queue.join_thread()
                test.assertEqual(1,ledger.cost()['admitted_requests'])
        finally:
            path.unlink(missing_ok=True)


class EnvLayoutTests(unittest.TestCase):
    def test_normalize_env_removes_obsolete_provider_route_keys_and_preserves_values(self) -> None:
        raw = "\n".join(
            [
                "VISION_GEMINI_ENDPOINTS=https://old.example|key|model",
                "HOLDAI_API_KEY=secret-holdai",
                "YUNWU_API_KEY=secret-yunwu",
                "CCAPI_API_KEY=secret-ccapi",
                "GEMINI_API_KEY=secret-gemini",
                "NAMAX_API_KEY=secret-namax",
                "ZIVV_API_KEY=fixture-zivv",
                "MODEL_PULS_API_KEY=retired-model-puls",
                "NEWTOKEN_API_KEY=retired-newtoken",
                "R2_BUCKET=my-bucket",
                "IMAGE_PUBLISH_STORAGE=oci_par",
                "OCI_PAR_UPLOAD_URL=https://fixture.invalid/secret",
                "AMAZON_FACTORY_PYTHON=stale",
                "UNKNOWN_KEEP=value",
                "VIP123_API_KEY=retired",
                "AMAZON_FACTORY_STRICT_OCR=0",
            ]
        )

        normalized = env_layout.normalize_env_text(raw)
        self.assertNotIn("AMAZON_FACTORY_PYTHON", normalized)

        self.assertIn("HOLDAI_API_KEY=secret-holdai", normalized)
        self.assertIn("YUNWU_API_KEY=secret-yunwu", normalized)
        self.assertIn("NAMAX_API_KEY=secret-namax", normalized)
        self.assertIn("CCAPI_API_KEY=secret-ccapi", normalized)
        self.assertIn("ZIVV_API_KEY=fixture-zivv", normalized)
        self.assertIn("R2_BUCKET=my-bucket", normalized)
        self.assertIn("IMAGE_PUBLISH_STORAGE=oci_par", normalized)
        self.assertIn("OCI_PAR_UPLOAD_URL=https://fixture.invalid/secret", normalized)
        self.assertIn("UNKNOWN_KEEP=value", normalized)
        self.assertNotIn("GEMINI_API_KEY", normalized)
        self.assertNotIn("VISION_GEMINI_ENDPOINTS", normalized)
        self.assertNotIn("VIP123_API_KEY", normalized)
        self.assertNotIn("MODEL_PULS_API_KEY", normalized)
        self.assertNotIn("NEWTOKEN_API_KEY", normalized)
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from core.io import load_env
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'TEST_KEY': 'before'}, clear=True):
            path = Path(tmp) / 'fixture.env'
            path.write_text('NEW_KEY=synthetic-one\nTEST_KEY=synthetic-two\nTEST_KEY=synthetic-three\n')
            with self.assertRaises(ValueError) as caught:
                load_env(path, override=True)
            self.assertNotIn('synthetic', str(caught.exception))
            self.assertIn('lines 2, 3', str(caught.exception))
            self.assertEqual({'TEST_KEY': 'before'}, dict(os.environ))
            self.assertEqual({'NEW_KEY': 'synthetic-one'}, load_env(path, only_keys={'NEW_KEY'}))
            path.write_text('TEST_KEY=same\nTEST_KEY=same\n')
            load_env(path)
            self.assertEqual('before', os.environ['TEST_KEY'])
            load_env(path, override=True)
            self.assertEqual('same', os.environ['TEST_KEY'])
            path.write_text('invalid name=synthetic-secret\n')
            with self.assertRaisesRegex(ValueError, 'line 1') as caught:load_env(path)
            self.assertNotIn('synthetic-secret',str(caught.exception))

        # normalize env groups model keys by scope
        _verify_spawn_admission(self)
        from tests.audit_remediation_fixture import verify_local_failure_waits_for_change, verify_heartbeat_progress_deadline
        verify_local_failure_waits_for_change(self)
        verify_heartbeat_progress_deadline(self)
        from tests.continuity_contract_fixture import verify_test_isolation, verify_configuration_identity
        verify_test_isolation(self); verify_configuration_identity(self)
        raw = "\n".join(
            [
                "CAVOTI_API_KEY=secret-cavoti",
                "HOLDAI_API_KEY=secret-holdai",
                "YUNWU_API_KEY=secret-yunwu",
                "NAMAX_API_KEY=secret-namax",
                "CCAPI_API_KEY=secret-ccapi",
                "ZIVV_API_KEY=fixture-zivv",
            ]
        )

        normalized = env_layout.normalize_env_text(raw)

        self.assertLess(normalized.index("# Vision models"), normalized.index("HOLDAI_API_KEY"))
        self.assertLess(normalized.index("# Vision models"), normalized.index("YUNWU_API_KEY"))
        self.assertLess(normalized.index("# Vision models"), normalized.index("NAMAX_API_KEY"))
        self.assertLess(normalized.index("# Vision models"), normalized.index("CCAPI_API_KEY"))
        self.assertLess(normalized.index("# Vision models"), normalized.index("ZIVV_API_KEY"))
        self.assertLess(normalized.index("# Image generation"), normalized.index("CAVOTI_API_KEY"))




if __name__ == "__main__":
    unittest.main()
