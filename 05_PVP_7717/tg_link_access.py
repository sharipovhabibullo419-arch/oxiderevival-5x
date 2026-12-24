"""REVOKED access V3: one-time game-login proof + Telegram bot deep-link passes.

The same SQLite file is used by X3 and HVH.  Legacy keys, Telegram-group
invites, PlayFab read-only reg flags and V2 links never authorize game entry.
No historical player/wallet databases are deleted during migration.
"""
from __future__ import annotations
import hashlib
import re
import secrets
import sqlite3
import time

ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'  # avoid I/O/0/1 confusion
CODE_TTL = 300
MAX_ATTEMPTS = 5
ATTEMPT_WINDOW = 600
LOCKOUT = 900
TOKEN_RE = re.compile(r'[A-Za-z0-9_-]{16,48}\Z')
ACCOUNT_RE = re.compile(r'[A-Za-z0-9_.*:-]{1,128}\Z')
SECONDS = {'m':60, 'h':3600, 'd':86400, 'w':604800, 'y':31536000}


def duration(raw):
    value=str(raw).strip().lower()
    if value in ('perm','forever','permanent','навсегда'): return None
    m=re.fullmatch(r'([1-9][0-9]{0,4})([mhdwy])',value)
    if not m: raise ValueError('Срок: 1m, 2h, 7d, 30d, 1y или perm')
    seconds=int(m[1])*SECONDS[m[2]]
    if seconds>10*31536000: raise ValueError('Максимум 10 лет')
    return seconds


def _uid(value):
    value=str(value).strip()
    if not value.isdecimal() or len(value)>22:raise ValueError('Неверный Telegram ID')
    return value


def _account(value):
    value=str(value or '').strip()
    if not ACCOUNT_RE.fullmatch(value):raise ValueError('Неверный PlayFab ID')
    return value


def initialize(store):
    with store._session() as db:
        db.executescript('''
          CREATE TABLE IF NOT EXISTS tg_v3_links (
            telegram_id TEXT NOT NULL, account TEXT NOT NULL UNIQUE, linked_at REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS tg_v3_codes (
            account TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE,
            expires REAL NOT NULL, issued_at REAL NOT NULL);
          CREATE INDEX IF NOT EXISTS idx_tg_v3_codes_exp ON tg_v3_codes(expires);
          CREATE TABLE IF NOT EXISTS tg_v3_attempts (
            telegram_id TEXT PRIMARY KEY, window_start REAL NOT NULL,
            failures INTEGER NOT NULL, blocked_until REAL NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS tg_v3_passes (
            telegram_id TEXT PRIMARY KEY, expires REAL,
            permanent INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS tg_v3_referrals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash TEXT NOT NULL UNIQUE,
            duration_seconds INTEGER,
            max_users INTEGER NOT NULL CHECK(max_users BETWEEN 1 AND 100000),
            used INTEGER NOT NULL DEFAULT 0,
            revoked INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, created_by TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS tg_v3_ref_claims (
            referral_id INTEGER NOT NULL, telegram_id TEXT NOT NULL,
            claimed_at REAL NOT NULL, resulting_expiry REAL,
            PRIMARY KEY(referral_id,telegram_id));
          CREATE TABLE IF NOT EXISTS tg_v3_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL,
            action TEXT NOT NULL, target TEXT NOT NULL, created_at REAL NOT NULL);
        ''')
        # Serialize the migration across all five processes before inspecting the schema.
        db.execute('BEGIN IMMEDIATE')
        # Existing deployments have telegram_id as PRIMARY KEY. Rebuild safely once.
        info=db.execute('PRAGMA table_info(tg_v3_links)').fetchall()
        if any(r['name']=='telegram_id' and r['pk'] for r in info):
            # Guard against interruption between rename and insert.
            db.execute('SAVEPOINT dual_link_upgrade')
            try:
                db.execute('ALTER TABLE tg_v3_links RENAME TO tg_v3_links_old')
                db.execute('''CREATE TABLE tg_v3_links (
                    telegram_id TEXT NOT NULL, account TEXT NOT NULL UNIQUE,
                    linked_at REAL NOT NULL)''')
                db.execute('''INSERT INTO tg_v3_links(telegram_id,account,linked_at)
                              SELECT telegram_id,account,linked_at FROM tg_v3_links_old''')
                db.execute('DROP TABLE tg_v3_links_old')
                db.execute('RELEASE SAVEPOINT dual_link_upgrade')
            except BaseException:
                db.execute('ROLLBACK TO SAVEPOINT dual_link_upgrade')
                db.execute('RELEASE SAVEPOINT dual_link_upgrade')
                raise
        db.execute('CREATE INDEX IF NOT EXISTS idx_tg_v3_links_uid ON tg_v3_links(telegram_id)')


def _hex_playfab_id(account):
    # Only 16-character hex PlayFab IDs are case-insensitive.
    # Preserve exact matching for other types of account identifiers.
    return bool(re.fullmatch(r'[0-9A-Fa-f]{16}', account))


def _linked_account(db, account):
    # A case variant must never choose a different Telegram owner's pass.
    sql='SELECT telegram_id FROM tg_v3_links WHERE account=?'
    rows=db.execute(sql+(' COLLATE NOCASE' if _hex_playfab_id(account) else ''),(account,)).fetchall()
    if len({r['telegram_id'] for r in rows})>1:
        raise ValueError('Конфликт привязок PlayFab ID. Обратитесь к администрации.')
    return rows[0] if rows else None


def _pass_state(row, now):
    if row is None:return 'pending',None
    if row['permanent']:return 'active',None
    if row['expires'] is None:return 'pending',None
    expiry=float(row['expires'])
    return ('active',expiry) if expiry>now else ('expired',expiry)


def _user_state(db, uid, now):
    row=db.execute('SELECT expires,permanent FROM tg_v3_passes WHERE telegram_id=?',(uid,)).fetchone()
    return _pass_state(row,now)


def status(store, account, now=None):
    if not store or not account:return 'unlinked',None
    account=_account(account)
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN')
        owner=_linked_account(db,account)
        if owner is None:return 'unlinked',None
        return _user_state(db,owner['telegram_id'],now)


def code_for_login(store, account, now=None):
    account=_account(account)
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        if _linked_account(db,account):
            return None
        previous=db.execute('SELECT code,expires FROM tg_v3_codes WHERE account=?',(account,)).fetchone()
        if previous and previous['expires']>now+30:return previous['code']
        for _ in range(30):
            code=''.join(secrets.choice(ALPHABET) for _ in range(5))
            # Re-using old codes of a different account is impossible through UNIQUE.
            try:
                db.execute('''INSERT INTO tg_v3_codes(account,code,expires,issued_at)
                              VALUES(?,?,?,?) ON CONFLICT(account) DO UPDATE SET
                              code=excluded.code,expires=excluded.expires,issued_at=excluded.issued_at''',
                           (account,code,now+CODE_TTL,now))
                return code
            except sqlite3.IntegrityError:pass
    raise RuntimeError('Не удалось создать код, повтори вход')


def link_by_code(store, telegram_id, raw_code, now=None):
    uid=_uid(telegram_id)
    code=str(raw_code or '').strip().upper()
    if not re.fullmatch(r'[A-Z2-9]{5}',code):
        raise ValueError('Отправь /link КОД — пять символов из игры')
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        attempt=db.execute('SELECT * FROM tg_v3_attempts WHERE telegram_id=?',(uid,)).fetchone()
        if attempt and float(attempt['blocked_until'])>now:
            raise ValueError('Слишком много попыток. Повтори позже.')
        failures=0 if attempt is None or now-float(attempt['window_start'])>=ATTEMPT_WINDOW else int(attempt['failures'])
        start=now if attempt is None or now-float(attempt['window_start'])>=ATTEMPT_WINDOW else float(attempt['window_start'])
        if failures>=MAX_ATTEMPTS:
            db.execute('INSERT INTO tg_v3_attempts VALUES (?,?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET blocked_until=excluded.blocked_until',
                       (uid,start,failures,now+LOCKOUT))
            db.commit()
            raise ValueError('Слишком много попыток. Повтори через 15 минут.')
        # Charge an attempt even for valid codes; reset counter on success.
        db.execute('''INSERT INTO tg_v3_attempts VALUES (?,?,?,0)
                      ON CONFLICT(telegram_id) DO UPDATE SET
                      window_start=excluded.window_start,failures=excluded.failures,blocked_until=0''',
                   (uid,start,failures+1))
        matched=db.execute('SELECT account FROM tg_v3_codes WHERE code=? AND expires>?',(code,now)).fetchone()
        if not matched:
            db.commit()
            raise ValueError('Код неверный или истёк. Перезайди в игру для нового кода.')
        account=matched['account']
        prior=db.execute('SELECT account FROM tg_v3_links WHERE telegram_id=?',(uid,)).fetchall()
        owner=_linked_account(db,account)
        if owner and owner['telegram_id']!=uid:
            db.commit()
            raise ValueError('Игровой аккаунт уже привязан к другому Telegram.')
        # The same PlayFab hex ID with different letter case is ONE game account.
        already_linked=owner is not None
        if len(prior)>=2 and not already_linked:
            db.commit()
            raise ValueError('На одну проходку можно привязать максимум 2 игровых аккаунта.')
        if not already_linked:
            db.execute('INSERT INTO tg_v3_links VALUES (?,?,?)',(uid,account,now))
        if hasattr(store,'_welcome_bonus'):
            store._welcome_bonus(db,account)
        db.execute('DELETE FROM tg_v3_codes WHERE account=?',(account,))
        db.execute('DELETE FROM tg_v3_attempts WHERE telegram_id=?',(uid,))
        db.execute('INSERT INTO tg_v3_audit(actor,action,target,created_at) VALUES(?,?,?,?)',(uid,'link',account,now))
        return account


def accounts_for(store, telegram_id):
    with store._session() as db:
        rows=db.execute('SELECT account FROM tg_v3_links WHERE telegram_id=? ORDER BY linked_at,account',
                        (_uid(telegram_id),)).fetchall()
        return [r['account'] for r in rows]


def account_for(store, telegram_id):
    with store._session() as db:
        row=db.execute('SELECT account FROM tg_v3_links WHERE telegram_id=? ORDER BY linked_at,account LIMIT 1',
                       (_uid(telegram_id),)).fetchone()
        return row['account'] if row else None


def unlink(store, telegram_id, actor, now=None):
    uid=_uid(telegram_id)
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT account FROM tg_v3_links WHERE telegram_id=? ORDER BY linked_at DESC LIMIT 1',(uid,)).fetchone()
        if not row:raise ValueError('У Telegram нет новой привязки')
        db.execute('DELETE FROM tg_v3_links WHERE telegram_id=? AND account=?',(uid,row['account']))
        db.execute('DELETE FROM tg_v3_codes WHERE account=?',(row['account'],))
        db.execute('INSERT INTO tg_v3_audit(actor,action,target,created_at) VALUES(?,?,?,?)',(str(actor),'unlink',row['account'],now))
        return row['account']


def _credit(db, uid, seconds, now):
    before=db.execute('SELECT expires,permanent FROM tg_v3_passes WHERE telegram_id=?',(uid,)).fetchone()
    if seconds is None or (before and before['permanent']):
        expiry=None;perm=1
    else:
        base=max(now,float(before['expires']) if before and before['expires'] is not None else 0)
        expiry=base+int(seconds);perm=0
    db.execute('''INSERT INTO tg_v3_passes(telegram_id,expires,permanent,updated_at)
                  VALUES(?,?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET
                  expires=excluded.expires,permanent=excluded.permanent,updated_at=excluded.updated_at''',
               (uid,expiry,perm,now))
    return expiry


def create_referral(store, period, max_users, creator, now=None):
    seconds=duration(period)
    if type(max_users) is not int or not 1<=max_users<=100000:
        raise ValueError('Число пользователей: 1–100000')
    now=time.time() if now is None else float(now)
    with store._session() as db:
        for _ in range(10):
            token=secrets.token_urlsafe(24)
            digest=hashlib.sha256(token.encode('ascii')).hexdigest()
            try:
                cur=db.execute('''INSERT INTO tg_v3_referrals(token_hash,duration_seconds,max_users,created_at,created_by)
                                  VALUES(?,?,?,?,?)''',(digest,seconds,max_users,now,str(creator)))
                return int(cur.lastrowid),token
            except sqlite3.IntegrityError:pass
    raise RuntimeError('Не удалось создать ссылку')


def redeem_referral(store, telegram_id, token, now=None):
    uid=_uid(telegram_id)
    token=str(token).strip()
    if not TOKEN_RE.fullmatch(token):raise ValueError('Некорректная реферальная ссылка')
    digest=hashlib.sha256(token.encode('ascii')).hexdigest()
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        ref=db.execute('SELECT * FROM tg_v3_referrals WHERE token_hash=?',(digest,)).fetchone()
        if not ref:raise ValueError('Ссылка не найдена')
        claimed=db.execute('SELECT resulting_expiry FROM tg_v3_ref_claims WHERE referral_id=? AND telegram_id=?',
                           (ref['id'],uid)).fetchone()
        if claimed:
            state,expiry=_user_state(db,uid,now)
            return {'new':False,'expires':expiry,'active':state=='active','state':state,'remaining':int(ref['max_users'])-int(ref['used'])}
        if ref['revoked']:raise ValueError('Ссылка отключена')
        if ref['used']>=ref['max_users']:raise ValueError('По этой ссылке закончились места')
        expiry=_credit(db,uid,ref['duration_seconds'],now)
        db.execute('INSERT INTO tg_v3_ref_claims VALUES(?,?,?,?)',(ref['id'],uid,now,expiry))
        db.execute('UPDATE tg_v3_referrals SET used=used+1 WHERE id=?',(ref['id'],))
        db.execute('INSERT INTO tg_v3_audit(actor,action,target,created_at) VALUES(?,?,?,?)',
                   (uid,'ref-redeem',str(ref['id']),now))
        return {'new':True,'expires':expiry,'active':True,'state':'active','remaining':int(ref['max_users'])-int(ref['used'])-1}


def list_referrals(store, limit=20):
    with store._session() as db:
        return [dict(row) for row in db.execute('''SELECT id,duration_seconds,max_users,used,revoked,created_at
                                      FROM tg_v3_referrals ORDER BY id DESC LIMIT ?''',(int(limit),))]


def revoke_referral(store, referral_id, actor):
    with store._session() as db:
        changed=db.execute('UPDATE tg_v3_referrals SET revoked=1 WHERE id=? AND revoked=0',(int(referral_id),))
        if not changed.rowcount:raise ValueError('Ссылка не найдена или уже отключена')
        db.execute('INSERT INTO tg_v3_audit(actor,action,target,created_at) VALUES(?,?,?,?)',
                   (str(actor),'ref-revoke',str(referral_id),time.time()))


def grant_account(store, account, period, actor, now=None):
    account=_account(account)
    seconds=duration(period)
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        row=_linked_account(db,account)
        if row is None:raise ValueError('Сначала игрок должен привязаться через /link КОД')
        expiry=_credit(db,row['telegram_id'],seconds,now)
        db.execute('INSERT INTO tg_v3_audit(actor,action,target,created_at) VALUES(?,?,?,?)',
                   (str(actor),'grant:'+str(period),account,now))
        return expiry


def revoke_account(store, account, actor, now=None):
    account=_account(account)
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN IMMEDIATE')
        row=_linked_account(db,account)
        if row is None:raise ValueError('Игровой аккаунт не привязан')
        db.execute('''INSERT INTO tg_v3_passes(telegram_id,expires,permanent,updated_at)
                      VALUES(?,?,0,?) ON CONFLICT(telegram_id) DO UPDATE SET
                      expires=excluded.expires,permanent=0,updated_at=excluded.updated_at''',
                   (row['telegram_id'],now,now))
        db.execute('INSERT INTO tg_v3_audit(actor,action,target,created_at) VALUES(?,?,?,?)',
                   (str(actor),'revoke',account,now))


def telegram_profile(store, telegram_id, now=None):
    uid=_uid(telegram_id)
    now=time.time() if now is None else float(now)
    with store._session() as db:
        db.execute('BEGIN')
        rows=db.execute('SELECT account FROM tg_v3_links WHERE telegram_id=? ORDER BY linked_at,account',(uid,)).fetchall()
        accounts=[row['account'] for row in rows]
        state,expiry=_user_state(db,uid,now)
        verified=[]
        conflicts=[]
        for account in accounts:
            try:
                if _linked_account(db,account)['telegram_id']==uid:verified.append(account)
            except ValueError:
                conflicts.append(account)
        return {'account':verified[0] if verified else None,'accounts':verified,'conflicts':conflicts,
                'active':state=='active','state':state,'expires':expiry,
                'permanent':state=='active' and expiry is None,
                'can_join':bool(verified) and state=='active'}
