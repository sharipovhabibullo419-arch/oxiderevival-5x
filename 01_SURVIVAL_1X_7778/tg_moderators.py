"""Persistent, owner-managed Telegram moderator registry.

Roles are bound to signed Telegram ID AND the verified username that the user
presented on their last Mini App authorization. Username lookup is limited to
accounts that have signed in to this Mini App; usernames alone never authenticate.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
REGISTRY = BASE / 'tg_moderators.json'
USERNAME = re.compile(r'^[A-Za-z0-9_]{5,32}$')


class ModeratorRegistry:
    def __init__(self, path=REGISTRY):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.data = {'seen': {}, 'moderators': {}}
        try:
            obj = json.loads(self.path.read_text('utf-8'))
            if isinstance(obj, dict):
                for key in ('seen', 'moderators'):
                    if isinstance(obj.get(key), dict):
                        self.data[key] = obj[key]
        except (OSError, ValueError):
            pass

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=self.path.parent, prefix='.tg-moderators-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(self.data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    @staticmethod
    def normalize(value):
        name = str(value or '').strip().lstrip('@')
        if not USERNAME.fullmatch(name):
            raise ValueError('Укажи Telegram @username (5–32 символа, латиница, цифры или _)')
        return name.lower()

    def register_seen(self, user):
        """Called ONLY after Telegram signed initData verification."""
        uid = str(user['id'])
        name = str(user.get('username', '')).strip()
        if name and not USERNAME.fullmatch(name):
            name = ''
        with self.lock:
            old = self.data['seen'].get(uid)
            if (old and old.get('username', '').lower() == name.lower()
                    and old.get('first_name') == user.get('first_name', '')
                    and time.time() - old.get('seen_at',0) < 600):
                return
            self.data['seen'][uid] = {'id': uid, 'username': name,
                                      'first_name': str(user.get('first_name', ''))[:80],
                                      'seen_at': time.time()}
            # Keep a bounded registry, retaining all active moderators even when old.
            if len(self.data['seen']) > 3000:
                keep = set(self.data['moderators']) | {uid}
                for key, _ in sorted(self.data['seen'].items(), key=lambda kv: kv[1].get('seen_at', 0))[:300]:
                    if key not in keep:
                        self.data['seen'].pop(key, None)
            self._save()

    def role(self, user, owner_id):
        uid = str(user['id'])
        if uid == str(owner_id):
            return 'owner'
        with self.lock:
            record = self.data['moderators'].get(uid)
            if (record and user.get('username') and
                    str(user['username']).lower() == record.get('username', '').lower()):
                return 'moderator'
        return 'user'

    def resolve_seen_username(self, username):
        """Resolve verified Telegram login from signed Mini App sessions; no caller-provided user IDs."""
        name = self.normalize(username)
        with self.lock:
            matches = [dict(row) for row in self.data['seen'].values()
                       if row.get('username', '').lower() == name]
        if len(matches) != 1 or time.time() - matches[0].get('seen_at',0) > 86400:
            raise ValueError('Юзернейм не найден, устарел или неоднозначен; пользователь должен открыть Mini App.')
        return matches[0]['id']

    def add(self, username, owner_id):
        name = self.normalize(username)
        with self.lock:
            matches = [row for row in self.data['seen'].values() if row.get('username', '').lower() == name]
            if not matches:
                raise ValueError('Пользователь ещё не открывал Mini App с этим @username. Пусть войдёт и повтори.')
            record = max(matches, key=lambda row: row.get('seen_at', 0))
            uid = str(record['id'])
            if uid == str(owner_id):
                raise ValueError('Владелец уже имеет все права')
            self.data['moderators'][uid] = {'id': uid, 'username': name,
                                            'added_at': time.time()}
            self._save()
            return self.data['moderators'][uid].copy()

    def remove(self, user_id):
        uid = str(user_id)
        with self.lock:
            if uid not in self.data['moderators']:
                raise ValueError('Модератор не найден')
            del self.data['moderators'][uid]
            self._save()

    def moderators(self):
        with self.lock:
            return sorted([dict(value) for value in self.data['moderators'].values()],
                          key=lambda row: row['username'])
