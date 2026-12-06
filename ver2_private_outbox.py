#!/usr/bin/env python3
"""Manual, synthetic-only GitHub outbox smoke and isolated GAS restore.

The only remote target is the fixed private repository below. No market data,
production database, X API, or latest_report.txt is read or written here.
Credentials are environment-only and are never included in output or payloads.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from ver2_writer_smoke import SafeHttpFailure, send_reconcile, signed, validate_url

REPO = "yu12ou03-maker/pachinko-monitor"
BRANCH = "ver2-outbox"
API = "https://api.github.com"
MAX_BODY = 512 * 1024
MAX_API_RESPONSE = 2 * 1024 * 1024
ID_RE = re.compile(r"^outbox_[0-9]{1,20}_[0-9]{1,4}$")
EXPIRY = "NOT_REPORTED"


class SafeFailure(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


TRACE = []
CURRENT_STAGE = "startup"
REPO_ACCESS = {}
RULESET_STATUS = {"state": "NOT_CHECKED"}


def _trace(method: str, stage: str, status: int):
    if len(TRACE) < 24:
        TRACE.append({"method": method, "stage": stage, "http_status": status})


def _header(headers, name: str, default: str = ""):
    value = headers.get(name, default) if hasattr(headers, "get") else default
    if value != default:
        return value
    if hasattr(headers, "items"):
        for key, item in headers.items():
            if str(key).lower() == name.lower():
                return item
    return default


def _permission_hint(headers):
    value = _header(headers, "x-accepted-github-permissions", "")
    if not value or len(value) > 200 or not re.fullmatch(r"[A-Za-z0-9_=, .:/-]+", value):
        return "NOT_REPORTED"
    return value


def _safe_refusal_reason(raw_body: bytes):
    try:
        body = json.loads(raw_body[:4096].decode("utf-8"))
        message = body.get("message", "") if isinstance(body, dict) else ""
    except (UnicodeDecodeError, json.JSONDecodeError):
        message = ""
    if not isinstance(message, str):
        message = ""
    folded = message.casefold()
    if "upgrade to github pro" in folded:
        return "GITHUB_PLAN_RESTRICTION"
    if "resource not accessible by personal access token" in folded:
        return "PERSONAL_ACCESS_TOKEN_PERMISSION_REQUIRED"
    if "resource not accessible by integration" in folded:
        return "INTEGRATION_PERMISSION_REQUIRED"
    if "must have admin rights to repository" in folded:
        return "REPOSITORY_ADMIN_PERMISSION_REQUIRED"
    if "write access to this repository" in folded or "push access" in folded:
        return "REPOSITORY_WRITE_PERMISSION_REQUIRED"
    if "not found" in folded:
        return "RESOURCE_NOT_FOUND"
    return "GITHUB_API_REASON_UNCLASSIFIED"


class APIError(Exception):
    def __init__(self, status: int, headers, stage: str, method: str, body: bytes):
        self.status = status
        self.stage = stage
        self.method = method
        self.reason = _safe_refusal_reason(body)
        self.accepted_permissions = _permission_hint(headers)
        expiry = (_header(headers, "github-authentication-token-expired", "")
                  or _header(headers, "github-authentication-token-expiration", ""))
        self.expiry = expiry if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", expiry) else "NOT_REPORTED"
        self.rate_limited = _header(headers, "x-ratelimit-remaining", "") == "0"
        super().__init__("GITHUB_API_ERROR")


class SafeAPIRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if (parsed.scheme != "https" or parsed.hostname != "api.github.com"
                or parsed.port not in (None, 443)
                or not (parsed.path == f"/repos/{REPO}" or parsed.path.startswith(f"/repos/{REPO}/"))):
            raise SafeFailure("GITHUB_REDIRECT_REJECTED")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def api_stage(path: str, method: str = "", phase: str = ""):
    if phase:
        return phase
    if path == f"/repos/{REPO}":
        return "repo_metadata_read"
    if "/rulesets" in path:
        return "rulesets_read"
    if "/git/refs" in path:
        return "branch_create"
    if "/git/ref/heads/" in path:
        return "branch_read"
    if "/contents/" in path:
        if not method:
            return "contents_read_or_write"
        return "contents_read" if method == "GET" else "contents_write"
    return "repository_api"


def _note_expiry(headers):
    global EXPIRY
    value = (_header(headers, "github-authentication-token-expired", "")
             or _header(headers, "github-authentication-token-expiration", ""))
    if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        EXPIRY = value


def api(method: str, path: str, token: str, body=None, stage: str = ""):
    if (method not in ("GET", "POST", "PUT")
            or not (path == f"/repos/{REPO}" or path.startswith(f"/repos/{REPO}/")) or "#" in path
            or ("?" in path and not re.fullmatch(r"/repos/[^?]+\?ref=[A-Za-z0-9_./-]+", path))):
        raise SafeFailure("API_PATH_REJECTED")
    stage = api_stage(path, method, stage)
    raw_body = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(API + path, data=raw_body, method=method, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + token,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ver2-private-outbox",
        **({"Content-Type": "application/json"} if raw_body is not None else {}),
    })
    try:
        with urllib.request.build_opener(SafeAPIRedirect()).open(req, timeout=20) as response:
            _note_expiry(response.headers)
            data = response.read(MAX_API_RESPONSE + 1)
            _trace(method, stage, response.status)
    except urllib.error.HTTPError as exc:
        _note_expiry(exc.headers)
        error_body = exc.read(MAX_API_RESPONSE + 1)
        _trace(method, stage, exc.code)
        raise APIError(exc.code, exc.headers, stage, method, error_body) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise SafeFailure("GITHUB_NETWORK_OUTCOME_UNKNOWN") from None
    if len(data) > MAX_API_RESPONSE:
        raise SafeFailure("GITHUB_RESPONSE_TOO_LARGE")
    try:
        return json.loads(data.decode("utf-8")) if data else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SafeFailure("GITHUB_RESPONSE_INVALID") from None


def api_code(error: APIError):
    if error.status == 401:
        return "TOKEN_EXPIRED_OR_INVALID"
    if error.status == 403:
        return "TOKEN_RATE_LIMITED" if error.rate_limited else "TOKEN_PERMISSION_DENIED"
    if error.status == 404:
        return "PRIVATE_REPO_OR_PATH_UNAVAILABLE"
    if error.status >= 500:
        return "GITHUB_SERVER_ERROR"
    if error.status == 422:
        return "GITHUB_CONFLICT"
    return "GITHUB_REQUEST_REJECTED"


def repo_path(suffix: str):
    return f"/repos/{REPO}" if not suffix.strip("/") else f"/repos/{REPO}/{suffix.lstrip('/')}"


def ensure_private_target(token: str):
    global REPO_ACCESS
    data = api("GET", repo_path(""), token, stage="repo_metadata_read")
    if data.get("full_name", "").lower() != REPO.lower() or data.get("private") is not True:
        raise SafeFailure("TARGET_REPO_NOT_PRIVATE_OR_MISMATCH")
    perms = data.get("permissions") or {}
    REPO_ACCESS = {key: bool(perms.get(key)) for key in ("admin", "maintain", "push", "triage", "pull") if key in perms}
    if perms.get("push") is not True:
        raise SafeFailure("TARGET_REPO_CONTENTS_WRITE_UNCONFIRMED")
    return data


def ensure_branch(token: str, default_branch: str):
    refpath = repo_path("git/ref/heads/" + urllib.parse.quote(BRANCH, safe=""))
    try:
        api("GET", refpath, token, stage="branch_read")
        return
    except APIError as exc:
        if exc.status != 404:
            raise
    base = api("GET", repo_path("git/ref/heads/" + urllib.parse.quote(default_branch, safe="")), token, stage="branch_read")
    sha = base.get("object", {}).get("sha", "")
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise SafeFailure("DEFAULT_BRANCH_REF_INVALID")
    try:
        api("POST", repo_path("git/refs"), token,
            {"ref": "refs/heads/" + BRANCH, "sha": sha}, stage="branch_create")
    except APIError as exc:
        # A concurrent first run may create the same fixed data branch.
        if exc.status != 422:
            raise
        api("GET", refpath, token, stage="branch_read")


def contents_path(path: str):
    return repo_path("contents/" + urllib.parse.quote(path, safe="/"))


def read_file(token: str, path: str, stage: str = "contents_read"):
    try:
        data = api("GET", contents_path(path) + "?ref=" + urllib.parse.quote(BRANCH, safe=""), token, stage=stage)
    except APIError as exc:
        if exc.status == 404:
            return None
        raise
    if data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
        raise SafeFailure("OUTBOX_CONTENT_ENCODING_INVALID")
    try:
        content = base64.b64decode(data["content"], validate=False)
    except Exception:
        raise SafeFailure("OUTBOX_CONTENT_BASE64_INVALID") from None
    if len(content) > MAX_BODY:
        raise SafeFailure("OUTBOX_RECORD_TOO_LARGE")
    return content


def put_immutable(token: str, path: str, content: bytes, message: str):
    if len(content) > MAX_BODY:
        raise SafeFailure("OUTBOX_RECORD_TOO_LARGE")
    urlpath = contents_path(path)
    for attempt in range(3):
        try:
            existing = read_file(token, path, stage="contents_prewrite_read")
            if existing is not None:
                if hashlib.sha256(existing).digest() == hashlib.sha256(content).digest():
                    return "ALREADY_PRESENT"
                raise SafeFailure("OUTBOX_IMMUTABLE_CONFLICT")
            api("PUT", urlpath, token, {
                "message": message,
                "content": base64.b64encode(content).decode("ascii"),
                "branch": BRANCH,
            }, stage="contents_write")
            # Verify persistence via a fresh GET, not only the write response.
            reread = read_file(token, path, stage="contents_postwrite_read")
            if reread is not None and hashlib.sha256(reread).digest() == hashlib.sha256(content).digest():
                return "WRITTEN_AND_READ_BACK"
        except APIError as exc:
            if exc.status == 422:
                reread = read_file(token, path, stage="contents_conflict_readback")
                if reread is not None and hashlib.sha256(reread).digest() == hashlib.sha256(content).digest():
                    return "WRITTEN_AND_READ_BACK"
            if exc.status < 500 or attempt == 2:
                raise
        except SafeFailure as exc:
            if exc.code != "GITHUB_NETWORK_OUTCOME_UNKNOWN" or attempt == 2:
                raise
        if attempt < 2:
            time.sleep(attempt + 1)
    raise SafeFailure("OUTBOX_RECONCILIATION_EXHAUSTED")

def make_backup(run_id: str, attempt: str):
    if not re.fullmatch(r"\d{1,20}", run_id) or not re.fullmatch(r"\d{1,4}", attempt):
        raise SafeFailure("RUN_ID_INVALID")
    record_id = f"outbox_{int(run_id)}_{int(attempt)}"
    if not ID_RE.fullmatch(record_id):
        raise SafeFailure("OUTBOX_ID_INVALID")
    record = {
        "schema_version": 1,
        "record_id": record_id,
        "kind": "synthetic_restore_smoke",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "business_key": "ver2:private-outbox:synthetic:" + record_id,
        "record": {
            "business_key": "ver2:private-outbox:synthetic:" + record_id,
            "record_type": "web",
            "payload": {"fixture": "synthetic", "outbox_record_id": record_id},
        },
    }
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return record_id, raw


def probe_rulesets(token: str):
    global RULESET_STATUS
    try:
        rulesets = api("GET", repo_path("rulesets"), token, stage="rulesets_read")
        RULESET_STATUS = {"state": "READ", "count": len(rulesets) if isinstance(rulesets, list) else "INVALID"}
    except APIError as exc:
        RULESET_STATUS = {
            "state": "BLOCKED",
            "http_status": exc.status,
            "reason": exc.reason,
            "accepted_permissions": exc.accepted_permissions,
        }
    print(json.dumps({"diagnostic": "rulesets", **RULESET_STATUS}, separators=(",", ":")))


def choose_pending(token: str):
    try:
        listing = api("GET", contents_path(".ver2-outbox/pending") + "?ref=" + urllib.parse.quote(BRANCH, safe=""), token)
    except APIError as exc:
        if exc.status == 404:
            return None
        raise
    if not isinstance(listing, list):
        raise SafeFailure("OUTBOX_LIST_INVALID")
    candidates = []
    for entry in listing:
        name = entry.get("name", "")
        if not name.endswith(".json"):
            continue
        record_id = name[:-5]
        if ID_RE.fullmatch(record_id):
            candidates.append(record_id)
    for record_id in sorted(candidates, key=lambda x: (int(x.split("_")[1]), int(x.split("_")[2]))):
        receipt_path = f".ver2-outbox/receipts/{record_id}.json"
        if read_file(token, receipt_path) is None:
            return record_id
    return None


def restore(token: str, record_id: str, run_id: str, attempt: str):
    if not ID_RE.fullmatch(record_id):
        raise SafeFailure("OUTBOX_ID_INVALID")
    path = f".ver2-outbox/pending/{record_id}.json"
    global CURRENT_STAGE
    CURRENT_STAGE = "restore_outbox_record_get"
    raw = read_file(token, path)
    if raw is None:
        raise SafeFailure("OUTBOX_RECORD_NOT_FOUND")
    CURRENT_STAGE = "restore_record_parse"
    try:
        saved = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SafeFailure("OUTBOX_RECORD_JSON_INVALID") from None
    record = saved.get("record") if isinstance(saved, dict) else None
    business_key = "ver2:private-outbox:synthetic:" + record_id
    payload = record.get("payload") if isinstance(record, dict) else None
    if (saved.get("schema_version") != 1 or saved.get("kind") != "synthetic_restore_smoke"
            or saved.get("record_id") != record_id or saved.get("business_key") != business_key
            or not isinstance(record, dict) or record.get("business_key") != business_key
            or not isinstance(payload, dict) or payload.get("fixture") != "synthetic"):
        raise SafeFailure("OUTBOX_SYNTHETIC_SCHEMA_REJECTED")

    CURRENT_STAGE = "restore_record_validate"
    url = os.environ.get("VER2_STAGING_GAS_URL", "")
    hmac_secret = os.environ.get("VER2_HMAC_SECRET", "")
    source = os.environ.get("VER2_ALLOWED_SOURCE_ID", "")
    deployment_id = os.environ.get("VER2_STAGING_DEPLOYMENT_ID", "")
    if not url or len(hmac_secret.encode("utf-8")) < 32 or not source or not deployment_id:
        raise SafeFailure("STAGING_WRITER_CONFIG_MISSING")
    try:
        validate_url(url, deployment_id)
    except (ValueError, TypeError):
        raise SafeFailure("STAGING_WRITER_TARGET_REJECTED") from None
    request_id = f"restore_{run_id}_{attempt}"
    nonce = f"restore_nonce_{run_id}_{attempt}"
    envelope = signed(hmac_secret, source, [record], request_id, nonce)
    CURRENT_STAGE = "restore_staging_gas_post"
    result = send_reconcile(url, envelope)
    CURRENT_STAGE = "restore_staging_response_validate"
    if result.get("status") != "ok" or result.get("code") not in ("VERIFIED", "DUPLICATE_VERIFIED"):
        raise SafeFailure("STAGING_RESTORE_NOT_VERIFIED")
    receipt = {
        "schema_version": 1,
        "record_id": record_id,
        "business_key": business_key,
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "restore_result": result["code"],
        "restored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    receipt_raw = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
    receipt_path = f".ver2-outbox/receipts/{record_id}.json"
    CURRENT_STAGE = "restore_receipt_get"
    existing_receipt = read_file(token, receipt_path)
    if existing_receipt is not None:
        try:
            prior = json.loads(existing_receipt.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise SafeFailure("OUTBOX_RECEIPT_INVALID") from None
        if (prior.get("record_id") != record_id or prior.get("business_key") != business_key
                or prior.get("payload_sha256") != receipt["payload_sha256"]):
            raise SafeFailure("OUTBOX_RECEIPT_CONFLICT")
        receipt_status = "ALREADY_PRESENT"
    else:
        CURRENT_STAGE = "restore_receipt_put"
        receipt_status = put_immutable(token, receipt_path, receipt_raw, "Record synthetic outbox restore receipt")
    CURRENT_STAGE = "restore_complete"
    return result["code"], receipt_status


def write_output(name: str, value: str):
    path = os.environ.get("GITHUB_OUTPUT")
    if path and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value):
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def main():
    token = os.environ.get("VER2_PRIVATE_OUTBOX_TOKEN", "")
    mode = os.environ.get("OUTBOX_ACTION", "")
    if not token or len(token) < 20 or mode not in ("backup", "restore"):
        raise SafeFailure("OUTBOX_CONFIG_MISSING")
    global CURRENT_STAGE
    CURRENT_STAGE = "github_repository_verify"
    metadata = ensure_private_target(token)
    if EXPIRY == "NOT_REPORTED":
        print("token_expiry=NOT_REPORTED")
    else:
        print("token_expiry=" + EXPIRY)
    CURRENT_STAGE = "github_branch_verify"
    ensure_branch(token, metadata.get("default_branch", "main"))
    print(json.dumps({"diagnostic": "repository_access", "permissions": REPO_ACCESS}, separators=(",", ":")))
    probe_rulesets(token)
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    if mode == "backup":
        CURRENT_STAGE = "backup_record_create"
        record_id, raw = make_backup(run_id, attempt)
        path = f".ver2-outbox/pending/{record_id}.json"
        status = put_immutable(token, path, raw, "Store synthetic Ver.2 outbox test record")
        reread = read_file(token, path)
        if reread is None or hashlib.sha256(reread).digest() != hashlib.sha256(raw).digest():
            raise SafeFailure("OUTBOX_POSTWRITE_READBACK_MISMATCH")
        write_output("record_id", record_id)
        print(json.dumps({"status": "PASS", "operation": "synthetic_backup", "record_id": record_id,
                          "private_target": "verified", "write_readback": "PASS", "record": status,
                          "request_trace": TRACE}, separators=(",", ":")))
        return
    record_id = os.environ.get("OUTBOX_RECORD_ID", "").strip()
    if not record_id:
        record_id = choose_pending(token) or ""
    if not record_id:
        raise SafeFailure("NO_PENDING_SYNTHETIC_RECORD")
    code, receipt_status = restore(token, record_id, run_id, attempt)
    write_output("record_id", record_id)
    print(json.dumps({"status": "PASS", "operation": "separate_run_restore", "record_id": record_id,
                      "staging_sheet_readback": code, "durable_receipt": receipt_status}, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main()
    except APIError as exc:
        code = api_code(exc)
        print(json.dumps({"status": "FAIL", "code": code, "stage": exc.stage, "method": exc.method,
                          "http_status": exc.status, "reason": exc.reason,
                          "accepted_permissions": exc.accepted_permissions,
                          "token_expiry": exc.expiry,
                          "rate_limited": exc.rate_limited if exc.status == 403 else "unknown",
                          "repository_access": REPO_ACCESS, "request_trace": TRACE,
                          "rulesets": RULESET_STATUS}, separators=(",", ":")), file=sys.stderr)
        sys.exit(1)
    except SafeHttpFailure as exc:
        print(json.dumps({"status": "FAIL", "code": exc.code, "stage": CURRENT_STAGE,
                          "method": "POST", "http_status": exc.http_status or "NOT_REPORTED",
                          "token_expiry": EXPIRY, "repository_access": REPO_ACCESS,
                          "request_trace": TRACE, "rulesets": RULESET_STATUS},
                         separators=(",", ":")), file=sys.stderr)
        sys.exit(1)
    except SafeFailure as exc:
        print(json.dumps({"status": "FAIL", "code": exc.code, "stage": CURRENT_STAGE,
                          "token_expiry": EXPIRY, "repository_access": REPO_ACCESS,
                          "request_trace": TRACE, "rulesets": RULESET_STATUS},
                         separators=(",", ":")), file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        # Never emit exception messages, request objects, headers, or payloads.
        name = type(exc).__name__
        allowed = {"AttributeError", "KeyError", "TypeError", "ValueError", "OSError",
                   "TimeoutError", "UnicodeDecodeError", "RuntimeError"}
        safe_class = name if name in allowed else "OTHER"
        safe_code = getattr(exc, "code", None)
        if not isinstance(safe_code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", safe_code):
            safe_code = "NOT_CLASSIFIED"
        print(json.dumps({"status": "FAIL", "code": "UNEXPECTED_FAILURE",
                          "stage": CURRENT_STAGE, "exception_class": safe_class,
                          "safe_error_code": safe_code, "token_expiry": EXPIRY,
                          "repository_access": REPO_ACCESS, "request_trace": TRACE,
                          "rulesets": RULESET_STATUS}, separators=(",", ":")), file=sys.stderr)
        sys.exit(1)
