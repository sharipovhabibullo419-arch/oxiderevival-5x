"""Access V2: Telegram invite seats + verified-game-account grants.

All access decisions are made by paid_access.status against one SQLite file.
Neither legacy PlayFab 'reg' nor old links/private_passes grants access.
"""
from __future__ import annotations
import re
import sqlite3
import secrets
import time

_UNITS={'m':60,'h':3600,'d':86400,'w':604800,'y':31536000}

def parse_duration(value):
    raw=str(value).strip().lower()
    if raw in ('perm','forever','permanent','навсегда'):
        return None
    m=re.fullmatch(r'([1-9][0-9]{0,4})([mhdwy])',raw)
    if not m:
        raise ValueError('Срок: 1m, 2h, 7d, 30d, 1y или perm')
    seconds=int(m[1])*_UNITS[m[2]]
    if seconds>10*31536000:
        raise ValueError('Максимальный срок: 10 лет')
    return seconds


def initialize(store):
    with store._session() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS access_v2_invites (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          invite_link TEXT NOT NULL UNIQUE,
          duration_seconds INTEGER,
          max_uses INTEGER NOT NULL CHECK(max_uses > 0),
          used INTEGER NOT NULL DEFAULT 0,
          closed INTEGER NOT NULL DEFAULT 0,
          created REAL NOT NULL,
          created_by TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS access_v2_members (
          telegram_id TEXT PRIMARY KEY,
          invite_id INTEGER NOT NULL,
          joined_at REAL NOT NULL,
          expires REAL,
          account TEXT UNIQUE,
          active INTEGER NOT NULL DEFAULT 1,
          group_kicked INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_access_v2_expires
          ON access_v2_members(active, expires);
        CREATE TABLE IF NOT EXISTS access_v2_grants (
          account TEXT PRIMARY KEY,
          expires REAL,
          permanent INTEGER NOT NULL DEFAULT 0,
          granted_at REAL NOT NULL,
          granted_by TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS access_v2_pf_resets (
          account TEXT PRIMARY KEY, created REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS access_v2_reset_kicks (
          telegram_id TEXT PRIMARY KEY, created REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS access_v2_claim_codes (
          code TEXT PRIMARY KEY, account TEXT NOT NULL UNIQUE, expires REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS access_v2_audit (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          actor TEXT NOT NULL, action TEXT NOT NULL,
          target TEXT NOT NULL, created REAL NOT NULL
        );
        ''')


def _valid_account(value):
    account=str(value or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9_.*:-]{1,128}',account):
        raise ValueError('Неверный PlayFab ID')
    return account


def create_invite(store, url, seconds, max_uses, owner):
    if seconds is not None and not 60<=seconds<=10*31536000:
        raise ValueError('Неверный срок')
    if not isinstance(max_uses,int) or not 1<=max_uses<=999:
        raise ValueError('Количество участников: 1–999')
    with store._session() as db:
        cur=db.execute('INSERT INTO access_v2_invites(invite_link,duration_seconds,max_uses,created,created_by) VALUES(?,?,?,?,?)',
                       (str(url),seconds,max_uses,time.time(),str(owner)))
        return cur.lastrowid


def admit(store, telegram_id, invite_link, now=None):
    """Atomic seat reservation. Return ('new'/'duplicate'/'full'/'unknown', exhausted)."""
    uid=str(telegram_id)
    now=time.time() if now is None else float(now)
    with store._session() as db:
        # Serialize concurrent worker operations in WAL; avoid over-selling last seat.
        db.execute('BEGIN IMMEDIATE')
        link=db.execute('SELECT * FROM access_v2_invites WHERE invite_link=?',(invite_link,)).fetchone()
        if not link:return 'unknown',False
        old=db.execute('SELECT * FROM access_v2_members WHERE telegram_id=?',(uid,)).fetchone()
        if old and old['active'] and (old['expires'] is None or old['expires']>now):
            return 'duplicate',False
        if link['closed'] or link['used']>=link['max_uses']:
            return 'full',False
        expiry=now+link['duration_seconds'] if link['duration_seconds'] is not None else None
        # Old claims cannot be renewed without joining a NEW invitation.
        db.execute('''INSERT INTO access_v2_members(telegram_id,invite_id,joined_at,expires,account,active,group_kicked)
                      VALUES(?,?,?,?,NULL,1,0)
                      ON CONFLICT(telegram_id) DO UPDATE SET
                      invite_id=excluded.invite_id,joined_at=excluded.joined_at,
                      expires=excluded.expires,account=NULL,active=1,group_kicked=0''',
                   (uid,link['id'],now,expiry))
        db.execute('UPDATE access_v2_invites SET used=used+1,closed=CASE WHEN used+1>=max_uses THEN 1 ELSE closed END WHERE id=?',(link['id'],))
        return 'new',link['used']+1>=link['max_uses']


def release_failed_join(store, uid, invite_link):
    """Rollback a reserved seat only if no account has been claimed yet."""
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        link=db.execute('SELECT id FROM access_v2_invites WHERE invite_link=?',(invite_link,)).fetchone()
        if not link:return
        row=db.execute('SELECT account FROM access_v2_members WHERE telegram_id=? AND invite_id=?',
                       (str(uid),link['id'])).fetchone()
        if row is None or row['account']:return
        db.execute('DELETE FROM access_v2_members WHERE telegram_id=? AND invite_id=?',(str(uid),link['id']))
        db.execute('UPDATE access_v2_invites SET used=MAX(0,used-1),closed=0 WHERE id=?',(link['id'],))


def enrollment(store, uid, now=None):
    now=time.time() if now is None else float(now)
    with store._session() as db:
        row=db.execute('SELECT * FROM access_v2_members WHERE telegram_id=?',(str(uid),)).fetchone()
    if row is None or not row['active'] or (row['expires'] is not None and row['expires']<=now):
        raise ValueError('Нет активной проходки. Вступи по новой ссылке владельца.')
    return dict(row)


def issue_claim_code(store, account, now=None):
    # Generated automatically for a PlayFab login rejected by the access gate.
    account=_valid_account(account)
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT code,expires FROM access_v2_claim_codes WHERE account=?',(account,)).fetchone()
        if row and row['expires']>now+60:
            return row['code']
        for _ in range(10):
            code=secrets.token_hex(5).upper()
            try:
                db.execute('''INSERT INTO access_v2_claim_codes(code,account,expires)
                              VALUES(?,?,?) ON CONFLICT(account) DO UPDATE SET
                              code=excluded.code,expires=excluded.expires''',(code,account,now+600))
                return code
            except sqlite3.IntegrityError:
                pass
    raise ValueError('Не удалось создать код регистрации')


def register_by_code(store, uid, code, now=None):
    # Claiming requires a code issued to the legitimate account at game login.
    uid=str(uid)
    code=str(code).strip().upper()
    if not re.fullmatch(r'[0-9A-F]{10}',code):
        raise ValueError('Введи /reg КОД (10 символов из сообщения в игре)')
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        member=db.execute('SELECT * FROM access_v2_members WHERE telegram_id=?',(uid,)).fetchone()
        if member is None or not member['active'] or (member['expires'] is not None and member['expires']<=now):
            raise ValueError('Нет действующей проходки по Telegram-ссылке')
        claim=db.execute('SELECT account FROM access_v2_claim_codes WHERE code=? AND expires>?',(code,now)).fetchone()
        if not claim:
            raise ValueError('Код неверный или истёк. Попробуй снова войти в игру для нового кода.')
        account=claim['account']
        if member['account']:
            if member['account']==account:
                db.execute('DELETE FROM access_v2_claim_codes WHERE code=?',(code,))
                return account,member['expires']
            raise ValueError('По проходке уже зарегистрирован другой игровой аккаунт')
        existing=db.execute('SELECT telegram_id FROM access_v2_members WHERE account=?',(account,)).fetchone()
        if existing and existing['telegram_id']!=uid:
            raise ValueError('Аккаунт уже закреплён за другим Telegram-пользователем')
        linked=db.execute('SELECT account FROM links WHERE telegram_id=?',(uid,)).fetchone()
        if linked and linked['account']!=account:
            raise ValueError('Telegram уже привязан к другому игровому аккаунту; попроси владельца отвязать его')
        owner=db.execute('SELECT telegram_id FROM links WHERE account=?',(account,)).fetchone()
        if owner and owner['telegram_id']!=uid:
            raise ValueError('Игровой аккаунт уже привязан к другому Telegram')
        db.execute('INSERT OR IGNORE INTO links(telegram_id,account,linked) VALUES(?,?,?)',(uid,account,now))
        db.execute('UPDATE access_v2_members SET account=? WHERE telegram_id=? AND account IS NULL',(account,uid))
        db.execute('DELETE FROM access_v2_claim_codes WHERE code=?',(code,))
        return account,member['expires']


def register_known_link(store, uid, account, now=None):
    # Secure prior /link claim allows immediate auto-registration after Telegram join.
    account=_valid_account(account)
    uid=str(uid)
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        proof=db.execute('SELECT 1 FROM links WHERE telegram_id=? AND account=?',(uid,account)).fetchone()
        if proof is None:
            raise ValueError('Нет подтверждённой старой связи Telegram с аккаунтом')
        member=db.execute('SELECT * FROM access_v2_members WHERE telegram_id=?',(uid,)).fetchone()
        if member is None or not member['active'] or (member['expires'] is not None and member['expires']<=now):
            raise ValueError('Нет действующей проходки')
        if member['account'] and member['account']!=account:
            raise ValueError('Проходка уже связана с другим аккаунтом')
        other=db.execute('SELECT telegram_id FROM access_v2_members WHERE account=?',(account,)).fetchone()
        if other and other['telegram_id']!=uid:
            raise ValueError('Аккаунт закреплён за другим Telegram')
        db.execute('UPDATE access_v2_members SET account=? WHERE telegram_id=?',(account,uid))
        return member['expires']


def existing_link(store, uid):
    """A prior secure /tgcode binding allows truly automatic enrollment on join."""
    with store._session() as db:
        row=db.execute('SELECT account FROM links WHERE telegram_id=?',(str(uid),)).fetchone()
        return row['account'] if row else None


def expire_due(store, now=None):
    now=time.time() if now is None else float(now)
    with store._session() as db:
        rows=[dict(r) for r in db.execute('SELECT * FROM access_v2_members WHERE active=1 AND expires IS NOT NULL AND expires<=?',(now,))]
        for row in rows:
            db.execute('UPDATE access_v2_members SET active=0 WHERE telegram_id=? AND active=1',(row['telegram_id'],))
    return rows


def pending_group_kicks(store):
    with store._session() as db:
        return [dict(r) for r in db.execute('SELECT telegram_id FROM access_v2_members WHERE active=0 AND expires IS NOT NULL AND group_kicked=0 LIMIT 100')]


def mark_group_kicked(store, uid):
    with store._session() as db:
        db.execute('UPDATE access_v2_members SET group_kicked=1 WHERE telegram_id=? AND active=0',(str(uid),))


def reset_all_registrations(store, actor, backup_dir=None):
    """One-time explicit owner operation. Preserves world, wallet and purchases.

    Backup uses SQLite online backup API for WAL consistency. Existing PlayFab reg
    flags are intentionally not mass-mutated; both gates ignore them.
    """
    from pathlib import Path
    from datetime import datetime, timezone
    path=Path(store.path).resolve()
    backup_home=Path(backup_dir) if backup_dir else path.parent
    backup_home.mkdir(parents=True,exist_ok=True)
    backup=backup_home/(path.stem+'.registrations_before_reset_'+datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')+'.sqlite3')
    if backup.exists():raise RuntimeError('Архив с этим временем уже существует; повтори команду')
    with store.connect() as source, sqlite3.connect(backup) as target:
        source.backup(target)
    backup.chmod(0o600)
    tables=('access_v2_members','access_v2_invites','access_v2_grants',
            'group_admissions','group_invites','group_legacy','group_migrations',
            'private_passes','links','codes','permanent_link_codes',
            'access_v2_claim_codes')
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        found={r['name'] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        known_users=set()
        known_accounts=set()
        for table in ('access_v2_members','group_admissions','group_legacy','links'):
            if table in found:
                known_users.update(str(row[0]) for row in db.execute('SELECT telegram_id FROM '+table))
        for table in ('access_v2_members','access_v2_grants','group_admissions','group_legacy','links','private_passes'):
            if table in found:
                known_accounts.update(str(row[0]) for row in db.execute('SELECT account FROM '+table+' WHERE account IS NOT NULL'))
        for table in tables:
            if table in found:db.execute('DELETE FROM '+table)
        db.execute('DELETE FROM access_v2_reset_kicks')
        db.execute('DELETE FROM access_v2_pf_resets')
        db.executemany('INSERT OR IGNORE INTO access_v2_reset_kicks(telegram_id,created) VALUES(?,?)',
                       ((user,time.time()) for user in known_users if user.isdecimal() and user!=str(actor)))
        db.executemany('INSERT OR IGNORE INTO access_v2_pf_resets(account,created) VALUES(?,?)',
                       ((account,time.time()) for account in known_accounts if account))
        db.execute('INSERT INTO access_v2_audit(actor,action,target,created) VALUES(?,?,?,?)',
                   (str(actor),'reset_all_registrations','all',time.time()))
    return str(backup)


def pending_reset_kicks(store):
    with store._session() as db:
        return [r['telegram_id'] for r in db.execute(
            'SELECT telegram_id FROM access_v2_reset_kicks WHERE done=0 ORDER BY created LIMIT 10')]


def mark_reset_kicked(store, uid):
    with store._session() as db:
        db.execute('UPDATE access_v2_reset_kicks SET done=1 WHERE telegram_id=?',(str(uid),))


def pending_pf_resets(store):
    with store._session() as db:
        return [r['account'] for r in db.execute(
            'SELECT account FROM access_v2_pf_resets WHERE done=0 ORDER BY created LIMIT 5')]


def mark_pf_reset(store, account):
    with store._session() as db:
        db.execute('UPDATE access_v2_pf_resets SET done=1 WHERE account=?',(str(account),))
