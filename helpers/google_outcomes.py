"""Shared, process-local outcomes for manual and background Google pulls."""
from copy import deepcopy
from datetime import datetime, timezone
import threading
import time

from usr.plugins.mech_calendar.helpers import google_auth as auth


_IDLE = {'outcome': 'idle', 'last_attempt': None, 'per_calendar': {}, 'error': ''}
_COUNTS = ('imported', 'updated', 'removed')
_ITEM_ERRORS = ('event_apply_failed', 'reconciliation_failed', 'cursor_write_failed')
_LOCK = threading.Lock()
_latest = None


def _credential_key(token):
    return tuple(token.get(key) for key in auth._CREDENTIAL_KEYS) if token else None


def clear_status():
    """Forget previous attempts after an explicit connection change."""
    global _latest
    with _LOCK:
        _latest = None


def snapshot(token):
    """Read a copy of the latest summary for the current connection only."""
    with _LOCK:
        if _latest is not None and _latest[0] == _credential_key(token):
            return deepcopy(_latest[2])
    return deepcopy(_IDLE)


def refresh_failure(exc):
    """Classify a Google refresh exception without using its message text."""
    try:
        from google.auth.exceptions import RefreshError
    except ImportError:
        return None
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, RefreshError):
            if not exc.retryable and any(
                isinstance(arg, dict) and arg.get('error') == 'invalid_grant'
                for arg in exc.args
            ):
                return 'invalid_grant'
            return 'refresh_failed'
        exc = exc.__cause__ or exc.__context__
    return None


def _safe_failure(exc):
    if type(exc) is RuntimeError:
        return 'sync failed: RuntimeError'  # legacy safe error label
    return 'Google Calendar sync failed'


class PullRun:
    """Build compatible reports and publish only safe diagnostics to status."""

    def __init__(self, token):
        self.token = token
        self.last_attempt = datetime.now(timezone.utc).isoformat()
        self.started = time.monotonic_ns()
        self.reports = []
        self.per_calendar = {}
        self.error = ''
        self.stopped = False
        self.reconnect = False

    def record(self, calendar_id, report):
        report = report or {}
        errors = [item if isinstance(item, str) and item in _ITEM_ERRORS
                  else 'event_apply_failed' for item in report.get('errors', [])]
        counts = {field: report.get(field, 0) for field in _COUNTS}
        safe_report = {field: counts[field] for field in _COUNTS if field in report}
        if 'errors' in report:
            safe_report['errors'] = errors
        self.reports.append({'calendar_id': calendar_id, 'report': safe_report})
        self.per_calendar[calendar_id] = {
            **counts, 'error_count': len(errors),
            'outcome': 'partial' if errors else 'success',
        }

    def fail(self, exc, calendar_id=None):
        """Record failure; return whether the account-wide run should stop."""
        refresh = refresh_failure(exc)
        self.stopped = refresh is not None
        if refresh == 'invalid_grant':
            try:
                self.reconnect = auth.clear_token_if_current(self.token)
            except OSError:
                self.reconnect = False
        self.error = 'reconnect required' if self.reconnect else _safe_failure(exc)
        if calendar_id is not None:
            counts = dict.fromkeys(_COUNTS, 0)
            self.per_calendar[calendar_id] = {
                **counts, 'error_count': 1,
                'outcome': 'reconnect_required' if self.reconnect else 'failure',
            }
            self.reports.append({'calendar_id': calendar_id,
                                 'report': {**counts, 'errors': [self.error]}})
        return self.stopped

    def finish(self):
        """Publish results unless superseded by a newer attempt or credentials."""
        global _latest
        outcomes = {result['outcome'] for result in self.per_calendar.values()}
        if self.reconnect:
            outcome = 'reconnect_required'
        elif outcomes & {'success', 'partial'}:
            outcome = 'partial' if self.error or outcomes != {'success'} else 'success'
        else:
            outcome = 'failure' if self.error else 'success'
        error = self.error
        if outcome == 'partial':
            error = 'Google Calendar sync completed with errors'
        summary = {'outcome': outcome, 'last_attempt': self.last_attempt,
                   'per_calendar': self.per_calendar, 'error': error}
        key = None if self.reconnect else _credential_key(self.token)
        with _LOCK:
            current = _credential_key(auth.load_token())
            if key == current and (_latest is None or self.started >= _latest[1]):
                current_summary = deepcopy(summary)
                if _latest is not None and _latest[0] == key:
                    unresolved = {
                        cid: result for cid, result in _latest[2]['per_calendar'].items()
                        if result['outcome'] != 'success' and cid not in self.per_calendar
                    }
                    current_summary['per_calendar'].update(unresolved)
                    if unresolved and not current_summary['error']:
                        current_summary['error'] = 'Some Google calendars still need attention'
                _latest = key, self.started, current_summary
        result = {'ok': outcome in ('success', 'partial'), **summary,
                  'reports': self.reports,
                  'report': self.reports[0]['report'] if self.reports else {}}
        return result
