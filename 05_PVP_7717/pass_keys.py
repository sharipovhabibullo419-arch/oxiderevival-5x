"""Activation keys with owner-defined unique PlayFab account capacity.

Keys are SHA-256 digests; plaintext is shown only at creation. The new
multi_account_enabled flag preserves the one-use rule for *old* keys even if
an obsolete database row happened to advertise a larger max_uses.

max_uses = 0 means unlimited. Every PlayFab account can redeem a particular
key at most once. Redemption and capacity checks are in one SQLite transaction.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time

from tg_group_access import parse_duration, _valid_account

_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
MAX_SEATS = 1_000_000


def initialize(store):
    # Legacy key records still require their historical grant table. They never authorize V3 entry.
    from tg_group_access import initialize as init_legacy
    init_legacy(store)
    with store._session() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS access_v3_keys (
            id INTEGER PRIMARY KEY,
            digest TEXT NOT NULL UNIQUE,
            created REAL NOT NULL,
            created_by TEXT NOT NULL,
            seconds INTEGER,
            max_uses INTEGER NOT NULL,
            uses INTEGER NOT NULL DEFAULT 0,
            disabled INTEGER NOT NULL DEFAULT 0,
            multi_account_enabled INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS access_v3_redemptions (
            key_id INTEGER NOT NULL,
            account TEXT NOT NULL,
            redeemed_at REAL NOT NULL,
            expires REAL,
            PRIMARY KEY (key_id, account)
        );
        CREATE INDEX IF NOT EXISTS idx_v3_account ON access_v3_redemptions(account);
        """)
        # Legacy databases have no flag. Historical multi-use keys must stay
        # single-use until the owner intentionally creates a new multi-use key.
        if 'multi_account_enabled' not in {col[1] for col in db.execute('PRAGMA table_info(access_v3_keys)')}:
            try:
                db.execute('ALTER TABLE access_v3_keys ADD COLUMN multi_account_enabled INTEGER NOT NULL DEFAULT 0')
            except sqlite3.OperationalError as exc:
                # Multiple server processes may perform the migration concurrently.
                if 'duplicate column name' not in str(exc).lower():
                    raise


def normalize(code):
    result = re.sub(r'[ -]', '', str(code or '').upper())
    if not re.fullmatch(r'[A-HJ-NP-Z2-9]{16}', result):
        raise ValueError('Ключ должен содержать 16 символов')
    return result


def _digest(code):
    return hashlib.sha256(normalize(code).encode('ascii')).hexdigest()


def parse_seats(value):
    """1..1,000,000 distinct PlayFab accounts, or zero for unlimited."""
    value = str(value).strip().lower()
    if value in ('0', '∞', 'unlim', 'unlimited', 'inf', 'безлимит'):
        return 0
    if not re.fullmatch(r'[1-9][0-9]*', value):
        raise ValueError('Количество аккаунтов: 1–1000000 или unlim (безлимит)')
    # Avoid converting unbounded input to an integer.
    if len(value) > 7 or int(value) > MAX_SEATS:
        raise ValueError('Количество аккаунтов: 1–1000000 или unlim (безлимит)')
    return int(value)


def _capacity(row):
    # New keys explicitly permit multiple accounts; legacy keys retain one.
    return int(row['max_uses']) if row['multi_account_enabled'] else 1


def create(store, period, seats, owner):
    seconds = parse_duration(period)
    seats = parse_seats(seats)
    initialize(store)
    now = time.time()
    for _ in range(5):
        code = ''.join(secrets.choice(_ALPHABET) for _ in range(16))
        try:
            with store._session() as db:
                db.execute("""INSERT INTO access_v3_keys
                              (digest,created,created_by,seconds,max_uses,multi_account_enabled)
                              VALUES(?,?,?,?,?,1)""",
                           (_digest(code), now, str(owner), seconds, seats))
            return '-'.join(code[i:i+4] for i in range(0, 16, 4))
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError('Не удалось сгенерировать уникальный ключ')


def validate_unused(store, code):
    """Quick capacity check before contacting PlayFab; final check in redeem."""
    digest = _digest(code)
    with store._session() as db:
        row = db.execute('''SELECT uses,max_uses,disabled,multi_account_enabled
                            FROM access_v3_keys WHERE digest=?''', (digest,)).fetchone()
    if row is None or row['disabled']:
        raise ValueError('Ключ недействителен или отключён')
    capacity = _capacity(row)
    if capacity != 0 and row['uses'] >= capacity:
        raise ValueError('Все активации ключа уже использованы')


def redeem(store, code, account):
    """Grant exactly one seat per unique account, atomically, even under load."""
    digest = _digest(code)
    account = _valid_account(account)
    now = time.time()
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM access_v3_keys WHERE digest=?', (digest,)).fetchone()
        if row is None or row['disabled']:
            raise ValueError('Ключ недействителен или отключён')
        if db.execute('SELECT 1 FROM access_v3_redemptions WHERE key_id=? AND account=?',
                      (row['id'], account)).fetchone():
            raise ValueError('Ключ уже использован для этого аккаунта')
        capacity = _capacity(row)
        if capacity != 0 and row['uses'] >= capacity:
            raise ValueError('Все активации ключа уже использованы')
        prior = db.execute('SELECT expires,permanent FROM access_v2_grants WHERE account=?',
                           (account,)).fetchone()
        if row['seconds'] is None or (prior and prior['permanent']):
            expiry, permanent = None, 1
        else:
            expiry = max(now, float(prior['expires'] or 0) if prior else 0) + row['seconds']
            permanent = 0
        db.execute('''INSERT INTO access_v2_grants(account,expires,permanent,granted_at,granted_by)
                      VALUES(?,?,?,?,?) ON CONFLICT(account) DO UPDATE SET
                      expires=excluded.expires, permanent=excluded.permanent,
                      granted_at=excluded.granted_at,granted_by=excluded.granted_by''',
                   (account, expiry, permanent, now, 'KEY#' + str(row['id'])))
        db.execute('''INSERT INTO access_v3_redemptions(key_id,account,redeemed_at,expires)
                      VALUES(?,?,?,?)''', (row['id'], account, now, expiry))
        db.execute('UPDATE access_v3_keys SET uses=uses+1 WHERE id=?', (row['id'],))
        db.execute('''INSERT INTO access_v2_audit(actor,action,target,created)
                      VALUES(?,?,?,?)''', ('KEY#' + str(row['id']), 'redeem', account, now))
        return expiry, False


def cancel(store, code, owner):
    initialize(store)
    with store._session() as db:
        cur = db.execute('UPDATE access_v3_keys SET disabled=1 WHERE digest=?', (_digest(code),))
        if not cur.rowcount:
            raise ValueError('Ключ не найден')
        db.execute('''INSERT INTO access_v2_audit(actor,action,target,created)
                      VALUES(?,?,?,?)''', (str(owner), 'cancel-key', _digest(code)[:12], time.time()))
    # Cancelling a key prevents FUTURE redemptions; old grants remain active.


def list_keys(store, limit=20):
    initialize(store)
    with store._session() as db:
        return [dict(row) for row in db.execute('''
            SELECT id,created,created_by,seconds,
                   CASE WHEN multi_account_enabled=1 THEN max_uses ELSE 1 END AS max_uses,
                   uses,disabled
            FROM access_v3_keys ORDER BY id DESC LIMIT ?''', (max(1, min(int(limit), 100)),))]


def key_accounts(store, key_id, page=1, page_size=20):
    """Owner-only caller obtains a page of redeemed PlayFab accounts by key ID."""
    initialize(store)
    try:
        key_id, page = int(key_id), int(page)
    except (ValueError, TypeError):
        raise ValueError('Формат: /keyusers ID [СТРАНИЦА]') from None
    if key_id < 1 or page < 1:
        raise ValueError('ID и страница должны быть положительными')
    page_size = max(1, min(int(page_size), 30))
    with store._session() as db:
        row = db.execute('''SELECT id,uses,disabled,max_uses,multi_account_enabled
                            FROM access_v3_keys WHERE id=?''', (key_id,)).fetchone()
        if row is None:
            raise ValueError('Ключ с таким ID не найден')
        accounts = [dict(r) for r in db.execute('''
            SELECT account,redeemed_at,expires FROM access_v3_redemptions
            WHERE key_id=? ORDER BY redeemed_at,account LIMIT ? OFFSET ?''',
            (key_id, page_size, (page - 1) * page_size))]
    return {'id': row['id'], 'uses': row['uses'], 'max_uses': _capacity(row),
            'disabled': bool(row['disabled']), 'page': page, 'page_size': page_size,
            'accounts': accounts}
