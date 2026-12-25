from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from core import api_registry, model_router
from core.vision_gemini_client import (
    _bounded_visual_planning_clients,
    _visual_transport_failure_domain,
    gemini_stream_generate,
    ordered_gemini_clients,
)
from core.vision_errors import VisionRequestError
from core.image_provider_common import ProviderQueueUnavailable


class ModelRouterTests(unittest.TestCase):
    def setUp(self):
        # These tests mock the network; real spending/lease admission is covered
        # separately by batch_fixture with a real SQLite ledger.
        paid=patch('core.batch_ledger.admit_paid_request',return_value='mock-network-admission')
        paid.start();self.addCleanup(paid.stop)
        import tempfile
        from pathlib import Path
        directory=tempfile.TemporaryDirectory();self.addCleanup(directory.cleanup)
        self.receipts=Path(directory.name)

    def test_visual_planning_uses_configured_sol_route(self) -> None:
        from pathlib import Path
        registry_path = Path(__file__).resolve().parents[1] / "configs/api_registry.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        planners = [row for row in registry["providers"] if row.get("scope") == "visual_planning"]
        keys = {row["key_env"]: "synthetic-" + row["name"] for row in planners if row.get("key_env")}
        with patch.dict("os.environ", {
            "AMAZON_FACTORY_API_REGISTRY": "", "AMAZON_FACTORY_API_REGISTRY_FILE": str(registry_path), **keys,
        }, clear=False):
            clients = model_router.clients_for_scope("visual_planning")
        self.assertCountEqual(
            [(row["name"], row["model"]) for row in planners if row.get("enabled", True)],
            [(client["name"], client["model"]) for client in clients],
        )
        sol = next(client for client in clients if client["name"] == "railway_gpt_62_sol_896_visual_planning")
        self.assertEqual("gpt-6.2-sol", sol["model"])
        from core.planning_lookup import original_route
        from hashlib import sha256
        from core.provider_policy import load_provider_policy
        import os
        # Replay a frozen registry with a retired planner, a renamed account and a permitted peer on the same gateway.
        base = next(row for row in planners if row['name'] == sol['name'])
        peer = dict(base, name='independent_peer', base_url='https://gateway.example/v1', api_key='peer-fixture', key_env='')
        retired = dict(peer, name='modelshare_gpt61_visual_planning', api_key='rotated-fixture')
        alias = dict(retired, name='old_backup', key_env='MODEL_SHARE_FIXED_API_KEY')
        anonymous = dict(retired, name='unnamed_backup', api_key='old-fixture')
        policy = load_provider_policy()
        accounts = dict(policy['forbidden_provider_accounts'])
        accounts['modelshare'] = [sha256(b'old-fixture').hexdigest()]
        frozen = dict(os.environ, AMAZON_FACTORY_API_REGISTRY=json.dumps([retired, alias, anonymous, peer]))
        with patch.object(api_registry, 'load_provider_policy', return_value=dict(policy, forbidden_provider_accounts=accounts)):
            self.assertEqual(['independent_peer'], [c['name'] for c in api_registry.model_clients_for_scope('visual_planning', settings=frozen)])
            self.assertIsNone(original_route(retired['name'], settings=frozen))
        import base64
        import io
        from PIL import Image
        from core.vision_gemini_client import _openai_chat_payload, _openai_responses_payload
        official = next(c for c in clients if c['name'] == 'openai_official_gpt62_sol_planning')
        pool = [c for c in clients if c['name'].startswith('subrouter_sol_')]
        configured = sorted((p for p in planners if p['name'].startswith('subrouter_sol_')
                             and p.get('enabled', True)), key=lambda p: p['priority'], reverse=True)
        self.assertEqual(len(configured), len({c['key_env'] for c in pool}))
        from contextlib import ExitStack
        from core.provider_policy import planning_nodes
        from core.model_call_health import planning_node_attempt
        nodes = planning_nodes(pool[0])
        self.assertEqual(7,len(nodes))
        self.assertTrue(all(planning_nodes(c)==nodes for c in pool))
        self.assertFalse(any(planning_nodes(c) for c in (official,sol,dict(pool[0],name='unrelated'))))
        with patch('core.model_call_health.model_call_health_ledger_path',return_value=self.receipts/'health.json'):
            with ExitStack() as stack:
                audit={}
                first=stack.enter_context(planning_node_attempt(nodes,whole=True,timeout=60,audit=audit))
                self.assertEqual('regional',nodes[first])
                with ExitStack() as peers:
                    others=[peers.enter_context(planning_node_attempt(nodes,whole=True,timeout=60,audit={}))
                            for _ in range(6)]
                    self.assertCountEqual(nodes,[first,*others])
                    audit['http_status']=524
                    stack.close()
                    with planning_node_attempt(nodes,whole=True,timeout=60,audit={}) as following:
                        self.assertNotEqual(first,following)
                    with planning_node_attempt(nodes,whole=False,timeout=60,audit={}) as short:
                        self.assertEqual(first,short)
        with patch('core.vision_gemini_client.model_health_scores',return_value={}), \
                patch('core.planning_lookup.verified_lookup',side_effect=lambda c:c==official):
            ranked = ordered_gemini_clients(clients[::-1],'',[],client_scope='visual_planning')
            self.assertEqual([c['name'] for c in configured] + [official['name'], sol['name']],
                             [c['name'] for c in ranked])
        with patch('core.vision_gemini_client.model_health_scores',return_value={configured[0]['name']:-1}):
            self.assertEqual(configured[1]['name'], ordered_gemini_clients(clients,'',[],client_scope='visual_planning')[0]['name'])
        with patch('core.vision_gemini_client.model_health_scores',return_value={official['name']:-1}), \
                patch('core.planning_lookup.verified_lookup',side_effect=lambda c:c==official):
            self.assertEqual(sol,ordered_gemini_clients([official,sol],'',[],client_scope='visual_planning')[0])
        self.assertEqual(('https://api.openai.com/v1', 'openai_responses', sol['model']),
                         (official['base_url'], official['protocol'], official['model']))
        refs = [self.receipts / f'{color}.png' for color in ('red', 'blue')]
        for path in refs:
            Image.new('RGB', (1600, 1200), path.stem).save(path)
        payload = _openai_chat_payload(sol['model'], 'Both references are required.', refs, sol)
        self.assertNotIn('reasoning_effort', payload)
        for client in pool:
            if client['protocol']=='openai_responses':
                req = _openai_responses_payload(client['model'], 'JSON', refs, client)
                self.assertEqual('xhigh', req['reasoning']['effort'])
                self.assertFalse(req['store'])
            else:
                req = _openai_chat_payload(client['model'], 'JSON', refs, client)
                self.assertEqual('xhigh', req['reasoning_effort'])
                self.assertIn('max_completion_tokens', req)
                self.assertNotIn('temperature', req)
        parts = payload['messages'][-1]['content']
        responses = _openai_responses_payload(official['model'], parts[0]['text'], refs, official)
        official_parts = responses['input'][-1]['content']
        self.assertEqual('Both references are required.', parts[0]['text'])
        self.assertEqual(parts[0]['text'], official_parts[0]['text'])
        for part, official_part, color in zip(parts[1:], official_parts[1:], ('red', 'blue'), strict=True):
            self.assertTrue(part['image_url']['url'] == official_part['image_url'], 'Planning attachment bytes differ')
            with Image.open(io.BytesIO(base64.b64decode(part['image_url']['url'].split(',', 1)[1]))) as ref:
                self.assertEqual((896, 672), ref.size)
                self.assertGreater(ref.getpixel((10,10))[0 if color=='red' else 2], 240)

        # registry requires explicit scope
        from tests.continuity_contract_fixture import verify_routes
        verify_routes(self)
        from tests.audit_recovery_fixture import verify_registry_contract
        verify_registry_contract(self)
        registry = {
            "providers": [
                {
                    "name": "ambiguous_model",
                    "family": "gemini",
                    "protocol": "openai",
                    "base_url": "https://ambiguous.example/v1",
                    "api_key": "test-key",
                    "model": "gemini-3.5-flash",
                    "capabilities": ["vision_input", "json_output"],
                }
            ]
        }

        with patch.dict("os.environ", {"AMAZON_FACTORY_API_REGISTRY": json.dumps(registry)}, clear=False):
            errors, _warnings = api_registry.validate_registry()

        self.assertTrue(any("requires explicit scope" in item["error"] for item in errors))
        future = {
            "name": "future_planner",
            "model": "future-vision-model",
            "protocol": "openai",
            "capabilities": ["vision_input", "json_output", "visual_planning"],
        }
        with patch.object(api_registry, "model_clients_for_scope", return_value=[future]):
            self.assertEqual([future], model_router.clients_for_scope("visual_planning"))

        image_registry = {
            "providers": [
                {
                    "name": name, "family": "image_generation", "scope": "image_generation",
                    "api_type": "openai_images_edit", "base_url": "https://shared.example/v1",
                    "key_env": key_env, "model": "gpt-image-2",
                    "protocol_profile": {"request_size": "1024x1024", "output_contract": "square"},
                    "capabilities": ["image_edit", "reference_image", "square_output"],
                    'allowed_roles': ['main','scene','func','size'], 'prompt_max_chars': 12000,
                    "enabled": True,
                }
                for name, key_env in (("first", "CXK_FIXED_API_KEY"), ("second", "KRIORA_FIXED_API_KEY"), ("other", "OTHER_KEY"))
            ]
        }
        with patch.dict("os.environ", {"AMAZON_FACTORY_API_REGISTRY": json.dumps(image_registry), "CXK_FIXED_API_KEY":"test1", "KRIORA_FIXED_API_KEY":"test2", "OTHER_KEY":"test3"}, clear=False):
            self.assertEqual(["first", "second"], api_registry.image_provider_names())
        from pathlib import Path
        registry = json.loads((Path(__file__).resolve().parents[1] / "configs/api_registry.json").read_text(encoding="utf-8"))
        rows = {row["name"]: row for row in registry["providers"]}
        sunburst = rows["cxk_gpt_image_25_sunburst"]
        self.assertEqual("gpt-image-2.5-sunburst", sunburst["model"])
        self.assertTrue(sunburst["enabled"])
        self.assertEqual(rows["cxk_fixed"]["key_env"], sunburst["key_env"])
        self.assertFalse(rows["lz_token_gpt_image_2"]["enabled"])
        import io
        from email import policy
        from email.parser import BytesParser
        from PIL import Image
        from unittest.mock import MagicMock
        from core import image_provider_transport as transport
        spec = transport.ImageProviderSpec(name=sunburst["name"], display="test", url="https://subrouter.ai/v1/images/edits",
            api_type="openai_images_edit", key_env="FIXTURE", api_key="test-only", model=sunburst["model"],
            request_size=sunburst["protocol_profile"]["request_size"], output_contract="square", protocol_profile=sunburst["protocol_profile"])
        images = []
        for color in ("white", "blue"):
            buffer = io.BytesIO()
            with Image.new("RGB", (32, 32), color) as image:
                image.save(buffer, format="PNG")
            images.append(buffer.getvalue())
        for response_model in (None, sunburst["model"]):
            from core.image_response import begin_response,submit_response,response_directory,response_binding
            task={'job_dir':str(self.receipts),'logical_task_id':'wire:'+str(response_model),
                'task_fingerprint':'fixture','prompt':'Exact fixture task'}
            audit={'response_binding':response_binding(task),'logical_task_id':task['logical_task_id'],
                   'image_node':'https://hk.orbitlink.me/v1/images/edits'}
            receipt=begin_response(response_directory(task),provider=spec.name,audit=audit)
            audit.update(attempt_id=receipt.stem,receipt_path=str(receipt))
            response = MagicMock()
            response.__enter__.return_value = response
            response.headers = {"x-request-id": "gateway-fixture"}
            response.read.side_effect = io.BytesIO(json.dumps({"model": response_model, "created": 123, "data": []}).encode()).read
            with patch.object(transport, "_image_provider_spec", return_value=spec), patch.object(
                    transport.api_registry, "image_provider_supports_multiple_references", return_value=True), patch.object(
                    transport.urllib.request, "urlopen", return_value=response) as send, patch.object(
                    transport, "_decode_image_response", return_value=b"candidate"):
                transport.generate_with_registry_image_provider(provider_name=spec.name, image_inputs=images,
                    prompt="Exact fixture task", request_audit=audit,
                    request_observer=lambda snapshot:submit_response(receipt,snapshot))
            request = send.call_args.args[0]
            self.assertEqual(audit['image_node'],request.full_url)
            self.assertEqual('hk.orbitlink.me',audit['endpoint']['host'])
            message = BytesParser(policy=policy.default).parsebytes(
                ("Content-Type: " + request.get_header("Content-type") + "\r\n\r\n").encode() + request.data)
            parts = list(message.iter_parts())
            fields = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                      for part in parts if not part.get_filename()}
            self.assertEqual(sunburst["model"].encode(), fields["model"])
            self.assertEqual(b"high", fields["quality"])
            self.assertNotIn("size",fields)
            self.assertNotIn("size",audit["request_fields"])
            self.assertEqual("1:1",audit["request_size"])
            files = [part.get_payload(decode=True) for part in parts if part.get_filename()]
            self.assertEqual(images, files)
            self.assertEqual(2, len(files))
            self.assertTrue(all(part.get_param("name", header="content-disposition") == "image[]" for part in parts if part.get_filename()))
            self.assertEqual("gateway-fixture", audit["remote_request_id"])
            self.assertEqual("gateway_reported_not_independently_verified" if response_model else "configured_alias_only",
                             audit["model_identity_verification"])


    def test_visual_planning_budget_keeps_cross_endpoint_fallback(self) -> None:
        clients = [
            {"name": name, "base_url": "https://subrouter.ai/v1", "protocol": "openai", "key_env": key}
            for name, key in (("cavoti", "CAVOTI_KEY"), ("stable", "STABLE_KEY"), ("lz", "LZ_KEY"), ("zero", "ZERO_KEY"))
        ] + [{"name": "reserve", "base_url": "https://reserve.fixture.invalid/v1", "protocol": "openai", "key_env": "RESERVE_KEY"}]
        bounded = _bounded_visual_planning_clients(clients, 4)
        self.assertEqual(["cavoti", "stable", "lz", "reserve", "zero"], [row["name"] for row in bounded])
        with patch("core.vision_gemini_client.model_health_scores", return_value={}):
            self.assertEqual(clients, ordered_gemini_clients(clients, "prompt", [], client_scope="visual_planning"))
        with patch("core.vision_gemini_client.model_health_scores", return_value={"cavoti": -1}):
            self.assertEqual(clients[1:] + clients[:1], ordered_gemini_clients(clients, "prompt", [], client_scope="visual_planning"))
        self.assertNotEqual(
            _visual_transport_failure_domain(clients[0]),
            _visual_transport_failure_domain(clients[1]),
        )

    def test_visual_planning_uses_one_schema_repair_even_when_transport_attempts_is_one(self) -> None:
        client = {
            "name": "planner", "family": "openai_vision", "scope": "visual_planning",
            "base_url": "https://planner.example/v1", "api_key": "secret", "key_env": "PLANNER_KEY",
            "model": "gpt-5.6-sol", "protocol": "openai", "capabilities": ["vision_input", "json_output"],
        }
        bodies = [
            json.dumps({"choices": [{"message": {"content": "bad"}}]}),
            json.dumps({"choices": [{"message": {"content": "good"}}]}),
        ]
        with (
            patch("core.vision_gemini_client.gemini_clients", return_value=[client]),
            patch("core.vision_gemini_client._post_json_once", side_effect=bodies) as request,
            patch.dict("os.environ", {"AMAZON_FACTORY_VISUAL_PLANNER_ATTEMPTS": "1"}, clear=False),
        ):
            result = gemini_stream_generate(
                "prompt", [], client_scope="visual_planning", attempts=1,
                total_timeout_seconds=10,
                response_validator=lambda text: text == "good",
                request_id="schema-repair-test",
            )
        self.assertEqual("good", result)
        self.assertEqual(2, request.call_count)

    def test_durable_request_submits_once_and_tracks_each_transport(self) -> None:
        from http.client import IncompleteRead
        clients = [
            {
                "name": name, "family": "openai_vision", "scope": "visual_planning",
                "base_url": f"https://{name}.example/v1", "api_key": "secret",
                "key_env": f"{name.upper()}_KEY", "model": "gpt-5.6-sol",
                "protocol": "openai", "capabilities": ["vision_input", "json_output"],
            }
            for name in ("primary", "fallback")
        ]
        invalid = json.dumps({"choices": [{"message": {"content": "bad"}}]})
        def transport(*responses):
            pending=iter(responses)
            def send(*args,on_submit,**kwargs):
                on_submit()
                result=next(pending)
                if isinstance(result,Exception):raise result
                return result
            return send
        from core.service_response import request_admission_scope
        with (
            request_admission_scope(__file__,'single-planner-receipt'),
            patch("core.vision_gemini_client.gemini_clients", return_value=clients),
            patch(
                "core.vision_gemini_client._post_json_once",
                side_effect=transport(invalid),
            ) as request,
        ):
            with self.assertRaises(VisionRequestError) as raised:
                gemini_stream_generate(
                    "prompt", [], client_scope="visual_planning", attempts=2,
                    total_timeout_seconds=10, 
                    response_validator=lambda _text: False,
                    request_id="physical-budget-test",
                )
        self.assertEqual(1,request.call_count)
        self.assertEqual("validation_failure", raised.exception.failure_kind)
        self.assertEqual(1,raised.exception.metadata["physical_request_count"])
        client = {
            "name": "planner", "family": "openai_vision", "scope": "visual_planning",
            "base_url": "https://planner.example/v1", "api_key": "secret",
            "key_env": "PLANNER_KEY", "model": "gpt-5.6-sol",
            "protocol": "openai", "capabilities": ["vision_input", "json_output"],
        }
        fallback = {**client, "name": "planner-fallback", "base_url": "https://planner-fallback.example/v1"}
        good = json.dumps({"choices": [{"message": {"content": "good"}}]})
        events = []
        with patch("core.vision_gemini_client.gemini_clients", return_value=[client, fallback]), patch(
            "core.vision_gemini_client._post_json_once", side_effect=transport(IncompleteRead(b'{"choices": [', 100), good),
        ) as truncated, patch("core.vision_gemini_client._deadline_sleep"):
            self.assertEqual("good", gemini_stream_generate("prompt", [], client_scope="visual_planning",
                total_timeout_seconds=10,  request_id="truncated-response-test", attempt_observer=events.append))
        self.assertEqual(2, truncated.call_count)
        self.assertEqual(["transport_failure", "success"], [event['status'] for event in events if event.get('event') != 'request_count'])
        self.assertEqual([0, 1, 2], [event['physical_request_count'] for event in events if event.get('event') == 'request_count'])
        self.assertEqual('{"choices": [', next(event['response_body'] for event in events if event.get('status') == 'transport_failure'))
        events.clear()
        from contextlib import nullcontext
        with (
            patch.dict('os.environ',{'AMAZON_FACTORY_VISUAL_PLANNER_TIMEOUT_SECONDS':'17'}),
            patch("core.vision_gemini_client.gemini_clients", return_value=[client, fallback]),
            patch(
                "core.vision_gemini_client.provider_concurrency_slot",
                side_effect=[ProviderQueueUnavailable("planner", "busy"), nullcontext()],
            ) as admission,
            patch(
                "core.vision_gemini_client._post_json_once", side_effect=transport(good),
            ) as request,
            patch("core.vision_gemini_client._deadline_sleep"),
        ):
            result = gemini_stream_generate(
                "prompt", [], client_scope="visual_planning",
                total_timeout_seconds=30, 
                response_validator=lambda text: text == "good",
                request_id="queue-budget-test",
                attempt_observer=events.append,
            )
        self.assertEqual("good", result)
        self.assertEqual(2, admission.call_count)
        self.assertEqual(1, request.call_count)
        self.assertEqual(17,request.call_args.kwargs['timeout_seconds'])
        self.assertEqual([0, 0, 1], [event['physical_request_count'] for event in events if event.get('event') == 'request_count'])


if __name__ == "__main__":
    unittest.main()
