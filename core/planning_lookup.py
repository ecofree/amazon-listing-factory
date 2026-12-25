"""Read the original stored planning completion on the account which accepted it."""
from __future__ import annotations

import hashlib
import json
import re
import time
from urllib.parse import urlsplit

import httpx

from .io import read_json, write_json
from .model_router import _client_capabilities


def stored_chat(client):
    from .vision_gemini_client import _is_openai_chat_protocol, _openai_store_value
    return (_is_openai_chat_protocol(client.get('protocol')) and _openai_store_value(client) is not False
            and 'stored_chat_completions' in _client_capabilities(client))


def lookup_method(client):
    from .vision_gemini_client import _is_openai_responses_protocol, _openai_store_value
    if stored_chat(client):return 'stored_chat_completions'
    if (_is_openai_responses_protocol(client.get('protocol')) and _openai_store_value(client) is not False
            and 'stored_responses' in _client_capabilities(client)):return 'stored_responses'
    return ''


def account_id(client):
    key = str(client.get('bearer_token') or client.get('api_key') or '')
    return hashlib.sha256(('planning-account\0'+key).encode()).hexdigest()


def original_route(provider, settings=None):
    from . import vision_gemini_client as vision
    from .api_registry import model_clients_for_scope
    clients=(vision.gemini_clients(client_scope='visual_planning') if settings is None
             else model_clients_for_scope('visual_planning',settings=settings))
    entries = [c for c in clients if c.get('name') == provider]
    if len(entries) != 1:
        return None
    client = entries[0]
    if vision._is_openai_chat_protocol(client.get('protocol')):
        url = vision._openai_chat_completions_url(client['base_url'])
    elif vision._is_openai_responses_protocol(client.get('protocol')):
        url = vision._openai_responses_url(client['base_url'])
    else:
        return None
    return client, url


def _read(session, url, params=None):
    with session.stream('GET', url, params=params) as response:
        response.raise_for_status()
        raw = bytearray()
        end = time.monotonic() + 12
        for chunk in response.iter_bytes(65536):
            if time.monotonic() > end or len(raw) + len(chunk) > 31*1024*1024:
                raise ValueError('Stored completion exceeds the lookup time or byte limit')
            raw.extend(chunk)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('Stored completion response is not an object')
        return data, bytes(raw)


def lookup_binding(client):
    from . import vision_gemini_client as vision
    endpoint=str(client.get('base_url') or '').rstrip('/')
    if vision._is_openai_chat_protocol(client.get('protocol')):endpoint=vision._openai_chat_completions_url(endpoint)
    elif vision._is_openai_responses_protocol(client.get('protocol')):endpoint=vision._openai_responses_url(endpoint)
    return hashlib.sha256(json.dumps([endpoint,client.get('model'),account_id(client)]).encode()).hexdigest()


def verified_lookup(client):
    if not lookup_method(client):return False
    from .provider_smoke_store import read_smoke_results
    try:
        rows=read_smoke_results()
    except (OSError,ValueError):
        return False
    expected=lookup_binding(client)
    return any(r.get('scope')=='visual_planning' and r.get('provider')==client.get('name') and isinstance(r.get('steps'),list)
               and any(isinstance(s,dict) and s.get('stored_completion_verified')==expected for s in r['steps'])
               for r in rows)


def read_stored_completion(client,url,key):
    from . import vision_gemini_client as vision
    def belongs(item):
        return (isinstance(item,dict) and item.get('model') == client['model']
                and isinstance(item.get('metadata'),dict) and item['metadata'].get('factory_planning_request') == key)
    headers = vision._openai_chat_headers(client['api_key'], auth_mode=vision._openai_auth_modes(client)[0],
                                          bearer_token=client.get('bearer_token'))
    with httpx.Client(headers=headers,timeout=8,follow_redirects=False) as session:
        page, _ = _read(session,url,{'metadata[factory_planning_request]':key,'limit':2})
        items = page.get('data')
        if not isinstance(items,list) or len(items)>1 or page.get('has_more'):
            raise ValueError('Stored completion listing is ambiguous or incomplete')
        if not items:return None
        item=items[0]
        if not belongs(item) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}',str(item.get('id') or '')):
            raise ValueError('Stored completion list did not echo the original identity')
        result,body=_read(session,url+'/'+item['id'])
        if not belongs(result) or result.get('id')!=item['id'] or not vision._parse_openai_chat_candidates(body.decode()):
            raise ValueError('Stored completion body did not match the original planning request')
        return item['id'],body


def read_stored_response(client,url,response_id,key):
    from . import vision_gemini_client as vision
    if not isinstance(response_id,str) or not re.fullmatch(r'resp_[A-Za-z0-9_-]{1,190}',response_id):
        return None
    headers=vision._openai_chat_headers(client['api_key'],auth_mode=vision._openai_auth_modes(client)[0],
                                         bearer_token=client.get('bearer_token'))
    with httpx.Client(headers=headers,timeout=8,follow_redirects=False) as session:
        item,body=_read(session,url+'/'+response_id)
    if (item.get('id')!=response_id or item.get('model')!=client['model'] or
            key and (item.get('metadata') or {}).get('factory_planning_request')!=key):
        raise ValueError('Stored response identity differs from the original planning request')
    if item.get('status') in {'queued','in_progress'}:return None
    if item.get('status') not in {'failed','cancelled','incomplete'} and (
            item.get('status')!='completed' or not vision._parse_openai_responses_candidates(body.decode())):
        raise ValueError('Stored response lacks a terminal outcome')
    return response_id,body


def retrieve(journal, identity, trace, original, *, now, settings=None):
    """A lookup miss or error describes the GET only. It can never authorize a POST."""
    method=original.get('result_lookup')
    location = trace/'result_lookup.json'
    def unavailable(reason):
        # Preserve the last GET separately. No timer or remote attempt until this binding changes.
        state={'local_request_id':identity,'result':reason}
        if location.is_file():
            try:prior=read_json(location)
            except (OSError,ValueError):prior={}
            if isinstance(prior,dict) and prior.get('local_request_id')==identity:
                last=prior if 'attempt' in prior else prior.get('last_get')
                if last:state['last_get']=last
                if prior==state:return
        write_json(location,state)
    if method not in {'stored_chat_completions','stored_responses'}:
        return unavailable('lookup_unsupported')
    if method=='stored_responses' and not original.get('response_id'):
        return unavailable('missing_response_id')
    bound = original_route(original['provider'],settings)
    if not bound:
        return unavailable('original_route_unavailable')
    client, url = bound
    endpoint = urlsplit(url)
    if (lookup_method(client)!=method or endpoint.scheme != 'https' or endpoint.netloc != original.get('endpoint_authority')
            or endpoint.path != original['endpoint_path'] or client['model'] != original['model']
            or account_id(client) != original.get('lookup_account')):
        return unavailable('original_binding_mismatch')
    try:last = read_json(location) if location.is_file() else {}
    except (OSError,ValueError):last={}
    prior=last
    if isinstance(last,dict) and last.get('local_request_id')==identity:
        last=last.get('last_get',last)
    if (not isinstance(last,dict) or last.get('local_request_id')!=identity or type(last.get('attempt'))!=int
            or not isinstance(last.get('next_at'),(int,float))):last={}
    if last.get('next_at', 0) > now:
        if last!=prior:write_json(location,last)
        return last['next_at']
    attempt = last.get('attempt', 0) + 1
    due = now + min(900, 30 * 2**min(attempt-1, 5))
    record = dict(local_request_id=identity, attempt=attempt, next_at=due, observed_at=now)
    key = original['client_request_id']
    try:
        found=(read_stored_response(client,url,original['response_id'],key) if method=='stored_responses'
               else read_stored_completion(client,url,key))
        if found is None:
            record['result']='no_match'
        else:
            completion_id,body=found
            journal.save_transport(identity,trace,'body_received',{
                **original,'http_status':200,'response_complete':True,'response_bytes':len(body),
                'retrieved_completion_id':completion_id,
                'response_source':'authenticated_stored_completion'},body)
            record.update(result='received',completion_id=completion_id)
    except httpx.HTTPStatusError as exc:
        record.update(result='lookup_http_error',http_status=exc.response.status_code)
    except (httpx.HTTPError,ValueError) as exc:
        record.update(result='lookup_unavailable',error=type(exc).__name__)
    write_json(location,record)
    return None if record['result']=='received' else due
