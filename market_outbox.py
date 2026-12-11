"""Durably preserve the exact validated market report before requesting a save."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re
from zoneinfo import ZoneInfo

from ver2_private_outbox import ensure_private_target, put_immutable, read_file

HEADER = re.compile(r'【(\d{4}/\d{2}/\d{2} \d{2}:\d{2}) 更新】')
ROOT = '.ver2-outbox/market'


def report_day(report):
    header = report.partition('\n')[0]
    match = HEADER.fullmatch(header)
    if match is None:
        raise ValueError('MARKET_REPORT_TIMESTAMP_INVALID')
    return datetime.strptime(match[1], '%Y/%m/%d %H:%M').date()


def backup_validated_report(report, token, day=None):
    """Write once and require an exact independent read before allowing POST."""
    if not token:
        raise ValueError('MARKET_OUTBOX_CREDENTIAL_UNAVAILABLE')
    expected_day = day or datetime.now(ZoneInfo('Asia/Tokyo')).date()
    if report_day(report) != expected_day:
        raise ValueError('MARKET_REPORT_DAY_MISMATCH')
    raw = report.encode('utf-8')
    path = f'{ROOT}/{expected_day}/validated_report.txt'
    ensure_private_target(token)
    put_immutable(token, path, raw, 'Preserve validated market report before save [skip ci]')
    if read_file(token, path) != raw:
        raise ValueError('MARKET_OUTBOX_READBACK_MISMATCH')
    return path

def record_failed_save(report, token):
    """Record an attempted send whose handler returned an error."""
    day = report_day(report)
    run_id = os.environ.get('GITHUB_RUN_ID', '')
    if not re.fullmatch(r'[0-9]+', run_id):
        raise ValueError('MARKET_RUN_ID_INVALID')
    payload = json.dumps({
        'day': day.isoformat(), 'backup_sha256': sha256(report.encode()).hexdigest(),
        'failure_recorded_at': datetime.now(timezone.utc).isoformat(),
        'producer_run_id': run_id,
    }, sort_keys=True).encode()
    put_immutable(token, f'{ROOT}/{day}/save-failed.json', payload,
                  'Record incomplete market save [skip ci]')
