"""Image boundary contracts merged into the existing production cases."""
from io import BytesIO
from functools import lru_cache
import base64
import json
from pathlib import Path
import tempfile
from unittest.mock import patch
from PIL import Image, ImageDraw


@lru_cache(maxsize=8)
def native_bytes(size=(1024, 1024)):
    image = Image.new('RGB', size, 'white')
    ImageDraw.Draw(image).rectangle((size[0]//4, size[1]//4, size[0]*3//4, size[1]*3//4), fill='#808080')
    out = BytesIO(); image.save(out, format='PNG')
    return out.getvalue()


def verify_native_and_transport(test):
    from core import image_provider_transport as transport
    from core.imagegen_artifacts import assert_native_image, assert_image_output, normalize_native_image
    from core.image_provider_common import CandidateCommitError, ImageOutputRejected
    good = native_bytes()
    for side in (768,1024,1254,2048):
        test.assertEqual([side,side],assert_native_image(native_bytes((side,side)))['size'])
    for data in (native_bytes((2, 2)), native_bytes((1024, 1000))):
        with test.assertRaises(CandidateCommitError):
            assert_native_image(data)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/'solid.png'
        for color in ('#808080', '#ff0000', '#ffffff', '#000000'):
            Image.new('RGB', (1600, 1600), color).save(path)
            with test.assertRaises(Exception):
                assert_image_output(path)
            with test.assertRaises(CandidateCommitError):
                assert_native_image(path.read_bytes())
        Image.new('RGBA', (1024, 1024), (0, 0, 0, 0)).save(path)
        with test.assertRaises(CandidateCommitError):
            assert_native_image(path.read_bytes())
        for mode, white, black, transparency in [('RGB', 'white', 'black', (0, 0, 0)), ('L', 255, 0, 0), ('P', 255, 0, 0)]:
            image = Image.new(mode, (1024, 1024), white)
            if mode == 'P': image.putpalette([v for i in range(256) for v in (i, i, i)])
            ImageDraw.Draw(image).rectangle((256, 256, 768, 768), fill=black)
            image.save(path, format='PNG', transparency=transparency)
            data = path.read_bytes()
            with test.assertRaises(ImageOutputRejected): assert_native_image(data)
            with Image.open(BytesIO(normalize_native_image(data))) as visible:
                test.assertEqual('RGB', visible.mode)
                test.assertNotIn('transparency', visible.info)
                test.assertEqual((255, 255, 255), visible.getpixel((512, 512)))
            with test.assertRaises(Exception): assert_image_output(path)
        image = Image.new('RGB', (1024, 1024), 'white')
        draw = ImageDraw.Draw(image)
        draw.rectangle((256, 256, 768, 768), fill='black')
        draw.rectangle((10, 10, 30, 30), fill='#808080')
        image.save(path, format='PNG', transparency=(0, 0, 0))
        data = path.read_bytes()
        test.assertEqual([1024, 1024], assert_native_image(data)['size'])
        with Image.open(BytesIO(normalize_native_image(data))) as visible:
            test.assertEqual((255, 255, 255), visible.getpixel((512, 512)))
            test.assertEqual((128, 128, 128), visible.getpixel((20, 20)))
    import errno
    for failure in (MemoryError('bounded local memory'), OSError(errno.ENOMEM, 'local allocator'),
                    OSError('out of memory when reading image file'), OSError('decoder fixture not available'),
                    OSError('unknown local codec failure'), RuntimeError('local decoder fault')):
        with patch('PIL.Image.open', side_effect=failure):
            with test.assertRaises(CandidateCommitError) as raised: assert_native_image(good)
            test.assertNotIsInstance(raised.exception, ImageOutputRejected)
            if not isinstance(failure, RuntimeError):
                with test.assertRaises(CandidateCommitError) as raised: transport._validate_output_bytes(good)
                test.assertNotIsInstance(raised.exception, ImageOutputRejected)
    source = native_bytes((5000, 1000))
    bounded = transport._bounded_image_data_url_bytes(source)
    test.assertEqual((4096,819), Image.open(BytesIO(bounded)).size)
    # Count actual chunks, even with a missing/lying Content-Length.
    class Response:
        status_code = 200
        headers = {}
        closed = False
        def iter_content(self, chunk_size):
            yield good
            yield b'x'
            raise AssertionError('Read beyond the first excessive chunk')
        def close(self): self.closed = True
    response = Response()
    with patch.object(transport, 'IMAGE_OUTPUT_MAX_BYTES', len(good)), patch.object(
            transport, 'request_public_url', return_value=response):
        with test.assertRaises(CandidateCommitError):
            transport._download_image_bytes('https://example.invalid/generated.png')
    test.assertTrue(response.closed)
    payload = json.dumps({'data': [{'b64_json': base64.b64encode(good).decode()}]})
    with patch.object(transport, 'IMAGE_OUTPUT_MAX_BYTES', len(good)):
        test.assertEqual(good, transport._decode_image_response(payload))
        bad = json.dumps({'data': [{'b64_json': base64.b64encode(good+b'x').decode()}]})
        with test.assertRaises(CandidateCommitError):
            transport._decode_image_response(bad)
    with patch.object(transport, 'IMAGE_RESPONSE_MAX_BYTES', 10):
        with test.assertRaises(CandidateCommitError):
            transport._decode_image_response(payload)
        from types import SimpleNamespace
        body = BytesIO(b'x'*11)
        with test.assertRaises(ImageOutputRejected) as raised:
            transport._bounded_response_bytes(SimpleNamespace(headers={'Content-Length':'1'}, read=body.read))
        test.assertEqual(11, body.tell())
        test.assertEqual(b'x'*10, raised.exception.partial)
        exact = BytesIO(b'x'*10)
        test.assertEqual(b'x'*10, transport._bounded_response_bytes(SimpleNamespace(headers={}, read=exact.read)))
        declared = BytesIO(b'x'*11)
        with test.assertRaises(ImageOutputRejected):
            transport._bounded_response_bytes(SimpleNamespace(headers={'Content-Length':'11'}, read=declared.read))
        test.assertEqual(0, declared.tell())
    with patch.object(transport, 'IMAGE_OUTPUT_MAX_PIXELS', 10):
        with test.assertRaises(CandidateCommitError):
            transport._decode_image_response(payload)


def verify_rejection_disposition(test):
    from core.image_response import (begin_response, submit_response, save_response, recover_response,
        response_binding, response_directory, resolve_response, response_submission_metrics)
    from core.image_generation_executor import generate_one, _finalize_local as finalize_candidate
    from core.image_provider_common import CandidateCommitError
    from core.io import read_json
    with tempfile.TemporaryDirectory() as tmp:
        job = Path(tmp)
        task = dict(job_dir=tmp, logical_task_id='generate:B1:main', task_fingerprint='fixture',
            candidate_revision=0, child='B1', role='main', prompt='fixture', generation_references=[],
            output_path=str(job/'fixture.candidate0.png'), source_path='source.png')
        (job/'source.png').write_bytes(native_bytes())
        audit = dict(response_binding=response_binding(task), logical_task_id=task['logical_task_id'], request_id='paid-once')
        receipt = begin_response(response_directory(task), provider='fixture', audit=audit)
        submit_response(receipt, audit)
        save_response(receipt, native_bytes((2,2)), audit)
        with patch('core.image_generation_executor.send_provider_request') as remote, patch(
                'core.image_generation_executor.reserve_image'), patch('core.image_generation_executor.release_image'):
            saved = generate_one(task, plugin=None)
            with test.assertRaises(CandidateCommitError):
                finalize_candidate(saved, plugin=None)
            test.assertEqual('output_rejected', read_json(receipt)['status'])
            with test.assertRaises(CandidateCommitError):
                generate_one(task, plugin=None)
            remote.assert_not_called()
        test.assertTrue(receipt.with_suffix('.bin').is_file())
        test.assertEqual(1, response_submission_metrics(job)['image_provider_submission_count'])
        relative = receipt.relative_to(job).as_posix()
        result = resolve_response(job, relative, action='approve_one_resend', reason='Operator reviewed rejected native output; one replacement authorized')
        test.assertEqual(0, result['requests_sent'])
        test.assertEqual({}, recover_response(task))
        replacement = begin_response(response_directory(task), provider='fixture', audit=audit)
        test.assertEqual(1, response_submission_metrics(job)['image_provider_submission_count'])
        # The transport worker, not the test, crosses the replacement POST boundary.
        from core.image_provider_common import ImageOutputRejected
        from core.image_provider_routing import _provider_worker
        from queue import Queue
        queue=Queue()
        def limited(**kwargs):
            kwargs['request_observer'](kwargs['request_audit'])
            raise ImageOutputRejected('Synthetic envelope byte limit reached')
        with patch('core.image_provider_routing.generate_with_registry_image_provider', side_effect=limited):
            _provider_worker('fixture',[str(job/'source.png')],'fixture','paid-once',str(replacement),queue)
        event=queue.get_nowait()
        if event.get('event'):event=queue.get_nowait()
        test.assertTrue(event['local_failure'])
        test.assertEqual('output_rejected',read_json(replacement)['status'])
        with test.assertRaises(CandidateCommitError):recover_response(task)
        test.assertEqual(2,response_submission_metrics(job)['image_provider_submission_count'])
        # Retained rejected bytes must not re-block an explicitly authorized replacement.
        with patch('core.image_response.IMAGE_OUTPUT_MAX_BYTES',1):
            resolve_response(job,replacement.relative_to(job).as_posix(),action='approve_one_resend',reason='Second rejected result explicitly disposed')
            third=begin_response(response_directory(task),provider='fixture',audit=audit)
            submit_response(third,audit)
        test.assertEqual(3,response_submission_metrics(job)['image_provider_submission_count'])
    from types import SimpleNamespace
    from http.client import IncompleteRead
    from core import image_provider_transport as transport
    from core.image_response import save_transport_response, materialize_response
    jpeg = BytesIO()
    with Image.open(BytesIO(native_bytes())) as image: image.save(jpeg, format='JPEG')
    envelope = json.dumps({'data': [{'b64_json': base64.b64encode(jpeg.getvalue()[:250]).decode()}]}).encode()
    prefix, tail = b'first completed chunk', b'last incomplete chunk'
    spec = transport.ImageProviderSpec(name='fixture', display='fixture', api_type='openai_images_edit',
        url='https://fixture.invalid', model='gpt-image-2', key_env='', protocol_profile={},
        request_size='1024x1024', output_contract='square')
    class Response:
        headers = {}
        def __init__(self, partial): self.partial, self.reads, self.stream = partial, 0, BytesIO(envelope)
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, size):
            if not self.partial: return self.stream.read(size)
            self.reads += 1
            if self.reads == 1: return prefix
            raise IncompleteRead(tail, 1)
    for mode in ('header_recovery', 'header_worker', 'partial', 'overflow_partial'):
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp); (job/'source.png').write_bytes(native_bytes())
            task = dict(job_dir=tmp, logical_task_id='generate:B1:main', task_fingerprint='fixture',
                candidate_revision=0, child='B1', role='main', prompt='fixture', generation_references=[])
            audit = dict(response_binding=response_binding(task), logical_task_id=task['logical_task_id'], request_id=mode)
            receipt = begin_response(response_directory(task), provider='fixture', audit=audit)
            if mode == 'header_recovery':
                submit_response(receipt, audit)
                save_transport_response(receipt, 'body', envelope, audit)
                with test.assertRaises(CandidateCommitError): materialize_response(receipt)
            else:
                limit = 41 if mode == 'overflow_partial' else transport.IMAGE_RESPONSE_MAX_BYTES
                with patch.object(transport, '_image_provider_spec', return_value=spec), patch.object(
                        transport, '_provider_api_key', return_value='local-fixture-token'), patch.object(
                        transport, '_canonical_image_edit_request', return_value=SimpleNamespace(
                            prompt='fixture', quality='', background='', moderation='', size='1024x1024')), patch.object(
                        transport, '_openai_images_edit_multipart_body', return_value=(b'fixture request', 'fixture')), patch.object(
                        transport, 'IMAGE_RESPONSE_MAX_BYTES', limit), patch.object(
                        transport, '_decode_image_response', wraps=transport._decode_image_response) as decode, patch.object(
                        transport.urllib.request, 'urlopen', return_value=Response(mode in ('partial', 'overflow_partial'))) as remote:
                    _provider_worker('fixture', [str(job/'source.png')], 'fixture', mode, str(receipt), Queue())
                test.assertEqual(1, remote.call_count)
                test.assertEqual(1 if mode == 'header_worker' else 0, decode.call_count)
            record = read_json(receipt)
            test.assertEqual('submitted' if mode == 'partial' else 'output_rejected', record['status'])
            test.assertEqual(1, response_submission_metrics(job)['image_provider_submission_count'])
            if mode in ('partial', 'overflow_partial'):
                expected = prefix+tail if mode == 'partial' else (prefix+tail)[:41]
                test.assertEqual(expected, receipt.with_suffix('.partial').read_bytes())
                test.assertNotIn('body_sha256', record)
            else:
                test.assertEqual(envelope, receipt.with_suffix('.http').read_bytes())
                test.assertFalse(receipt.with_suffix('.bin').exists())
            if mode != 'partial':
                with test.assertRaises(CandidateCommitError): recover_response(task)
                result = resolve_response(job, receipt.relative_to(job).as_posix(), action='approve_one_resend', reason='Explicit fixture disposition')
                test.assertEqual(0, result['requests_sent'])
                test.assertEqual(1, response_submission_metrics(job)['image_provider_submission_count'])
