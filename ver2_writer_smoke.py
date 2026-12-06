#!/usr/bin/env python3
"""Manual-only, synthetic-data HTTP smoke for the isolated Ver.2 GAS writer.

Never use this against production. Secrets are read from the environment and
never printed. Requests use stable IDs so an ambiguous response is reconciled
by resending the identical signed envelope within the writer's time window.
"""
from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_RESPONSE_BYTES = 4096

class SafeHttpFailure(RuntimeError):
    def __init__(self, code: str, http_status: int | None = None):
        super().__init__(code)
        self.code = code
        self.http_status = http_status


ALLOWED_ENTRY_HOST = "script.google.com"
ALLOWED_REDIRECT_HOST = "script.googleusercontent.com"
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
REQUEST_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


def canonical(value):
    if isinstance(value, list):
        return "[" + ",".join(canonical(v) for v in value) + "]"
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: k.encode("utf-16-be", errors="surrogatepass"))
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + canonical(value[k]) for k in keys) + "}"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname != ALLOWED_REDIRECT_HOST or parsed.port not in (None, 443):
            raise RuntimeError("REDIRECT_HOST_REJECTED")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def validate_url(url, expected_deployment_id):
    p = urllib.parse.urlparse(url)
    expected_path = f"/macros/s/{expected_deployment_id}/exec"
    if (not re.fullmatch(r"[A-Za-z0-9_-]{20,150}", expected_deployment_id)
            or p.scheme != "https" or p.hostname != ALLOWED_ENTRY_HOST or p.port not in (None, 443)
            or p.path != expected_path or p.query or p.fragment or p.username or p.password):
        raise ValueError("WRITER_URL_OR_DEPLOYMENT_MISMATCH")


def signed(secret, source, records, request_id, nonce):
    ts = int(time.time())
    digest = hashlib.sha256(canonical(records).encode("utf-8")).hexdigest()
    msg = f"ver2-v1\n{source}\n{ts}\n{nonce}\n{request_id}\n{digest}".encode("utf-8")
    sig = base64.b64encode(hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).digest()).decode("ascii")
    return {"version": 1, "source_id": source, "timestamp": ts, "nonce": nonce,
            "request_id": request_id, "records": records, "signature": sig}


def _request(url, envelope, timeout=25):
    data = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    return urllib.request.build_opener(SafeRedirect()).open(req, timeout=timeout)


def post(url, envelope, timeout=25):
    try:
        with _request(url, envelope, timeout) as response:
            final = urllib.parse.urlparse(response.geturl())
            if final.scheme != "https" or final.hostname not in (ALLOWED_ENTRY_HOST, ALLOWED_REDIRECT_HOST) or final.port not in (None, 443):
                raise RuntimeError("RESPONSE_HOST_REJECTED")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = int(exc.code) if isinstance(exc.code, int) and 100 <= exc.code <= 599 else None
        if status is not None and status >= 500:
            raise SafeHttpFailure("HTTP_SERVER_ERROR", status) from None
        raise SafeHttpFailure("HTTP_REJECTED", status) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise RuntimeError("HTTP_OUTCOME_UNKNOWN") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RuntimeError("RESPONSE_TOO_LARGE")
    try:
        result = json.loads(raw.decode("utf-8"))
    except Exception:
        raise RuntimeError("RESPONSE_INVALID") from None
    if not isinstance(result, dict) or result.get("status") not in ("ok", "rejected"):
        raise RuntimeError("RESPONSE_INVALID")
    return result


def discard_response(url, envelope):
    """Send once but deliberately discard the body, simulating a lost response."""
    try:
        with _request(url, envelope) as response:
            final = urllib.parse.urlparse(response.geturl())
            if final.scheme != "https" or final.hostname not in (ALLOWED_ENTRY_HOST, ALLOWED_REDIRECT_HOST):
                raise RuntimeError("RESPONSE_HOST_REJECTED")
            response.close()
    except urllib.error.HTTPError as exc:
        if exc.code >= 500:
            return
        raise RuntimeError("HTTP_REJECTED") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        return


def send_reconcile(url, envelope):
    # Bounded identical replays only; never mint a new request ID or nonce.
    for attempt in range(3):
        try:
            result = post(url, envelope)
        except RuntimeError as exc:
            if str(exc) not in ("HTTP_OUTCOME_UNKNOWN", "HTTP_SERVER_ERROR") or attempt == 2:
                raise
            continue
        if result.get("status") == "rejected" and result.get("code") == "WRITER_BUSY" and attempt < 2:
            time.sleep(1)
            continue
        return result
    raise RuntimeError("RECONCILIATION_RETRY_EXHAUSTED")


def main():
    url = os.environ.get("VER2_STAGING_GAS_URL", "")
    secret = os.environ.get("VER2_HMAC_SECRET", "")
    source = os.environ.get("VER2_ALLOWED_SOURCE_ID", "")
    deployment_id = os.environ.get("VER2_STAGING_DEPLOYMENT_ID", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    if not url or len(secret.encode("utf-8")) < 32 or not source or not run_id or not deployment_id:
        raise RuntimeError("SMOKE_CONFIG_MISSING")
    validate_url(url, deployment_id)
    request_id = f"smoke_{run_id}_{attempt}"
    nonce = f"nonce_{run_id}_{attempt}"
    if not REQUEST_RE.fullmatch(request_id) or not NONCE_RE.fullmatch(nonce):
        raise RuntimeError("SMOKE_ID_INVALID")

    records = [
        {"business_key": f"smoke:actions:{run_id}:a", "record_type": "web",
         "payload": {"fixture": "synthetic", "item": "a"}},
        {"business_key": f"smoke:actions:{run_id}:b", "record_type": "web",
         "payload": {"fixture": "synthetic", "item": "b"}},
    ]
    valid = signed(secret, source, records, request_id, nonce)
    invalid = dict(valid)
    invalid["signature"] = base64.b64encode(b"invalid synthetic signature").decode("ascii")
    denied = send_reconcile(url, invalid)
    if denied.get("status") != "rejected" or denied.get("code") != "AUTHENTICATION_FAILED":
        raise RuntimeError("AUTH_REJECTION_ASSERTION_FAILED")

    # First valid save has its response body deliberately discarded. Reconcile
    # the same request and require the writer's verified duplicate response.
    discard_response(url, valid)
    recovered = send_reconcile(url, valid)
    if recovered.get("status") != "ok" or recovered.get("code") != "DUPLICATE_VERIFIED":
        raise RuntimeError("UNKNOWN_OUTCOME_RECONCILIATION_FAILED")

    # A separate new synthetic batch is sent twice concurrently.
    concurrent_id = f"parallel_{run_id}_{attempt}"
    concurrent_nonce = f"parallel_nonce_{run_id}_{attempt}"
    concurrent_records = [
        {"business_key": f"smoke:actions:{run_id}:parallel:a", "record_type": "web",
         "payload": {"fixture": "synthetic", "item": "parallel-a"}},
        {"business_key": f"smoke:actions:{run_id}:parallel:b", "record_type": "web",
         "payload": {"fixture": "synthetic", "item": "parallel-b"}},
    ]
    concurrent_request = signed(secret, source, concurrent_records, concurrent_id, concurrent_nonce)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(send_reconcile, url, concurrent_request) for _ in range(2)]
        results = [f.result() for f in futures]
    codes = sorted(r.get("code", "") for r in results)
    if codes != ["DUPLICATE_VERIFIED", "VERIFIED"]:
        raise RuntimeError("CONCURRENCY_ASSERTION_FAILED")

    print(json.dumps({"status": "PASS", "auth_rejection": "PASS", "batch": 2,
                      "parallel_idempotency": "PASS", "discarded_response_reconciliation": "PASS",
                      "server_readback": "PASS"}, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        code = str(exc) if re.fullmatch(r"[A-Z0-9_]{1,64}", str(exc)) else "SMOKE_FAILED"
        print(json.dumps({"status": "FAIL", "code": code}, separators=(",", ":")), file=sys.stderr)
        sys.exit(1)
