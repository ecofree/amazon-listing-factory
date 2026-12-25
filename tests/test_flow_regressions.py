from __future__ import annotations

import urllib.error
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from core import publish, template_package
from core.source_fetch.apify_client import ApifyClient


class FlowRegressionTests(unittest.TestCase):
    def test_partial_release_keeps_approved_rows_for_upload(self) -> None:
        from tests.audit_delivery_fixture import verify_remote_content_identity
        verify_remote_content_identity(self)
        from core.release_manifest import _production_task_completion, approved_release_rows, release_order_complete, release_submit_ready
        from core.production import _release_terminal_before_publish

        rows = approved_release_rows({
            "children": {"B1": {"status": "incomplete"}, "B2": {"status": "approved"}},
            "rows": [
                {"child": "B1", "role": "main", "final_decision": "approved", "candidate_sha256": "a" * 64},
                {"child": "B2", "role": "scene", "final_decision": "approved", "candidate_sha256": "b" * 64},
            ],
        })
        self.assertEqual({"B1", "B2"}, {row["child"] for row in rows})
        completion = _production_task_completion([
            {"child": "B1", "role": "main", "final_decision": "approved", "required_slot": True},
            {"child": "B1", "role": "func", "final_decision": "blocked_task", "required_slot": False},
        ], expected_required=1)
        self.assertEqual("success", completion["status"])
        rows = [{'child':'B1','role':'main','required_slot':True,'final_decision':'approved'}]
        for complete in (False, True):
            if complete:rows.append({**rows[0], 'role':'func_04','required_slot':False})
            inventory = _production_task_completion(rows, expected_required=1, frozen={'B1':{'main','func_04'}}, source_coverage={'status':'success','rows':[]})
            manifest = {'status':'success','rows':rows,'production_task_completion':inventory}
            self.assertTrue(release_submit_ready(manifest))
            self.assertEqual(complete,release_order_complete(manifest))
        inventory=_production_task_completion(rows,expected_required=1,frozen={'B1':{'main','func_04'}},
            source_coverage={'status':'warnings','rows':[{'status':'covered'},{'status':'output_missing'}]})
        manifest['production_task_completion']=inventory
        self.assertTrue(release_submit_ready(manifest))
        self.assertFalse(release_order_complete(manifest))
        self.assertEqual("terminal_partial", completion["optional"]["status"])
        self.assertEqual("", _release_terminal_before_publish({
            "status": "partial_success",
            "rows": [
                {"child": "B1", "role": "main", "final_decision": "approved"},
                {"child": "B1", "role": "func", "final_decision": "approved"},
            ],
        }))
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            (job / "images").mkdir()
            candidate = job / "candidate.png"
            candidate.write_bytes(b"current")
            sha = publish.file_sha256(candidate)
            release_row = {"parent": "P", "child": "B1", "role": "main", "candidate_sha256": sha, "local_path": str(candidate)}
            fields = "job_id,parent,child,role,candidate_sha256,local_path,object_key,url,local_sha256\n"
            stale = f"{job.name},P,B1,main,{'a' * 64},{candidate},old/key,https://old.invalid/key,{'a' * 64}\n"
            object_key = publish._build_key("current/prefix", "P", "B1", candidate, sha)
            current = f"{job.name},P,B1,main,{sha},{candidate},{object_key},https://example.com/{object_key},{sha}\n"
            (job / "images" / "_r2_image_urls.csv").write_text(fields + stale, encoding="utf-8-sig")
            (job / "images" / "_r2_image_urls.partial.csv").write_text(fields + current, encoding="utf-8-sig")
            with patch("core.publish.load_job", return_value={"r2_prefix": "current/prefix", "category_id": "test"}):
                rows = publish.current_published_release_rows(job, [release_row])
            self.assertEqual([sha], [row["candidate_sha256"] for row in rows])
            stale_prefix_row = {
                **release_row, "local_sha256": sha,
                "object_key": publish._build_key("old/prefix", "P", "B1", candidate, sha),
                "url": "", "job_id": job.name,
            }
            with patch("core.publish.load_job", return_value={"r2_prefix": "current/prefix", "category_id": "test"}):
                self.assertEqual([], publish._reusable_publish_rows(job, [release_row], [stale_prefix_row], upload=False))
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            valid = job / "images" / "generated" / "main.png"
            valid.parent.mkdir(parents=True)
            Image.new("RGB", (1600, 1600), "white").save(valid)
            valid_sha = publish.file_sha256(valid)
            release = {
                "status": "success",
                "required_role_counts": {"main": 1},
                "children": {"B1": {"status": "approved"}},
                "rows": [
                    {
                        "parent": "P", "child": "B1", "role": "main", "role_prefix": "main",
                        "final_decision": "approved", "candidate_sha256": valid_sha,
                        "local_path": str(valid), "required_slot": True,
                    },
                    {
                        "parent": "P", "child": "B1", "role": "func_02", "role_prefix": "func",
                        "final_decision": "approved", "candidate_sha256": "f" * 64,
                        "local_path": str(job / "missing.png"), "required_slot": False,
                    },
                ],
            }
            with (
                patch("core.publish.load_job", return_value={"r2_prefix": "current/prefix", "category_id": "test"}),
                patch("core.release_manifest.build_release_manifest", return_value=release),
                patch("core.product_family.read_product_family", return_value={'family':{'parent_asin':'P','children':[{'asin':'B1'}]}}),
            ):
                result = publish.publish_approved_release(
                    job_dir=job, plugin=SimpleNamespace(category_id="test"), upload=False,
                )
            self.assertEqual(["main"], [row["role"] for row in result["tasks"]])
            self.assertEqual(["func_02"], [row["role"] for row in result["warnings"]])

        # extra source task stays visible without blocking a satisfied required slot
        from core.release_manifest import _assign_required_slots, _child_status

        rows = [
            {"child": "B1", "role": "func", "role_prefix": "func", "final_decision": "blocked_task", "required_slot": False},
            {"child": "B1", "role": "func_02", "role_prefix": "func", "final_decision": "approved", "required_slot": False},
        ]
        _assign_required_slots(rows, {"func": 1})
        child = _child_status(rows, {"func": 1}, ["B1"])["B1"]
        self.assertFalse(rows[0]["required_slot"])
        self.assertTrue(rows[1]["required_slot"])
        self.assertEqual("approved", child["status"])
        self.assertEqual(
            [{"role": "func", "final_decision": "blocked_task"}],
            child["optional_unresolved_tasks"],
        )
    def test_source_inventory_coverage_keeps_failed_and_review_sources_visible(self) -> None:
        from hashlib import sha256
        main_sha, ref_sha = (sha256(data).hexdigest() for data in (b'main source', b'reference source'))
        from core.final_source_intents import (
            _current_source_intent_reviews,
            record_source_intent_review,
            selected_task_source_intents,
        )
        from core.release_manifest import (
            _production_task_completion,
            _release_status,
            build_release_manifest,
            release_submit_ready,
            source_inventory_coverage,
        )

        downloads = {
            "rows": [
                {"child": "B1", "index": 0, "status": "ok", "source_sha256": main_sha},
                {"child": "B1", "index": 1, "status": "failed", "error": "invalid image"},
                {"child": "B1", "index": 2, "status": "ok", "source_sha256": "review-sha"},
                {"child": "B1", "index": 3, "status": "ok", "source_sha256": "classify-sha"},
                {"child": "B1", "index": 4, "status": "ok", "source_sha256": ref_sha},
                {"child": "B1", "index": 5, "status": "ok", "source_sha256": ref_sha},
            ],
        }
        intents = [
            {"child": "B1", "source_index": 0, "status": "success", "role": "main", "source_sha256": main_sha, "input_revision_id": "main-rev"},
            {"child": "B1", "source_index": 2, "status": "success", "role": "review_required", "source_sha256": "review-sha", "input_revision_id": "review-rev", "classification_reason": "ambiguous authored content"},
            {"child": "B1", "source_index": 3, "status": "failed", "role": "failed", "source_sha256": "classify-sha", "input_revision_id": "classify-rev", "error": "image evidence unavailable"},
            *[{"child": "B1", "source_index": index, "status": "success", "role": "reference_only", "source_sha256": ref_sha,
               "input_revision_id": f"reference-{index}", "classification_reason": "No separate output needed"} for index in (4, 5)],
        ]
        from core import production
        from core.final_source_intents import _stage_failure
        conflict = {**intents[1], "logical_task_id": "classify:B1:2"}
        current = {"tasks": intents, "failures": [_stage_failure(conflict)]}
        request = production.JobRunRequest(job_dir=Path('unused'),plugin=SimpleNamespace(),workers=1,resume=True)
        with patch.object(production, "assert_family_matches_plugin"), patch("core.final_source_intents.build_final_source_intents", return_value=current):
            resumed = production._run_stage("classify", request=request)
        self.assertEqual(current["failures"], resumed["failures"])
        self.assertFalse(production._stage_has_usable_output("classify", {"tasks": [conflict]}))
        failure = _stage_failure(conflict)
        self.assertEqual("blocked", failure["task_status"])
        self.assertEqual("source_review_required", failure["task"]["reason_code"])
        reference = dict(kind='product_evidence', source_id='source_04', sha256=ref_sha)
        tasks = [
            {"child": "B1", "role": "main", "source_index":5,"source_sha256": ref_sha, 'task_fingerprint':'a'*64,'generation_references': [reference]},
            {'child': 'B1', 'role': 'func', 'generation_references': [reference]},
            {'child': 'B2', 'role': 'scene', 'generation_references': [reference]},
            {'child': 'B1', 'role': 'scene', 'generation_references': [{**reference, 'kind': 'design_reference'}]},
        ]
        with (
            tempfile.TemporaryDirectory() as root,
            patch("core.release_manifest.read_download_manifest", return_value=downloads),
            patch("core.release_manifest.read_final_source_intents", return_value=intents),
            patch("core.run_scope.read_run_scope",return_value={"selected_children":["B1","B2"],"selected_sources":{"B1":list(range(7)),"B2":[]}}),
        ):
            from core.image_response import RESPONSE_SCHEMA
            from core.io import write_json
            job=Path(root)
            attempt = '1' * 32
            record=job/'reports/image_responses'/('b'*64)/(attempt + '.json')
            refs=[dict(kind='edit_base',source_id='source_00',sha256=main_sha),reference]
            audit=dict(logical_task_id='generate:B1:main',response_binding=record.parent.name,attempt_id=attempt,
                       task_fingerprint='a'*64,references=[dict(r,attachment_number=i) for i,r in enumerate(refs,1)],
                       inputs=[dict(original_sha256=r['sha256'],sent_sha256='c'*64) for r in refs])
            write_json(record,dict(schema=RESPONSE_SCHEMA,binding=record.parent.name,status='finalized',raw_sha256='d'*64,request_audit=audit))
            selection = {('B1','main'):(record.parent.name,attempt)}
            other_attempt = '2' * 32
            other = {**audit, 'attempt_id':other_attempt,
                     'references':[dict(kind='product_evidence',source_id='source_05',sha256=ref_sha,attachment_number=1)],
                     'inputs':[dict(original_sha256=ref_sha,sent_sha256='e'*64)]}
            write_json(record.with_name(other_attempt+'.json'), dict(schema=RESPONSE_SCHEMA,binding=record.parent.name,
                       status='finalized',raw_sha256='f'*64,request_audit=other))
            self.assertEqual(0,source_inventory_coverage(job_path=job, plugin=SimpleNamespace(), tasks=tasks)['covered_count'])
            coverage = source_inventory_coverage(job_path=job, plugin=SimpleNamespace(), tasks=tasks, delivered_bindings=selection)
            # Formed jobs use their selected attachments even when the gallery
            # proposed a different original. True receipt gaps still stay visible.
            scene_receipt=record.parent.parent/('c'*64)/(other_attempt+'.json')
            scene_audit={**audit,'logical_task_id':'generate:B1:scene','response_binding':scene_receipt.parent.name,
                         'attempt_id':other_attempt,'references':audit['references'][:1],'inputs':audit['inputs'][:1]}
            write_json(scene_receipt,dict(schema=RESPONSE_SCHEMA,binding=scene_receipt.parent.name,status='finalized',
                                          raw_sha256='d'*64,request_audit=scene_audit))
            scene_tasks=[
                {**tasks[0], 'formation_status':'ready', 'generation_references':refs},
                *tasks[1:-1],
                {**tasks[-1], 'source_index':4, 'source_sha256':ref_sha, 'task_fingerprint':'a'*64,
                 'formation_status':'ready', 'generation_references':refs[:1]},
            ]
            scene_selection={**selection,('B1','scene'):(scene_receipt.parent.name,other_attempt)}
            scene_intents=[{**v,'role':'scene'} if v['source_index']==4 else v for v in intents]
            with patch('core.release_manifest.read_final_source_intents',return_value=scene_intents):
                result=source_inventory_coverage(job_path=job,plugin=SimpleNamespace(),tasks=scene_tasks,delivered_bindings=scene_selection)
                self.assertEqual('covered',result['rows'][4]['status'])
                self.assertEqual(['main', 'scene'], result['rows'][0]['allocated_roles'])
                self.assertEqual('reference_only', result['rows'][5]['status'])
                self.assertEqual([], result['rows'][5]['allocated_roles'])
                missing=source_inventory_coverage(job_path=job,plugin=SimpleNamespace(),tasks=scene_tasks,delivered_bindings=selection)
                self.assertEqual('covered', missing['rows'][4]['status'])
                self.assertEqual(['scene'], missing['rows'][0]['unattached_roles'])
            from core.release_manifest import _production_task_completion
            complete_row = dict(child='B1',role='main',required_slot=True,final_decision='approved')
            missing = {**coverage,'rows':[coverage['rows'][5]]}
            outcome = _production_task_completion([complete_row],expected_required=1,source_coverage=missing,frozen={'B1':['main']})
            self.assertFalse(outcome['full_image_delivery_complete'])
            self.assertEqual('success',outcome['required']['status'])
            review={**coverage,'rows':[coverage['rows'][2]],'unformed_slots':[]}
            review['rows']=[{**review['rows'][0],'allocated_roles':['main']}]
            outcome=_production_task_completion([complete_row],expected_required=1,source_coverage=review,frozen={'B1':['main']})
            self.assertTrue(outcome['frozen_inventory_complete'])
            self.assertEqual('review_required',outcome['source_inventory_issues'][0]['status'])
            self.assertFalse(outcome['full_image_delivery_complete'])
        self.assertEqual("warnings", coverage["status"])
        self.assertEqual(
            ["covered", "download_failed", "review_required", "source_intent_failed", "covered", "awaiting_attachment", "download_failed"],
            [row["status"] for row in coverage["rows"]],
        )
        self.assertEqual(['main'], coverage['rows'][4]['image_task_roles'])
        self.assertEqual(['main'], coverage['rows'][5]['unattached_roles'])
        self.assertEqual(2,coverage['covered_count'])
        self.assertEqual('product_evidence',coverage['rows'][4]['sent_attachments'][0]['kind'])
        self.assertEqual('No separate output needed', coverage['rows'][4]['disposition_reason'])
        self.assertEqual([], coverage['rows'][5]['image_task_roles'])
        # Planning now retains unresolved source records instead of aliasing the
        # old usable-only source selector. Explicit exclusions alone disappear.
        selected=[*intents,{'child':'B2','role':'scene','status':'success'}]
        with patch('core.final_source_intents.read_final_source_intents',return_value=[*selected,{'child':'B1','role':'excluded_wrong_variant'}]):
            self.assertEqual(selected,selected_task_source_intents('unused',plugin=SimpleNamespace()))
            self.assertEqual(intents,selected_task_source_intents('unused',plugin=SimpleNamespace(),child='B1'))
        with tempfile.TemporaryDirectory() as tmp:
            source = {"child": "B1", "index": 2, "status": "ok", "source_sha256": "review-sha"}
            with (
                patch("core.final_source_intents.ensure_run_scope"),
                patch("core.final_source_intents.read_download_manifest", return_value={"rows": [source]}),
                patch("core.final_source_intents.row_in_scope", return_value=True),
            ):
                record_source_intent_review(
                    tmp, child="B1", source_index=2, role="scene", reason="Human verified room context"
                )
                from core.status import job_run_lock, JobLockError
                with job_run_lock(tmp), self.assertRaises(JobLockError):
                    record_source_intent_review(tmp, child='B1', source_index=2, role='main', reason='Conflicting writer')
            current = _current_source_intent_reviews(Path(tmp), [source])
            self.assertEqual("scene", current[("B1", 2, "review-sha")]["role"])
            self.assertNotIn(("B1", 2, "new-sha"), _current_source_intent_reviews(
                Path(tmp), [{**source, "source_sha256": "new-sha"}],
            ))
        completion = _production_task_completion(
            [{"child": "B1", "role": "main", "final_decision": "approved", "required_slot": True}],
            expected_required=1, source_coverage=coverage,
        )
        self.assertEqual("success", completion["status"])
        self.assertEqual(
            "success",
            _production_task_completion(
                [{"child": "B1", "role": "main", "final_decision": "approved", "required_slot": True}],
                expected_required=1, source_coverage={"status": "incomplete", "rows": []},
            )["status"],
        )
        self.assertEqual(
            "success",
            _release_status({"B1": {"status": "approved"}}),
        )
        self.assertTrue(release_submit_ready({
            "status": "success",
            "production_task_completion": completion,
            "source_inventory_coverage": coverage,
        }))
        complete_tasks = {"status": "success"}
        complete_sources = {"status": "success"}
        self.assertTrue(release_submit_ready({
            "status": "success",
            "production_task_completion": complete_tasks,
            "source_inventory_coverage": coverage,
        }))
        self.assertFalse(release_submit_ready({
            "status": "success",
            "production_task_completion": {"status": "incomplete"},
            "source_inventory_coverage": complete_sources,
        }))
        self.assertTrue(release_submit_ready({
            "status": "success",
            "production_task_completion": complete_tasks,
            "source_inventory_coverage": complete_sources,
        }))
        with patch("core.release_manifest.build_release_manifest", return_value={
            "status": "partial_success",
            "production_task_completion": completion,
            "source_inventory_coverage": coverage,
        }):
            with self.assertRaisesRegex(publish.PublishError, "requires every configured role"):
                publish.assert_published_release_complete(job_dir=Path("unused"), plugin=SimpleNamespace())
        with (
            patch("core.release_manifest._product_family", return_value={"family": {"parent_asin": "B1", "children": [{"asin": "B1"}]}}),
            patch("core.release_manifest.scoped_family_children", return_value=[{"asin": "B1"}]),
            patch("core.release_manifest.required_role_policy", return_value=SimpleNamespace(counts={"main": 1}, policy_id="policy")),
            patch("core.release_manifest.image_branch_currentness", return_value=(False, "FinalSourceIntent inventory mismatch")),
            patch("core.release_manifest.source_inventory_coverage", return_value=coverage),
            patch("core.release_manifest._persist_release_manifest", side_effect=lambda _job, payload: payload),
        ):
            incomplete_release = build_release_manifest(job_dir=Path("unused"), plugin=SimpleNamespace(category_id="test"))
        self.assertEqual("failed", incomplete_release["status"])
        self.assertEqual("incomplete", incomplete_release["production_task_completion"]["status"])
        self.assertEqual("FinalSourceIntent inventory mismatch", incomplete_release["production_task_completion"]["image_branch_error"])
        self.assertEqual(0, incomplete_release['diagnostics']['current_candidate_count'])
        self.assertEqual('FinalSourceIntent inventory mismatch', incomplete_release['diagnostics']['image_branch_error'])
        self.assertIn('repair_current_image_branch_before_generation', incomplete_release['diagnostics']['next_actions'])
        self.assertNotIn('complete_required_generation_or_publishing_review', incomplete_release['diagnostics']['next_actions'])
        self.assertEqual(coverage, incomplete_release["source_inventory_coverage"])

    def test_release_publishes_valid_candidate_and_keeps_invalid_binding_blocked(self) -> None:
        from core.candidate_state import CandidateStateError
        from core.release_manifest import _assign_required_slots, _child_status, build_release_manifest

        rows = [
            {"child": "B1", "role": "main", "role_prefix": "main", "final_decision": "approved", "required_slot": False},
            {"child": "B1", "role": "func", "role_prefix": "func", "final_decision": "awaiting_generation", "required_slot": False},
        ]
        _assign_required_slots(rows, {"main": 1, "func": 1})
        self.assertEqual("incomplete", _child_status(rows, {"main": 1, "func": 1}, ["B1"])["B1"]["status"])

        tasks = [
            {
                "child": "B1", "role": role, "role_family": role,
                "formation_status": "ready", "task_fingerprint": f"task-{role}",
                "source_sha256": "d" * 64,
                "input_revision_id": f"revision-{role}", "logical_task_id": f"generate:B1:{role}",
            }
            for role in ("main", "scene")
        ]
        scene_candidate = {
            "candidate_sha256": "a" * 64, "output_path": "images/scene.png",
            "task_prompt_fingerprint": "prompt-scene", "provider_name": "fixture-provider",
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("core.release_manifest._product_family", return_value={"family": {"parent_asin": "B1", "children": [{"asin": "B1"}]}}),
            patch("core.release_manifest.scoped_family_children", return_value=[{"asin": "B1"}]),
            patch("core.release_manifest.required_role_policy", return_value=SimpleNamespace(counts={"main": 1, "scene": 1}, policy_id="policy")),
            patch("core.release_manifest.image_branch_currentness", return_value=(True, "")),
            patch("core.release_manifest.read_image_prompts", return_value={"prompts": [
                {"child": "B1", "role": "main", "status": "ready", "task_fingerprint": "task-main", "prompt_sha256": "prompt-main"},
                {"child": "B1", "role": "scene", "status": "ready", "task_fingerprint": "task-scene", "prompt_sha256": "prompt-scene"},
            ]}),
            patch("core.release_manifest.read_image_tasks", return_value={"tasks": tasks}),
            patch("core.release_manifest.validate_task_inventory"),
            patch("core.release_manifest.current_candidate", side_effect=[CandidateStateError("manifest bytes changed"), scene_candidate]),
            patch("core.release_manifest.load_status",return_value={"tasks":{}}),
            patch("core.release_manifest.production_candidate_error", return_value=""),
            patch("core.release_manifest.production_reference_error", return_value=""),
            patch("core.release_manifest.source_inventory_coverage", return_value={"status": "success", "rows": []}),
        ):
            release = build_release_manifest(job_dir=tmp, plugin=SimpleNamespace(category_id="test"))
        decisions = {row["role"]: row["final_decision"] for row in release["rows"]}
        self.assertEqual("blocked_candidate", decisions["main"])
        self.assertEqual("approved", decisions["scene"])
        self.assertIn("CandidateStateError", next(row for row in release["rows"] if row["role"] == "main")["task_error"])

    def test_publish_manifest_rejects_foreign_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp) / "job"
            ledger = job / "images" / "_r2_image_urls.partial.csv"
            ledger.parent.mkdir(parents=True)
            outside = Path(tmp) / "outside.png"
            outside.write_bytes(b"outside")
            ledger.write_text(
                "parent,child,role,candidate_sha256,local_path,object_key,url,local_sha256\n"
                f"P,B1,main,{'a' * 64},{outside},key,,{'a' * 64}\n",
                encoding="utf-8-sig",
            )
            with self.assertRaisesRegex(publish.PublishError, "escapes the current job"):
                publish._load_partial_publish_rows(job)

    def test_apify_permission_error_fails_fast(self) -> None:
        client = ApifyClient(tokens=["token"], actor_id="actor")
        with (
            patch("core.source_fetch.apify_client.urllib.request.urlopen", side_effect=urllib.error.URLError(OSError(10013, "blocked"))) as mocked_urlopen,
            patch("core.source_fetch.apify_client.time.sleep") as mocked_sleep,
        ):
            with self.assertRaises(RuntimeError) as raised:
                client._json_request("https://api.apify.com/v2/test", token="token")
        self.assertIn("blocked by local socket permissions", str(raised.exception))
        self.assertEqual(1, mocked_urlopen.call_count)
        mocked_sleep.assert_not_called()

    def test_template_package_clears_stale_cells_before_detected_data_row(self) -> None:
        xml = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>
  <row r="5"><c r="A5" t="inlineStr"><is><t>contribution_sku#1.value</t></is></c><c r="B5" t="inlineStr"><is><t>parentage_level[marketplace_id=ATVPDKIKX0DER]#1.value</t></is></c></row>
  <row r="8"><c r="A8" t="inlineStr"><is><t>STALE-SKU</t></is></c><c r="B8" t="inlineStr"><is><t>STALE-PARENT</t></is></c></row>
  <row r="9"><c r="A9" t="inlineStr"><is><t>OLD</t></is></c></row>
</sheetData></worksheet>'''
        fields = {"contribution_sku#1.value": 1, "parentage_level[marketplace_id=ATVPDKIKX0DER]#1.value": 2}
        rows = [{"field_values": {"contribution_sku#1.value": "PARENT", "parentage_level[marketplace_id=ATVPDKIKX0DER]#1.value": "Parent"}}]

        output = template_package._worksheet_xml_with_plan_values(
            xml,
            fields=fields,
            rows=rows,
            data_start_row=9,
            value_transform=lambda _field, value: value,
        )

        text = output.decode("utf-8")
        self.assertIn(">PARENT<", text)
        self.assertNotIn("STALE-SKU", text)
        self.assertNotIn("STALE-PARENT", text)



if __name__ == "__main__":
    unittest.main()
