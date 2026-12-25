import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.io import file_sha256, read_json, write_json


class ImageHandoffTests(unittest.TestCase):
    def test_provider_errors_are_not_recoverable_image_bodies(self):
        from core import image_provider_transport as transport
        from core.batch_console import _receipts
        from core.image_provider_common import ProviderTransportError
        from core.image_response import begin_response, save_transport_response, submit_response

        with TemporaryDirectory() as tmp:
            job = Path(tmp)
            directory = job / 'reports/image_responses' / ('a' * 64)
            for code, status, action in (
                ('funding_temporarily_unavailable', 503, 'check_funding_after_cooldown'),
                ('funding_outcome_unknown', 503, 'reconcile_original_payment'),
                ('unknown_external_error', 200, None),
            ):
                audit = {'response_binding': directory.name, 'logical_task_id': 'generate:B1:size'}
                receipt = begin_response(directory, provider='fixture', audit=audit)
                submit_response(receipt, audit)
                failure = json.dumps({'error': {'code': code, 'message': 'error (request id: vendor-001)'}})
                with self.assertRaises(ProviderTransportError) as caught:
                    transport._raise_image_rejection('fixture', failure, status, request_audit=audit)
                self.assertTrue(caught.exception.ambiguous)
                save_transport_response(receipt, 'headers', b'', audit)
                self.assertFalse(receipt.with_suffix('.http').exists())
                row = next(r for r in _receipts(job) if r['request_id'] == receipt.stem)
                self.assertEqual('vendor-001', row['provider_request_id'])
                self.assertEqual(code, row['provider_error']['code'])
                self.assertEqual(action, row['provider_error'].get('next_action'))
                receipt.unlink()

    def test_submitted_image_cannot_be_reclassified_by_a_note(self):
        from core.image_response import begin_response, image_receipt_status, resolve_response, submit_response

        with TemporaryDirectory() as tmp:
            job = Path(tmp)
            directory = job / 'reports/image_responses' / ('b' * 64)
            audit = {'response_binding': directory.name, 'logical_task_id': 'generate:B1:size'}
            receipt = begin_response(directory, provider='fixture', audit=audit)
            submit_response(receipt, audit)
            before = file_sha256(receipt)
            with self.assertRaisesRegex(ValueError, 'submitted request'):
                resolve_response(job, str(receipt), action='confirmed_not_generated', reason='A bare note')
            self.assertEqual(before, file_sha256(receipt))
            write_json(receipt, {**read_json(receipt), 'status': 'known_failure',
                                 'resolution': {'action': 'confirmed_not_generated'}})
            self.assertEqual('submitted', image_receipt_status(read_json(receipt)))
            decision = resolve_response(job, str(receipt), action='approve_one_resend', reason='Explicit one-call replacement')
            self.assertTrue(decision['resolution']['duplicate_charge_risk_accepted'])

    def test_open_primary_circuit_does_not_hide_available_backup(self):
        from core import image_generation_executor as executor
        from core.image_response import begin_response, response_directory, save_response, submit_response
        from tests.image_boundary_fixture import native_bytes
        from tests.test_provider_runtime_v1 import _Plugin

        with TemporaryDirectory() as tmp:
            job = Path(tmp)
            source = job / 'source.png'
            source.write_bytes(native_bytes())
            task = {'job_dir': tmp, 'output_path': str(job / 'out.png'), 'prompt': 'fixture',
                    'providers': ['primary', 'backup'], 'child': 'B1', 'role': 'size',
                    'task_fingerprint': 'fixture', 'logical_task_id': 'generate:B1:size',
                    'execution_profile': 'reference_edit_soft_lock', 'generation_references': []}
            references = [{'source_id': 'source_00', 'sha256': file_sha256(source), 'kind': 'edit_base',
                           'path': source, 'purpose': 'fixture', 'evidence_ids': []}]

            def generate(**call):
                self.assertEqual('backup', call['provider_name'])
                receipt = begin_response(response_directory(task), provider='backup', audit=call['request_audit'])
                submit_response(receipt, call['request_audit'])
                save_response(receipt, source.read_bytes(), call['request_audit'])
                return receipt

            with (
                patch.object(executor, 'generation_reference_primary_path', return_value=source),
                patch.object(executor, 'generation_reference_sources', return_value=references),
                patch.object(executor, 'assert_imagegen_prompt_preflight'),
                patch.object(executor, 'assert_provider_allowed'),
                patch.object(executor, 'provider_runtime_circuit_key', side_effect=lambda name: name),
                patch.object(executor, 'provider_run_circuit_open', side_effect=lambda name: name == 'primary'),
                patch.object(executor, 'send_provider_request', side_effect=generate) as remote,
            ):
                result = executor._generate_admitted(task, plugin=_Plugin())
            self.assertEqual('backup', result['provider'])
            self.assertEqual(1, remote.call_count)

    def test_saved_images_are_delivered_and_eligible_for_publication(self):
        from core.plugin import load_plugin
        from core.production import JobRunRequest, run_job
        from core.release_manifest import approved_release_rows, build_release_manifest
        from core.required_role_policy import main_image_policy
        from tests.continuity_flow_fixture import fresh_family, form_images
        from tests.role_restore_fixture import _candidate

        with fresh_family(count=1) as (job, plugin, family):
            tasks, prompts = form_images(job, plugin, family)
            expected = {'main', 'scene', 'func'}
            for task in tasks:
                if task['role'] in expected:
                    _candidate(job, task, next(p for p in prompts if p['role'] == task['role']))
            with (
                patch('core.image_generation.provider_order', return_value=[]),
                patch('core.image_provider_routing.provider_order', return_value=[]),
                patch('core.image_generation.generate_one', side_effect=AssertionError('Do not resend')) as remote,
                patch('core.vision_gemini_client.gemini_stream_generate', side_effect=AssertionError('No model review')) as vision,
            ):
                summary = run_job(JobRunRequest(job_dir=job, plugin=plugin, workers=1), stages=['generate'])
            remote.assert_not_called()
            vision.assert_not_called()
            result = read_json(job / 'reports/imagegen_results_v3.json')
            self.assertEqual('partial_success', result['execution']['status'])
            self.assertEqual(expected, {item['role'] for item in result['tasks']})
            self.assertEqual(expected, {item['role'] for item in summary['image_delivery']})
            self.assertEqual(['size'], [failure['task']['role'] for failure in result['failures']])
            for item in result['tasks']:
                path = Path(item['local_delivery_path'])
                family_key, child, name = path.relative_to(job / 'Fianl_pics').parts
                self.assertTrue(family_key)
                self.assertEqual(item['child'], child)
                self.assertEqual(item['role'], Path(name).stem)
                self.assertEqual(item['candidate_sha256'], file_sha256(path))
                self.assertFalse(list(path.parent.glob('image_urls.*.json')))
            release = build_release_manifest(job_dir=job, plugin=plugin)
            self.assertEqual(expected, {row['role'] for row in approved_release_rows(release)})
            from core.publish import local_delivery_current
            item = result['tasks'][0]
            path = Path(item['local_delivery_path'])
            slot = {'role':item['role'], 'child':item['child'],'local_path':str(path),'candidate_sha256':item['candidate_sha256']}
            self.assertTrue(local_delivery_current(job,family_key,slot,item))
            path.write_bytes(b'unrelated destination content')
            self.assertFalse(local_delivery_current(job,family_key,slot,item))
            with (patch('core.image_generation.provider_order',return_value=[]),
                  patch('core.image_provider_routing.provider_order',return_value=[]),
                  patch('core.image_generation.generate_one',side_effect=AssertionError('Paid regeneration')) as remote):
                recovered = run_job(JobRunRequest(job_dir=job, plugin=plugin, workers=1),stages=['generate'])
            conflicted = next(r for r in recovered['image_delivery'] if r['role']==item['role'])
            self.assertIn('local_export_error',conflicted)
            self.assertNotIn('local_delivery_path',conflicted)
            self.assertEqual(b'unrelated destination content',path.read_bytes())
            remote.assert_not_called()
        self.assertEqual('product_first_lifestyle', main_image_policy(load_plugin('bed_frame')))

    def test_unrelated_source_rows_cannot_quarantine_this_child(self):
        from core import asset_manager

        keep = {'child': 'B1', 'index': 0, 'url': 'https://example.invalid/x.jpg', 'status': 'ok'}
        keep['input_revision_id'] = asset_manager._download_input_revision(keep['url'])
        other = {**keep, 'child': 'B2'}
        rows = [keep, other, dict(other)]
        artifact = {'rows': rows, 'inventory_fingerprint': asset_manager._inventory_fingerprint(rows)}
        with TemporaryDirectory() as tmp, \
             patch.object(asset_manager, 'read_download_manifest', return_value=artifact), \
             patch.object(asset_manager, '_expected_inventory', return_value=[keep, other]), \
             patch.object(asset_manager, '_download_row_reusable', return_value=True):
            self.assertEqual((True, []), asset_manager.download_artifacts_current(tmp, children={'B1'}))
            self.assertFalse(asset_manager.download_artifacts_current(tmp, children={'B2'})[0])

    def test_python_comment_is_not_a_new_execution_version(self):
        from core import production_batch

        with TemporaryDirectory() as tmp, patch.object(production_batch, 'FACTORY_ROOT', Path(tmp)):
            code = Path(tmp) / 'core' / 'worker.py'
            code.parent.mkdir()
            code.write_text('value = 1\n', encoding='utf-8')
            config = Path(tmp) / 'configs'
            config.mkdir()
            original = production_batch.production_revision()
            (config / 'api_registry.example.json').write_text('{}')
            (config / 'provider_policy.example.json').write_text('{}')
            cache = config / 'sp_api_schema_cache'
            cache.mkdir()
            (cache / 'inactive.json').write_text('{}')
            code.write_text('# description\nvalue = 1  # comment\n', encoding='utf-8')
            self.assertEqual(original, production_batch.production_revision())
            (config / 'provider_policy.json').write_text('{"providers":[]}')
            self.assertNotEqual(original,production_batch.production_revision())
            original = production_batch.production_revision()
            code.write_text('value = 2\n', encoding='utf-8')
            self.assertNotEqual(original, production_batch.production_revision())
