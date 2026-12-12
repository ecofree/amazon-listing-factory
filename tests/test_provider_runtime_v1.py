from __future__ import annotations

import tempfile
import time
import threading
import subprocess
import sys
import unittest
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from core import image_provider_routing as routing
from core.image_provider_common import (
    ImageGenerationError,
    ProviderConfigurationError,
    ProviderContentError,
    ProviderQueueUnavailable,
    ProviderTransportError,
    normalize_provider_error,
    provider_failure_class,
)
from core.model_call_health import (
    model_provider_cooldown_active,
    open_provider_run_circuit,
    provider_run_circuit_open,
    reset_provider_run_circuits,
)
from core.io import write_json
from core.candidate_state import CandidateStateError
from core.image_generation import (
    _dispatch_generation_batch,
    _effective_generation_workers,
    _execute,
    _generation_failure_status,
    run_image_revision,
)
from core.image_generation_executor import generate_one
from tests.current_image_contract_fixture import current_image_task, current_prompt_artifact


class _Plugin:
    category_id = "bed_frame"

    def merged_config(self) -> dict:
        return {}


class ProviderRuntimeV1Tests(unittest.TestCase):
    def setUp(self):
        paid=patch('core.batch_ledger.admit_paid_request',return_value='mock-network-admission')
        paid.start();self.addCleanup(paid.stop)
        memory = patch("core.image_provider_common._system_memory_bytes", return_value=(32 * 1024**3, 20 * 1024**3))
        memory.start()
        self.addCleanup(memory.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for replacement in (patch('core.model_call_health.model_call_health_ledger_path',return_value=Path(directory.name)/'health.json'),
                            patch('core.image_resources._LEDGER', Path(directory.name) / 'leases.json'),
                            patch('core.image_resources._system_memory_bytes', return_value=(32 * 1024**3, 20 * 1024**3))):
            replacement.start()
            self.addCleanup(replacement.stop)
        local = patch('core.image_generation.finalize_candidate', side_effect=lambda task, **kwargs: task)
        local.start()
        self.addCleanup(local.stop)

    def tearDown(self) -> None:
        reset_provider_run_circuits()

    def test_assigned_tasks_keep_eligible_reserves_and_health_order(self) -> None:
        with (
            patch.object(routing, "provider_order", return_value=["fixture_gpt_image_2", "aicost_gpt_image_2", "apimart"]),
            patch.object(routing, "image_provider_entries", return_value=[
                SimpleNamespace(name=name, api_key="", bearer_token="", raw={"allowed_roles": ["scene"]})
                for name in ("fixture_gpt_image_2", "aicost_gpt_image_2", "apimart")]),
            patch.object(routing, "_global_provider_cooldown_active", return_value=False),
        ):
            task = routing.apply_role_provider_policy({"role": "scene_01", "role_family": "scene", "job_dir": "job"}, _Plugin())
        self.assertEqual(3, len(task["providers"]))
        with (
            patch.object(routing, "_order_by_health", side_effect=lambda _task, providers: providers),
            patch.object(routing, "_provider_scores", side_effect=lambda _task, providers: {name: 0.0 for name in providers}),
        ):
            assigned = routing.assign_provider_pool([task])[0]
        self.assertLessEqual(len(assigned["providers"]), 2)
        self.assertEqual(["aicost_gpt_image_2", "apimart"], assigned["child_provider_reserve"])
        self.assertEqual("fixture_gpt_image_2", assigned["child_provider_primary"])
        self.assertEqual("", assigned["child_provider_backup"])
        self.assertNotIn('child_provider_lock', assigned)
        entries = [SimpleNamespace(name="flare", raw={}), SimpleNamespace(name="sunburst", raw={"role_priority": {"func": 1, "size": 1}})]
        with patch.object(routing, "image_provider_entries", return_value=entries), patch.object(routing, "_provider_scores", return_value={"flare": 0.0, "sunburst": 0.0}):
            self.assertEqual(["sunburst", "flare"], routing._order_by_health({"role": "func_02"}, ["flare", "sunburst"]))
            self.assertEqual(["flare", "sunburst"], routing._order_by_health({"role": "main"}, ["flare", "sunburst"]))
            self.assertEqual(["flare"], routing._order_by_health({"role": "func"}, ["flare"]))
        with patch.object(routing, "image_provider_entries", return_value=entries), patch.object(routing, "_provider_scores", return_value={"flare": 0.0, "sunburst": -3.0}):
            self.assertEqual(["flare", "sunburst"], routing._order_by_health({"role": "size"}, ["flare", "sunburst"]))

        # pool spreads same child roles across free models
        from core.api_registry import image_provider_resource_group
        entries = [SimpleNamespace(name=name, raw={"resource_group": "account-a"}) for name in ("model-a", "model-b")]
        with patch("core.api_registry.image_provider_entries", return_value=entries):
            self.assertEqual(image_provider_resource_group("model-a"), image_provider_resource_group("model-b"))
            with patch("core.image_generation.provider_concurrency_limit", return_value=1), patch("core.image_generation._memory_worker_cap", return_value=8), patch("core.image_generation._policy_parallel_cap", return_value=8):
                self.assertEqual(1, _effective_generation_workers([
                    {"providers": ["model-a"]}, {"providers": ["model-b"]}], requested_workers=8))
        tasks = [
            {"child": "B1", "job_dir": "job", "category_id": "bed_frame", "role": role, "providers": ["a", "b", "c"]}
            for role in ("main", "scene", "scene_02")
        ]
        with (
            patch.object(routing, "_order_by_health", side_effect=lambda _task, providers: providers),
            patch.object(routing, "_provider_scores", return_value={"a": 0.0, "b": 0.0, "c": 0.0}),
            patch.object(routing, "image_provider_physical_identity", return_value={"model": "gpt-image-2"}),
        ):
            assigned = routing.assign_provider_pool(tasks)
        self.assertEqual(["a", "b", "c"], [row["child_provider_primary"] for row in assigned])
        self.assertTrue(all(len(row["providers"]) <= 2 for row in assigned))
        with (
            patch.object(routing, "_order_by_health", side_effect=lambda _task, providers: providers),
            patch.object(routing, "_provider_scores", return_value={"a": 0.0, "b": 0.0, "c": -2.0}),
            patch.object(routing, "image_provider_physical_identity", return_value={"model": "gpt-image-2"}),
        ):
            assigned = routing.assign_provider_pool(tasks)
            self.assertEqual(["a", "b", "c"], [row["child_provider_primary"] for row in assigned])

        infographic_tasks = [
            {
                "child": "B1", "job_dir": "job", "category_id": "bed_frame", "role": role,
                "providers": ["aicost_gpt_image_2", "apimart", "dragoncode_gpt_image_2"],
            }
            for role in ("func", "func_02", "size")
        ]
        with (
            patch.object(routing, "_order_by_health", side_effect=lambda _task, providers: providers),
            patch.object(
                routing, "_provider_scores",
                side_effect=lambda _task, providers: {name: 0.0 for name in providers},
            ),
        ):
            assigned = routing.assign_provider_pool(infographic_tasks)
        self.assertEqual(3, len({row["child_provider_primary"] for row in assigned}))
        self.assertTrue(all('child_provider_lock' not in row for row in assigned))
        self.assertTrue(all(row["child_provider_role_lane"] == "infographic" for row in assigned))
        self.assertTrue(all(set(row["providers"] + row["child_provider_reserve"]) == set(infographic_tasks[0]["providers"]) for row in assigned))
        hosts=[SimpleNamespace(name=n,url='https://'+h+'/v1/images/edits') for n,h in
               [('primary','one.invalid'),('alias','one.invalid'),('independent','two.invalid')]]
        with patch.object(routing,'image_provider_entries',return_value=hosts), \
             patch.object(routing,'_order_by_health',side_effect=lambda task,names:names), \
             patch.object(routing,'image_provider_fallback_only',side_effect=lambda n:n!='primary'):
            for role in ('main','scene','func','size'):
                assignment=routing.assign_provider_pool([{'role':role,'providers':['primary','alias','independent']}])[0]
                self.assertEqual(['primary','independent'],assignment['providers'])


    def test_auto_generation_admits_three_child_lanes_across_three_providers(self) -> None:
        from core import image_provider_common as common
        from core import image_resources as resources
        with patch.object(resources.psutil,'Process',side_effect=AssertionError('A drained reservation has no process')):
            self.assertIsNone(resources._process({'pid':0,'peak':0}))
        with tempfile.TemporaryDirectory() as tmp, patch.object(resources, '_LEDGER', Path(tmp) / 'leases.json'), patch.object(resources, "_system_memory_bytes", return_value=(8 * 1024**3, 4 * 1024**3)):
            with self.assertRaises(ProviderQueueUnavailable):
                resources.reserve_image({'job_dir': tmp, 'generation_references': []})
        from concurrent.futures import ThreadPoolExecutor
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(resources, '_LEDGER', Path(tmp) / 'leases.json'),
            patch.object(resources, '_system_memory_bytes', return_value=(32 * 1024**3, int(6.9 * 1024**3))),
            patch.object(resources, '_rss', return_value=0),
        ):
            tasks = [{'job_dir': tmp, 'logical_task_id': f'generate:memory:B{i}', 'generation_references': []}
                     for i in range(2)]
            self.assertEqual(1, resources.image_memory_capacity(tasks))
            barrier = threading.Barrier(2)

            def admit(task):
                barrier.wait(timeout=5)
                try:
                    return task, resources.reserve_image(task)
                except ProviderQueueUnavailable:
                    return task, ''

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(admit, tasks))
            admitted = [(task, lease) for task, lease in results if lease]
            self.assertEqual(1, len(admitted), 'simultaneous requests must share one available memory lane')
            active, lease = admitted[0]
            other = next(task for task, token in results if not token)
            try:
                self.assertEqual(0, resources.image_memory_capacity([other]))
                with self.assertRaises(ProviderQueueUnavailable):
                    resources.reserve_image(other, local=True)
                code = '\n'.join([
                    'import sys; from pathlib import Path; from core import image_resources as r',
                    'from core.image_provider_common import ProviderQueueUnavailable',
                    'r._LEDGER=Path(sys.argv[1])/"leases.json"; r._system_memory_bytes=lambda:(32*1024**3,int(6.9*1024**3)); r._rss=lambda p:0',
                    'task={"job_dir":sys.argv[1],"logical_task_id":"generate:memory:child","generation_references":[]}',
                    'for local in (False,True):',
                    ' try: r.reserve_image(task,local=local)',
                    ' except ProviderQueueUnavailable: continue',
                    ' raise AssertionError("cross-process memory overcommit")',
                ])
                child = subprocess.run([sys.executable, '-c', code, tmp], capture_output=True, text=True, timeout=10)
                self.assertEqual(0, child.returncode, child.stderr[-500:])
            finally:
                resources.release_image(active, lease)
            with self.assertRaises(ProviderQueueUnavailable):resources.reserve_image(active, local=True)
            with patch.object(resources, '_system_memory_bytes', return_value=(32*1024**3, 8*1024**3)):
                local_lease = resources.reserve_image(active, local=True)
                try:
                    with self.assertRaises(ProviderQueueUnavailable):
                        resources.reserve_image(other)
                finally:
                    resources.release_image(active, local_lease)
            self.assertEqual(1, resources.image_memory_capacity(tasks))
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(common, "_provider_slot_directory", return_value=Path(tmp)),
        ):
            code = (
                "import sys; from pathlib import Path; from core import image_provider_common as c\n"
                "c._provider_slot_directory=lambda name:Path(sys.argv[1])\n"
                "with c.provider_concurrency_slot('host_gpu_auto'):\n"
                " print('held',flush=True); sys.stdin.readline()"
            )
            self.assertEqual(1,common.provider_concurrency_limit('host_gpu_auto'))
            with ThreadPoolExecutor(max_workers=1) as pool, subprocess.Popen(
                    [sys.executable,'-c',code,tmp],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as child:
                try:
                    self.assertEqual('held',pool.submit(child.stdout.readline).result(timeout=10).strip())
                    with self.assertRaisesRegex(ProviderQueueUnavailable,'cross-process'), common.provider_concurrency_slot(
                            'host_gpu_auto',deadline=time.monotonic()+.1):
                        self.fail('held provider slot was acquired twice')
                finally:
                    child.stdin.close()
                    try:child.wait(timeout=10)
                    except subprocess.TimeoutExpired:child.kill();raise
            self.assertEqual(0,child.returncode)
            with common.provider_concurrency_slot('host_gpu_auto',deadline=time.monotonic()+1):
                pass
        tasks = [
            {
                "child": f"B{i}",
                "child_provider_lane": f"lane-{i}",
                "child_provider_primary": provider,
                "providers": [provider, "backup"],
                "role": "main",
            }
            for i, provider in enumerate(("a", "b", "c"), start=1)
        ]
        with (
            patch("core.image_generation._effective_generation_workers", return_value=3),
            patch("core.image_generation.provider_concurrency_limit", return_value=1),
        ):
            selected, deferred = _dispatch_generation_batch(tasks, requested_workers=0)
        self.assertEqual(3, len(selected))
        self.assertEqual([], deferred)
        self.assertEqual({"B1", "B2", "B3"}, {row["child"] for row in selected})
        self.assertEqual({"a", "b", "c"}, {row["child_provider_primary"] for row in selected})

        refilled = threading.Event()
        overlap = []
        work = [{"child": child, "role": role, "providers": [provider]}
                for child, role, provider in [("slow", "main", "a"), ("fast", "main", "b"), ("fast", "scene", "b")]]
        def generate(task, **_kwargs):
            if task["child"] == "slow":
                overlap.append(refilled.wait(2))
            elif task["role"] == "scene":
                refilled.set()
            return task
        with (
            patch("core.image_generation._effective_generation_workers", return_value=2),
            patch("core.image_generation._generation_worker_limit", return_value=2),
            patch("core.image_generation.provider_concurrency_limit", return_value=1),
            patch("core.image_generation.generate_one", side_effect=generate),
        ):
            completed, failures = _execute(work, plugin=_Plugin(), workers=2)
        self.assertEqual([True], overlap, "free provider must refill before the slow sibling finishes")
        self.assertEqual(3, len(completed))
        self.assertEqual([], failures)

        for cap in (6,8):
            with self.subTest(remote_lanes=cap):
                concurrent = threading.Barrier(cap)
                batch = [{'child':f'B{i//4}', 'role':f'scene_{i}', 'providers':[f'provider-{i}']}
                         for i in range(cap)]
                def hold_until_full(task, **_kwargs):
                    concurrent.wait(timeout=4)
                    return task
                with (
                    patch('core.image_generation._policy_parallel_cap', return_value=8),
                    patch('core.image_generation._memory_worker_cap', return_value=8),
                    patch('core.image_generation.os.cpu_count', return_value=20),
                    patch('core.image_generation.provider_concurrency_limit', return_value=1),
                    patch('core.api_registry.image_provider_resource_group', side_effect=lambda provider: provider),
                    patch('core.image_generation.generate_one', side_effect=hold_until_full),
                ):
                    completed,failures = _execute(batch,plugin=_Plugin(),workers=cap)
                self.assertEqual((cap,0),(len(completed),len(failures)))

        tasks = [
            {"child": f"B{i}", "child_provider_primary": provider, "providers": [provider]}
            for i, provider in enumerate(("a", "b", "c"), start=1)
        ]
        with (
            tempfile.TemporaryDirectory() as memory_root,
            patch("core.image_resources._LEDGER", Path(memory_root) / 'memory.json'),
            patch("core.image_resources._system_memory_bytes", return_value=(32 * 1024**3, 14 * 1024**3)),
            patch("core.image_generation._policy_parallel_cap", return_value=4),
            patch("core.image_generation.provider_concurrency_limit", return_value=1),
        ):
            self.assertEqual(3, _effective_generation_workers(tasks, requested_workers=0))

        providers = [
            "highwayapi_gpt_image_2", "apimart", "qc_yc_fixed", "cxk_fixed",
            "fixture_gpt_image_2", "aicost_gpt_image_2", "dragoncode",
        ]
        with patch.object(
            routing,
            "_provider_scores",
            return_value={name: (10.0 if name == "highwayapi_gpt_image_2" else 0.0) for name in providers},
        ):
            ordered = routing._order_by_health({"job_dir": "job"}, providers)
        self.assertEqual(
            ["highwayapi_gpt_image_2", "apimart", "qc_yc_fixed", "cxk_fixed", "fixture_gpt_image_2"],
            ordered[:5],
        )
        self.assertEqual(["aicost_gpt_image_2", "dragoncode"], ordered[5:])
        tasks = [
            {
                "child": f"B{i}",
                "child_provider_lane_key": f"bed_frame:job:B{i}",
                "job_dir": "job",
                "category_id": "bed_frame",
                "role": "scene",
                "providers": ["aicost_gpt_image_2", "qc_yc_fixed", "cxk_fixed", "lz_token_gpt_image_2"],
            }
            for i in range(8)
        ]
        with (
            patch.object(routing, "_order_by_health", side_effect=lambda _task, providers: providers),
            patch.object(
                routing,
                "_provider_scores",
                side_effect=lambda _task, providers: {
                    name: float(len(providers) - index) for index, name in enumerate(providers)
                },
            ),
        ):
            assigned = routing.assign_provider_pool(tasks)
        self.assertGreater(len({row["child_provider_primary"] for row in assigned}), 1)
        self.assertTrue(all(row["providers"][:1] for row in assigned))

    def test_busy_primary_uses_assigned_backup_before_batch_requeue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "candidate.png"
            source = Path(tmp) / "source.png"
            source.write_bytes(b"source")
            receipt = Path(tmp) / 'response.json'
            from tests.image_boundary_fixture import native_bytes
            receipt.with_suffix('.bin').write_bytes(native_bytes())
            task = {
                "job_dir": tmp, "output_path": str(output), "prompt": "prompt",
                "providers": ["a", "b"], "child_provider_reserve": ["c", "d"],
                "execution_profile": "reference_edit_soft_lock", "child": "B1", "role": "scene",
                "logical_task_id": "generate:B1:scene", "provider_attempts": {},
                "task_fingerprint": "fixture-task", "generation_references": [],
            }
            with (
                patch("core.image_generation_executor.generation_reference_primary_path", return_value=source),
                patch(
                    "core.image_generation_executor.generation_reference_sources",
                    return_value=[{"kind": "edit_base", "path": source, "source_id": "source_00", "sha256": "a" * 64, "purpose": "Product evidence", "evidence_ids": []}],
                ),
                patch("core.image_generation_executor.assert_imagegen_prompt_preflight"),
                patch("core.image_generation_executor.load_provider_policy", return_value={}),
                patch("core.image_generation_executor.provider_run_circuit_open", return_value=False),
                patch("core.image_generation_executor.provider_runtime_circuit_key", side_effect=lambda name: f"provider:{name}"),
                patch("core.image_generation_executor.assert_provider_allowed"),
                 patch(
                     "core.image_generation_executor.generate_with_provider_retries",
                     side_effect=[ProviderQueueUnavailable("a", "local lane busy"), receipt],
                 ) as generate,
                 patch("core.image_generation_executor._record_generation_progress"),
                 patch("core.image_generation_executor._record_provider_event_audit_only"),
             ):
                 result = generate_one(task, plugin=_Plugin())
                 self.assertEqual(["a", "b"], [c.kwargs["provider_name"] for c in generate.call_args_list])
                 self.assertEqual("b", result["provider"])

                 soon = ProviderQueueUnavailable("a", "local lane busy")
                 cooldown = ProviderQueueUnavailable("image_gateway", "different gateway cooling")
                 cooldown.retry_at = time.time() + 600
                 cooldown.retry_routes = (("other-gateway", cooldown.retry_at),)
                 generate.reset_mock()
                 generate.side_effect = [soon, cooldown, cooldown, cooldown]
                 with self.assertRaises(ProviderQueueUnavailable) as deferred:
                     generate_one(task, plugin=_Plugin())
                 self.assertEqual(0, deferred.exception.retry_at)
                 self.assertIn((None, 0), deferred.exception.retry_routes)
                 self.assertEqual(["a", "b", "c", "d"], [c.kwargs["provider_name"] for c in generate.call_args_list])

    def test_provider_receives_exact_ordered_originals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            source = job / "source.png"
            output = job / "fixture-task.candidate0.png"
            Image.new("RGB", (32, 32), "white").save(source)
            receipt = job / 'response.json'
            from tests.image_boundary_fixture import native_bytes
            receipt.with_suffix('.bin').write_bytes(native_bytes())
            support = job / "support.png"
            Image.new("RGB", (32, 32), "blue").save(support)
            source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
            task = {
                "job_dir": str(job), "output_path": str(output), "prompt": "prompt",
                "providers": ["unsupported", "a"], "child_provider_reserve": [],
                "execution_profile": "reference_edit_soft_lock", "child": "B1", "role": "func",
                "logical_task_id": "generate:B1:func", "provider_attempts": {}, "edit_base_sha256": source_sha,
                "task_fingerprint": "fixture-task",
                "generation_references": [{
                    "kind": "edit_base", "path": "source.png", "sha256": source_sha,
                    "child": "B1", "source_id": "source_00", "purpose": "Edit original photograph", "evidence_ids": [],
                }, {"kind": "product_evidence", "path": "support.png", "sha256": hashlib.sha256(support.read_bytes()).hexdigest(),
                    "child": "B1", "source_id": "source_01", "purpose": "Verify drawer side", "evidence_ids": []}],
            }
            with (
                patch("core.image_generation_executor.assert_imagegen_prompt_preflight"),
                patch("core.image_generation_executor.load_provider_policy", return_value={}),
                patch("core.image_generation_executor.provider_run_circuit_open", return_value=False),
                patch("core.image_generation_executor.provider_runtime_circuit_key", return_value="provider:a"),
                patch("core.image_generation_executor.assert_provider_allowed"),
                patch("core.image_generation_executor.image_provider_supports_multiple_references", side_effect=lambda name, count: name == "a" and count == 2),
                patch("core.image_generation_executor.generate_with_provider_retries", return_value=receipt) as generate,
                patch("core.image_generation_executor._record_generation_progress"),
                patch("core.image_generation_executor._record_provider_event_audit_only"),
            ):
                generate_one(task, plugin=_Plugin())
            from core.image_reference_context import reference_prompt
            text = reference_prompt(task['generation_references'], design_transfer=[])
            self.assertIn('Attachment 2: product_evidence', text)
            self.assertNotIn('Attachment 3',text)
            from core import image_provider_transport as transport
            audit = {}
            spec = transport.ImageProviderSpec(name="a", display="a", url="https://invalid.example", api_type="openai_images_edit",
                key_env="FIXTURE_ONLY", model="fixture", protocol_profile={"request_size": "1024x1024", "quality": "low"})
            with patch.object(transport, "_image_provider_spec", return_value=spec), patch.object(
                transport.api_registry, "image_provider_supports_multiple_references", return_value=True,
            ), patch.object(transport, "_generate_with_openai_images_edit", return_value=b"candidate") as send:
                transport.generate_with_registry_image_provider(provider_name="a", image_inputs=[source.read_bytes(), support.read_bytes()],
                    prompt="fixture", request_id="fixture-request", request_audit=audit)
            sent = send.call_args.kwargs["image_inputs"]
            self.assertEqual([source.read_bytes(),support.read_bytes()],sent)
            self.assertEqual([hashlib.sha256(data).hexdigest() for data in sent], [row["sent_sha256"] for row in audit["inputs"]])
            self.assertEqual([source_sha, hashlib.sha256(support.read_bytes()).hexdigest()], [row['original_sha256'] for row in audit['inputs']])
            from core.candidate_state import commit_candidate_output, current_candidate, CandidateStateError
            from core.io import read_json, write_json
            from tests.publication_resize_fixture import fixture_processing
            prompt_path = job / 'prompt.txt'; prompt_path.write_text('fixture', encoding='utf-8')
            runtime = {**task, 'provider': 'a', 'source_path': 'source.png', 'source_sha256': source_sha,
                'output_dir': '.', 'input_revision_id': 'fixture-input', 'request_audit': audit,
                'prompt_path': str(prompt_path), 'task_prompt_fingerprint': 'fixture-prompt',
                'request_prompt_fingerprint': hashlib.sha256(b'fixture').hexdigest()}
            native = native_bytes((1600, 1600))
            with patch('core.candidate_state.upscale_for_publication', return_value=(native, fixture_processing(native))):
                committed = commit_candidate_output(job, runtime, native)
            self.assertEqual(committed['candidate_sha256'], current_candidate(job, runtime)['candidate_sha256'])
            manifest_path = job / 'reports/candidate_manifests/B1/func/fixture-task/candidate0.json'
            manifest = read_json(manifest_path)
            from copy import deepcopy
            for error in ('missing', 'wrong_order'):
                altered = deepcopy(manifest)
                if error=='missing':altered['request_audit']['inputs'].pop()
                else:altered['request_audit']['inputs'].reverse()
                write_json(manifest_path, altered)
                with self.assertRaises(CandidateStateError): current_candidate(job, runtime)
            write_json(manifest_path, manifest)
            with patch.object(transport, "_image_provider_spec", return_value=spec), patch.object(
                transport.api_registry, "image_provider_supports_multiple_references", return_value=False,
            ), patch.object(transport, "_generate_with_openai_images_edit") as unsupported:
                with self.assertRaises(ProviderConfigurationError):
                    transport.generate_with_registry_image_provider(provider_name="a", image_inputs=[source.read_bytes(), support.read_bytes()], prompt="fixture")
                unsupported.assert_not_called()
        self.assertEqual("a", generate.call_args.kwargs["provider_name"])
        self.assertEqual(1, generate.call_count)

    def test_failed_primary_uses_fallback_and_unknown_resends_are_durable(self) -> None:
        from core.image_response import begin_response, submit_response, save_response, response_directory, response_submission_metrics, resolve_response
        from core.io import read_json
        for unknown, failures in ((False, 1), (True, 1)):
            with self.subTest(unknown=unknown, failures=failures), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "source.png"
                from tests.image_boundary_fixture import native_bytes
                source.write_bytes(native_bytes())
                task = {"job_dir": tmp, "output_path": str(Path(tmp)/'candidate.png'), "prompt": "prompt",
                    "providers": ["primary", "fallback-a"], "child_provider_reserve": ["other-primary", "fallback-b"],
                    "execution_profile": "reference_edit_soft_lock", "child": "B1", "role": "func",
                    "logical_task_id": "generate:B1:func", "provider_attempts": {},
                    "task_fingerprint": "fixture-task", "generation_references": []}
                calls = []
                def request(**kwargs):
                    name, audit = kwargs['provider_name'], kwargs['request_audit']
                    calls.append(name)
                    receipt = begin_response(response_directory(task), provider=name, audit=audit)
                    submit_response(receipt, audit)
                    if len(calls) <= failures:
                        if unknown:
                            raise ProviderTransportError(name, 'HTTP 524: remote outcome unknown', ambiguous=True)
                        from core.image_response import finish_response
                        finish_response(receipt, 'known_failure')
                        raise ProviderContentError(name, 'invalid content')
                    save_response(receipt, source.read_bytes(), audit)
                    return receipt
                with (
                    patch('core.image_generation_executor.image_provider_fallback_only', side_effect=lambda name: name.startswith('fallback')),
                    patch('core.api_registry.image_provider_physical_identity', side_effect=lambda name: {
                        'url': ('https://backup.invalid/v1' if name == 'fallback-b' else 'https://primary.invalid/v1'),
                        'key_env': 'ALTERNATE' if name in {'fallback-b', 'other-primary'} else 'PRIMARY',
                    }),
                    patch('core.image_generation_executor.reserve_image'),
                    patch('core.image_generation_executor.release_image'),
                    patch('core.image_generation_executor.generation_reference_primary_path', return_value=source),
                    patch('core.image_generation_executor.generation_reference_sources', return_value=[{
                        'kind':'edit_base','path':source,'source_id':'source_00','sha256':'a'*64,'purpose':'Product evidence','evidence_ids':[]}]),
                    patch('core.image_generation_executor.assert_imagegen_prompt_preflight'),
                    patch('core.image_generation_executor.provider_run_circuit_open', return_value=False),
                    patch('core.image_generation_executor.assert_provider_allowed'),
                    patch('core.image_generation_executor.generate_with_provider_retries', side_effect=request),
                    patch('core.image_generation_executor._record_generation_progress'),
                    patch('core.image_generation_executor._record_provider_event_audit_only'),
                ):
                    if unknown:
                        with self.assertRaises(ProviderTransportError):generate_one(task, plugin=_Plugin())
                        with self.assertRaises(ProviderTransportError):generate_one({**task, 'request_outcome': ''}, plugin=_Plugin())
                        self.assertEqual(1, len(calls))
                        receipt=next(response_directory(task).glob('*.json'))
                        resolve_response(Path(tmp),str(receipt),action='approve_one_resend',reason='One explicit fixture replacement')
                    result = generate_one(task, plugin=_Plugin())
                    self.assertEqual('fallback-a' if unknown else 'fallback-b', result['provider'])
                    self.assertEqual(task['logical_task_id'], result['logical_task_id'])
                    self.assertNotIn('request_outcome', result)
                    count = len(calls)
                    self.assertEqual(count, response_submission_metrics(Path(tmp))['image_provider_submission_count'])
                    generate_one(task, plugin=_Plugin())  # Saved paid response: no resend.
                    self.assertEqual(count, len(calls))
                    self.assertEqual(count, response_submission_metrics(Path(tmp))['image_provider_submission_count'])
                self.assertEqual('primary', calls[0])
                self.assertTrue(all(name.startswith('fallback') for name in calls[1:]))
                receipts = [read_json(p) for p in response_directory(task).glob('*.json')]
                self.assertEqual(len(calls), response_submission_metrics(Path(tmp))['image_provider_submission_count'])
                self.assertEqual(1, len({r['request_audit']['logical_task_id'] for r in receipts}))
                self.assertEqual(1, sum(r['status'] == 'received' for r in receipts))
                self.assertEqual(1 if unknown else 0,
                    sum(r.get('resolution', {}).get('action') == 'approve_one_resend' for r in receipts))

    def test_moderation_rejection_does_not_poison_physical_provider_circuit(self) -> None:
        error = ImageGenerationError(
            "highwayapi_gpt_image_2 HTTP 400: moderation_blocked; rejected by the safety system"
        )
        normalized = normalize_provider_error("highwayapi_gpt_image_2", error)
        self.assertIsInstance(normalized, ProviderContentError)
        self.assertEqual("content", provider_failure_class(normalized))

        # Explicit authentication/configuration status wins even when a
        # provider message also contains a generic transport phrase.
        error = ImageGenerationError("request failed: HTTP 403: invalid api key; read timed out")
        normalized = normalize_provider_error("provider-a", error)
        self.assertIsInstance(normalized, ProviderConfigurationError)
        self.assertEqual("configuration", provider_failure_class(normalized))

        from core.image_provider_transport import _raise_image_rejection
        from core.image_provider_common import ProviderTransportError
        with self.assertRaises(ProviderTransportError) as busy:
            _raise_image_rejection('qc_yc_fixed', '{"error":{"code":"image_account_selection_timeout","type":"invalid_request_error"}}', 400)
        self.assertEqual('transient', provider_failure_class(busy.exception))
        self.assertFalse(busy.exception.ambiguous)
        with self.assertRaises(ProviderConfigurationError):
            _raise_image_rejection('qc_yc_fixed', '{"error":{"code":"invalid_api_key"}}', 400)
        self.assertEqual('configuration', provider_failure_class(normalize_provider_error(
            'qc_yc_fixed', ImageGenerationError('HTTP 400: invalid image size'))))

    def test_explicit_revision_recovers_corrupt_state_and_uses_an_alternate_provider(self) -> None:
        task = current_image_task("main", category_id="bed_frame")
        captured: dict = {}

        def assign(rows: list[dict]) -> list[dict]:
            captured.update(rows[0])
            return rows

        def execute(rows: list[dict], **_kwargs: object) -> tuple[list[dict], list[dict]]:
            prompt_path = Path(rows[0]["job_dir"]) / rows[0]["prompt_path"]
            captured["revision_prompt_exists"] = prompt_path.is_file()
            captured["revision_prompt_text"] = prompt_path.read_text(encoding="utf-8")
            captured["revision_prompt_sha"] = hashlib.sha256(prompt_path.read_bytes()).hexdigest()
            return [{
                **rows[0], "provider": "healthy", "provider_attempts": {"healthy": 1},
                "provider_attempts_exact": True,
            }], []

        with tempfile.TemporaryDirectory() as tmp:
            prompt_artifact = current_prompt_artifact(tmp, task)
            candidate0 = Path(tmp) / task["output_dir"] / f"{task['task_fingerprint']}.candidate0.png"
            candidate0.parent.mkdir(parents=True, exist_ok=True)
            candidate0.write_bytes(b"owned candidate zero")
            with (
                patch("core.image_generation.load_job", return_value={}),
                patch("core.image_generation._load_generation_env"),
                patch("core.image_generation.require_current_image_branch"),
                patch("core.image_generation.read_image_prompts", return_value=prompt_artifact),
                patch("core.image_generation.read_image_tasks", return_value={"tasks": [task]}),
                patch("core.image_generation.current_candidate", side_effect=[
                    CandidateStateError("current manifest is corrupt"),
                    {
                        "candidate_revision": 1, "candidate_sha256": "sha", "candidate_path": "candidate.png",
                        "provider_name": "healthy", "provider_physical": "physical",
                        "task_prompt_fingerprint": "task-prompt", "request_prompt_fingerprint": "request-prompt",
                        "transport_attempt": 1, "provider_attempts": {"healthy": 1},
                    },
                ]),
                patch("core.image_generation.provider_order", return_value=["healthy"]),
                patch("core.image_generation._generation_execution_revision", return_value="exec"),
                patch("core.image_generation._runtime_generation_references", return_value=task['generation_references']),
                patch("core.image_generation.apply_role_provider_policy"),
                patch("core.image_generation.eligible_imagegen_providers", side_effect=lambda _prompt, providers: providers),
                patch("core.image_generation.assign_provider_pool", side_effect=assign),
                patch("core.image_generation._execute", side_effect=execute),
            ):
                result = run_image_revision(
                    job_dir=tmp, plugin=_Plugin(), child="B1", role="main", reason="human revision", revision_mode="full_redraw",
                )
        self.assertEqual(str(Path(tmp).resolve()), captured["job_dir"])
        self.assertEqual(1, len(captured["generation_references"]))
        self.assertEqual(1, captured["candidate_revision"])
        self.assertEqual("full_redraw", result["revision_mode"])
        self.assertTrue(str(captured["output_path"]).endswith(".candidate1.png"))
        self.assertTrue(captured["revision_prompt_exists"])
        self.assertIn("human revision", captured["revision_prompt_text"])
        self.assertIn("Requested change: human revision", captured["revision_prompt_text"])
        self.assertEqual(task["generation_references"],captured["generation_references"])
        self.assertNotIn("SOURCE EDIT REPLACEMENT REQUEST",captured["revision_prompt_text"])
        self.assertEqual(captured["request_prompt_fingerprint"], captured["revision_prompt_sha"])
        self.assertEqual(1, captured["transport_attempt"])
        self.assertEqual({}, captured["provider_attempts"])
        self.assertEqual({"healthy": 1}, result["tasks"][0]["provider_attempts"])

        alternate: dict = {}
        with tempfile.TemporaryDirectory() as tmp:
            prompt_artifact = current_prompt_artifact(tmp, task)

            def assign_alternate(rows: list[dict]) -> list[dict]:
                return [{
                    **rows[0],
                    "providers": ["old-provider", "new-provider"],
                    "child_provider_reserve": ["reserve-provider"],
                }]

            def capture_alternate(rows: list[dict], **_kwargs: object) -> tuple[list[dict], list[dict]]:
                alternate.update(rows[0])
                return [], [{"task_status": "retryable", "error": "probe only"}]

            with (
                patch("core.image_generation.load_job", return_value={}),
                patch("core.image_generation._load_generation_env"),
                patch("core.image_generation.require_current_image_branch"),
                patch("core.image_generation.read_image_prompts", return_value=prompt_artifact),
                patch("core.image_generation.read_image_tasks", return_value={"tasks": [task]}),
                patch("core.image_generation.current_candidate", return_value={
                    "candidate_revision": 0,
                    "provider_name": "old-provider", "candidate_sha256": "b" * 64, "candidate_path": "previous.png",
                }),
                patch("core.image_generation.provider_order", return_value=[
                    "old-provider", "new-provider", "reserve-provider",
                ]),
                patch("core.image_generation._generation_execution_revision", return_value="exec"),
                patch("core.image_generation._runtime_generation_references", return_value=task["generation_references"]),
                patch("core.image_generation.apply_role_provider_policy"),
                patch("core.image_generation.eligible_imagegen_providers", side_effect=lambda _prompt, providers: providers),
                patch("core.image_generation.assign_provider_pool", side_effect=assign_alternate),
                patch("core.image_generation._execute", side_effect=capture_alternate),
            ):
                run_image_revision(
                    job_dir=tmp, plugin=_Plugin(), child="B1", role="main",
                    reason="declared new edit revision",
                )
        self.assertEqual(["old-provider", "new-provider"], alternate["providers"])
        self.assertEqual(["reserve-provider"], alternate["child_provider_reserve"])
        self.assertEqual("b" * 64, alternate["edit_base_sha256"])
        self.assertEqual(task["source_sha256"], alternate["source_sha256"])
        self.assertEqual(["edit_base", "product_evidence"], [ref["kind"] for ref in alternate["generation_references"]])
        self.assertIn("Repair the selected candidate", alternate["prompt"])
        self.assertNotIn("-> canvas", alternate["prompt"])
        self.assertNotIn("Canvas positions", alternate["prompt"])
        self.assertNotIn("no style authority", alternate["prompt"])
        self.assertIn("Selected candidate: retain its design", alternate["prompt"])
        from core.image_prompt_compiler import compile_task_prompt
        for role in ("func", "size"):
            target = current_image_task(role)
            target["generation_references"] = alternate["generation_references"]
            prompt = compile_task_prompt(task=target, targeted_edit=True)
            self.assertNotIn("-> canvas", prompt)
            self.assertNotIn("Creative treatment:", prompt)
            self.assertIn("text_color = #303634", prompt)
            self.assertIn("Preserve:", prompt)
            if role == "func":
                self.assertIn("Adjustable Shelf", prompt)
        from core.image_task_inputs import role_art_direction
        photography = {'lighting': 'soft_daylight', 'exposure': 'balanced'}
        for role, environment, policy, canvas in (
            ('main', 'designed_environment', 'white_background', True),
            ('func', 'graphic_canvas', '', True),
            ('main', 'designed_environment', 'product_first_lifestyle', False),
            ('scene', 'designed_environment', '', False),
        ):
            target = current_image_task(role)
            target['category_image_policy']['main_image_policy'] = policy
            target['image_direction']['environment_mode'] = environment
            target['family_art_direction']['photography_direction'] = photography
            required = role_art_direction(target['family_art_direction'], target['image_direction'], role,
                main_policy=policy)['photography_direction']
            prompt = compile_task_prompt(task=target)
            self.assertTrue(all(f'{key} = {value}' in prompt for key, value in required.items()))
            if canvas:
                self.assertEqual({'lighting': 'source', 'exposure': 'source'}, required)
                self.assertIn("edit-base light direction, exposure, clarity", prompt)
                self.assertIn('source-visible material detail', prompt)
            else:
                self.assertEqual(photography, required)
                self.assertIn('lighting = soft_daylight', prompt)

    def test_configuration_failure_opens_run_circuit(self) -> None:
        error = ProviderConfigurationError("bad", "401")
        with patch.object(routing, "_generate_with_provider_deadline", side_effect=error):
            with self.assertRaises(ProviderConfigurationError):
                routing.generate_with_provider_retries(provider_name="bad", image_input_paths=[], prompt="x")
        self.assertTrue(provider_run_circuit_open(routing.provider_runtime_circuit_key("bad")))
        self.assertEqual("retryable", _generation_failure_status(error))
        reset_provider_run_circuits()
        circuit = routing.provider_runtime_circuit_key("bad")

        class _Slot:
            def __enter__(self) -> None:
                open_provider_run_circuit(circuit)

            def __exit__(self, *_args: object) -> None:
                return None

        with (
            patch.object(routing, "provider_concurrency_slot", return_value=_Slot()),
            patch.object(routing, "_generate_with_provider_deadline") as request,
        ):
            with self.assertRaisesRegex(ProviderConfigurationError, "waited for a concurrency slot"):
                routing.generate_with_provider_retries(provider_name="bad", image_input_paths=[], prompt="x")
        request.assert_not_called()

        # configuration cooldown expires when credential revision changes
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp) / "job"
            output = job / "images" / "generated" / "candidate.png"
            task = {
                "category_id": "bed_frame", "role": "scene", "logical_task_id": "generate:B1:scene",
                "job_dir": str(job), "output_path": str(output),
            }
            first = SimpleNamespace(name="p", api_key="secret-a", bearer_token="")
            second = SimpleNamespace(name="p", api_key="secret-b", bearer_token="")
            with (
                patch.object(routing, "image_provider_entries", return_value=[first]),
                patch.object(routing, "image_provider_physical_identity", return_value={"url": "https://example.test", "model": "image"}),
            ):
                first_revision = routing._provider_configuration_revision("p")
                first_circuit = routing.provider_runtime_circuit_key("p")
                routing.record_provider_transport_attempt_event(
                    output_path=output,provider='p',task=task,attempt=1,
                    status='configuration_failure',failure_class='configuration')
                self.assertTrue(routing._global_provider_cooldown_active('p'))
            from core.model_call_health import model_call_health_ledger_path
            ledger_path=model_call_health_ledger_path()
            self.assertNotIn("secret-a", ledger_path.read_text(encoding="utf-8"))
            with (
                patch.object(routing, "image_provider_entries", return_value=[second]),
                patch.object(routing, "image_provider_physical_identity", return_value={"url": "https://example.test", "model": "image"}),
            ):
                self.assertNotEqual(first_revision, routing._provider_configuration_revision("p"))
                self.assertNotEqual(first_circuit, routing.provider_runtime_circuit_key("p"))
                self.assertFalse(routing._global_provider_cooldown_active('p'))


    def test_single_transient_failure_does_not_collapse_global_provider_pool(self) -> None:
        from core import model_call_health as health
        from tests.transient_vision_fixture import verify_repeat_cooldown
        verify_repeat_cooldown(self)
        with patch.object(health.time, 'monotonic', return_value=0):
            health.record_provider_run_result('probe-fixture', 'timeout_failure')
            health.record_provider_run_result('probe-fixture', 'timeout_failure')
            self.assertTrue(health.provider_run_circuit_open('probe-fixture'))
        with patch.object(health.time, 'monotonic', return_value=181):
            self.assertTrue(health.admit_provider_probe('probe-fixture'))
            self.assertFalse(health.admit_provider_probe('probe-fixture'))
            health.record_provider_run_result('probe-fixture', 'success')
            self.assertFalse(health.provider_run_circuit_open('probe-fixture'))
            health.open_provider_run_circuit('hard-fixture')
            self.assertFalse(health.admit_provider_probe('hard-fixture'))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "health.json"
            updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            write_json(path, {"entries": {
                "image_generation|p|image": {
                    "last_status": "transport_failure", "last_updated": updated,
                    "recent_events": [{"status": "transport_failure"}],
                },
            }})
            with patch("core.model_call_health.model_call_health_ledger_path", return_value=path):
                self.assertFalse(model_provider_cooldown_active(scope="image_generation", provider="p", model="image"))

    def test_timeout_ends_provider_attempts_and_opens_run_circuit(self) -> None:
        with patch.object(routing, "_generate_with_provider_deadline") as transport:
            with self.assertRaisesRegex(ImageGenerationError, "deadline expired"):
                routing.generate_with_provider_retries(provider_name="budget-test", image_input_paths=[], prompt="x", total_timeout_seconds=0)
            transport.assert_not_called()
            self.assertFalse(provider_run_circuit_open(routing.provider_runtime_circuit_key("budget-test")))
        with (
            patch.object(routing.time, "monotonic", return_value=100.0),
            patch.object(routing, "provider_concurrency_slot") as slot,
            patch.object(routing, "_generate_with_provider_deadline", return_value=b"image") as transport,
        ):
            routing.generate_with_provider_retries(provider_name="budget-test", image_input_paths=[], prompt="x", total_timeout_seconds=60)
            self.assertLessEqual(transport.call_args.kwargs["timeout_seconds"], 60)
            self.assertLessEqual(slot.call_args.kwargs["deadline"], 105)
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp) / "job"
            output = job / "images" / "generated" / "candidate.png"
            task = {
                "category_id": "bed_frame", "role": "scene", "logical_task_id": "generate:B1:scene",
                "candidate_revision": 0, "job_dir": str(job), "output_path": str(output),
            }
            statuses: list[str] = []

            def observe(provider: str, attempt: int, *, status: str, **details: object) -> None:
                statuses.append(status)
                routing.record_provider_transport_attempt_event(
                    output_path=output, provider=provider, task=task, attempt=attempt,
                    status=status, duration_seconds=details.get("duration_seconds"),
                    error=str(details.get("error") or ""),
                    failure_class=str(details.get("failure_class") or ""),
                )

            with (
                patch.object(routing, "provider_attempts", return_value=2),
                patch.object(routing, "provider_retry_delay_seconds", return_value=0),
                patch.object(routing, "provider_timeout_seconds", return_value=30),
                patch.object(routing, "provider_concurrency_slot") as slot,
                patch.object(routing, "_generate_with_provider_deadline", side_effect=ProviderTransportError("p", "timeout", status="timeout_failure")) as call,
            ):
                slot.return_value.__enter__.return_value = None
                with self.assertRaises(ProviderTransportError):
                    routing.generate_with_provider_retries(
                        provider_name="p", image_input_paths=[], prompt="x",
                        total_timeout_seconds=30, attempt_observer=observe,
                    )
            self.assertEqual(["started", "timeout_failure", "started", "timeout_failure"], statuses)
            self.assertEqual(2, call.call_count)
            self.assertTrue(provider_run_circuit_open(routing.provider_runtime_circuit_key("p")))
            from core.model_call_health import model_call_health_ledger_path
            from core.io import read_json
            entry=next(iter(read_json(model_call_health_ledger_path())['entries'].values()))
            self.assertEqual(2,entry['attempts'])
            self.assertEqual({},entry['active_attempts'])
            self.assertEqual('timeout_failure',entry['last_status'])
            self.assertTrue(routing._global_provider_cooldown_active('p'))
            routing.record_provider_transport_attempt_event(
                output_path=output, provider="p", task=task, attempt=2, status="started",
            )
            entry=next(iter(read_json(model_call_health_ledger_path())['entries'].values()))
            self.assertEqual('timeout_failure',entry['last_status'])
            self.assertTrue(entry['active_attempts'])

        from core import vision_gemini_client as vision
        clients = [{"name": name, "model": "gemini", "protocol": "openai", "api_key": name,
                    "base_url": f"https://{name}.example/v1", "key_env": name.upper()}
                   for name in ("timeout-primary", "timeout-reserve")]
        good = json.dumps({"choices": [{"message": {"content": "good"}}]})
        for arguments, total, expected in (({"timeout_seconds": 60}, 90, [60, 30]), ({}, 300, [180, 120])):
            reset_provider_run_circuits()
            clock, timeouts, events = [100.0], [], []

            def respond(_url, _payload, **kwargs):
                kwargs['on_submit']()
                timeouts.append(kwargs["timeout_seconds"])
                if len(timeouts) == 1:
                    clock[0] += kwargs["timeout_seconds"]
                    raise TimeoutError("primary timed out")
                return good

            with (
                patch.object(vision, "gemini_clients", return_value=clients),
                patch.object(vision, "ordered_gemini_clients", return_value=clients),
                patch.object(vision, "model_provider_cooldown_active", return_value=False),
                patch.object(vision, "_record_vision_model_event"),
                patch.object(vision.time, "monotonic", side_effect=lambda: clock[0]),
                patch.object(vision, "provider_concurrency_slot"),
                patch.object(vision, "_post_json_once", side_effect=respond),
                patch.dict("os.environ", {"AMAZON_FACTORY_VISUAL_PLANNER_TIMEOUT_SECONDS": "180"}),
            ):
                self.assertEqual("good", vision.gemini_stream_generate("fixture", [], client_scope="visual_planning",
                    total_timeout_seconds=total,  attempt_observer=events.append, **arguments))
            self.assertEqual(expected, timeouts)
            self.assertEqual([0, 1, 2], [event["physical_request_count"] for event in events if event.get("event") == "request_count"])

    def test_revision_exceeding_all_route_limits_waits_for_changed_input(self) -> None:
        task = current_image_task("main", category_id="bed_frame")
        with tempfile.TemporaryDirectory() as tmp:
            prompt_artifact = current_prompt_artifact(tmp, task)
            with (
                patch("core.image_generation.load_job", return_value={}),
                patch("core.image_generation._load_generation_env"),
                patch("core.image_generation.require_current_image_branch"),
                patch("core.image_generation.read_image_prompts", return_value=prompt_artifact),
                patch("core.image_generation.read_image_tasks", return_value={"tasks": [task]}),
                patch("core.image_generation.current_candidate", return_value={}),
                patch("core.image_generation.provider_order", return_value=["p"]),
                patch("core.image_generation._generation_execution_revision", return_value="exec"),
                patch("core.image_generation._runtime_generation_references", return_value=task["generation_references"]),
                patch("core.image_generation.apply_role_provider_policy"),
                patch("core.image_generation.eligible_imagegen_providers", return_value=[]),
                patch("core.image_generation._execute") as execute,
            ):
                from core.image_generation import unissued_redraw_evidence
                intent=dict(revision_mode='full_redraw',task_fingerprint=task['task_fingerprint'],revision=0,reason='missing provider capability')
                original=unissued_redraw_evidence(Path(tmp),task,intent)
                self.assertIsNotNone(original)
                self.assertEqual(original,unissued_redraw_evidence(Path(tmp),task,intent))
                result = run_image_revision(
                    job_dir=tmp, plugin=_Plugin(), child="B1", role="main", reason="missing provider capability",revision_mode="full_redraw",
                )
                self.assertIsNone(unissued_redraw_evidence(Path(tmp),task,intent))
            from core.image_response import receipt_work
            state=dict(status="blocked",next_action="repair_input",remote_request_allowed=False,
                       request_outcome=result["failures"][0]["task"]["request_outcome"])
            prompt=prompt_artifact["prompts"][0]["prompt"]
            self.assertEqual("blocked_task",receipt_work(Path(tmp),task,prompt,state)[0])
            self.assertEqual("awaiting_receipt",receipt_work(Path(tmp),task,prompt,{**state,"request_outcome":"unknown"})[0])
        self.assertEqual([], result["tasks"])
        self.assertEqual("generation_prompt_length", result["failures"][0]["failure_owner"])
        self.assertEqual("blocked", result["failures"][0]["task_status"])
        self.assertEqual("not_sent", result["failures"][0]["task"]["request_outcome"])
        execute.assert_not_called()

        # provider content failure is retryable for logical task
        task = {"logical_task_id": "generate:B1:func", "child": "B1", "role": "func", "providers": ["p"]}
        with patch("core.image_generation.generate_one", side_effect=ProviderContentError("p", "invalid returned pixels")):
            completed, failures = _execute([task], plugin=_Plugin(), workers=1)
        self.assertEqual([], completed)
        self.assertEqual(1, len(failures))
        self.assertEqual("retryable", failures[0]["task_status"])
        unknown = ProviderTransportError("p", "remote result not received", ambiguous=True)
        self.assertEqual("review", _generation_failure_status(unknown))
        with patch.object(routing, "_generate_with_provider_deadline", side_effect=unknown) as transport:
            with self.assertRaises(ProviderTransportError):
                routing.generate_with_provider_retries(provider_name="p", image_input_paths=[], prompt="x")
        self.assertEqual(1, transport.call_count)
        with patch("core.image_generation.generate_one", return_value=task):
            with self.assertRaisesRegex(OSError, "state write"):
                _execute([task], plugin=_Plugin(), workers=1,
                         on_success=lambda _task: (_ for _ in ()).throw(OSError("state write")))
        from core.image_provider_common import provider_concurrency_limit
        with patch.dict("os.environ", {"AMAZON_FACTORY_IMAGEGEN_PROVIDER_CONCURRENCY": "invalid"}):
            self.assertGreater(provider_concurrency_limit("test_unconfigured_provider"), 0)


    def test_batch_requeues_capacity_without_failing_logical_task(self) -> None:
        task = {"logical_task_id": "generate:B1:scene", "child": "B1", "role": "scene", "providers": ["p"]}
        from core import image_resources as resources
        with tempfile.TemporaryDirectory() as directory, patch.object(resources,'_LEDGER',Path(directory)/'leases.json'), patch.object(
                resources,'response_directory',return_value=Path(directory)/'response'), patch.object(resources,'record_progress'), patch.object(
                resources,'_system_memory_bytes',return_value=(16*1024**3,10*1024**3)):
            bound={**task,'job_dir':directory}
            lease=resources.reserve_image(bound)
            with self.assertRaises(ProviderQueueUnavailable) as denied:
                resources.reserve_image(bound,local=True)
            self.assertTrue(resources.image_capacity_waiting(denied.exception,bound,True))
            resources.release_image(bound,lease)
            self.assertFalse(resources.image_capacity_waiting(denied.exception,bound,True))
        saved = {**task, 'raw_response_path': 'paid-receipt.json', 'provider': 'p'}
        with patch('core.image_generation.generate_one', return_value=saved) as remote, patch(
                'core.image_generation.finalize_candidate', side_effect=[ProviderQueueUnavailable('host_image_memory', 'busy'), saved]) as local:
            completed, failures = _execute([task], plugin=_Plugin(), workers=1)
        self.assertEqual([], failures)
        self.assertEqual([saved], completed)
        self.assertEqual(1, remote.call_count)
        self.assertEqual(2, local.call_count)
        with patch('core.image_generation.generate_one', return_value=saved) as remote, patch(
                'core.image_generation.finalize_candidate', side_effect=ProviderQueueUnavailable('host_image_memory', 'busy')), patch(
                'core.image_generation._capacity_stall_budget_seconds', return_value=0):
            completed, failures = _execute([task], plugin=_Plugin(), workers=1)
        self.assertEqual('generation_local_capacity', failures[0]['failure_owner'])
        self.assertEqual(1, remote.call_count)
        with patch("core.image_generation.generate_one", side_effect=[
            ProviderQueueUnavailable("p", "busy"), ProviderQueueUnavailable("p", "busy"),
            ProviderQueueUnavailable("p", "busy"), {**task, "provider": "p"},
        ]) as call:
            completed, failures = _execute([task], plugin=_Plugin(), workers=1)
        self.assertEqual(4, call.call_count)
        self.assertEqual(1, len(completed))
        self.assertEqual([], failures)
        with (
            patch("core.image_generation._capacity_stall_budget_seconds", return_value=0),
            patch("core.image_generation.generate_one", side_effect=ProviderQueueUnavailable("p", "busy")) as call,
        ):
            completed, failures = _execute([task], plugin=_Plugin(), workers=1)
        self.assertEqual([], completed)
        self.assertEqual(1, call.call_count)
        self.assertEqual("retryable", failures[0]["task_status"])
        self.assertEqual("generation_provider_capacity", failures[0]["failure_owner"])
        waiting = {"logical_task_id": "generate:B1:size", "child": "B1", "role": "size", "providers": ["p"]}
        active = {"logical_task_id": "generate:B1:scene", "child": "B1", "role": "scene", "providers": ["p"]}
        with (
            patch("core.image_generation._capacity_stall_budget_seconds", return_value=0),
            patch(
                "core.image_generation.generate_one",
                side_effect=[ProviderQueueUnavailable("p", "busy"), {**active, "provider": "p"}, {**waiting, "provider": "p"}],
            ) as call,
        ):
            completed, failures = _execute([waiting, active], plugin=_Plugin(), workers=1)
        self.assertEqual(3, call.call_count)
        self.assertEqual({"scene", "size"}, {row["role"] for row in completed})
        self.assertEqual([], failures)

        from core import vision_gemini_client as vision
        from contextlib import contextmanager
        primary = {"name": "queue-primary", "model": "gemini-3.8", "protocol": "openai", "api_key": "account-a",
                   "base_url": "https://queue.example/v1", "key_env": "QUEUE_A"}
        clients = [primary, {**primary, "name": "queue-alias", "model": "gemini-3.7"},
                   {**primary, "name": "queue-reserve", "api_key": "account-b", "key_env": "QUEUE_B"}]
        events, resources = [], []
        busy = vision._vision_resource(primary)[1]

        def reply(*args,on_submit,**kwargs):
            on_submit()
            return json.dumps({"choices":[{"message":{"content":"good"}}]})

        @contextmanager
        def slot(_provider, **kwargs):
            resources.append(kwargs["resource_key"])
            if kwargs["resource_key"] == busy:
                raise ProviderQueueUnavailable("queue-primary", "busy")
            yield

        with (
            patch.object(vision, "gemini_clients", return_value=clients),
            patch.object(vision, "ordered_gemini_clients", return_value=clients),
            patch.object(vision, "model_provider_cooldown_active", return_value=False),
            patch.object(vision, "_record_vision_model_event"),
            patch.object(vision, "provider_concurrency_slot", side_effect=slot),
            patch.object(vision, "_post_json_once", side_effect=reply) as post,
        ):
            self.assertEqual("good", vision.gemini_stream_generate("fixture", [], client_scope="visual_planning",
                total_timeout_seconds=90,  attempt_observer=events.append))
        self.assertEqual([busy, vision._vision_resource(clients[2])[1]], resources)
        self.assertEqual(1, post.call_count)
        self.assertEqual(["queue_unavailable", "success"], [event["status"] for event in events if event.get("event") != "request_count"])
        self.assertEqual([0, 0, 1], [event["physical_request_count"] for event in events if event.get("event") == "request_count"])
        from tests.christmas_recovery_fixture import verify_unsent_budget_and_account, verify_gateway_wait
        verify_unsent_budget_and_account(self)
        verify_gateway_wait(self)

if __name__ == "__main__":
    unittest.main()
