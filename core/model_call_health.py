from __future__ import annotations

import threading
import time
import urllib.error
import os
import calendar
from contextlib import contextmanager, suppress
from urllib.parse import urlsplit
from uuid import uuid4
from hashlib import sha256
from pathlib import Path
from .io import read_json, write_json
from .process_lock import process_file_lock


MODEL_CALL_HEALTH_SCHEMA_VERSION = 1
_LOCK = threading.RLock()
_RUN_CIRCUIT_LOCK = threading.RLock()
_RUN_OPEN_CIRCUITS: set[str] = set()
_RUN_CIRCUIT_TASKS: dict[str, str] = {}
_RUN_TRANSIENT_FAILURES: dict[str, int] = {}
_RUN_RETRY_AT: dict[str, float] = {}
_RUN_PROBE_USED: set[str] = set()


def reset_provider_run_circuits() -> None:
    with _RUN_CIRCUIT_LOCK:
        _RUN_OPEN_CIRCUITS.clear()
        _RUN_CIRCUIT_TASKS.clear()
        _RUN_TRANSIENT_FAILURES.clear()
        _RUN_RETRY_AT.clear()
        _RUN_PROBE_USED.clear()


def provider_run_circuit_open(provider: str, *, task_id: str = "") -> bool:
    del task_id
    key = str(provider or "").strip()
    with _RUN_CIRCUIT_LOCK:
        return key in _RUN_OPEN_CIRCUITS and (
            key not in _RUN_RETRY_AT or key in _RUN_PROBE_USED or time.monotonic() < _RUN_RETRY_AT[key])


def admit_provider_probe(provider: str) -> bool:
    """Reserve at most one post-cooldown request inside the existing health authority."""
    with _RUN_CIRCUIT_LOCK:
        if provider_run_circuit_open(provider):
            return False
        if provider in _RUN_OPEN_CIRCUITS:
            _RUN_PROBE_USED.add(provider)
        return True


def release_unused_provider_probe(provider: str) -> None:
    with _RUN_CIRCUIT_LOCK:
        if provider in _RUN_RETRY_AT:
            _RUN_PROBE_USED.discard(provider)


def open_provider_run_circuit(provider: str, *, task_id: str = "") -> None:
    key = str(provider or "").strip()
    if key:
        with _RUN_CIRCUIT_LOCK:
            _RUN_OPEN_CIRCUITS.add(key)
            _RUN_RETRY_AT.pop(key, None)
            _RUN_CIRCUIT_TASKS[key] = str(task_id or "").strip()


def record_provider_run_result(provider: str, status: str, *, threshold: int = 2) -> bool:
    key = str(provider or "").strip()
    if not key:
        return False
    normalized = str(status or "").strip()
    with _RUN_CIRCUIT_LOCK:
        if normalized == "success":
            _RUN_TRANSIENT_FAILURES.pop(key, None)
            _RUN_PROBE_USED.discard(key)
            if key in _RUN_RETRY_AT:
                _RUN_OPEN_CIRCUITS.discard(key)
                _RUN_RETRY_AT.pop(key, None)
            return key in _RUN_OPEN_CIRCUITS
        if normalized not in {"timeout_failure", "transport_failure", "payment_failure"}:
            return key in _RUN_OPEN_CIRCUITS
        failures = int(_RUN_TRANSIENT_FAILURES.get(key) or 0) + 1
        _RUN_TRANSIENT_FAILURES[key] = failures
        if failures >= (1 if normalized == 'payment_failure' else max(1, int(threshold))):
            _RUN_OPEN_CIRCUITS.add(key)
            _RUN_RETRY_AT[key] = time.monotonic() + 180.0
            _RUN_PROBE_USED.discard(key)
        return key in _RUN_OPEN_CIRCUITS


def record_model_call_event(
    *,
    scope: str,
    provider: str,
    model: str,
    status: str,
    protocol: str = "",
    error: str = "",
    configuration_revision: str = "",
    attempt_id: str = "",
    retry_at: float = 0,
) -> None:
    """Record model endpoint health in one project-level 30-day ledger."""

    scope = str(scope or "unknown").strip() or "unknown"
    provider = str(provider or "unknown").strip() or "unknown"
    model = str(model or "unknown").strip() or "unknown"
    status = str(status or "unknown").strip() or "unknown"
    path = model_call_health_ledger_path()
    key = f"{scope}|{provider}|{model}"
    now_ts = time.time()
    with _LOCK, process_file_lock(path.with_suffix(".lock")):
        try:
            ledger = read_json(path) if path.exists() else {}
        except Exception:
            ledger = {}
        entries = ledger.setdefault("entries", {})
        entry = entries.setdefault(
            key,
            {
                "scope": scope,
                "provider": provider,
                "model": model,
                "protocol": protocol,
                "attempts": 0,
                "successes": 0,
                "failures": 0,
            },
        )
        if configuration_revision and entry.get('configuration_revision')!=configuration_revision:
            entry.clear();entry.update(scope=scope,provider=provider,model=model,protocol=protocol,
                configuration_revision=configuration_revision,attempts=0,successes=0,failures=0)
        active=entry.setdefault('active_attempts',{})
        if attempt_id:
            if status=='started':active[attempt_id]=now_ts
            else:active.pop(attempt_id,None)
        if status in _attempt_statuses():
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
        if status == "success":
            entry["successes"] = int(entry.get("successes") or 0) + 1
        if status in _failure_statuses():
            entry["failures"] = int(entry.get("failures") or 0) + 1
            entry[f"{statuses_key(status)}"] = int(entry.get(statuses_key(status)) or 0) + 1
        if error:
            entry["last_error"] = str(error)[:500]
        if retry_at and retry_at>=entry.get('retry_at',0):
            entry.update(retry_at=retry_at,refusal_id=attempt_id)
        events = entry.get("recent_events")
        if not isinstance(events, list):
            events = []
        if status in _attempt_statuses():events.append({"ts":now_ts,"status":status,"attempt_id":attempt_id})
        cutoff = now_ts - 30 * 24 * 60 * 60
        recent = [item for item in events if isinstance(item, dict) and float(item.get("ts") or 0.0) >= cutoff][-300:]
        entry["recent_events"] = recent
        entry["recent_attempts"] = sum(1 for item in recent if str(item.get("status") or "") in _attempt_statuses())
        entry["recent_successes"] = sum(1 for item in recent if str(item.get("status") or "") == "success")
        entry["recent_failures"] = sum(1 for item in recent if str(item.get("status") or "") in _failure_statuses())
        if status in _attempt_statuses():
            entry["last_status"] = status
            entry["last_updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
        entry.setdefault('last_updated',time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(now_ts)))
        ledger["schema_version"] = MODEL_CALL_HEALTH_SCHEMA_VERSION
        ledger["decay_window_days"] = 30
        ledger["updated_at"] = entry["last_updated"]
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, ledger)


def model_call_health_ledger_path() -> Path:
    root = Path(__file__).resolve().parents[1]
    return root / "runtime" / "model_call_health_ledger.json"


def model_provider_cooldown_active(*, scope: str, provider: str, model: str, now: float | None = None, configuration_revision: str = '') -> bool:
    """Temporarily demote a recently failing endpoint without disabling future recovery."""
    path = model_call_health_ledger_path()
    try:
        ledger = read_json(path) if path.is_file() else {}
    except Exception:
        return False
    entry = (ledger.get("entries") or {}).get(f"{scope}|{provider}|{model}")
    if not isinstance(entry, dict) or configuration_revision and entry.get('configuration_revision')!=configuration_revision:
        return False
    status = str(entry.get("last_status") or "")
    if status == "success":
        return False
    if status == "request_failure" and scope == "visual_planning":
        return False  # Invalid input belongs to this request, including existing ledger entries.
    if status in {"auth_failure", "configuration_failure", "model_not_found", "request_failure"}:
        default, env_key = 3600.0, "AMAZON_FACTORY_PROVIDER_CONFIG_COOLDOWN_SECONDS"
    elif status in {"timeout_failure", "transport_failure", "rate_limit_failure", "payment_failure"}:
        recent = entry.get("recent_events") if isinstance(entry.get("recent_events"), list) else []
        consecutive_transient = 0
        for event in reversed(recent):
            event_status = str(event.get("status") or "") if isinstance(event, dict) else ""
            if event_status not in {"timeout_failure", "transport_failure", "rate_limit_failure", "payment_failure"}:
                break
            consecutive_transient += 1
        if consecutive_transient < (1 if status == 'payment_failure' else 2):
            return False
        default, env_key = 180.0, "AMAZON_FACTORY_PROVIDER_TRANSIENT_COOLDOWN_SECONDS"
    else:
        return False
    try:
        cooldown = max(30.0, float(os.environ.get(env_key) or default))
        updated = calendar.timegm(time.strptime(str(entry.get("last_updated") or ""), "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError, OverflowError):
        return False
    return float(now if now is not None else time.time()) - updated < cooldown


def model_health_scores(*,scope,providers):
    """Transport-only read projection from the single health authority, not quality scoring."""
    path=model_call_health_ledger_path()
    data=read_json(path) if path.is_file() else {};result={}
    for provider,(model,revision) in providers.items():
        row=data.get('entries',{}).get(f'{scope}|{provider}|{model}',{})
        if row.get('configuration_revision')!=revision:result[provider]=0.0;continue
        status=row.get('last_status')
        try:age=time.time()-calendar.timegm(time.strptime(row['last_updated'],'%Y-%m-%dT%H:%M:%SZ'))
        except (KeyError,ValueError):age=float('inf')
        if age>(3600 if status in {'configuration_failure','auth_failure','model_not_found'} else 180):
            result[provider]=0.0;continue
        result[provider]=-5.0 if status in {'configuration_failure','auth_failure','model_not_found'} else -1.0 if status in {'timeout_failure','transport_failure','rate_limit_failure','payment_failure'} else 0.0
    return result


def _image_gateway_wait_until(row):
    return max(row.get('retry_at', 0), row.get('probe_until', 0))


def current_image_gateway_waits(keys):
    if not keys:
        return {}
    try:
        entries = read_json(model_call_health_ledger_path()).get('entries', {})
    except FileNotFoundError:
        entries = {}
    except (OSError, ValueError):
        return {}  # Keep the last known delay if the live ledger is temporarily unreadable.
    return {key: _image_gateway_wait_until(entries.get(key, {})) for key in keys}


def _gateway_key(endpoint, scope, operation):
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {'https','http'} or not parsed.hostname:
        return ''
    origin = f'{parsed.scheme}://{parsed.hostname.lower()}:{parsed.port or (443 if parsed.scheme=="https" else 80)}'
    proxy = os.environ.get(parsed.scheme.upper()+'_PROXY') or os.environ.get(parsed.scheme+'_proxy', '')
    bypass = os.environ.get('NO_PROXY') or os.environ.get('no_proxy', '')
    egress = sha256((proxy+'|'+bypass).encode('utf-8')).hexdigest()[:20]
    return '|'.join((scope,origin,operation,egress))


def image_gateway_key(endpoint: str):
    return _gateway_key(endpoint,'image_gateway','images_edit')


@contextmanager
def planning_node_attempt(nodes, *, whole, timeout, audit):
    """Share live load across orders. A node penalty affects order only, never admission."""
    path=model_call_health_ledger_path()
    keys={n:_gateway_key(n,'planning_gateway','visual_planning') for n in nodes}
    token=uuid4().hex
    # No optional scheduling write may hide a successful provider receipt.
    node=min(nodes,key=lambda n:whole and nodes[n]!='regional')
    with suppress(OSError,ValueError), _LOCK, process_file_lock(path.with_suffix('.lock')):
        data=read_json(path) if path.is_file() else {'schema_version':MODEL_CALL_HEALTH_SCHEMA_VERSION}
        entries=data.setdefault('entries',{})
        now=time.time()
        def rank(node):
            row=entries.get(keys[node],{})
            busy=sum(until>now for until in row.get('active_until',{}).values())
            affected=row.get('retry_at',0)>now or whole and row.get('long_retry_at',0)>now
            return (affected,busy,whole and nodes[node]!='regional',row.get('last_used',0))
        node=min(nodes,key=rank)
        row=entries.setdefault(keys[node],{})
        active={k:v for k,v in row.get('active_until',{}).items() if v>now}
        active[token]=now+timeout
        row.update(scope='planning_gateway',last_used=now,active_until=active)
        write_json(path,data)
    try:
        yield node
    except (TimeoutError, ConnectionError, urllib.error.URLError) as exc:
        if not isinstance(exc,urllib.error.HTTPError) and not audit.get('http_status'):
            audit['node_failure']=True
        raise
    finally:
        # An HTTP refusal, account balance error or model response is not a bad node.
        code=audit.get('http_status')
        gateway=code in (502,503,504) and (audit.get('gateway_error') or not audit.get('error_code'))
        if code==524 or audit.get('connection_failure') or gateway:
            audit['node_failure']=True
        audit['planning_node']=node
        with suppress(OSError,ValueError,KeyError), _LOCK, process_file_lock(path.with_suffix('.lock')):
            data=read_json(path)
            row=data['entries'][keys[node]]
            row['active_until'].pop(token,None)
            if audit.get('node_failure'):
                row['long_retry_at' if code==524 and whole else 'retry_at']=time.time()+180
            row.update(http_status=code,elapsed_ms=audit.get('elapsed_ms'),connected_ms=audit.get('connected_ms'))
            write_json(path,data)


@contextmanager
def image_gateway_attempt(endpoint: str, *, request_audit=None):
    """One persisted transport-domain circuit, independent of aliases and receipt authority."""
    from .image_provider_common import ProviderQueueUnavailable, ProviderTransportError
    key = image_gateway_key(endpoint)
    if not key:
        yield
        return
    origin = key.split('|')[1]
    path = model_call_health_ledger_path()
    token = uuid4().hex
    def ledger():
        return read_json(path) if path.is_file() else {'schema_version':MODEL_CALL_HEALTH_SCHEMA_VERSION,'entries':{}}
    with _LOCK, process_file_lock(path.with_suffix('.lock')):
        data=ledger(); row=data.setdefault('entries',{}).setdefault(key,{})
        now=time.time()
        retry_at = _image_gateway_wait_until(row)
        if retry_at > now:
            exc = ProviderQueueUnavailable('image_gateway', 'Shared image gateway is cooling down or has an active half-open probe')
            exc.retry_at = retry_at
            exc.retry_routes = ((key, retry_at),)
            raise exc
        if row.get('failures_in_sequence',0)>=2:
            row.update(probe_token=token,probe_until=now+600)
            write_json(path,data)
    outcome=None
    try:
        yield key
        outcome='success'
    except ProviderTransportError as exc:
        # An explicit pre-generation refusal (e.g. account throttling) reached the node.
        if not exc.ambiguous and (request_audit or {}).get('provider_error'):
            outcome='provider_rejection'
        else:
            outcome='transport_failure'
        raise
    finally:
        with _LOCK, process_file_lock(path.with_suffix('.lock')):
            data=ledger(); row=data.setdefault('entries',{}).setdefault(key,{})
            if outcome=='success':
                row.update(failures_in_sequence=0,retry_at=0)
            elif outcome=='transport_failure':
                row['failures_in_sequence']=row.get('failures_in_sequence',0)+1
                if row['failures_in_sequence']>=2:row['retry_at']=time.time()+180
            if row.get('probe_token')==token:
                row.pop('probe_token',None);row.pop('probe_until',None)
            row.update(scope='image_gateway',origin=origin,last_result=outcome or 'local_or_content_failure',updated_at=time.time())
            write_json(path,data)


def model_status_from_exception(exc: Exception, detail: str = "") -> str:
    text = f"{type(exc).__name__}: {exc} {detail}".lower()
    code = exc.code if isinstance(exc, urllib.error.HTTPError) else 0
    if code == 402:
        return "payment_failure"
    if code == 404 or "model_not_found" in text or "model not found" in text:
        return "model_not_found"
    if "401" in text or "403" in text or "unauthorized" in text or "forbidden" in text:
        return "auth_failure"
    if code == 400:
        return "request_failure"
    if code == 429 or "rate limit" in text or "too many requests" in text:
        return "rate_limit_failure"
    if "timeout" in text or "timed out" in text:
        return "timeout_failure"
    if isinstance(exc, (urllib.error.URLError, ConnectionError)) or "500" in text or "502" in text or "503" in text or "504" in text or "connection" in text:
        return "transport_failure"
    return "content_failure"


def statuses_key(status: str) -> str:
    return f"{str(status or 'failure').strip()}s"


def _attempt_statuses() -> set[str]:
    return {"success", *_failure_statuses()}


def _failure_statuses() -> set[str]:
    return {
        "auth_failure", "configuration_failure", "model_not_found", "request_failure",
        "rate_limit_failure", "timeout_failure", "transport_failure", "payment_failure", "content_failure",
        "validation_failure",
    }
