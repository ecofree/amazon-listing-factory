from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path


AMAZON_HOSTS = {
    "US": "www.amazon.com",
    "CA": "www.amazon.ca",
    "MX": "www.amazon.com.mx",
    "UK": "www.amazon.co.uk",
    "DE": "www.amazon.de",
    "FR": "www.amazon.fr",
    "IT": "www.amazon.it",
    "ES": "www.amazon.es",
    "JP": "www.amazon.co.jp",
    "AU": "www.amazon.com.au",
}


@dataclass
class ApifyClient:
    tokens: list[str] | str
    actor_id: str
    marketplace: str = "US"
    poll_seconds: int = 5
    timeout_seconds: int = 300
    deadline_monotonic: float | None = None
    receipt_root: Path | None = None
    refresh_received: bool = False
    _token_index: int = field(default=0, init=False, repr=False)
    _token_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _token_cooldowns: dict[str, float] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        raw_tokens = [self.tokens] if isinstance(self.tokens, str) else list(self.tokens)
        self.tokens = list(dict.fromkeys(str(token).strip() for token in raw_tokens if str(token).strip()))
        if not self.tokens:
            raise RuntimeError("At least one Apify token is required")

    def _next_token(self, *, exclude=()) -> str:
        with self._token_lock:
            now = time.time()
            for _ in range(len(self.tokens)):
                token = self.tokens[self._token_index % len(self.tokens)]
                self._token_index += 1
                if token not in exclude and self._token_cooldowns.get(token, 0.0) <= now:
                    return token
            token = min((item for item in self.tokens if item not in exclude), key=lambda item: self._token_cooldowns.get(item, 0.0))
            self._token_index += 1
            return token

    def _mark_token_cooldown(self, token: str, *, seconds: float = 60.0) -> None:
        with self._token_lock:
            self._token_cooldowns[token] = time.time() + max(1.0, seconds)

    def _request_timeout(self) -> float:
        remaining = self.deadline_monotonic - time.monotonic() if self.deadline_monotonic is not None else 120.0
        if remaining <= 0:
            raise TimeoutError("Apify execution deadline exhausted")
        return min(120.0, remaining)

    def _sleep(self, seconds: float) -> None:
        if self.deadline_monotonic is not None and time.monotonic() + seconds >= self.deadline_monotonic:
            raise TimeoutError("Apify execution deadline exhausted before retry")
        time.sleep(seconds)

    def product_url(self, asin: str) -> str:
        site = str(self.marketplace).strip().upper()
        if site not in AMAZON_HOSTS:
            raise ValueError(f'Unsupported source marketplace: {site}')
        host = AMAZON_HOSTS[site]
        return f"https://{host}/dp/{asin}?th=1&psc=1"

    def fetch_product(self, asin: str) -> dict[str, Any]:
        asin = str(asin).strip().upper()
        if not re.fullmatch('[A-Z0-9]{10}', asin):
            raise RuntimeError('Requested ASIN must be ten alphanumeric characters')
        items = self.fetch_items(asin)
        matched = {json.dumps(item, sort_keys=True, ensure_ascii=False): item
                   for item in items if returned_asin(item) == asin}
        if len(matched) != 1:
            raise RuntimeError(f'Apify needs exactly one returned product matching {asin}; found {len(matched)}')
        return next(iter(matched.values()))

    def fetch_items(self, asin: str) -> list[dict[str, Any]]:
        payload = {
            "categoryOrProductUrls": [{"url": self.product_url(asin)}],
            "startUrls": [{"url": self.product_url(asin)}],
            "asins": [asin],
        }
        from ..service_response import LocalResponseUnavailable, RequestRejected

        resource, _, identifier = self.actor_id.partition("/")
        if resource in {"acts", "actor-tasks"} and identifier:
            kinds = (resource,)
        else:
            identifier, kinds = self.actor_id, ("acts", "actor-tasks")
        encoded = urllib.parse.quote(identifier, safe="~")
        endpoints = [f"https://api.apify.com/v2/{kind}/{encoded}/runs" for kind in kinds]

        # Recover the exact original run before a new account or endpoint gets a POST.
        if not self.refresh_received:
            for endpoint in endpoints:
                try:
                    run, token = self._post_run(endpoint, payload, token=self.tokens[0], saved_only=True)
                except LocalResponseUnavailable:
                    continue
                return self._run_items(run, token)

        last_refusal = None
        tried = set()
        for _ in self.tokens:
            token = self._next_token(exclude=tried)
            tried.add(token)
            for endpoint in endpoints:
                try:
                    run, run_token = self._post_run(endpoint, payload, token=token)
                except RequestRejected as exc:
                    last_refusal = exc
                    if exc.code == 404:
                        continue
                    if exc.code in {401, 403, 429}:
                        cooldown = exc.retry_at - time.time() if exc.code == 429 else float("inf")
                        self._mark_token_cooldown(token, seconds=cooldown)
                        break
                    raise
                return self._run_items(run, run_token)
            else:
                from ..image_provider_common import ProviderConfigurationError
                raise ProviderConfigurationError("apify", "Configured Apify actor/task was not found")
        raise last_refusal

    def _run_items(self, run: dict, token: str) -> list[dict[str, Any]]:
        completed = self._wait_for_run(run["id"], token=token)
        if completed.get("status") != "SUCCEEDED":
            raise RuntimeError(f"Apify run ended with status {completed.get('status')} for {completed.get('id')}")
        dataset_id = completed.get("defaultDatasetId")
        if not dataset_id:
            return []
        items = self._json_request(f"https://api.apify.com/v2/datasets/{dataset_id}/items?clean=true", token=token)
        return items if isinstance(items, list) else []

    def _headers(self, token: str | None = None) -> dict[str, str]:
        return {"Authorization": f"Bearer {token or self._next_token()}", "Accept": "application/json"}

    def _json_request(
        self,
        url: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        token: str | None = None,
        retry_attempts: int | None = None,
    ) -> Any:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        attempts = (
            max(1, min(8, int(retry_attempts)))
            if retry_attempts is not None
            else _retry_attempts("AMAZON_FACTORY_APIFY_REQUEST_RETRY_ATTEMPTS", 3)
        )
        if method.upper() != 'GET':
            attempts = 1  # Side-effect admission belongs to the durable request owner, never this GET retry loop.
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            headers = self._headers(token)
            if payload is not None:
                headers["Content-Type"] = "application/json"
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                from ..service_response import prepare_request,start_submission
                with prepare_request():
                    timeout=self._request_timeout()
                    if method.upper() == 'POST':
                        from ..batch_ledger import admit_paid_request
                        admit_paid_request('fetch')
                checkpoint=start_submission()
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    body = response.read().decode("utf-8", errors="replace")
                return json.loads(body) if body else {}
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if method.upper() == "POST" and exc.code in {401, 403, 404, 429}:
                    from ..service_response import rejected_submission

                    body = exc.read(65537)
                    headers = exc.headers or {}
                    length = headers.get("Content-Length")
                    complete = len(body) <= 65536 and (length is None or str(length).strip() == str(len(body)))
                    if complete and exc.url == url and _run_refused(exc.code, body):
                        retry_at = time.time() + _retry_after_seconds(headers.get("Retry-After")) if exc.code == 429 else None
                        refusal = rejected_submission(checkpoint, body, http_status=exc.code, retry_at=retry_at)
                        if refusal is not None:
                            raise refusal from exc
                if exc.code == 429 and token:
                    self._mark_token_cooldown(token, seconds=_retry_after_seconds(exc.headers.get("Retry-After")))
                if exc.code not in {429, 500, 502, 503, 504} or attempt >= attempts:
                    raise
            except urllib.error.URLError as exc:
                last_exc = exc
                if _is_socket_permission_error(exc):
                    raise RuntimeError(f"Apify request blocked by local socket permissions: {exc.reason}") from exc
                if attempt >= attempts:
                    raise
            self._sleep(_request_retry_delay(attempt))
        if last_exc:
            raise last_exc
        return {}

    def _post_run(self, endpoint: str, payload: dict[str, Any], *, token: str, saved_only=False) -> tuple[dict, str]:
        from ..service_response import perform_request
        self._request_timeout()
        if self.receipt_root is None or not payload.get('asins'):
            raise RuntimeError('Apify POST requires durable request context and explicit ASIN owners')
        owners = [f'fetch:{asin}' for asin in payload['asins']]
        identity = {'operation': 'apify_create_run', 'endpoint': endpoint, 'marketplace': self.marketplace, 'payload': payload}
        def send():
            return json.dumps(self._json_request(endpoint, method='POST', payload=payload, token=token, retry_attempts=1), ensure_ascii=False).encode()
        receipt = {}
        raw = perform_request(self.receipt_root, owners, identity, None if saved_only else send,
                              retry_received=self.refresh_received, connection_revision=hashlib.sha256(token.encode()).hexdigest(),
                              receipt_observer=receipt.update)
        from ..io import read_json
        connection = read_json(Path(receipt['receipt'])).get('connection_revision')
        # A rotated credential may read a saved run. Poll failure never buys a new run.
        run_token = next((candidate for candidate in self.tokens if hashlib.sha256(candidate.encode()).hexdigest() == connection), token)
        return json.loads(raw)['data'], run_token

    def _wait_for_run(self, run_id: str, *, token: str) -> dict[str, Any]:
        deadline = time.time() + self.timeout_seconds
        while True:
            self._request_timeout()
            try:
                response = self._json_request(f"https://api.apify.com/v2/actor-runs/{run_id}", token=token)
            except urllib.error.HTTPError as exc:
                if exc.code != 404 or time.time() >= deadline:
                    raise
                self._sleep(self.poll_seconds)
                continue
            run = response.get("data", {})
            if run.get("status") in {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}:
                return run
            if time.time() >= deadline:
                raise RuntimeError(f"Timed out waiting for Apify run {run_id}")
            self._sleep(self.poll_seconds)


def returned_asin(item: Any) -> str:
    """Only response identity, never request/input fields or a sibling's ASIN."""
    if not isinstance(item, dict):
        return ''
    values = {str(item[k]).strip().upper() for k in ('asin', 'ASIN') if item.get(k)}
    for key in ('productUrl', 'productURL', 'url'):
        url = urllib.parse.urlparse(str(item.get(key) or ''))
        if url.hostname in AMAZON_HOSTS.values():
            match = re.search(r'/(?:dp|gp/product)/([A-Za-z0-9]{10})(?:[/?]|$)', url.path)
            if match:
                values.add(match[1].upper())
    return next(iter(values)) if len(values) == 1 and re.fullmatch('[A-Z0-9]{10}', next(iter(values))) else ''


def _run_refused(status: int, body: bytes) -> bool:
    """Only a complete Apify create-run refusal can authorize another POST."""
    try:
        message = json.loads(body)
    except (ValueError, UnicodeError):
        # A complete response from the original endpoint can refuse authentication without JSON.
        return status in {401, 403}
    if isinstance(message, dict) and message.get("data"):
        return False
    if status in {401, 403}:
        return True
    error = message.get("error") if isinstance(message, dict) else None
    code = error.get("type") if isinstance(error, dict) else None
    return (status == 404 and code in ("record-not-found", "actor-not-found", "actor-task-not-found")
            or status == 429 and code in ("rate-limit-exceeded", "rate-limit-reached", "too-many-requests"))


def _retry_after_seconds(value: str | None) -> float:
    try:
        return min(300.0, max(1.0, float(value or "")))
    except (TypeError, ValueError):
        return 60.0


def _retry_attempts(env_name: str, default: int) -> int:
    try:
        return max(1, min(8, int(float(os.environ.get(env_name) or default))))
    except (TypeError, ValueError):
        return default


def _request_retry_delay(attempt: int) -> float:
    return min(8.0, 0.5 * (2 ** max(0, attempt - 1)))


def _is_socket_permission_error(exc: BaseException) -> bool:
    errno = getattr(exc, "errno", None)
    winerror = getattr(exc, "winerror", None)
    if errno == 10013 or winerror == 10013:
        return True
    reason = getattr(exc, "reason", None)
    if reason is not None and _is_socket_permission_error(reason):
        return True
    cause = getattr(exc, "__cause__", None)
    if cause is not None and _is_socket_permission_error(cause):
        return True
    text = str(exc)
    return "WinError 10013" in text or "10013" in text and "socket" in text.lower()
