from __future__ import annotations
from contextlib import nullcontext

import hashlib
from html.parser import HTMLParser
import json
import mimetypes
import os
from pathlib import Path
import re
import time
from urllib.parse import urlparse

import requests

from .batch_ledger import admit_paid_request
from .io import read_json, write_json
from .process_lock import process_file_lock
from .service_response import (
    LocalResponseUnavailable, RequestNotSent, RequestRejected, ServiceOutcomeUnknown, perform_request,
    prepare_request, rejected_submission, start_submission,
)
from .text_evidence import normalize_text
from .url_safety import UnsafeUrlError, assert_public_http_url, assert_response_peer_public, request_public_url


PADDLEOCR_MODEL = "PaddleOCR-VL-1.6"
PADDLEOCR_RECEIPTS = "reports/paddleocr_vl/requests"
_TRANSCRIPTION_VERSION = "structured-lines-v1"
_DEFAULT_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_OPTIONS = {"useDocOrientationClassify": False, "useDocUnwarping": False, "useOcrForImageBlock": True}
_MAX_ACK_BYTES = 64 * 1024
_MAX_RESULT_BYTES = 16 * 1024 * 1024


class _OcrError(RuntimeError):
    retry_after=0

    @classmethod
    def http(cls,stage,response):
        error=cls(f"PaddleOCR {stage} returned HTTP {response.status_code}")
        value=str(response.headers.get('Retry-After','')).strip()
        if value.isdigit():
            error.retry_after=int(value)
        elif value:
            from email.utils import parsedate_to_datetime
            try:error.retry_after=max(0,parsedate_to_datetime(value).timestamp()-time.time())
            except (ValueError,TypeError,OverflowError):pass
        return error


class _UseConfiguredRoute(Exception):
    pass


class _JobFailed(_OcrError):
    pass


class _BlockText(HTMLParser):
    """Render a transcription block as text while keeping table rows intact."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"td", "th"}:
            self.parts.append(" | ")
        elif tag in {"tr", "p", "div", "li"}:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def _block_lines(content):
    parser = _BlockText()
    parser.feed(re.sub(r"!\[[^\]\n]*\]\([^\n]*\)", "", content))
    parser.close()
    lines = [line for part in "".join(parser.parts).splitlines() if (line := normalize_text(part.strip(" |")))]
    # Document order inside a single printed block is sometimes unit, value, heading.
    units = [i for i, line in enumerate(lines) if re.fullmatch(r"(?:lbs?|[I1]bs?|kg)", line, re.I)]
    if len(units) == 1:
        numbers = [i for i, line in enumerate(lines) if re.fullmatch(r"\d+(?:[.,]\d+)?", line)]
        headings = [i for i, line in enumerate(lines) if re.fullmatch(r"(?:weight |load )?capacity|weight limit|load limit", line, re.I)]
        if len(numbers) == len(headings) == 1:
            start, _, end = sorted([units[0], numbers[0], headings[0]])
            if end - start == 2:
                unit = re.sub(r"^[I1]b", "lb", lines[units[0]], flags=re.I)
                lines[start:end + 1] = [f"{lines[headings[0]]} {lines[numbers[0]]} {unit}"]
    return lines


def _structured_lines(records, *, captions_only=False) -> list[str]:
    """Read every structured block, including footers omitted from Markdown."""
    lines = []
    pages = 0
    for record in records:
        document = record.get("result") if isinstance(record, dict) else None
        results = document.get("layoutParsingResults") if isinstance(document, dict) else None
        if not isinstance(results, list) or not results:
            raise _OcrError("PaddleOCR returned no structured pages")
        for page in results:
            pruned = page.get("prunedResult") if isinstance(page, dict) else None
            blocks = pruned.get("parsing_res_list") if isinstance(pruned, dict) else None
            if not isinstance(blocks, list):
                raise _OcrError("PaddleOCR returned an incomplete structured page")
            pages += 1
            for block in blocks:
                content = block.get("block_content") if isinstance(block, dict) else None
                if not isinstance(content, str):
                    raise _OcrError("PaddleOCR returned an invalid transcription block")
                if captions_only and block.get('block_label') not in {
                        'text', 'doc_title', 'paragraph_title', 'figure_title', 'figure_caption', 'table_title'}:
                    continue
                lines.extend(_block_lines(content))
    if not pages:
        raise _OcrError("PaddleOCR returned an empty structured result")
    return lines


def _remaining(deadline: float, limit: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _OcrError("PaddleOCR result timed out")
    return min(limit, remaining)


def _read_response(response: requests.Response, deadline: float, max_bytes: int) -> bytes:
    body = bytearray()
    for chunk in response.iter_content(chunk_size=65536):
        _remaining(deadline, 30)
        body.extend(chunk)
        if len(body) > max_bytes:
            raise _OcrError("PaddleOCR response exceeds the size limit")
    return bytes(body)


def _api_data(body: bytes) -> dict:
    value = json.loads(body)
    if not isinstance(value, dict) or not isinstance(value.get("data"), dict):
        raise _OcrError("PaddleOCR returned an invalid API response")
    if value.get("code") not in (0, None):
        raise _OcrError("PaddleOCR declined the API request")
    return value["data"]


def _queue_refusal(status, body):
    return status==429 or _queue_full(body) and status not in {401,403}


def _queue_delay(route, sha):
    from .model_call_health import model_call_health_ledger_path
    try:
        entry=read_json(model_call_health_ledger_path())['entries'][f'ocr|{route}|{PADDLEOCR_MODEL}']
        due=entry['retry_at']+int(sha[:4],16)%12
        if due>time.time():raise _QueueDeferred(due,entry['refusal_id'])
    except (KeyError,OSError,ValueError,TypeError):return


class _QueueDeferred(Exception):
    """Another original was declined on this route. This source has not been submitted."""


def _submit(image: Path, data: bytes, url: str, headers: dict, deadline: float, route: str) -> bytes:
    with prepare_request():
        timeout = _remaining(deadline, 25)
        assert_public_http_url(url)
        form = {"model": PADDLEOCR_MODEL, "optionalPayload": json.dumps(_OPTIONS)}
        files = {"file": (image.name, data, mimetypes.guess_type(image)[0])}
        admit_paid_request("ocr")
    checkpoint = start_submission()
    with requests.post(url, headers=headers, data=form, files=files, stream=True,
                       allow_redirects=False, timeout=timeout) as response:
        assert_response_peer_public(response, hostname=urlparse(url).hostname or "")
        body = _read_response(response, deadline, _MAX_ACK_BYTES)
        if response.status_code in {400, 401, 403, 404, 422, 429} or _queue_full(body):
            full=_queue_refusal(response.status_code,body)
            from email.utils import parsedate_to_datetime
            delay=getattr(response,'headers',{}).get('Retry-After','')
            try:seconds=float(delay) if str(delay).isdigit() else parsedate_to_datetime(str(delay)).timestamp()-time.time()
            except (ValueError,TypeError,OverflowError):seconds=30
            rejection = rejected_submission(checkpoint, body, http_status=response.status_code,
                                           retry_at=time.time()+max(1,seconds) if full else None)
            if rejection:
                if full:
                    from .model_call_health import record_model_call_event
                    try:
                        record_model_call_event(scope='ocr',provider=route,model=PADDLEOCR_MODEL,status='rate_limit_failure',
                                                attempt_id=rejection.receipt_id,retry_at=rejection.retry_at)
                    except (OSError,ValueError):pass  # The original refusal remains authoritative.
                raise rejection
        if response.status_code != 200:
            raise _OcrError(f"PaddleOCR submission returned HTTP {response.status_code}")
        return body


def _queue_full(body):
    try:
        result=json.loads(body)
    except (ValueError, UnicodeError):
        return False
    return isinstance(result,dict) and str(result.get('code'))=='10010'


def _read_job(url: str, headers: dict, deadline: float, interval: float, *, single_poll=False):
    while True:
        try:
            with requests.get(url, headers=headers, allow_redirects=False, stream=True,
                              timeout=_remaining(deadline, 15)) as response:
                assert_response_peer_public(response, hostname=urlparse(url).hostname or "")
                if response.status_code != 200:
                    raise _OcrError.http("job status",response)
                data = _api_data(_read_response(response, deadline, _MAX_ACK_BYTES))
        except (requests.ConnectionError, requests.Timeout):
            if single_poll:raise
            time.sleep(_remaining(deadline, interval))
            continue
        if data.get("jobId") not in (None, url.rsplit("/",1)[-1]):
            raise _OcrError("PaddleOCR status belongs to a different original job")
        state = data.get("state")
        if state == "done":
            urls = data.get("resultUrl")
            resource = urls.get("jsonUrl") if isinstance(urls, dict) else None
            if not isinstance(resource, str) or urlparse(resource).scheme != "https":
                raise _OcrError("PaddleOCR completed without a structured result URL")
            with request_public_url("GET", resource, timeout=_remaining(deadline, 30), stream=True) as response:
                if response.status_code != 200:
                    raise _OcrError.http("result download",response)
                body = _read_response(response, deadline, _MAX_RESULT_BYTES)
                records = [json.loads(line) for line in body.decode("utf-8-sig").splitlines() if line.strip()]
                return _structured_lines(records), records, hashlib.sha256(body).hexdigest()
        if state in {"failed","cancelled"}:
            raise _JobFailed("PaddleOCR confirmed original job "+state)
        if state not in {"pending", "running"}:
            raise _OcrError("PaddleOCR job failed or returned an unsupported state")
        if single_poll:return None
        time.sleep(_remaining(deadline, interval))


def _crop_layout(size, regions):
    top = 15
    for region in normalized_text_regions(regions):
        box = region['box']
        coords = tuple(round(n*span/1000) for n,span in zip(box,size*2))
        w,h = coords[2]-coords[0],coords[3]-coords[1]
        if region['rotation']: w,h = h,w
        if min(w,h)<1:raise ValueError('Empty source text region')
        broad = box[2]-box[0]>=400 and box[3]-box[1]>=300
        scale = min(3,1100/w,(880 if broad else 160)/h)
        w,h = max(1,round(w*scale)),max(1,round(h*scale))
        yield region,coords,(24,top,24+w,top+h)
        top += h+30


def _original_box(box, bounds, region):
    x,y,r,b = bounds
    if not (isinstance(box,list) and len(box)==4 and all(isinstance(v,(float,int)) for v in box)
            and x<=box[0]<box[2]<=r and y<=box[1]<box[3]<=b):
        return None
    left,top,right,bottom=region['box']
    def point(cx,cy):
        u,v=(cx-x)/(r-x),(cy-y)/(b-y)
        if region['rotation']==90:u,v=1-v,u
        elif region['rotation']==270:u,v=v,1-u
        return round(left+u*(right-left)),round(top+v*(bottom-top))
    a,c=point(*box[:2]);d,e=point(*box[2:])
    return [min(a,d),min(c,e),max(a,d),max(c,e)]


def transcription_layout(records, lines, regions, image=None):
    """Describe where text was read, without assigning the picture a product role."""
    pages = [page['prunedResult'] for record in records for page in record['result']['layoutParsingResults']]
    blocks = [block for page in pages for block in page['parsing_res_list']]
    # A page title can be legible even when the diagram itself has no transcription.
    result = {'chart_without_text': any(b.get('block_label') == 'chart' for b in blocks) and
              not any(b.get('block_content','').strip() and b.get('block_label') not in
                      {'paragraph_title','doc_title'} for b in blocks)}
    spans=[]
    if regions and image and Path(image).is_file():
        from PIL import Image
        with Image.open(image) as original:
            tiles=list(_crop_layout(original.size,regions))
    else:
        tiles=[]
    for page in pages:
        width,height=page.get('width'),page.get('height')
        if not all(isinstance(v,(int,float)) and v>0 for v in (width,height)):continue
        inputs=tiles if regions else [({'box':[0,0,1000,1000],'rotation':0},None,(0,0,width,height))]
        if tiles and (max(t[2][2] for t in tiles)+24!=width or tiles[-1][2][3]+35!=height):
            continue
        for block in page['parsing_res_list']:
            box = block.get('block_bbox')
            if not isinstance(box, list) or len(box) != 4 or not all(isinstance(n, (int, float)) for n in box):
                continue
            # Layout blocks may include the white gutter of a composed OCR input.
            # Map a block only if its pixels intersect exactly one source tile.
            overlaps = []
            for region, _, bounds in inputs:
                clipped = [max(box[0], bounds[0]), max(box[1], bounds[1]),
                           min(box[2], bounds[2]), min(box[3], bounds[3])]
                if clipped[0] < clipped[2] and clipped[1] < clipped[3]:
                    overlaps.append(_original_box(clipped, bounds, region))
            if len(overlaps) == 1 and overlaps[0]:
                spans.extend({'text':line, 'box':overlaps[0]} for line in _block_lines(block.get('block_content','')))
    if spans:result['text_positions']=spans
    if not lines or len(regions or []) != 1 or len(pages) != 1:
        return result
    written = [b for b in blocks if isinstance(b.get('block_content'), str) and b['block_content'].strip()]
    if len(written) != 1 or written[0].get('block_label') != 'image':
        return result
    vertices = written[0].get('block_bbox')
    width, height = pages[0].get('width'), pages[0].get('height')
    if not (isinstance(vertices, list) and len(vertices) == 4 and
            all(isinstance(v, (float, int)) for v in [width, height, *vertices])):
        return result
    x, y, right, bottom = vertices
    if width <= 0 or height <= 0 or not (0 <= x < right <= width and 0 <= y < bottom <= height):
        return result
    left, top, end, base = regions[0]['box']
    crop_fraction = (end - left) * (base - top) / 1_000_000
    result['embedded_text_fraction'] = crop_fraction * (right - x) * (bottom - y) / (width * height)
    return result


def normalized_text_regions(regions):
    selected=[]
    for item in regions or ():
        box=item.get('box') if isinstance(item,dict) else None
        rot=item.get('rotation',0) if isinstance(item,dict) else None
        if not (isinstance(box,(list,tuple)) and len(box)==4 and all(type(v) is int for v in box)
                and 0<=box[0]<box[2]<=1000 and 0<=box[1]<box[3]<=1000 and rot in (0,90,270)):
            raise ValueError("Invalid source text region")
        region={'box':list(box),'rotation':rot}
        if region not in selected:selected.append(region)
    return sorted(selected,key=lambda r:(tuple(r['box']),r['rotation']))


def region_transcription_input(image,regions):
    """Render original crops as separate readable lines. Never infer missing marks or units."""
    import io
    from PIL import Image
    with Image.open(image) as original:
        tiles=list(_crop_layout(original.size,regions))
        sheet=Image.new('RGB',(max(t[2][2] for t in tiles)+24,tiles[-1][2][3]+35),'white')
        for region,coords,(x,y,r,b) in tiles:
            crop=original.crop(coords).convert('RGB').rotate(region['rotation'],expand=True)
            sheet.paste(crop.resize((r-x,b-y),Image.Resampling.LANCZOS),(x,y))
    body=io.BytesIO()
    sheet.save(body,format='PNG')
    return body.getvalue()


def _transcription(root, sha, url, regions=()):
    identity = {"operation": "paddleocr_vl_submit", "model": PADDLEOCR_MODEL, "url": url,
                "source_sha256": sha, "options": _OPTIONS}
    if regions:identity.update(read_method='original-crops-v1',regions=normalized_text_regions(regions))
    key = hashlib.sha256(json.dumps([_TRANSCRIPTION_VERSION, identity], sort_keys=True).encode()).hexdigest()
    return identity, root.parent / 'transcriptions' / (key + '.json')


def _saved_transcription(path):
    saved = read_json(path)
    if (not isinstance(saved, dict) or saved.get('key') != path.stem
            or not isinstance(saved.get('job_id'), str) or not _JOB_ID.fullmatch(saved['job_id'])
            or not isinstance(saved.get('lines'), list) or any(not isinstance(line, str) for line in saved['lines'])):
        raise _OcrError("Saved OCR transcription is invalid")
    if 'structured_result' in saved:
        fingerprint=hashlib.sha256(json.dumps(saved['structured_result'],sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        if saved.get('structured_sha256')!=fingerprint:raise _OcrError('Saved OCR structured result changed')
        if saved['structured_result']:
            saved['lines'] = _structured_lines(saved['structured_result'])
    return saved


def _original_transcription(root, sha, url, evidence):
    """Resolve only the exact recorded job id for this source and read method."""
    regions = evidence.get('regions') or []
    identity, path = _transcription(root, sha, url, regions)
    if path.is_file():
        record = read_json(path)
        if (record.get('job_id')==evidence.get('job_id') and record.get('source_sha256')==sha
                and record.get('key')==path.stem and (record.get('regions') or [])==normalized_text_regions(regions)):
            return identity,path,record
        raise _OcrError('OCR job ID or region no longer matches the source receipt')
    # Restore a completed whole job by exact ID when the caller attached a
    # proposed crop to it. The proposal is never evidence of a crop read.
    if regions and evidence.get('job_id') and not evidence.get('read_method'):
        whole,original=_transcription(root,sha,url)
        if original.is_file():
            record=_saved_transcription(original)
            if (record['job_id']==evidence['job_id'] and record.get('source_sha256')==sha
                    and not record.get('regions')):
                return whole,original,record
    return identity,path,{}


def next_original_ocr_poll(job, row):
    """Read the persisted poll time without submitting or changing a receipt."""
    evidence=row.get('ocr_evidence') or {}
    if evidence.get('pending_roles'):return 0,False
    if not evidence.get('job_id') or evidence.get('available') or evidence.get('terminal'):return None,False
    url=evidence.get('endpoint') or _DEFAULT_URL
    try:
        _,_,stored=_original_transcription(job/PADDLEOCR_RECEIPTS,row['source_sha256'],url,evidence)
    except (OSError, ValueError, _OcrError):
        return None,True
    if 'lines' in stored or stored.get('terminal'):return 0,False
    return stored.get('next_poll_at',0),bool(evidence.get('poll_deferred') or stored.get('poll_errors',0)>1)


def combined_transcription(root,sha,evidence,latest_lines,*,image=None):
    """Project the unchanged, same-original whole and regional receipts in reading order."""
    prior=list(evidence.get('prior_reads', []))
    whole=evidence.get('whole_image_job_id')
    if whole and whole!=evidence.get('job_id'):
        prior.insert(0,{'job_id':whole,'endpoint':evidence.get('endpoint'),'regions':[]})
    if not prior:return latest_lines
    lines=[];seen_jobs=set();positions=[]
    for ref in prior:
        key=ref['job_id']
        if key in seen_jobs or key==evidence.get('job_id'):continue
        seen_jobs.add(key)
        _,path=_transcription(root,sha,ref.get('endpoint') or _DEFAULT_URL,ref.get('regions') or [])
        record=_saved_transcription(path)
        if record['job_id']!=key or record.get('source_sha256',sha)!=sha:
            raise _OcrError('Supplementary text receipt does not match its original')
        if image is not None:
            layout=transcription_layout(record.get('structured_result',[]),record['lines'],ref.get('regions'),image)
            positions.extend(layout.get('text_positions',[]))
            if not ref.get('regions') and layout.get('chart_without_text') and not latest_lines:
                evidence['chart_without_text']=True
        known=set(lines);lines.extend(line for line in record['lines'] if line not in known)
    if image is not None and positions:
        all_positions=positions+evidence.get('text_positions',[])
        evidence['text_positions']=[dict(text=t,box=list(b)) for t,b in dict.fromkeys(
            (p['text'],tuple(p['box'])) for p in all_positions)]
    known=set(lines);return lines+[line for line in latest_lines if line not in known]


def diagram_caption_lines(root, sha, evidence, caption_regions):
    """Recover independently printed captions from the existing reads of a mixed diagram."""
    lines = set()
    for ref in [*evidence.get('prior_reads', []), evidence]:
        regions = ref.get('regions') or []
        if not ref.get('job_id'):
            continue
        _, path = _transcription(root, sha, ref.get('endpoint') or _DEFAULT_URL, regions)
        if not path.is_file():
            continue
        record = _saved_transcription(path)
        if record['job_id'] != ref['job_id'] or record.get('source_sha256') != sha:
            continue
        if regions and all(region in caption_regions for region in regions):
            lines.update(record['lines'])
        elif record.get('structured_result'):
            lines.update(_structured_lines(record['structured_result'], captions_only=True))
    return lines


def source_transcription_matches(job, row):
    evidence = row['ocr_evidence']
    if evidence.get('model') != PADDLEOCR_MODEL or not evidence.get('job_id'):
        return False
    url = evidence.get('endpoint') or os.environ.get('PADDLEOCR_API_URL', _DEFAULT_URL).strip().rstrip('/')
    try:
        if not evidence.get('available'):
            return bool(evidence.get('lines')) and combined_transcription(
                job/PADDLEOCR_RECEIPTS,row['source_sha256'],evidence,[])==evidence['lines']
        identity,path,_=_original_transcription(job/PADDLEOCR_RECEIPTS,row['source_sha256'],url,evidence)
        if (identity.get('regions') or [])!=(evidence.get('regions') or []):return False
        saved = _saved_transcription(path)
        return (saved['job_id']==evidence['job_id'] and combined_transcription(job/PADDLEOCR_RECEIPTS,row['source_sha256'],evidence,saved['lines'])==evidence.get('lines')
                and saved.get('source_sha256',row['source_sha256'])==row['source_sha256'])
    except (OSError, ValueError, _OcrError):
        return False


def ocr_evidence_for_image(image: Path, *, receipt_root: Path | None, deadline_monotonic: float | None = None,
                           original: dict | None = None, settings=None, replace_failed=False, regions=(), submit_only=False,
                           local_only=False) -> dict:
    """Read text from one image. A failed text request is evidence for that source only."""
    evidence = {"available": False, "lines": [], "error": "", "model": PADDLEOCR_MODEL}
    regions=normalized_text_regions((original or {}).get('regions',regions))
    if regions:evidence.update(regions=regions,read_method='original-crops-v1')
    settings=os.environ if settings is None else settings
    token = settings.get("PADDLEOCR_API_TOKEN", "").strip()
    configured = settings.get("PADDLEOCR_API_URL", _DEFAULT_URL).strip().rstrip("/")
    url = (original or {}).get('endpoint') or configured
    if original:
        evidence.update(job_id=original.get('job_id',''),endpoint=url)
        if original.get('model')!=PADDLEOCR_MODEL:return {**evidence,'error':'Unrecognized original OCR model'}
        if original.get('unknown_receipt') and not evidence['job_id']:
            evidence['unknown_receipt']=original['unknown_receipt']
        elif not _JOB_ID.fullmatch(str(evidence['job_id'] or '')):
            return {**evidence,'error':'Missing original OCR job ID','poll_deferred':True}
    try:
        if receipt_root is None:
            raise _OcrError("PaddleOCR receipt directory is unavailable")
        target = urlparse(url)
        if target.scheme != "https" or not target.hostname or target.username or target.password or target.query or target.fragment:
            raise _OcrError("PaddleOCR API URL must be HTTPS without credentials or query parameters")
        data = image.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if evidence.get('job_id'):
            identity,result_path,_=_original_transcription(receipt_root,sha,url,original)
            if regions and not identity.get('regions'):
                regions=[]
                evidence.pop('regions')
                evidence.pop('read_method')
        else:
            identity,result_path=_transcription(receipt_root,sha,url,regions)
        evidence['endpoint'] = url
        # Atomic transcription files can be read while another worker owns a slow poll.
        with nullcontext() if local_only else process_file_lock(result_path.with_suffix('.lock')):
            stored={}
            exists=result_path.is_file()
            if exists:stored=read_json(result_path)
            if local_only and 'lines' not in stored:return evidence
            if exists:
                if (stored.get('key')!=result_path.stem or stored.get('source_sha256')!=sha
                        or not _JOB_ID.fullmatch(str(stored.get('job_id') or '')) or (stored.get('regions') or [])!=regions
                        or evidence.get('job_id') and stored['job_id']!=evidence['job_id']):
                    raise _OcrError("Stored OCR job ID or region no longer matches the source receipt")
                evidence.pop('unknown_receipt',None)
                if 'lines' in stored:
                    saved = _saved_transcription(result_path)
                    return {**evidence, 'available': True, 'job_id': saved['job_id'], 'lines': saved['lines'],
                            **({'empty_result':True} if not saved['lines'] else {}),
                            **({'received_at':saved['received_at']} if 'received_at' in saved else {}),
                            **transcription_layout(saved.get('structured_result', []), saved['lines'], regions, image)}
                # Reentry without the caller's original dict is still an accepted job.
                evidence.update(job_id=stored['job_id'],error=stored.get('error','Original OCR job is pending'))
                if stored.get('terminal'):
                    if original and replace_failed and url!=configured:
                        ack=perform_request(receipt_root,[f"ocr:{sha}"],identity,None,max_bytes=_MAX_ACK_BYTES)
                        if _api_data(ack).get('jobId')!=stored['job_id']:
                            raise _OcrError('Confirmed failure does not match the original OCR acknowledgement')
                        raise _UseConfiguredRoute
                    return {**evidence,'terminal':True}
                if time.time() < stored.get('next_poll_at',0):return evidence
            if url!=configured:
                evidence['poll_deferred']=True
                raise _OcrError('Original OCR route is unavailable; original job retained')
            if not token or settings.get("PADDLEOCR_ENABLED", "true").strip().lower() in {"0", "false", "off", "no"}:
                evidence['poll_deferred']=True
                raise _OcrError("PaddleOCR is disabled or its API token is missing")
            deadline = time.monotonic() + min(300, max(1, float(settings.get("PADDLEOCR_TIMEOUT") or "180")))
            if deadline_monotonic is not None:
                deadline = min(deadline, deadline_monotonic)
            interval = min(15, max(0.1, float(settings.get("PADDLEOCR_POLL_INTERVAL") or "3")))
            _remaining(deadline, 25)
            headers = {"Authorization": f"Bearer {token}"}
            attachment=image.with_suffix(".png") if regions else image
            accepted=evidence.get('job_id')
            lookup=bool(accepted or evidence.get('unknown_receipt'))
            if regions and not lookup:data=region_transcription_input(image,regions)
            route=hashlib.sha256((url+'\n'+token).encode()).hexdigest()
            ack = perform_request(receipt_root, [f"ocr:{sha}"], identity,
                                  None if lookup else lambda: _submit(attachment, data, url, headers, deadline, route),
                                  before_reserve=lambda:_queue_delay(route,sha),retryable_refusal=_queue_refusal,
                                  max_bytes=_MAX_ACK_BYTES,
                                  connection_revision=hashlib.sha256(token.encode()).hexdigest())
            job_id = _api_data(ack).get("jobId")
            if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
                raise _OcrError("PaddleOCR did not return a valid job ID")
            if accepted and accepted != job_id:
                raise _OcrError("Original OCR acknowledgement does not match this image")
            evidence.pop('unknown_receipt',None)
            evidence["job_id"] = job_id
            pending = {'key':result_path.stem,'job_id':job_id,'source_sha256':sha,'next_poll_at':time.time()+interval}
            if regions:pending.update(regions=regions,read_method='original-crops-v1')
            write_json(result_path,pending,activation=original is None)
            if submit_only:return {**evidence,'error':'Original OCR job is pending'}
            try:
                result = _read_job(f"{url}/{job_id}", headers, deadline, interval, single_poll=lookup)
            except _JobFailed as exc:
                write_json(result_path,{**pending,'terminal':True,'error':str(exc)},activation=original is None)
                return {**evidence,'terminal':True,'error':str(exc)}
            except (_OcrError,requests.RequestException) as exc:
                errors=int(stored.get('poll_errors',0))+1
                delay=max(min(300,interval*2**min(6,errors-1)),getattr(exc,'retry_after',0))
                write_json(result_path,{**pending,'poll_errors':errors,'next_poll_at':time.time()+delay,
                           'error':str(exc) if isinstance(exc,_OcrError) else type(exc).__name__},activation=original is None)
                raise
            if result is None:
                return {**evidence,'error':'Original OCR job is pending'}
            lines, records, raw_sha = result
            pending['received_at']=evidence['received_at']=time.time()
            structured_sha=hashlib.sha256(json.dumps(records,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
            write_json(result_path, {**pending,
                       'structured_result':records,'structured_sha256':structured_sha,'result_sha256':raw_sha,'lines':lines},activation=original is None)
            evidence.update(available=True,lines=lines,error='',**transcription_layout(records,lines,regions,image))
            if not lines:evidence['empty_result']=True
    except _UseConfiguredRoute:
        return ocr_evidence_for_image(image,receipt_root=receipt_root,deadline_monotonic=deadline_monotonic,settings=settings,regions=regions,submit_only=submit_only)
    except _OcrError as exc:
        evidence["error"] = str(exc)
    except _QueueDeferred as exc:
        evidence.update(error='Waiting for PaddleOCR submission queue',next_read={'at':exc.args[0],'regions':regions,'after':exc.args[1]})
    except RequestRejected as exc:
        evidence["error"] = f"PaddleOCR submission declined (HTTP {exc.code})"
        if exc.code == 429 or _queue_full(exc.body):
            evidence["error"] = "PaddleOCR submission queue is full"
            if not exc.exhausted:
                evidence['next_read'] = {'at':exc.retry_at+int(sha[:4],16)%12,'regions':regions,'after':exc.receipt_id}
    except RequestNotSent:
        evidence["error"] = "PaddleOCR request not sent"
    except LocalResponseUnavailable:
        evidence.update(error='Original OCR acknowledgement or result is unavailable',poll_deferred=True)
    except ServiceOutcomeUnknown as exc:
        evidence.update(error='Original OCR submission is unresolved',unknown_receipt=exc.receipt_id or 'unresolved')
    except (requests.RequestException, UnsafeUrlError, OSError, ValueError, TypeError) as exc:
        # Transport exceptions can include credentials or signed result URLs.
        evidence["error"] = f"PaddleOCR request unavailable ({type(exc).__name__})"
    return evidence
