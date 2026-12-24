"""Cross-island staff and moderation stored separately from paid pass SQLite.

SQLite WAL and short transactions make saves from five independent processes
safe. No sqlite changes are made to telegram_grants.sqlite3.
"""
from __future__ import annotations
from contextlib import contextmanager
import json
import os
import re
import sqlite3
import time
from pathlib import Path

DB=Path(os.environ.get('REVOKED_STAFF_DB', str(Path(__file__).resolve().parent.parent / 'network_staff.sqlite3')))
ROLES={'admin','moderator','media','none'}
_ROLE_CACHE={}
_LIST_CACHE={'at':0.0,'data':{}}
_INITIALIZED_DB=None


@contextmanager
def connect():
    global _INITIALIZED_DB
    DB.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(str(DB),timeout=3)
    try:
        c.execute('PRAGMA busy_timeout=3000')
        if _INITIALIZED_DB != str(DB):
            c.execute('PRAGMA journal_mode=WAL')
            c.execute('CREATE TABLE IF NOT EXISTS moderation (kind TEXT NOT NULL, account TEXT NOT NULL, entry TEXT NOT NULL, PRIMARY KEY(kind,account))')
            c.execute('CREATE TABLE IF NOT EXISTS staff (account TEXT PRIMARY KEY, role TEXT NOT NULL, changed REAL NOT NULL, actor TEXT)')
            c.commit()
            _INITIALIZED_DB=str(DB)
        yield c
        c.commit()
    finally:
        c.close()


def load_kind(kind):
    if kind not in ('ban','mute'):raise ValueError('Invalid moderation kind')
    with connect() as c:
        rows=c.execute('SELECT account,entry FROM moderation WHERE kind=?',(kind,)).fetchall()
    return {a:json.loads(v) for a,v in rows}


def save_delta(kind,before,after):
    if kind not in ('ban','mute'):raise ValueError('Invalid moderation kind')
    changed={k:v for k,v in after.items() if k not in before or before[k]!=v}
    deleted=set(before)-set(after)
    if not changed and not deleted:return
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        for account,entry in changed.items():
            c.execute('INSERT INTO moderation(kind,account,entry) VALUES(?,?,?) ON CONFLICT(kind,account) DO UPDATE SET entry=excluded.entry',
                      (kind,str(account),json.dumps(entry,ensure_ascii=False)))
        for account in deleted:
            # Do not delete a newer moderation record written by another server.
            row=c.execute('SELECT entry FROM moderation WHERE kind=? AND account=?',(kind,str(account))).fetchone()
            if row is not None and json.loads(row[0])==before[account]:
                c.execute('DELETE FROM moderation WHERE kind=? AND account=?',(kind,str(account)))
        c.commit()


def get_role(account):
    if not account:return None
    account=str(account)
    cached=_ROLE_CACHE.get(account)
    now=time.monotonic()
    if cached and now-cached[0] < 1.2:
        return cached[1]
    with connect() as c:
        row=c.execute('SELECT role FROM staff WHERE account=?',(account,)).fetchone()
    role=row[0] if row else None
    _ROLE_CACHE[account]=(now,role)
    if len(_ROLE_CACHE)>4096:
        _ROLE_CACHE.clear()
    return role


def set_role(account,role,actor):
    account=str(account).strip()
    role=str(role).lower().strip()
    if role not in ROLES or not re.fullmatch(r'[A-Za-z0-9_.*:-]{3,128}',account):
        raise ValueError('Bad account or role')
    with connect() as c:
        c.execute('INSERT INTO staff(account,role,changed,actor) VALUES(?,?,?,?) ON CONFLICT(account) DO UPDATE SET role=excluded.role,changed=excluded.changed,actor=excluded.actor',
                  (account,role,time.time(),str(actor)))
        c.commit()
    _ROLE_CACHE.pop(account,None)
    _LIST_CACHE['at']=0.0


def list_roles():
    now=time.monotonic()
    if now-_LIST_CACHE['at']<1.2:
        return _LIST_CACHE['data']
    with connect() as c:
        data={a:r for a,r in c.execute("SELECT account,role FROM staff WHERE role!='none'")}
    _LIST_CACHE['at']=now
    _LIST_CACHE['data']=data
    return data



def staff_list():
    with connect() as c:
        rows=c.execute("SELECT account,role FROM staff WHERE role!='none' ORDER BY role,account").fetchall()
        counts=dict(c.execute('SELECT kind,COUNT(*) FROM moderation GROUP BY kind').fetchall())
    return rows,counts


def import_legacy(root):
    """Idempotent migration, never overwrite existing central entries."""
    root=Path(root)
    dirs=[p for p in root.iterdir() if p.is_dir() and p.name[:2].isdigit()]
    counts={'ban':0,'mute':0}
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        for kind in ('ban','mute'):
            for folder in dirs:
                path=folder/('bans.json' if kind=='ban' else 'mutes.json')
                if not path.exists():continue
                try:data=json.loads(path.read_text('utf8'))
                except (OSError,ValueError):continue
                if not isinstance(data,dict):continue
                for account,entry in data.items():
                    cur=c.execute('INSERT OR IGNORE INTO moderation(kind,account,entry) VALUES(?,?,?)',
                                  (kind,str(account),json.dumps(entry,ensure_ascii=False)))
                    counts[kind]+=cur.rowcount
        for folder in dirs:
            path=folder/'roles.json'
            if not path.exists():continue
            try:roles=json.loads(path.read_text('utf8'))
            except (OSError,ValueError):continue
            if not isinstance(roles,dict):continue
            for account,role in roles.items():
                if str(role).lower() not in ('admin','moderator','media'):
                    continue
                c.execute('INSERT OR IGNORE INTO staff(account,role,changed,actor) VALUES(?,?,?,?)',
                          (str(account),str(role).lower(),time.time(),'migrated-local-roles'))
        c.commit()
    return counts
