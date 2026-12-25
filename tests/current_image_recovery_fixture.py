"""Paid-response failure scenarios shared by the current generation contract case."""
from pathlib import Path
from contextlib import contextmanager
from tempfile import TemporaryDirectory
from unittest.mock import patch, MagicMock
from queue import Queue
import threading

from PIL import Image

from core.io import write_json, read_json
from core.image_response import RESPONSE_SCHEMA, begin_response, response_directory, response_binding, recover_response
from core.image_provider_routing import _provider_worker
from core.image_generation_executor import generate_one, _finalize_local as finalize_candidate
from core.image_provider_common import CandidateCommitError, ProviderTransportError, ProviderQueueUnavailable


@contextmanager
def transport_attempt(provider='fixture'):
    from core.image_response import submit_response
    with TemporaryDirectory() as tmp:
        task={'job_dir':tmp,'logical_task_id':'wire:fixture','task_fingerprint':'fixture','prompt':'fixture'}
        audit={'response_binding':response_binding(task),'logical_task_id':task['logical_task_id']}
        receipt=begin_response(response_directory(task),provider=provider,audit=audit)
        audit.update(attempt_id=receipt.stem,receipt_path=str(receipt))
        yield audit, lambda snapshot:submit_response(receipt,snapshot)


def verify_exact_candidate_finalization(test, job, task, manifest):
    """A paid revision must not be discarded because an earlier candidate exists."""
    from copy import deepcopy
    from core.candidate_state import current_candidate
    from core.image_response import save_response, save_transport_response
    from core.imagegen_artifacts import imagegen_output_marker
    original = deepcopy(task)
    output = job / task['output_dir'] / 'task.candidate1.png'
    runtime = {**task, 'job_dir': str(job), 'candidate_revision': 1, 'provider': 'copy',
               'candidate_path': str(output), 'output_path': str(output), 'revision_mode': 'full_redraw',
               'prompt': 'immutable request prompt', 'prompt_path': str(job / manifest['prompt_path']),
               'task_prompt_fingerprint': manifest['task_prompt_fingerprint'],
               'request_prompt_fingerprint': manifest['request_prompt_fingerprint']}
    audit = dict(response_binding=response_binding(runtime), request_id='paid-once', provider='copy', logical_task_id=task['logical_task_id'])
    receipt = begin_response(response_directory(runtime), provider='copy', audit=audit)
    from tests.image_boundary_fixture import native_bytes
    new_bytes = native_bytes((1600,1600))
    envelope=b'{"supplier_request_id":"paid-once","image_url":"https://fixture.invalid/image.png"}'
    save_transport_response(receipt,'body',envelope,audit)
    save_response(receipt, new_bytes, audit)
    from tests.publication_resize_fixture import fixture_processing
    with patch('core.candidate_state.upscale_for_publication', side_effect=lambda value, **_: (value, fixture_processing(value))), patch(
            'core.image_generation_executor.reserve_image'), patch('core.image_generation_executor.release_image'), patch(
            'core.image_generation_executor.send_provider_request') as remote:
        ready = generate_one(runtime, plugin=None)
        with patch('core.image_generation_executor.finish_response', side_effect=OSError('interrupted after candidate commit')):
            with test.assertRaises(CandidateCommitError):
                finalize_candidate(ready, plugin=None)
        test.assertTrue(output.is_file())
        test.assertEqual('received', read_json(receipt)['status'])
        current_candidate(job, original)
        test.assertEqual('finalized', read_json(receipt)['status'])
        finalized = finalize_candidate(ready, plugin=None)
        test.assertEqual(len(new_bytes), finalized['bytes'])
        test.assertEqual(1, current_candidate(job, original)['candidate_revision'])
        test.assertEqual('finalized', read_json(receipt)['status'])
        test.assertEqual(new_bytes, receipt.with_suffix('.bin').read_bytes())
        test.assertEqual(envelope, receipt.with_suffix('.http').read_bytes())
        from core.image_response import settle_candidate_response
        with patch('core.image_response.finish_response') as cleanup:
            settle_candidate_response(job, current_candidate(job, original))
        cleanup.assert_not_called()
        finalize_candidate(ready, plugin=None)
        with test.assertRaisesRegex(CandidateCommitError, 'request'):
            finalize_candidate({**ready, 'request_prompt_fingerprint': 'different-request'}, plugin=None)
        remote.assert_not_called()
    output.unlink()
    imagegen_output_marker(output).unlink()
    (job / 'reports/candidate_manifests/B1/main/task/candidate1.json').unlink()


def verify_paid_response_recovery(test):
    verify_interrupted_response_recovery(test)
    verify_safe_transport_retry(test)
    verify_local_retry_in_same_run(test)
    verify_cross_process_admission(test)
    from core import image_resources as resources
    with TemporaryDirectory() as tmp, patch.object(resources, '_LEDGER', Path(tmp) / 'resources.json'), patch.object(
            resources, '_system_memory_bytes', return_value=(32 * 1024**3, 20 * 1024**3)):
        root = Path(tmp)
        source = root / 'source.png'
        Image.new('RGB', (32, 32), 'white').save(source)
        task = {'job_dir': tmp, 'logical_task_id': 'generate:B1:main', 'task_fingerprint': 'fixture',
                'candidate_revision': 0, 'child': 'B1', 'role': 'main', 'prompt': 'fixture',
                'generation_references': [], 'output_path': str(root / 'output.png')}
        referenced = {**task, 'generation_references': [{'kind': 'design_reference', 'source_id': 'style', 'sha256': 'a'*64, 'approval_scope': 'evaluation'}]}
        changed = {**referenced, 'generation_references': [{**referenced['generation_references'][0], 'approval_scope': 'production'}]}
        test.assertEqual(response_binding(referenced), response_binding(changed))
        changed['generation_references'][0]['sha256'] = 'b'*64
        test.assertNotEqual(response_binding(referenced), response_binding(changed))
        receipt = begin_response(response_directory(task), provider='fixture', audit={'response_binding': response_binding(task)})
        write_json(receipt, {'schema': RESPONSE_SCHEMA, 'binding': response_binding(task), 'status': 'prepared',
                            'provider': 'fixture', 'request_audit': {'request_id': 'paid-once', 'provider_attempts': {'fixture': 1}}})
        queue = Queue()
        with patch('core.image_provider_routing.generate_with_registry_image_provider', return_value=source.read_bytes()) as network:
            _provider_worker('fixture', [str(source)], 'fixture', 'paid-once', str(receipt), queue)
        test.assertEqual(1, network.call_count)
        test.assertTrue(queue.get_nowait()['ok'])
        with test.assertRaisesRegex(ValueError, 'root=.*resolved='):
            from core.paths import resolve_job_owned_path
            resolve_job_owned_path(task['job_dir'], '../outside.json')
        saved = recover_response(task)
        test.assertEqual('received', saved['status'])
        # Crash after atomic image write and before receipt metadata commit.
        metadata = read_json(receipt)
        write_json(receipt, {k: v for k, v in {**metadata, 'status': 'submitted'}.items() if k not in {'raw_sha256', 'raw_bytes'}})
        saved = recover_response(task)
        test.assertEqual('received', saved['status'])
        test.assertEqual(metadata['raw_sha256'], saved['raw_sha256'])

        with patch('core.image_generation_executor.send_provider_request') as remote, patch(
                'core.candidate_state.current_candidate', return_value={}), patch(
                'core.image_generation_executor.commit_candidate_output', side_effect=MemoryError('local OOM')):
            ready = generate_one(task, plugin=None)
            with test.assertRaises(CandidateCommitError):
                finalize_candidate(ready, plugin=None)
            test.assertTrue(Path(saved['raw_path']).exists())
            test.assertEqual('received', read_json(receipt)['status'])
            remote.assert_not_called()
        with patch('core.candidate_state.current_candidate', return_value={}), patch(
                'core.image_generation_executor.reserve_image', side_effect=ProviderQueueUnavailable('host_image_memory', 'busy')):
            with test.assertRaises(ProviderQueueUnavailable):
                finalize_candidate(ready, plugin=None)
            test.assertTrue(Path(saved['raw_path']).exists())
        with patch('core.image_generation_executor.send_provider_request') as remote, patch(
                'core.candidate_state.current_candidate', return_value={}), patch(
                'core.image_generation_executor.commit_candidate_output',
                side_effect=lambda job, current, data: Path(current['output_path']).write_bytes(data)):
            result = finalize_candidate(generate_one(task, plugin=None), plugin=None)
            test.assertGreater(result['bytes'], 0)
            test.assertEqual({'fixture': 1}, result['provider_attempts'])
            remote.assert_not_called()
        test.assertEqual(source.read_bytes(), Path(saved['raw_path']).read_bytes())
        test.assertEqual('finalized', read_json(receipt)['status'])
        with test.assertRaises(CandidateCommitError):
            begin_response(response_directory(task), provider='fixture', audit={'response_binding': response_binding(task)})
        task = {**task, 'candidate_revision': 1}
        audit = {'response_binding': response_binding(task), 'logical_task_id': task['logical_task_id']}
        unknown = begin_response(response_directory(task), provider='fixture', audit=audit)
        from core.image_response import submit_response
        submit_response(unknown, audit)
        with test.assertRaises(ProviderTransportError):
            generate_one(task, plugin=None)
        other = {**task, 'logical_task_id': 'generate:B2:main'}
        lease = resources.reserve_image(other)
        sibling = {**other, 'job_dir': str(root / 'another-job')}
        sibling_lease = resources.reserve_image(sibling)
        resources.release_image(sibling, lease)
        test.assertEqual(2, len(read_json(resources._LEDGER)))
        resources.release_image(sibling, sibling_lease)
        resources.release_image(other, lease)
        renewed = resources.reserve_image(other)
        resources.release_image(other, lease)
        test.assertEqual(renewed, read_json(resources._LEDGER)[str(response_directory(other)).casefold()]['lease'])
        lease = renewed
        with test.assertRaises(ProviderQueueUnavailable):
            lease = resources.reserve_image(other)
        resources.release_image(other, lease)
        with patch.object(resources, '_system_memory_bytes', return_value=(32 * 1024**3, 15 * 1024**3 // 2)):
            test.assertEqual(2, resources.image_memory_capacity([other]))
            lease = resources.reserve_image(other)
            resources.release_image(other, lease)
            with test.assertRaises(ProviderQueueUnavailable):
                resources.reserve_image(other, local=True)
        with patch.object(resources, '_system_memory_bytes', return_value=(int(31.79 * 1024**3), int(6.9 * 1024**3))):
            test.assertEqual(1, resources.image_memory_capacity([other]))
            lease = resources.reserve_image(other)
            second = {**other, 'logical_task_id': 'generate:B3:main'}
            with test.assertRaises(ProviderQueueUnavailable):
                resources.reserve_image(second)
            body = response_directory(other) / 'saved.http'
            body.write_bytes(b'paid response')
            resources.release_image(other, lease)
            test.assertEqual(body.stat().st_size, read_json(resources._LEDGER)[str(response_directory(other)).casefold()]['disk'])


def verify_cross_process_admission(test):
    import subprocess
    import sys
    from core import image_resources as resources
    with TemporaryDirectory() as tmp, patch.object(resources, '_LEDGER', Path(tmp) / 'leases.json'), patch.object(
            resources, '_system_memory_bytes', return_value=(32*1024**3, int(6.9*1024**3))):
        code = "\n".join([
            'import sys', 'from pathlib import Path', 'from core import image_resources as r',
            "r._LEDGER=Path(sys.argv[1])/'leases.json'",
            'r._system_memory_bytes=lambda:(32*1024**3,int(6.9*1024**3))',
            "task={'job_dir':sys.argv[1], 'logical_task_id':'generate:child:main', 'generation_references':[]}",
            'lease = r.reserve_image(task)', "print('reserved', flush=True)", 'input()', 'r.release_image(task, lease)',
        ])
        process = subprocess.Popen([sys.executable, '-B', '-c', code, tmp], cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            test.assertEqual('reserved', process.stdout.readline().strip())
            foreign = {'job_dir': tmp, 'logical_task_id': 'generate:child:main', 'generation_references': []}
            before = read_json(resources._LEDGER)
            foreign_lease = next(iter(before.values()))['lease']
            resources.release_image(foreign, foreign_lease)
            test.assertEqual(before, read_json(resources._LEDGER))
            own = {**foreign, 'job_dir': str(Path(tmp) / 'second-job')}
            test.assertEqual(0, resources.image_memory_capacity([own]))
            with test.assertRaises(ProviderQueueUnavailable):
                lease = resources.reserve_image(own)
            _, error = process.communicate('\n', timeout=5)
            test.assertEqual(0, process.returncode, error[-500:])
            test.assertEqual(1, resources.image_memory_capacity([own]))
            lease = resources.reserve_image(own)
            resources.release_image(own, lease)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


def verify_interrupted_response_recovery(test):
    from http.client import IncompleteRead
    from types import SimpleNamespace
    from core import image_provider_transport as transport
    from core.image_response import materialize_response
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / 'source.png'
        Image.new('RGB', (32, 32), 'white').save(source)
        spec = SimpleNamespace(api_type='openai_images_edit', model='fixture', url='https://fixture.invalid/v1/images/edits')
        write_json(root/'job.json',{'image_generation_retries':1})
        for partial in (True, 'read_timeout', False):
            task = {'job_dir': tmp, 'logical_task_id': f'generate:B1:{partial}', 'task_fingerprint': str(partial)}
            receipt = begin_response(response_directory(task), provider='fixture', audit={'response_binding': response_binding(task)})
            response = MagicMock()
            response.__enter__.return_value = response
            response.headers = {'x-request-id': 'remote-known-id'}
            from io import BytesIO
            if partial=='read_timeout':
                response.read.side_effect=[b'partial-image',TimeoutError('late body')]
            else:
                response.read.side_effect = IncompleteRead(b'partial-image', 100) if partial else BytesIO(b'{"data":[{"url":"https://fixture.invalid/paid-image.png"}]}').read
            def request(**kwargs):
                return transport._generate_with_openai_images_edit(provider_name='fixture', image_inputs=kwargs['image_inputs'],
                    prompt='fixture', request_audit=kwargs['request_audit'], transport_observer=kwargs['transport_observer'],
                    request_observer=kwargs['request_observer'])
            queue = Queue()
            with patch.object(transport, '_image_provider_spec', return_value=spec), patch.object(transport, '_provider_api_key', return_value='fixture'), \
                 patch.object(transport, '_canonical_image_edit_request', return_value=SimpleNamespace(
                     prompt='fixture', quality='', background='', moderation='', size='')), \
                 patch.object(transport, '_openai_images_edit_multipart_body', return_value=(b'post', 'fixture')), \
                 patch.object(transport, 'provider_timeout_seconds', return_value=1), patch.object(transport.urllib.request, 'urlopen', return_value=response) as post, \
                 patch.object(transport, '_decode_image_response', side_effect=OSError('download interrupted')), \
                 patch('core.image_provider_routing.generate_with_registry_image_provider', side_effect=request):
                _provider_worker('fixture', [str(source)], 'fixture', 'once', str(receipt), queue)
            outcome = queue.get_nowait()
            while outcome.get('event'):
                outcome = queue.get_nowait()
            record = read_json(receipt)
            test.assertEqual('remote-known-id', record['request_audit']['remote_request_id'])
            test.assertEqual(receipt.stem,record['request_audit']['client_request_id'])
            test.assertEqual(receipt.stem,post.call_args.args[0].get_header('X-client-request-id'))
            test.assertEqual('submitted', record['status'])
            test.assertEqual(1, post.call_count)
            if partial:
                test.assertTrue(outcome['ambiguous'])
                test.assertEqual(b'partial-image',receipt.with_suffix('.partial').read_bytes())
                with test.assertRaises(ProviderTransportError):
                    recover_response(task)
            else:
                test.assertTrue(outcome['local_failure'])
                with patch.object(transport, '_decode_image_response', return_value=source.read_bytes()) as download:
                    record = read_json(receipt)
                    write_json(receipt, {k: v for k, v in record.items() if k not in {'body_sha256', 'body_bytes'}})
                    from core.image_response import authorize_unknown_resend
                    test.assertFalse(authorize_unknown_resend(task))
                    test.assertEqual(str(receipt), recover_response(task)['receipt_path'])
                    download.assert_not_called()
                    test.assertEqual(source.read_bytes(), materialize_response(receipt).read_bytes())
                    test.assertEqual(1, download.call_count)


def verify_scheduler_overlap(test):
    from core.image_generation import _execute, _dispatch_generation_batch
    from types import SimpleNamespace
    entries = [SimpleNamespace(name=name, raw={'resource_group': group})
               for name, group in [('a1', 'A'), ('a2', 'A'), ('b', 'B')]]
    tasks = [{'child': 'same', 'role': role, 'providers': [provider]}
             for role, provider in [('main', 'a1'), ('scene', 'a2'), ('func', 'b')]]
    with patch('core.api_registry.image_provider_entries', return_value=entries), patch(
            'core.image_generation.provider_concurrency_limit', return_value=1), patch(
            'core.image_generation._effective_generation_workers', return_value=2):
        selected, deferred = _dispatch_generation_batch(tasks, 2)
        test.assertEqual(['main', 'func'], [task['role'] for task in selected])
        test.assertEqual(['scene'], [task['role'] for task in deferred])
        sent = threading.Event()
        overlaps = []
        def remote(task, **kwargs):
            if task['role'] == 'scene':
                sent.set()
            return task
        def local(task, **kwargs):
            if task['role'] == 'main':
                overlaps.append(sent.wait(2))
            return task
        with patch('core.image_generation.generate_one', side_effect=remote), patch(
                'core.image_generation.finalize_candidate', side_effect=local):
            completed, failures = _execute(tasks, plugin=None, workers=2)
        test.assertEqual([], failures)
        test.assertEqual(3, len(completed))
        test.assertEqual([True], overlaps)
    from itertools import chain, repeat
    tasks = [dict(child='same', role=role, providers=[provider]) for role, provider in [('main', 'a1'), ('scene', 'b')]]
    overlapped = threading.Event()
    def remote_after_capacity_returns(task, **kwargs):
        if task['role'] == 'main':
            test.assertTrue(overlapped.wait(2), 'Initial low memory permanently pinned the executor to one lane')
        else:
            overlapped.set()
        return task
    with patch('core.api_registry.image_provider_entries', return_value=entries), patch(
            'core.image_generation.provider_concurrency_limit', return_value=1), patch(
            'core.image_generation._policy_parallel_cap', return_value=2), patch(
            'core.image_generation._memory_worker_cap', side_effect=chain([1], repeat(2))), patch(
            'core.image_generation.generate_one', side_effect=remote_after_capacity_returns), patch(
            'core.image_generation.finalize_candidate', side_effect=lambda task, **kwargs: task):
        completed, failures = _execute(tasks, plugin=None, workers=0)
    test.assertEqual([], failures)
    test.assertEqual(2, len(completed))
    test.assertTrue(overlapped.is_set())


def verify_local_retry_in_same_run(test):
    from core import image_generation as generation
    from tests.current_image_contract_fixture import current_image_task, current_prompt_artifact
    from contextlib import ExitStack
    with TemporaryDirectory() as tmp, ExitStack() as stack:
        task = current_image_task('func_01')
        artifact = current_prompt_artifact(tmp, task)
        plugin = type('Plugin', (), {'category_id': 'bathroom_cabinet'})()
        for name, value in [('load_job', {}), ('_load_generation_env', None), ('require_current_image_branch', None),
                ('read_image_prompts', artifact), ('read_image_tasks', {'tasks': [task]}), ('current_candidate', {}),
                ('_runtime_generation_references', task['generation_references']), ('provider_order', []), ('recover_response', {'receipt_path': 'saved','provider':'fixture','request_audit':{}}),
                ('_execute', ([task], [])), ('_completed_task_result', {'recovered': True})]:
            stack.enter_context(patch.object(generation, name, return_value=value))
        route = stack.enter_context(patch.object(generation, 'apply_role_provider_policy', side_effect=AssertionError('Saved response needs no route')))
        from core.candidate_state import CandidateStateError
        with test.assertRaises(CandidateStateError):
            generation.run_image_revision(job_dir=tmp, plugin=plugin, child=task['child'], role=task['role'], reason='Missing parent cannot authorize initial generation')
        route.assert_not_called()
        with patch.object(generation, 'current_candidate', return_value={'candidate_revision': 0}):
            generation.run_image_revision(job_dir=tmp, plugin=plugin, child=task['child'], role=task['role'],
                                          reason='Repeat the source edit', revision_mode='full_redraw')
        request = generation._execute.call_args.args[0][0]
        test.assertEqual('full_redraw', request['revision_mode'])
        test.assertIn('Requested revision: Repeat the source edit', request['prompt'])
        test.assertIn('Edit the attached original',request['prompt'])
        test.assertNotIn('SOURCE EDIT REPLACEMENT REQUEST',request['prompt'])
        test.assertNotIn('FULL-REDRAW', request['prompt'])
        test.assertNotIn('Redraw a complete candidate', request['prompt'])
        original={'child':task['child'],'role':task['role'],'source_sha256':task['source_sha256'],
                  'candidate_revision':0,'candidate_sha256':'original-failed-output','candidate_path':'preserved-old.png'}
        decision={'original_candidate':{'path':'original-manifest.json','sha256':'bound-manifest'},
            'task_fingerprint':task['task_fingerprint'],'prompt_sha256':artifact['prompts'][0]['prompt_sha256'],
            'candidate_sha256':original['candidate_sha256'],'revision':1}
        with patch('core.candidate_state._adoption_original',return_value=original):
            with test.assertRaises(CandidateStateError):
                generation.run_image_revision(job_dir=tmp,plugin=plugin,child=task['child'],role=task['role'],
                    reason='Changed mask is not a reuse permission',authorized_revision=decision)
            generation.run_image_revision(job_dir=tmp,plugin=plugin,child=task['child'],role=task['role'],
                reason='Explicit source-bound repair after count correction',revision_mode='full_redraw',authorized_revision=decision)
            revised=generation._execute.call_args.args[0][0]
            test.assertEqual(task['generation_references'],revised['generation_references'])
            test.assertEqual(1,revised['candidate_revision'])
        with patch('core.candidate_state._adoption_original',return_value={**original,'source_sha256':'superseded-source'}):
            with test.assertRaises(CandidateStateError):
                generation.run_image_revision(job_dir=tmp,plugin=plugin,child=task['child'],role=task['role'],
                    reason='Stale source approval',candidate_sha256=original['candidate_sha256'],revision_mode='full_redraw',authorized_revision=decision)
            generation.run_image_revision(job_dir=tmp,plugin=plugin,child=task['child'],role=task['role'],
                reason='Use the corrected same-child original',revision_mode='full_redraw',
                authorized_revision={**decision,'redraw_source_sha256':task['source_sha256']})
            test.assertEqual(task['generation_references'],generation._execute.call_args.args[0][0]['generation_references'])
        with patch('core.candidate_state._adoption_original',return_value={**original,'child':'foreign-child'}):
            with test.assertRaises(CandidateStateError):
                generation.run_image_revision(job_dir=tmp,plugin=plugin,child=task['child'],role=task['role'],
                    reason='Cannot borrow another child',revision_mode='full_redraw',authorized_revision=decision)
    with TemporaryDirectory() as tmp:
        task = {'job_dir': tmp, 'logical_task_id': 'generate:B1:main', 'child': 'B1', 'role': 'main', 'providers': ['fixture']}
        saved = {'provider': 'fixture', 'request_audit': {}, 'receipt_path': str(Path(tmp) / 'paid.json')}
        for still_broken in (False, True):
            with patch.object(generation, '_effective_generation_workers', return_value=1), patch.object(
                    generation, '_dispatch_generation_batch', side_effect=lambda pending, *args, **kwargs: (pending, [])), patch.object(
                    generation, 'generate_one', return_value=task) as remote, patch.object(
                    generation, 'finalize_candidate', side_effect=[CandidateCommitError('local save failed'),
                        CandidateCommitError('still unavailable') if still_broken else task]) as local, patch.object(
                    generation, 'recover_response', return_value=saved), patch.object(generation, 'record_progress'):
                completed, failures = generation._execute([task], plugin=None, workers=1)
            test.assertEqual(1, remote.call_count)
            test.assertEqual(2, local.call_count)
            test.assertEqual(0 if still_broken else 1, len(completed))
            test.assertEqual(1 if still_broken else 0, len(failures))
            test.assertEqual(saved['receipt_path'], local.call_args.args[0]['raw_response_path'])
            if still_broken:
                test.assertEqual('generation_finalize', failures[0]['failure_owner'])


def verify_safe_transport_retry(test):
    import io
    import socket
    import ssl
    import urllib.error
    from types import SimpleNamespace
    from core import image_provider_transport as transport, image_provider_routing as routing
    from core.image_provider_common import ProviderConfigurationError
    spec = SimpleNamespace(api_type='openai_images_edit', model='fixture', url='https://fixture.invalid/v1/images/edits')
    cases = [(503, 'model_not_found', ProviderConfigurationError, False),
             (503, 'no_available_channel', ProviderTransportError, False),
             (503, 'upstream_admission_unavailable', ProviderTransportError, False),
             (503, 'generic_upstream_error', ProviderTransportError, True),
             (429, '', ProviderTransportError, False), (524, '', ProviderTransportError, True)]
    errors = [(urllib.error.HTTPError(spec.url, code, 'error', {}, io.BytesIO(
        ('{"error":{"code":"' + name + '"}}').encode())), kind, ambiguous) for code, name, kind, ambiguous in cases]
    errors.extend([(urllib.error.URLError(socket.gaierror('DNS failed')), ProviderTransportError, False),
                   (urllib.error.URLError(ssl.SSLEOFError('EOF')), ProviderTransportError, True)])
    for error, kind, ambiguous in errors:
        with transport_attempt() as (audit, observer), patch.object(transport, '_image_provider_spec', return_value=spec), patch.object(
                transport, '_provider_api_key', return_value='fixture'), patch.object(
                transport, '_canonical_image_edit_request', return_value=SimpleNamespace(
                    prompt='fixture', quality='', background='', moderation='', size='')), patch.object(
                transport, '_openai_images_edit_multipart_body', return_value=(b'post', 'fixture')), patch.object(
                transport.urllib.request, 'urlopen', side_effect=error):
            with test.assertRaises(kind) as caught:
                transport._generate_with_openai_images_edit(provider_name='fixture', image_inputs=[b'input'], prompt='fixture',
                    request_audit=audit,request_observer=observer)
            test.assertEqual(ambiguous, bool(getattr(caught.exception, 'ambiguous', False)))
    with test.assertRaises(ProviderTransportError) as accepted:
        transport._raise_image_rejection('fixture', '{"error":{"code":"upstream_admission_unavailable"}}',503,request_audit={'upstream_task_id':'job-1'})
    test.assertTrue(accepted.exception.ambiguous)
    for code, kind in (('model_not_found', ProviderConfigurationError), ('no_available_channel', ProviderTransportError),
                       ('unknown_gateway_error', ProviderTransportError),('timeout',ProviderTransportError),
                       ('accepted',ProviderTransportError)):
        with TemporaryDirectory() as tmp:
            task = {'job_dir': tmp, 'logical_task_id': 'generate:B1:func', 'prompt': 'fixture',
                    'task_fingerprint':'a'*64,'candidate_revision':0,'output_dir':'images','child':'B1','role':'func'}
            receipt = begin_response(response_directory(task), provider='fixture', audit={
                'response_binding': response_binding(task),'logical_task_id':task['logical_task_id']})
            response = MagicMock()
            response.__enter__.return_value = response
            response.headers = {'x-request-id': 'fixture-response'}
            from io import BytesIO
            response.read.side_effect = BytesIO(('{"error":{"code":"' + code + '"}}').encode()).read
            output = MagicMock()
            write_json(Path(tmp)/'job.json',{'image_generation_retries':1})
            def call_transport(**kwargs):
                return transport._generate_with_openai_images_edit(**{key: kwargs[key] for key in (
                    'provider_name', 'image_inputs', 'prompt', 'request_audit', 'transport_observer', 'request_observer')})
            source = Path(tmp) / 'source.png'
            source.write_bytes(b'fixture image handled by mocked encoder')
            with patch.object(transport, '_image_provider_spec', return_value=spec), patch.object(
                    transport, '_provider_api_key', return_value='fixture'), patch.object(
                    transport, '_canonical_image_edit_request', return_value=SimpleNamespace(
                        prompt='fixture', quality='', background='', moderation='', size='')), patch.object(
                    transport, '_openai_images_edit_multipart_body', return_value=(b'post', 'fixture')), patch.object(
                    transport.urllib.request, 'urlopen', return_value=response,
                    side_effect=urllib.error.HTTPError(spec.url,524,'timeout',
                        {'x-task-id':'started'} if code=='accepted' else {},BytesIO(b'gateway'))
                        if code in {'timeout','accepted'} else None), patch.object(
                    routing, 'generate_with_registry_image_provider', side_effect=call_transport):
                routing._provider_worker('fixture', [str(source)], 'fixture', '', str(receipt), output)
            record = read_json(receipt)
            result = output.put.call_args.args[0]
            if code in {'timeout','accepted'}:
                # No parent executor has seen the timeout. Restart using only its original receipt.
                from core.image_response import receipt_work
                if code=='timeout':
                    test.assertEqual('resend_authorized',record['status'])
                    test.assertEqual('awaiting_generation',receipt_work(Path(tmp),task,'fixture',{})[0])
                    dispatch={}
                    test.assertFalse(recover_response(task,dispatch=dispatch))
                    test.assertEqual((True,1),(dispatch['resend'],dispatch['remaining']))
                    test.assertEqual('order_timeout',record['resolution']['authorization_source'])
                else:
                    test.assertEqual('submitted',record['status'])
                    test.assertEqual('awaiting_receipt',receipt_work(Path(tmp),task,'fixture',{})[0])
            elif code != 'unknown_gateway_error':
                test.assertEqual('known_failure', record['status'])
                test.assertNotIn('body_sha256', record)
                test.assertFalse(result['local_failure'])
                test.assertIn(kind.__name__, result['message'])
                test.assertEqual({}, recover_response(task))
                from core.image_response import receipt_work
                from core.production_batch import _pending_receipts
                wake=[p for p,_,_ in _pending_receipts(Path(tmp))]
                test.assertEqual([receipt] if code=='no_available_channel' else [],wake)
                if wake:
                    test.assertEqual('switch_provider',receipt_work(Path(tmp),task,'fixture',{})[0])
            else:
                test.assertEqual('submitted', record['status'])
                test.assertNotIn('body_sha256', record)
                test.assertFalse(receipt.with_suffix('.http').exists())
                test.assertFalse(result['local_failure'])
                test.assertTrue(result['ambiguous'])
                test.assertEqual('unknown_gateway_error', record['request_audit']['provider_error']['code'])
                with test.assertRaises(ProviderTransportError):
                    recover_response(task)
    from core.image_response import submit_response
    # A disk fault in the final observer must not turn an unknown POST into a rejection.
    with TemporaryDirectory() as tmp:
        task = {'job_dir': tmp, 'logical_task_id': 'generate:B1:func', 'prompt': 'fixture'}
        receipt = begin_response(response_directory(task), provider='fixture', audit={'response_binding': response_binding(task)})
        def interrupted(**kwargs):
            kwargs['request_observer'](kwargs['request_audit'])
            raise OSError('could not persist response headers')
        with patch.object(routing, 'generate_with_registry_image_provider', side_effect=interrupted) as post:
            routing._provider_worker('fixture', [], 'fixture', '', str(receipt), Queue())
            with test.assertRaises(ProviderTransportError):
                recover_response(task)
            post.assert_called_once()
    for state in ('prepared', 'submitted', 'conflicting', 'saved'):
        with TemporaryDirectory() as tmp, test.subTest(worker_exit=state):
            task = {'job_dir':tmp, 'logical_task_id':'generate:B1:func', 'prompt':'fixture'}
            directory = response_directory(task)
            audit = {'response_binding':response_binding(task), 'logical_task_id':task['logical_task_id']}
            process = MagicMock()
            process.is_alive.return_value = False
            def failed_start():
                receipt = next(directory.glob('*.json'))
                if state in ('submitted', 'saved'):
                    submit_response(receipt, audit)
                    if state == 'saved':
                        Image.new('RGB', (24, 24), 'white').save(receipt.with_suffix('.bin'), 'PNG')
                elif state == 'conflicting':
                    receipt.with_suffix('.partial').write_bytes(b'incomplete remote body')
                raise RuntimeError('worker exited')
            process.start.side_effect = failed_start
            context = MagicMock()
            context.Process.return_value = process
            with patch.object(routing, 'assert_imagegen_prompt_contract'), patch.object(
                    routing, 'has_registry_image_provider', return_value=True), patch.object(
                    routing.multiprocessing, 'get_context', return_value=context):
                if state == 'saved':
                    path = routing._generate_with_provider_deadline(provider_name='fixture', image_input_paths=[],
                        prompt='fixture', request_audit=audit, response_directory=directory)
                    test.assertEqual('received',read_json(path)['status'])
                    process.start.assert_called_once()
                    continue
                with test.assertRaises(ProviderTransportError) as caught:
                    routing._generate_with_provider_deadline(provider_name='fixture', image_input_paths=[], prompt='fixture',
                        request_audit=audit, response_directory=directory)
            record = read_json(next(directory.glob('*.json')))
            test.assertEqual({'prepared':'known_failure', 'submitted':'submitted', 'conflicting':'prepared'}[state], record['status'])
            test.assertEqual(state != 'prepared', caught.exception.ambiguous)
