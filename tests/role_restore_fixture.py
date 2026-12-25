"""Explicit pending-role restoration using real sealed plans and synthetic paid bytes."""
from copy import deepcopy
import json
from unittest.mock import patch
from PIL import Image
import numpy as np


def _candidate(job,task,prompt):
    from tests.image_boundary_fixture import native_bytes
    from tests.publication_resize_fixture import fixture_processing
    from core.candidate_state import write_candidate_manifest
    from core.imagegen_artifacts import assert_native_image
    from core.image_response import response_binding,response_directory,begin_response,submit_response,save_response,finish_response
    from core.io import file_sha256
    data=native_bytes((1600,1600));output=job/task['output_dir']/(task['task_fingerprint']+'.candidate0.png')
    output.parent.mkdir(parents=True,exist_ok=True);output.write_bytes(data)
    runtime={**task,'job_dir':str(job),'provider':'synthetic-restore-provider','candidate_revision':0,
        'revision_mode':'initial','edit_parent_candidate_sha256':'','output_path':str(output),'candidate_path':str(output),
        'prompt':prompt['prompt'],'prompt_path':prompt['prompt_path'],'task_prompt_fingerprint':prompt['prompt_sha256'],
        'request_prompt_fingerprint':file_sha256(job/prompt['prompt_path'])}
    audit={'request_id':'synthetic-no-network','provider':runtime['provider'],'model':'synthetic-model',
        'endpoint':'https://fixture.invalid/images/edits','logical_task_id':task['logical_task_id'],
        'references':[dict(kind=r['kind'],source_id=r['source_id'],sha256=file_sha256(job/r['path']),attachment_number=n)
                      for n,r in enumerate(task['generation_references'],1)],
        'response_binding':response_binding(runtime),'inputs':[{'original_sha256':r['sha256'],'sent_sha256':r['sha256']} for r in task['generation_references']]}
    receipt=begin_response(response_directory(runtime),provider=runtime['provider'],audit=audit)
    audit.update(receipt_path=str(receipt),attempt_id=receipt.stem)
    runtime['request_audit']=audit
    submit_response(receipt,audit);save_response(receipt,data,audit);finish_response(receipt,'finalized')
    manifest=write_candidate_manifest(job,runtime,native_image=assert_native_image(data),postprocess=fixture_processing(data))
    path=job/'reports/candidate_manifests'/task['child']/task['role']/task['task_fingerprint']/'candidate0.json'
    return {'path':path.relative_to(job).as_posix(),'sha256':file_sha256(path)},manifest
