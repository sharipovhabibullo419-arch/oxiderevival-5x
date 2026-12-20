"""Atomic local player saves. Session tickets are never stored.

Админка: поля `tag` (строка, например "Admin") и `is_admin` (bool) в записи игрока.
Запись лежит под ключом sha256(account); старые записи под "сырым" account тоже читаются.
Файл можно править руками - изменения tag/is_admin подхватываются при входе и раз в ~5 с для онлайн-игроков.
Поле `hide` (bool): /hide on - префикс DEV скрыт; сохраняется между заходами.
"""
import asyncio
import hashlib
import json
import logging
import math
import sys
import threading
import time
from dataclasses import asdict
from typing import NamedTuple

_LOG = logging.getLogger('island')


def _item_dict(item):
    """Как asdict(item), но без рекурсии/deepcopy (поля Item - простые типы)."""
    return {n: getattr(item, n) for n in item.__dataclass_fields__}


class SaveSnapshot(NamedTuple):
    generation: int
    lines: tuple[str, ...]


class PlayerStore:
    def __init__(self, path):
        self.path = path
        self.data = self._read()
        self._mtime = self._stat()
        self._jcache = {}              # ключ -> готовый JSON записи; пересчитываются только изменённые
        self._dirty = set()
        self._io_lock = threading.Lock()
        self._generation = 0
        self._written_generation = 0
        self._flush_handle = None
        self._pending_flush = False

    @staticmethod
    def key(account):
        return hashlib.sha256(account.encode('utf-8')).hexdigest()

    # --- файл ---------------------------------------------------------------
    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8')) if self.path and self.path.exists() else {}
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _stat(self):
        try:
            return self.path.stat().st_mtime_ns if self.path and self.path.exists() else None
        except OSError:
            return None

    def _flush(self):
        """Синхронная запись (выход сервера, редкие админ-команды)."""
        if not self.path:
            return
        self.flush_payload(self.snapshot())

    def _request_flush(self):
        """save(flush=True) раньше писал ВЕСЬ players.json прямо в event loop на каждом дисконнекте
        (pure-Python json с indent: ~225 мс при 1000 аккаунтов - лаг у всех). Теперь запись откладывается
        на 0.5 с (события сливаются в одну) и идёт в рабочем потоке."""
        if not self.path:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush()
            return
        self._pending_flush = True
        if self._flush_handle is None:
            self._flush_handle = loop.call_later(0.5, self._run_deferred_flush, loop)

    def _run_deferred_flush(self, loop):
        self._flush_handle = None
        if not self._pending_flush:
            return
        self._pending_flush = False
        payload = self.snapshot()
        loop.run_in_executor(None, self._flush_payload_safe, payload)

    def _flush_payload_safe(self, payload):
        try:
            self.flush_payload(payload)
        except OSError:
            _LOG.exception('PLAYER SAVE failed: %s', self.path)

    def flush_now(self):
        """Дописать отложенное сохранение синхронно (остановка сервера)."""
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        pending = self._pending_flush
        self._pending_flush = False
        # A previously submitted worker may still be running. Write the newest
        # snapshot even if the timer already fired. Generation guards older work.
        if self.path and (pending or self._dirty or self._generation > self._written_generation):
            self._sync_external()
            self._flush()

    def flush(self):
        """Записывает уже подготовленные данные; вызывается из рабочего потока."""
        self._flush()

    def _sync_external(self):
        """Файл изменили снаружи (ручная правка): подтягиваем из него только поля админки."""
        # Coordinate own atomic renames with external modification detection.
        # Avoid waiting on disk I/O in the event loop: retry on next save.
        if not self._io_lock.acquire(blocking=False):
            return
        try:
            mtime = self._stat()
            if mtime == self._mtime:
                return
            records = self._read()
            self._mtime = mtime
        finally:
            self._io_lock.release()
        for key, rec in records.items():
            if not isinstance(rec, dict):
                continue
            mine = self.data.get(key)
            if mine is None:
                self.data[key] = rec
                self._dirty.add(key)
                continue
            for field in ('tag', 'is_admin', 'isAdmin', 'hide'):
                if field in rec:
                    mine[field] = rec[field]
                    self._dirty.add(key)

    # --- админка ------------------------------------------------------------
    def _record(self, account):
        return self.data.get(self.key(account)) or self.data.get(account) or {}

    def get_admin(self, account):
        # REVOKED_REMOVED_SECOND_DEV_V1
        if str(account).upper() == '2A0B677690AA0B4A':
            return False, ''
        """Global staff roles override local legacy tags across all five islands."""
        from network_shared_state import get_role
        shared_role = get_role(account)
        if shared_role is not None:
            return shared_role in ('admin', 'media'), {'admin':'Admin','moderator':'Moderator','media':'MEDIA'}.get(shared_role, '')
        rec = self._record(account)
        tag = rec.get('tag') or ''
        if not isinstance(tag, str):
            tag = str(tag)
        admin = bool(rec.get('is_admin') or rec.get('isAdmin')) or 'admin' in tag.lower()
        if admin and not tag:
            tag = 'Admin'
        return admin, tag

    def set_tag(self, account, tag):
        """Выдать (tag='Admin') или снять (tag=None) приписку; пишется сразу."""
        rec = self.data.get(self.key(account))
        if rec is None:
            rec = self.data[self.key(account)] = {}
        rec['tag'] = tag or ''
        rec['is_admin'] = bool(tag and 'admin' in str(tag).lower())
        rec.pop('isAdmin', None)
        self._dirty.add(self.key(account))
        if self.path:
            self._flush()

    def get_hide(self, account):
        return bool(self._record(account).get('hide'))

    def set_hide(self, account, on):
        """/hide on|off: скрыть префикс DEV; пишется сразу и переживает перезаход."""
        rec = self.data.get(self.key(account))
        if rec is None:
            rec = self.data[self.key(account)] = {}
        rec['hide'] = bool(on)
        self._dirty.add(self.key(account))
        if self.path:
            self._flush()

    # --- игрок --------------------------------------------------------------
    def restore(self, player):
        self._sync_external()
        player.admin, player.tag = self.get_admin(player.account)
        player.hide_dev = self.get_hide(player.account)
        record = self.data.get(self.key(player.account))
        if not record or 'position' not in record:
            return                       # запись есть только с админкой - инвентаря ещё нет
        Item = getattr(sys.modules.get('__main__'), 'Item', None)
        if Item is None:
            from server import Item
        from crafting import Job
        valid = set(Item.__dataclass_fields__)
        player.slots = {int(slot): Item(**{k: v for k, v in value.items() if k in valid})
                        for slot, value in record.get('slots', {}).items()}
        player.position = tuple(record['position'])
        player.selected = record.get('selected', 0)
        player.blueprints = set(record.get('blueprints', []))
        player.coins = (0 if __import__('os').environ.get('REVOKED_MODE') == 'survival_3x'
                        else max(0, int(record.get('coins', 0))))
        player.skin_entitlements = set(int(v) for v in record.get('skin_entitlements', [])
                                       if isinstance(v, (int, str)) and str(v).lstrip('-').isdigit())
        player.crafting.queue = [Job(**job) for job in record.get('queue', [])]
        if player.crafting.queue:
            job = player.crafting.queue[0]
            job.deadline = time.monotonic() + max(1, job.remaining)

    def save(self, player, flush=True):
        if not self.path or not player.initialized:
            return False
        self._sync_external()
        queue = [asdict(job) for job in player.crafting.queue]
        if queue:
            queue[0]['remaining'] = max(1, math.ceil(player.crafting.queue[0].deadline - time.monotonic()))
        for job in queue:
            job['deadline'] = 0

        key = self.key(player.account)
        rec = self.data.setdefault(key, {})
        self._dirty.add(key)
        rec.update(
            slots={str(i): _item_dict(item) for i, item in player.slots.items()},
            position=player.position,
            selected=player.selected,
            blueprints=sorted(player.blueprints),
            coins=(0 if __import__('os').environ.get('REVOKED_MODE') == 'survival_3x'
                   else max(0, int(getattr(player, 'coins', 0)))),
            skin_entitlements=sorted(getattr(player, 'skin_entitlements', set())),
            queue=queue,
        )
        rec.pop('isAdmin', None)
        rec.setdefault('tag', '')
        rec.setdefault('is_admin', False)
        rec.setdefault('hide', bool(getattr(player, 'hide_dev', False)))
        # Источник истины - файл/store: ручная правка tag/is_admin действует и на онлайн-игрока
        player.admin, player.tag = self.get_admin(player.account)
        if flush:
            self._request_flush()
        return True

    def snapshot(self):
        """Capture immutable cached JSON lines on the owner/event-loop thread."""
        cache, dirty = self._jcache, self._dirty
        # Only records changed since the previous snapshot are serialized again.
        for key in dirty:
            if key not in self.data:
                cache.pop(key, None)
        lines = []
        for key, rec in self.data.items():
            line = cache.get(key)
            if line is None or key in dirty:
                line = cache[key] = json.dumps(key) + ': ' + json.dumps(rec, ensure_ascii=False, separators=(',', ':'))
            lines.append(line)
        dirty.clear()
        self._generation += 1
        return SaveSnapshot(self._generation, tuple(lines))

    def serialized(self):
        """Compatibility helper for callers expecting a single JSON string."""
        lines = self.snapshot().lines
        return '{\n' + ',\n'.join(lines) + '\n}\n' if lines else '{}\n'

    def flush_payload(self, payload):
        """Stream an immutable snapshot; never overwrite newer saves with stale workers."""
        if not self.path:
            return
        if not isinstance(payload, SaveSnapshot):
            raise TypeError('flush_payload requires a versioned snapshot')
        temp = self.path.with_suffix('.tmp')
        with self._io_lock:
            if payload.generation <= self._written_generation:
                return
            try:
                with temp.open('w', encoding='utf-8') as fp:
                    if not payload.lines:
                        fp.write('{}\n')
                    else:
                        fp.write('{\n')
                        for i, line in enumerate(payload.lines):
                            if i:
                                fp.write(',\n')
                            fp.write(line)
                        fp.write('\n}\n')
                temp.replace(self.path)
            finally:
                temp.unlink(missing_ok=True)
            self._written_generation = payload.generation
            self._mtime = self._stat()
