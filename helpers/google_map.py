"""Persistent Google links, cursors and account-bound sync settings.

Every mutation reloads under an inter-process file lock, then atomically
replaces the JSON document. This prevents independent API/poller instances
from overwriting one another's newer links or cursors.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import json
import os
import threading
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows development fallback
    fcntl = None

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_map_path() -> str:
    return os.path.join(_PLUGIN_DIR, 'data', 'google_sync.map.json')


def _empty_state():
    return {'mappings': {}, 'sync_tokens': {}, 'primary_id': '',
            'import_calendar_id': '', 'write_calendar_id': ''}


class MappingStore:
    def __init__(self, path: str | None = None):
        self.path = path or default_map_path()
        self._lock = threading.RLock()
        self._data = _empty_state()
        self._load_error = False
        self._load()

    def _load(self):
        self._data = _empty_state()
        self._load_error = False
        try:
            with open(self.path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            self._load_error = True
            return
        if not isinstance(data, dict):
            self._load_error = True
            return
        for key in ('mappings', 'sync_tokens'):
            if isinstance(data.get(key), dict):
                self._data[key] = data[key]
        for key in ('primary_id', 'import_calendar_id', 'write_calendar_id'):
            value = data.get(key)
            if isinstance(value, str):
                self._data[key] = value

    @contextmanager
    def _file_lock(self):
        directory = os.path.dirname(self.path) or '.'
        os.makedirs(directory, exist_ok=True)
        with open(self.path + '.lock', 'a+', encoding='utf-8') as handle:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def _write_lock(self):
        with self._lock:
            with self._file_lock():
                self._load()
                if self._load_error:
                    raise ValueError('invalid Google sync state; repair or restore the sidecar')
                yield self._data

    @contextmanager
    def _read_lock(self):
        with self._lock:
            with self._file_lock():
                self._load()
                yield copy.deepcopy(self._data)

    def _persist(self):
        directory = os.path.dirname(self.path) or '.'
        os.makedirs(directory, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        # Include the thread ID so same-path writers never share a temp file.
        tmp = f'{self.path}.{os.getpid()}.{threading.get_ident()}.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(self._data, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    def get_mappings(self) -> dict:
        with self._read_lock() as data:
            return data['mappings']

    def get(self, evt_id: str):
        with self._read_lock() as data:
            return data['mappings'].get(evt_id)

    def put(self, rec: dict) -> None:
        if not isinstance(rec, dict) or not rec.get('evt_id'):
            raise ValueError('evt_id required')
        if not rec.get('google_id'):
            raise ValueError('google_id required')
        with self._write_lock() as data:
            data['mappings'][rec['evt_id']] = dict(rec)
            self._persist()

    def remove(self, evt_id: str) -> None:
        with self._write_lock() as data:
            if data['mappings'].pop(evt_id, None) is not None:
                self._persist()

    def find_by_google(self, calendar_id: str, google_id: str):
        with self._read_lock() as data:
            for evt_id, rec in data['mappings'].items():
                if rec.get('calendar_id') == calendar_id and rec.get('google_id') == google_id:
                    return evt_id
        return None

    def get_sync_token(self, calendar_id: str):
        with self._read_lock() as data:
            return data['sync_tokens'].get(calendar_id)

    def set_sync_token(self, calendar_id: str, token: str) -> None:
        with self._write_lock() as data:
            data['sync_tokens'][calendar_id] = token
            self._persist()

    def clear_sync_token(self, calendar_id: str) -> None:
        with self._write_lock() as data:
            if data['sync_tokens'].pop(calendar_id, None) is not None:
                self._persist()

    def get_primary_id(self):
        with self._read_lock() as data:
            return data['primary_id'] or None

    def references_calendar(self, calendar_id):
        with self._read_lock() as data:
            return (calendar_id in data['sync_tokens']
                    or data['import_calendar_id'] == calendar_id
                    or data['write_calendar_id'] == calendar_id
                    or any(rec.get('calendar_id') == calendar_id
                           for rec in data['mappings'].values()))

    def canonicalize_primary(self, primary_id, migrate_alias=False):
        """Bind a verified primary and optionally migrate alias records.

        Alias cursors are deliberately discarded: their query identity differs
        from the canonical calendar. The next import rebuilds a full snapshot.
        """
        with self._write_lock() as data:
            bound = data['primary_id']
            if bound and bound != primary_id:
                raise ValueError('google_account_mismatch')
            changed = False
            if migrate_alias:
                old_bound = bound or 'primary'
                for rec in data['mappings'].values():
                    if rec.get('calendar_id') == 'primary':
                        rec['calendar_id'] = primary_id
                        changed = True
                for key in ('primary', primary_id):
                    if data['sync_tokens'].pop(key, None) is not None:
                        changed = True
                for key in ('import_calendar_id', 'write_calendar_id'):
                    if data[key] in {'primary', old_bound}:
                        data[key] = primary_id
                        changed = True
            if bound != primary_id:
                data['primary_id'] = primary_id
                changed = True
            if changed:
                self._persist()

    def get_import_calendar(self):
        with self._read_lock() as data:
            return data['import_calendar_id'] or None

    def set_import_calendar(self, calendar_id):
        with self._write_lock() as data:
            data['import_calendar_id'] = str(calendar_id or '')
            self._persist()

    def get_write_calendar(self):
        with self._read_lock() as data:
            return data['write_calendar_id'] or None

    def set_write_calendar(self, calendar_id):
        with self._write_lock() as data:
            data['write_calendar_id'] = str(calendar_id or '')
            self._persist()
