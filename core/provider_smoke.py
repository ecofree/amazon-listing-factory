"""Explicitly enrolled diagnostics using the existing service/image receipt owners."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
from datetime import datetime, timezone
from typing import Any

from PIL import Image, ImageDraw

from . import api_registry, vision_gemini_client as vision_client
from .batch_ledger import BatchLedger, AdmissionDenied, admit_paid_request
from .io import read_json
from .provider_smoke_store import registry_fingerprint
from .service_response import perform_request
from .status import input_revision_id


class ProviderSmokeError(RuntimeError):
    pass


def _diagnostic_context():
    database, key, lease = (os.environ.get(k) for k in ('FACTORY_BATCH_DB','FACTORY_BATCH_JOB','FACTORY_BATCH_LEASE'))
    if not database or not key or not lease:
        raise AdmissionDenied('Live diagnostics require an enrolled diagnostic worker; no request sent')
    row=BatchLedger(database).worker(key,lease)
    if json.loads(row['spec']).get('purpose') != 'provider_diagnostic':
        raise AdmissionDenied('A production lease is not permission for paid provider diagnostics')
    return Path(row['path']).resolve(), time.monotonic()+max(0,row['lease_until']-time.time())


def _result(name, scope, steps):
    status = 'failed' if any(s['status']=='failed' for s in steps) else 'cached' if any(s.get('reused') for s in steps) else 'passed'
    stamps=[s['submitted_at'] for s in steps if s.get('submitted_at')]
    return {'provider':name,'scope':scope,'status':status,'steps':steps,
        'checked_at':min(stamps) if stamps else None,'reported_at':datetime.now(timezone.utc).isoformat(),
        'acceptance_scope':'diagnostic_transport_only_not_listing_quality'}


def smoke_model_provider(client: dict[str, Any], *, scope: str) -> dict[str, Any]:
    steps=[]
    operations=[('text',_run_text_step)]
    if _has_capability(client,'vision_input'):operations.append(('image',_run_image_step))
    for name, operation in operations:
        try:
            receipt=operation(client,scope=scope)
            steps.append({'step':name,'status':'passed',**receipt})
        except Exception as exc:
            from urllib.error import HTTPError
            cause=exc.__cause__
            detail={}
            if isinstance(cause,HTTPError):
                detail['http_status']=cause.code
                header=cause.headers or {}
                detail['provider_request_id']=header.get('x-request-id') or header.get('request-id')
                try:
                    error=json.loads(cause.read(4096)).get('error') or {}
                    if isinstance(error,dict):
                        code=str(error.get('code') or error.get('type') or '')
                        if code and len(code)<80 and all(c.isalnum() or c in '-_.' for c in code):detail['provider_code']=code
                except (OSError,TypeError,ValueError):pass
            steps.append({'step':name,'status':'failed','error':f'{type(exc).__name__}: {exc}',**detail})
            break
    return _result(str(client.get('name') or ''),scope,steps)


def smoke_registry_provider(provider_name: str, *, scope: str = '') -> list[dict[str, Any]]:
    _diagnostic_context()  # Reject before even preparing diagnostic image inputs.
    entries=[e for e in api_registry.load_registry_entries() if e.name==provider_name]
    if not entries:raise ProviderSmokeError('Provider not found in api_registry: '+provider_name)
    results=[]
    for entry in entries:
        for selected in ([scope] if scope else list(entry.scopes)):
            if selected not in entry.scopes:raise ProviderSmokeError('Provider does not declare the requested scope')
            if selected=='image_generation':
                try:steps=[{'step':'configured','status':'passed'},
                           {'step':'image_generation','status':'passed',**_run_image_generation_step(entry)}]
                except Exception as exc:steps=[{'step':'image_generation','status':'failed','error':f'{type(exc).__name__}: {exc}'}]
                result=_result(entry.name,selected,steps)
            else:
                clients=[c for c in api_registry.model_clients_for_scope(selected) if c.get('name')==entry.name]
                if not clients:raise ProviderSmokeError('No usable model client for scope')
                result=smoke_model_provider(clients[0],scope=selected)
            result['registry_fingerprint']=registry_fingerprint(entry.raw)
            results.append(result)
    return results


def _run_text_step(client, *, scope):
    return _post_and_parse(client,_model_payload(client,'Return compact JSON only: {"ok":true}',[]),scope=scope,step='text')


def _run_image_step(client, *, scope):
    with tempfile.TemporaryDirectory() as tmp:
        image=Path(tmp)/'provider_smoke.jpg'
        Image.new('RGB',(32,32),(25,60,235)).save(image,format='JPEG')
        return _post_and_parse(client,_model_payload(client,'Read the solid swatch in the attached image. Return JSON with image_color set to the dominant color in English (red, green, blue, or black).',[image]),scope=scope,step='image')


def _model_payload(client, prompt, image_paths):
    protocol=str(client.get('protocol') or '').lower();model=str(client.get('model') or '')
    if vision_client._is_openai_responses_protocol(protocol):return vision_client._openai_responses_payload(model,prompt,image_paths,client)
    if vision_client._is_openai_chat_protocol(protocol):return vision_client._openai_chat_payload(model,prompt,image_paths,client)
    if protocol in {'gemini','google_gemini','native_gemini'}:
        return vision_client._gemini_native_payload([{'text':prompt},*[vision_client._image_part(p) for p in image_paths]],client)
    raise ProviderSmokeError('Unsupported diagnostic protocol: '+protocol)


def _post_and_parse(client, payload, *, scope, step):
    root,deadline=_diagnostic_context()
    if scope != 'visual_planning':raise ProviderSmokeError('Unsupported diagnostic scope')
    protocol=str(client.get('protocol') or '').lower();base=str(client.get('base_url') or '')
    headers=vision_client._openai_chat_headers(str(client.get('api_key') or ''),
        auth_mode=str(client.get('openai_auth_mode') or 'bearer'),bearer_token=client.get('bearer_token'))
    if vision_client._is_openai_responses_protocol(protocol):
        url=vision_client._openai_responses_url(base);parser=vision_client._parse_openai_responses_candidates
    elif vision_client._is_openai_chat_protocol(protocol):
        url=vision_client._openai_chat_completions_url(base);parser=vision_client._parse_openai_chat_candidates
    else:
        endpoint=vision_client._gemini_native_endpoint_url(base,str(client.get('model') or ''),'generateContent')
        mode=vision_client._normalize_gemini_auth_mode(str(client.get('auth_mode') or '')) or vision_client._gemini_auth_modes(base)[0]
        url,headers=vision_client._gemini_request_auth(endpoint,str(client.get('api_key') or ''),mode,client.get('bearer_token'))
        parser=vision_client._parse_generate_content_candidates
    identity={'operation':'provider_diagnostic','client':api_registry.model_client_physical_identity(client),'scope':scope,'payload':payload}
    from .planning_lookup import lookup_method, read_stored_response, read_stored_completion, lookup_binding
    lookup_key=''
    if step=='text' and lookup_method(client):
        lookup_key=vision_client.request_key_for_planning(input_revision_id([str(root),identity,lookup_binding(client)]))
        payload={**payload,'store':True,'metadata':{'factory_planning_request':lookup_key}}
        identity={**identity,'payload':payload}
    receipt={}
    def send():
        if time.monotonic()>=deadline:raise AdmissionDenied('Diagnostic lease expired before submission')
        admit_paid_request('planning')
        return vision_client._post_json_once(url,payload,headers=headers,
            timeout_seconds=min(90,max(1,int(deadline-time.monotonic())))).encode('utf-8')
    raw=perform_request(root/'reports/provider_smoke_requests',[f"smoke:{client.get('name')}:{scope}:{step}"],
        identity,send,receipt_observer=receipt.update)
    candidates=parser(raw.decode('utf-8'))
    expected='image_color' if step=='image' else 'ok'
    for candidate in candidates:
        try:value=json.loads(candidate)
        except (TypeError,ValueError):continue
        if isinstance(value,dict) and (str(value.get(expected,'')).strip().lower()=='blue' if step=='image' else value.get(expected) is True):break
    else:raise ProviderSmokeError('Saved response lacks the requested diagnostic JSON field: '+expected)
    if lookup_key:
        try:
            stored=(read_stored_response(client,url,json.loads(raw).get('id'),lookup_key)
                    if lookup_method(client)=='stored_responses' else read_stored_completion(client,url,lookup_key))
            if stored and json.loads(raw).get('id')==stored[0] and parser(stored[1].decode())==candidates:
                receipt['stored_completion_verified']=lookup_binding(client)
            else:receipt['stored_completion_lookup']='original_not_found'
        except (ValueError,OSError,vision_client.httpx.HTTPError) as exc:
            receipt['stored_completion_lookup']=type(exc).__name__
    return receipt


def _run_image_generation_step(entry):
    from .image_prompt_compiler import PROMPT_CONTRACT_VERSION
    from .image_provider_common import provider_concurrency_slot,provider_timeout_seconds
    from .image_provider_routing import _generate_with_provider_deadline
    from .image_response import response_binding,response_directory,recover_response,materialize_response
    from .imagegen_artifacts import assert_native_image
    from .io import write_bytes_atomic
    root,deadline=_diagnostic_context()
    source=Image.new('RGB',(384,384),'ivory')
    drawing=ImageDraw.Draw(source)
    drawing.ellipse((42,100,210,268),fill='navy',outline='black',width=6)
    drawing.rectangle((228,114,336,254),fill='gold',outline='black',width=6)
    canvases=[source]
    if 'multiple_reference_images' in entry.capabilities:
        palette=Image.new('RGB',source.size,'white')
        ImageDraw.Draw(palette).rounded_rectangle((64,64,320,320),radius=30,fill='orangered')
        canvases.append(palette)
    inputs=[]
    for canvas in canvases:
        buffer=io.BytesIO();canvas.save(buffer,format='PNG');inputs.append(buffer.getvalue())
    prompt=(f'IMAGE EDIT BRIEF {PROMPT_CONTRACT_VERSION}\n[ROLE]\nDiagnostic edit, not a listing product. '
        'Recolor the large navy circle orange-red. Keep the gold rectangle at the right and both black outlines. '
        '\n[REFERENCE]\nEdit the first attachment. Match the orange-red swatch in the second attachment when present. '
        '\n[STYLE]\nFlat colored geometric shapes on ivory.\n[TEXT]\nNo authored text, branding or watermark.'
        '\n[OUTPUT]\nReturn one square PNG image only.')
    task={'job_dir':str(root),'logical_task_id':'smoke:'+entry.name+':image','candidate_revision':0,'prompt':prompt,
          'task_fingerprint':input_revision_id({'provider':registry_fingerprint(entry.raw),'inputs':[hashlib.sha256(p).hexdigest() for p in inputs]}),
          'generation_references':[]}
    saved=recover_response(task)
    reused=bool(saved)
    if saved:receipt=Path(saved['receipt_path'])
    else:
        sources=[]
        for pixels in inputs:
            source=root/'reports/provider_smoke_inputs'/(hashlib.sha256(pixels).hexdigest()+'.png')
            write_bytes_atomic(source,pixels);sources.append(str(source))
        audit={'response_binding':response_binding(task),'logical_task_id':task['logical_task_id'],
               'request_id':task['task_fingerprint'],'purpose':'provider_diagnostic'}
        with provider_concurrency_slot(entry.name,deadline=deadline):
            remaining=min(provider_timeout_seconds(entry.name),deadline-time.monotonic())
            if remaining<=1:raise AdmissionDenied('Diagnostic deadline exhausted before image submission')
            receipt=_generate_with_provider_deadline(provider_name=entry.name,image_input_paths=sources,
                prompt=prompt,timeout_seconds=remaining,request_id=task['task_fingerprint'],
                request_audit=audit,response_directory=response_directory(task))
    native=materialize_response(receipt,deadline=deadline)
    assert_native_image(native.read_bytes())
    record=read_json(receipt)
    return {'receipt':str(receipt),'submitted_at':record.get('submitted_at'),'reused':reused,
            'reference_count':len(inputs),'native_sha256':hashlib.sha256(native.read_bytes()).hexdigest()}


def _has_capability(client, capability):
    raw=client.get('capabilities')
    if isinstance(raw,str):
        try:raw=json.loads(raw)
        except json.JSONDecodeError:raw=raw.replace(',',' ').split()
    return capability in {str(v).strip().lower().replace('-','_') for v in raw or []}
