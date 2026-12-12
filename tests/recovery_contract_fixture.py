"""Current recovery boundaries with local synthetic evidence; no original jobs or services."""
from copy import deepcopy
import json
from unittest.mock import patch


def verify_explicit_candidate_adoption(test,job,plugin,tasks,prompts):
    verify_current_projection(test,job,plugin,tasks)
    from core import candidate_state as candidates
    test.assertTrue(hasattr(candidates,'adopt_saved_candidate'),'Independent paid assets need explicit current-contract adoption')
    from core.io import file_sha256,write_json,read_json
    from core.status import input_revision_id
    from tests.role_restore_fixture import _candidate
    task=next(t for t in tasks if t['role']=='main');prompt=next(p for p in prompts if p['role']=='main')
    old=deepcopy(task);old.update(task_fingerprint='8'*64,input_revision_id='9'*64)
    old['generation_references'][0]['source_id']='source_07'
    path=job/'reports/independent.prompt.txt';path.write_text('Independently authorized original edit; preserve the reference product.',encoding='utf-8')
    old_prompt={'prompt':path.read_text(encoding='utf-8'),'prompt_path':path.relative_to(job).as_posix(),'prompt_sha256':file_sha256(path)}
    reference,manifest=_candidate(job,old,old_prompt)
    request={'child':task['child'],'role':task['role'],'expected_task_fingerprint':task['task_fingerprint'],
             'candidate':reference,'source_mapping':[{'original':'source_07','current':task['generation_references'][0]['source_id'],'sha256':task['source_sha256']}],
             'confirmation':'adopt_existing_output_for_current_contract'}
    snapshot=lambda:{p.relative_to(job).as_posix():file_sha256(p) for p in job.rglob('*') if p.is_file()}
    before=snapshot();preview=candidates.adopt_saved_candidate(job,plugin,request)
    test.assertEqual('preview',preview['status']);test.assertEqual(before,snapshot())
    with patch('core.image_tasks.image_tasks_current',return_value=False):
        with test.assertRaises(ValueError):candidates.adopt_saved_candidate(job,plugin,request)
    for bad in ({**request,'source_mapping':[]},{**request,'confirmation':'automatic'},
                {**request,'expected_task_fingerprint':'0'*64}):
        with test.assertRaises(ValueError):candidates.adopt_saved_candidate(job,plugin,bad)
    applied=candidates.adopt_saved_candidate(job,plugin,request,apply=True,proposal_sha256=preview['proposal_sha256'],decision_id='adopt-1',reason='Explicitly adopt the original paid result; publication requires a separate decision')
    test.assertEqual(0,applied['requests_sent']);test.assertFalse(applied['quality_changed'])
    for name,sha in before.items():test.assertEqual(sha,file_sha256(job/name),'Original evidence must remain immutable: '+name)
    adopted=snapshot();candidates.adopt_saved_candidate(job,plugin,request,apply=True,proposal_sha256=preview['proposal_sha256'],decision_id='adopt-1',reason='Explicitly adopt the original paid result; publication requires a separate decision')
    test.assertEqual(adopted,snapshot())
    current=candidates.current_candidate(job,task,required=True)
    test.assertEqual(manifest['candidate_sha256'],current['candidate_sha256'])
    test.assertTrue(candidates.candidate_prompt_current(task=task,candidate=current,prompt=prompt))
    test.assertEqual(2,len(current['provenance_manifests']))
    test.assertEqual(current['candidate_sha256'],candidates.candidate_by_sha(job,task,current['candidate_sha256'])['candidate_sha256'])
    path.write_text('changed original prompt',encoding='utf-8')
    with test.assertRaises((ValueError,candidates.CandidateStateError)):candidates.adopt_saved_candidate(job,plugin,request)
    with test.assertRaises(candidates.CandidateStateError):candidates.current_candidate(job,task,required=True)
    path.write_text(old_prompt['prompt'],encoding='utf-8')
    verify_received_finalization(test,job,tasks)


def verify_received_finalization(test,job,tasks):
    from core import image_response as responses
    test.assertTrue(hasattr(responses,'finalize_received_result'),'Received independent native bytes need explicit local-only finalization')
    from core.io import file_sha256,read_json
    from tests.image_boundary_fixture import native_bytes
    from core.status import input_revision_id
    from core.candidate_state import CandidateStateError
    task=next(t for t in tasks if t['role']=='scene');reference=task['generation_references'][0]
    path=job/'reports/original-size-exception.txt';path.write_text('Original explicitly authorized same-child edit.',encoding='utf-8')
    source={'path':reference['path'],'sha256':reference['sha256'],'source_id':'source_00'}
    original={'logical_task_id':task['logical_task_id'],'task_fingerprint':'7'*64,'candidate_revision':0,
        'prompt':path.read_text(encoding='utf-8'),'generation_references':[{'kind':'edit_base','source_id':'source_00','sha256':source['sha256']}]}
    audit={'request_id':'independent-native-fixture','provider':'synthetic-received','model':'fixture','endpoint':'https://fixture.invalid/images/edits',
        'logical_task_id':task['logical_task_id'],'response_binding':responses.response_binding(original),
        'independent_authorization':'Fixture explicit original edit authorization',
        'inputs':[{'original_sha256':source['sha256'],'sent_sha256':source['sha256']}]}
    receipt=responses.begin_response(responses.response_directory({**original,'job_dir':str(job)}),provider=audit['provider'],audit=audit)
    responses.submit_response(receipt,audit);responses.save_transport_response(receipt,'body',b'{"fixture":"saved response envelope"}',audit)
    responses.save_response(receipt,native_bytes((1254,1254)),audit)
    request={'child':task['child'],'role':task['role'],'task_fingerprint':original['task_fingerprint'],
        'receipt':{'path':receipt.relative_to(job).as_posix(),'sha256':file_sha256(receipt)},
        'prompt':{'path':path.relative_to(job).as_posix(),'sha256':file_sha256(path)},'source':source}
    before={p.relative_to(job).as_posix():file_sha256(p) for p in job.rglob('*') if p.is_file()}
    preview=responses.finalize_received_result(job,request)
    test.assertEqual(before,{p.relative_to(job).as_posix():file_sha256(p) for p in job.rglob('*') if p.is_file()})
    with test.assertRaises(ValueError):responses.finalize_received_result(job,{**request,'task_fingerprint':'0'*64})
    body=receipt.with_suffix('.http').read_bytes();native=receipt.with_suffix('.bin').read_bytes();original_receipt=receipt.read_bytes()
    from core.image_upscale import _resize_lanczos
    with patch('core.image_upscale._resize_lanczos',wraps=_resize_lanczos) as local,patch.object(responses,'finish_response',side_effect=RuntimeError('fixture crash after candidate commit')):
        with test.assertRaises(RuntimeError):responses.finalize_received_result(job,request,apply=True,proposal_sha256=preview['proposal_sha256'],decision_id='local-1',reason='Local receipt closure; no provider retry')
    test.assertEqual(1,local.call_count)
    test.assertEqual('prepared',read_json(receipt)['local_finalization']['status'])
    with patch('core.image_upscale._resize_lanczos',side_effect=AssertionError('Crash continuation must reuse committed bytes')):
        result=responses.finalize_received_result(job,request,apply=True,proposal_sha256=preview['proposal_sha256'],decision_id='local-1',reason='Local receipt closure; no provider retry')
    test.assertEqual(0,result['requests_sent']);test.assertFalse(result['quality_changed'])
    test.assertEqual('finalized',read_json(receipt)['status']);test.assertEqual(body,receipt.with_suffix('.http').read_bytes())
    test.assertEqual(native,receipt.with_suffix('.bin').read_bytes())
    test.assertEqual(original_receipt,(job/result['original_receipt_backup']).read_bytes())
    manifest=read_json(job/result['candidate']['path']);test.assertEqual([1254,1254],manifest['native_image']['size'])
    test.assertEqual('resample_enlargement',manifest['postprocess']['branch'])
    frozen={p.relative_to(job).as_posix():file_sha256(p) for p in job.rglob('*') if p.is_file()}
    with patch('core.image_upscale._resize_lanczos',side_effect=AssertionError('Idempotent closure cannot repeat processing')):
        responses.finalize_received_result(job,request,apply=True,proposal_sha256=preview['proposal_sha256'],decision_id='local-1',reason='Local receipt closure; no provider retry')
    test.assertEqual(frozen,{p.relative_to(job).as_posix():file_sha256(p) for p in job.rglob('*') if p.is_file()})


def verify_current_projection(test,job,plugin,tasks):
    from core import image_tasks
    test.assertTrue(hasattr(image_tasks,'reproject_image_contracts'),'Old staging projections need an explicit current-owner rebuild, not a compatibility reader')
    from core.io import write_jsonl,file_sha256,read_jsonl
    stale=deepcopy(tasks)
    next(t for t in stale if t['role']=='main')['category_image_policy']['replaceable_staging'][0]['object_kinds']=['old_alias']
    artifact=job/'reports/image_tasks_v13.jsonl';write_jsonl(artifact,stale)
    observed=image_tasks.read_image_tasks(job)
    test.assertEqual([('main',next(t['child'] for t in stale if t['role']=='main'))],
                     [(issue['role'],issue['child']) for issue in observed['issues']])
    test.assertEqual([t for t in tasks if t['role']!='main'],observed['tasks'])
    original=artifact.read_bytes()
    prompt_path=job/'reports/image_prompts_v2.jsonl';old_prompts=read_jsonl(prompt_path)
    old_prompts[0]['prompt']='old immutable request remains in its trace; this projection is stale'
    write_jsonl(prompt_path,old_prompts)
    request={'tasks_sha256':file_sha256(artifact),'prompts_sha256':file_sha256(prompt_path)}
    snapshot=lambda:{p.relative_to(job).as_posix():file_sha256(p) for p in job.rglob('*') if p.is_file()}
    before=snapshot();preview=image_tasks.reproject_image_contracts(job,plugin,request)
    test.assertEqual(before,snapshot());test.assertEqual(len(tasks),preview['role_count'])
    from core import image_prompt_compiler as compiler
    real=compiler.compile_image_prompts
    def interrupted(*args,**kwargs):
        if kwargs.get('write'):raise RuntimeError('fixture crash after task commit')
        return real(*args,**kwargs)
    with patch.object(compiler,'compile_image_prompts',side_effect=interrupted):
        with test.assertRaises(RuntimeError):image_tasks.reproject_image_contracts(job,plugin,request,apply=True,proposal_sha256=preview['proposal_sha256'],decision_id='projection-1',reason='Reproject current accepted contracts without reading retired staging permissions')
    with test.assertRaises(image_tasks.ImageTaskError):image_tasks.read_image_tasks(job)
    from core.visual_design_kit import require_current_plan_contract
    with test.assertRaises(image_tasks.ImageTaskError):require_current_plan_contract(job)
    image_tasks.resume_image_contract_projection(job,plugin)
    applied=image_tasks.reproject_image_contracts(job,plugin,request,apply=True,proposal_sha256=preview['proposal_sha256'],decision_id='projection-1',reason='Reproject current accepted contracts without reading retired staging permissions')
    test.assertEqual(0,applied['requests_sent']);test.assertEqual(original,(job/applied['backup_tasks']).read_bytes())
    test.assertEqual(tasks,image_tasks.read_image_tasks(job)['tasks'])
    after=snapshot();image_tasks.reproject_image_contracts(job,plugin,request,apply=True,proposal_sha256=preview['proposal_sha256'],decision_id='projection-1',reason='Reproject current accepted contracts without reading retired staging permissions')
    test.assertEqual(after,snapshot())
    # Changed derived inputs safely end their own preparation without another model call.
    write_jsonl(prompt_path,old_prompts)
    request={'tasks_sha256':file_sha256(artifact),'prompts_sha256':file_sha256(prompt_path)}
    preview=image_tasks.reproject_image_contracts(job,plugin,request)
    with patch.object(compiler,'compile_image_prompts',side_effect=interrupted):
        with test.assertRaises(RuntimeError):image_tasks.reproject_image_contracts(job,plugin,request,apply=True,
            proposal_sha256=preview['proposal_sha256'],decision_id='projection-drift',reason='Same locally prepared operation')
    def changed_projection(*args,**kwargs):
        rows=real(*args,**kwargs)
        return [{**row,'prompt':row['prompt']+' Current compiler input changed.'} for row in rows]
    with patch.object(compiler,'compile_image_prompts',side_effect=changed_projection):
        image_tasks.resume_image_contract_projection(job,plugin)
    image_tasks.require_settled_image_projection(job)
    test.assertEqual(request['prompts_sha256'],file_sha256(prompt_path))
    compiler.build_image_prompts(job_dir=job,plugin=plugin)
