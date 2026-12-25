"""Current source, transport, style and delivery boundaries after planner-loop replacement."""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from core.io import read_json,file_sha256,write_json


class VisualDesignRemediationTests(unittest.TestCase):
    def test_original_references_and_execution_permissions_remain_bound(self):
        from tests.convergence_fixture import verify_gateway_admission,verify_recovery_and_binding
        from tests.generation_selection_fixture import verify_execution_selection
        verify_gateway_admission(self)
        verify_recovery_and_binding(self)
        verify_execution_selection(self)

    def test_vision_admission_and_request_bounds(self):
        from tests.audit_delivery_fixture import verify_safe_redirects
        verify_safe_redirects(self)
        _verify_transport_deadline(self)
        from core import vision_gemini_client as client
        from core.image_provider_common import ProviderQueueUnavailable
        events=[]
        @contextmanager
        def slot(*args,**kwargs):events.append('admitted');yield
        def payload():events.append('encoded');return {'text':'fixture'}
        endpoint=dict(name='primary',base_url='https://fixture.invalid/v1',api_key='fixture')
        def send(*args,on_submit,**kwargs):
            on_submit()
            return 'ok'
        with patch.object(client,'provider_concurrency_slot',side_effect=slot),patch.object(client,'_post_json_once',side_effect=send), \
             patch('core.batch_ledger.admit_paid_request',return_value='mock-network-admission'):
            self.assertEqual('ok',client._post_vision_request(endpoint,'https://fixture.invalid',payload,headers={},timeout_seconds=5,deadline=time.monotonic()+10,on_submit=lambda:events.append('submitted')))
        self.assertEqual(['admitted','encoded','submitted'],events)
        with patch.object(client,'provider_concurrency_slot',side_effect=ProviderQueueUnavailable('fixture','busy')),patch.object(client,'_post_json_once') as network:
            with self.assertRaises(ProviderQueueUnavailable):client._post_vision_request(endpoint,'https://fixture.invalid',payload,headers={},timeout_seconds=5,deadline=time.monotonic()+1,on_submit=lambda:events.append('submitted'))
            network.assert_not_called()
        self.assertEqual(['admitted','encoded','submitted'],events)
        with patch.object(client,'MAX_VISION_REQUEST_BYTES',8,create=True), \
             patch.object(client,'provider_concurrency_slot',side_effect=slot), \
             patch('core.batch_ledger.admit_paid_request') as paid, \
             patch.object(client,'_post_json_once') as network:
            with self.assertRaises(client.VisionRequestError) as rejected:
                client._post_vision_request(endpoint,'https://fixture.invalid',lambda:{'text':'x'*50},
                    headers={},timeout_seconds=5,deadline=time.monotonic()+10,on_submit=lambda:events.append('submitted'))
            self.assertEqual(0,rejected.exception.metadata['physical_request_count'])
            network.assert_not_called();paid.assert_not_called()
        with patch.object(client,'provider_concurrency_slot',side_effect=slot), \
             patch('core.batch_ledger.admit_paid_request',return_value='bounded-large-mock'), \
             patch.object(client,'_post_json_once',return_value='ok') as network:
            self.assertEqual('ok',client._post_vision_request(endpoint,'https://fixture.invalid',
                lambda:{'text':'x'*4_300_000},headers={},timeout_seconds=5,
                deadline=time.monotonic()+10,on_submit=lambda:None))
            self.assertGreater(network.call_args.args[1].__len__(),4*1024*1024)

def _assert_transport_deadlines(test, url):
    from http.client import IncompleteRead
    from core import vision_gemini_client as client
    audit={}
    test.assertEqual('{}',client._post_json_once(url+'/ok',{}, {},timeout_seconds=2,audit=audit))
    test.assertEqual('fixture-gateway-id',audit['response_headers']['x-request-id'])
    with test.assertRaises(IncompleteRead):client._post_json_once(url+'/truncated',{}, {},timeout_seconds=2)
    with test.assertRaises(client.urllib.error.HTTPError) as rejected:
        client._post_json_once(url+'/error',{}, {},timeout_seconds=2,audit=audit)
    test.assertEqual(402,rejected.exception.code)
    test.assertEqual(b'{}',rejected.exception.read())
    for route in ('error','balance'):
        audit={}
        with test.assertRaises(client.urllib.error.HTTPError):
            client._post_json_once(url+'/'+route,{}, {},timeout_seconds=2,audit=audit)
        test.assertTrue(audit['response_complete'])
        test.assertEqual('rejected' if route=='balance' else 'unknown',audit['request_outcome'])
        event=client._emit_attempt(None,request_id='fixture',client={'_transport':audit},model='fixture',protocol='test',
            attempt=1,status='transport_failure',started=time.monotonic())
        test.assertTrue(event['response_body_sha256']);test.assertIn('error' if route=='balance' else '{}',event['response_body'])
        test.assertNotIn('_response_body',event['transport'])
    for route in ('slow','headers','error-slow','upload'):
        started=time.monotonic()
        payload={'padding':'x'*3_000_000} if route=='upload' else {}
        with test.assertRaises(TimeoutError):
            client._post_json_once(url+'/'+route,payload,{},timeout_seconds=2,deadline=started+.15)
        test.assertLess(time.monotonic()-started,.6,route)


def verify_loopback_transport_deadlines(test):
    # Cold optional-backend imports can exceed this fixture's two-second wire
    # deadline on Windows. Warm imports only; request/deadline bounds stay unchanged.
    import anyio._backends._asyncio
    import httpcore._backends.anyio
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    from threading import Thread
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            if self.path=='/upload':time.sleep(.4);return
            self.rfile.read(int(self.headers.get('Content-Length','0')))
            if self.path=='/headers':time.sleep(.4)
            body=b'{"error":{"type":"insufficient_balance"}}' if self.path=='/balance' else b'{}'
            self.send_response(402 if self.path.startswith('/error') or self.path=='/balance' else 200)
            self.send_header('x-request-id','fixture-gateway-id')
            self.send_header('Content-Length',str(len(body)) if self.path in {'/ok','/error','/balance'} else '100');self.end_headers()
            try:
                if self.path in {'/ok','/truncated','/error','/balance'}:self.wfile.write(body)
                else:
                    for _ in range(20):self.wfile.write(b'x');self.wfile.flush();time.sleep(.04)
            except ConnectionError:pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=Thread(target=lambda:server.serve_forever(poll_interval=.01),daemon=True);thread.start()
    try:
        url=f'http://127.0.0.1:{server.server_port}'
        _assert_transport_deadlines(test, url)
    finally:
        server.shutdown();server.server_close();thread.join(timeout=1)


def _verify_transport_deadline(test):
    import asyncio
    import httpx
    from core import vision_gemini_client as client
    from tests.offline_guard import mock_transport_loop

    class Body(httpx.AsyncByteStream):
        def __init__(self, route):
            self.route = route

        async def __aiter__(self):
            if self.route in ('/slow', '/error-slow'):
                yield b'x'
                await asyncio.sleep(1)
            yield b'{"error":{"type":"insufficient_balance"}}' if self.route == '/balance' else b'{}'
            if self.route == '/truncated':
                raise httpx.RemoteProtocolError('incomplete fixture body')

    async def respond(request):
        route = request.url.path
        if route in ('/upload', '/headers'):
            await asyncio.sleep(1)
        status = 402 if route.startswith('/error') or route == '/balance' else 200
        return httpx.Response(status, stream=Body(route), headers={'x-request-id': 'fixture-gateway-id'})

    client_class = httpx.AsyncClient
    with mock_transport_loop(), patch.object(client.httpx, 'AsyncClient',
            side_effect=lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw)):
        _assert_transport_deadlines(test, 'https://fixture.invalid')
    endpoint=dict(name='primary',base_url='https://fixture.invalid/v1',api_key='fixture')
    alias={**endpoint,'name':'alias','model':'different-model'};other={**endpoint,'name':'other','base_url':'https://other.invalid/v1'}
    with patch.object(client,'gemini_clients',return_value=[endpoint,alias,other]),patch.object(client,'provider_concurrency_limit',return_value=1):
        test.assertEqual(client._vision_resource(endpoint)[1],client._vision_resource(alias)[1]);test.assertNotEqual(client._vision_resource(endpoint)[1],client._vision_resource(other)[1])


if __name__=='__main__':
    unittest.main()
