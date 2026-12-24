"""Offline-safe Telegram grants, purchase receipts and support inbox (SQLite).

Only the game process writes grants and game state. A unique source identifier
prevents a Telegram payment update from awarding the same product twice.
"""
from __future__ import annotations
import json
import secrets
from contextlib import contextmanager
import sqlite3
import time
from pathlib import Path


class TelegramStore:
    def __init__(self, path):
        self.path = str(path)
        db = self.connect()
        try:
            # Switching a new database to WAL may return SQLITE_BUSY immediately
            # even with busy_timeout. Several independent units can boot together.
            deadline=time.monotonic()+15.0
            while True:
                try:
                    if db.execute('PRAGMA journal_mode=WAL').fetchone()[0].lower() != 'wal':
                        raise RuntimeError('SQLite did not activate WAL mode')
                    break
                except sqlite3.OperationalError as exc:
                    if ('locked' not in str(exc).lower() and 'busy' not in str(exc).lower()) or time.monotonic()>=deadline:
                        raise
                    time.sleep(.05)
            db.executescript('''
                CREATE TABLE IF NOT EXISTS grants (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  account TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL,
                  amount INTEGER NOT NULL, source TEXT NOT NULL UNIQUE,
                  created REAL NOT NULL, applied REAL);
                CREATE INDEX IF NOT EXISTS idx_grants_account ON grants(account,applied);
                CREATE TABLE IF NOT EXISTS links (
                  telegram_id TEXT PRIMARY KEY, account TEXT NOT NULL UNIQUE, linked REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS codes (
                  code TEXT PRIMARY KEY, account TEXT NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS permanent_link_codes (
                  account TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS bot_wallets (
                  account TEXT PRIMARY KEY, balance INTEGER NOT NULL DEFAULT 0 CHECK(balance >= 0));
                CREATE TABLE IF NOT EXISTS bot_wallet_ledger (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL,
                  delta INTEGER NOT NULL, source TEXT NOT NULL UNIQUE,
                  note TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS free_welcome_cases (
                  account TEXT PRIMARY KEY, donate_key TEXT NOT NULL, claimed REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS case_credits (
                  account TEXT PRIMARY KEY, balance INTEGER NOT NULL DEFAULT 0 CHECK(balance >= 0));
                CREATE TABLE IF NOT EXISTS case_credit_ledger (
                  account TEXT NOT NULL, source TEXT NOT NULL, amount INTEGER NOT NULL,
                  created REAL NOT NULL, PRIMARY KEY(account,source));
                CREATE TABLE IF NOT EXISTS case_automation (
                  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                  interval_seconds INTEGER NOT NULL DEFAULT 0,
                  amount INTEGER NOT NULL DEFAULT 1,
                  last_run REAL NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS bot_donate_purchases (
                  account TEXT NOT NULL, donate_key TEXT NOT NULL, created REAL NOT NULL,
                  PRIMARY KEY(account,donate_key));
                CREATE TABLE IF NOT EXISTS invoices (
                  nonce TEXT PRIMARY KEY, telegram_id TEXT NOT NULL, account TEXT NOT NULL,
                  sku TEXT NOT NULL, stars INTEGER NOT NULL, created REAL NOT NULL,
                  charge_id TEXT UNIQUE, kind TEXT NOT NULL, value TEXT NOT NULL,
                  amount INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS tickets (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id TEXT NOT NULL,
                  message TEXT NOT NULL, created REAL NOT NULL, reply TEXT);
                CREATE TABLE IF NOT EXISTS tg_admin_audit (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id TEXT NOT NULL,
                  command TEXT NOT NULL, result TEXT NOT NULL, created REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS idx_tickets_telegram ON tickets(telegram_id, created);
                CREATE TABLE IF NOT EXISTS ticket_videos (
                  id TEXT PRIMARY KEY, telegram_id TEXT NOT NULL, filename TEXT NOT NULL,
                  mime TEXT NOT NULL, size INTEGER NOT NULL, created REAL NOT NULL,
                  ticket_id INTEGER);
                CREATE INDEX IF NOT EXISTS idx_video_telegram ON ticket_videos(telegram_id,created);
            ''')
            # Serialize support migrations across independent game processes.
            db.execute('BEGIN IMMEDIATE')
            # Safe migration of the support inbox for older SQLite databases.
            cols={row[1] for row in db.execute('PRAGMA table_info(tickets)')}
            for name,typ in [('category','TEXT'),('subject','TEXT'),('player','TEXT'),('player_id','TEXT'),('evidence','TEXT'),('video_id','TEXT')]:
                if name not in cols: db.execute(f'ALTER TABLE tickets ADD COLUMN {name} {typ}')
            db.commit()
        finally:
            db.close()
        # All public store methods require the current access schema, even before server boot.
        from tg_link_access import initialize
        initialize(self)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=6)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=6000')
        db.execute('PRAGMA synchronous=FULL')
        return db

    @contextmanager
    def _session(self):
        db=self.connect()
        try:
            with db:
                yield db
        finally:
            db.close()

    def code(self, account):
        raise ValueError('Старые постоянные коды отключены. Получи 5-символьный код при входе.')

    def _welcome_bonus(self, db, account):
        """Exactly one 20-coin reward per linked game account (including old links)."""
        db.execute('INSERT OR IGNORE INTO bot_wallets(account,balance) VALUES (?,0)',(account,))
        source='link_bonus:'+account
        added=db.execute('INSERT OR IGNORE INTO bot_wallet_ledger(account,delta,source,note,created) '
                         'VALUES (?,20,?, ?, ?)',(account,source,'Бонус первой привязки',time.time()))
        if added.rowcount:
            db.execute('UPDATE bot_wallets SET balance=balance+20 WHERE account=?',(account,))
        return bool(added.rowcount)

    def redeem_code(self, telegram_id, code):
        raise ValueError('Старые коды отключены. Используй /link КОД из сообщения кика.')

    def confirm_account_code(self, telegram_id, expected_account, code):
        raise ValueError('Старая команда /confirm отключена. Используй /link КОД.')

    def wallet(self, telegram_id):
        account=self.account_for(telegram_id)
        if not account:
            return {'account':None,'balance':0,'history':[]}
        with self._session() as db:
            self._welcome_bonus(db,account)
            balance=db.execute('SELECT balance FROM bot_wallets WHERE account=?',(account,)).fetchone()['balance']
            history=[dict(row) for row in db.execute('SELECT delta,note,created FROM bot_wallet_ledger '
                     'WHERE account=? ORDER BY id DESC LIMIT 30',(account,))]
            return {'account':account,'balance':balance,'history':history}

    def welcome_case_status(self, telegram_id):
        account=self.account_for(telegram_id)
        if not account:return {'linked':False,'opened':False}
        with self._session() as db:
            row=db.execute('SELECT donate_key FROM free_welcome_cases WHERE account=?',(account,)).fetchone()
            credits=db.execute('SELECT balance FROM case_credits WHERE account=?',(account,)).fetchone()
            return {'linked':True,'opened':bool(row),'reward':row['donate_key'] if row else None,
                    'credits':int(credits['balance']) if credits else 0}

    def case_balance(self, account):
        with self._session() as db:
            row=db.execute('SELECT balance FROM case_credits WHERE account=?',(str(account),)).fetchone()
            return int(row['balance']) if row else 0

    def grant_cases_all(self, accounts, amount, source):
        """Idempotent offline case distribution, safe across process crashes/retries."""
        if type(amount) is not int or not 1 <= amount <= 1000:
            raise ValueError('Количество кейсов: 1–1000')
        if not isinstance(source,str) or not (8 <= len(source) <= 160):
            raise ValueError('Некорректный идентификатор выдачи')
        account_ids={str(a).strip() for a in accounts if a and 1 <= len(str(a)) <= 128}
        with self._session() as db:
            account_ids.update(str(row[0]) for row in db.execute('SELECT account FROM links'))
            granted=0
            for account in sorted(account_ids):
                db.execute('INSERT OR IGNORE INTO case_credits(account,balance) VALUES (?,0)',(account,))
                added=db.execute('INSERT OR IGNORE INTO case_credit_ledger(account,source,amount,created) VALUES (?,?,?,?)',
                                 (account,source,amount,time.time()))
                if added.rowcount:
                    db.execute('UPDATE case_credits SET balance=balance+? WHERE account=?',(amount,account))
                    granted+=1
            return {'accounts':len(account_ids),'credited':granted,'amount':amount,'source':source}

    def case_automation_status(self):
        with self._session() as db:
            row=db.execute('SELECT interval_seconds,amount,last_run FROM case_automation WHERE singleton=1').fetchone()
        return dict(row) if row else {'interval_seconds':0,'amount':1,'last_run':0.0}

    def configure_case_automation(self, interval_hours, amount=1):
        if type(interval_hours) is not int or interval_hours not in (0,1,3,6,12,24,48,72,168):
            raise ValueError('Период: выкл/1/3/6/12/24/48/72/168 часов')
        if type(amount) is not int or not 1 <= amount <= 1000:
            raise ValueError('Количество: 1–1000')
        with self._session() as db:
            db.execute('INSERT INTO case_automation(singleton,interval_seconds,amount,last_run) VALUES (1,?,?,?) '
                       'ON CONFLICT(singleton) DO UPDATE SET interval_seconds=excluded.interval_seconds, '
                       'amount=excluded.amount,last_run=excluded.last_run',
                       (interval_hours*3600,amount,time.time()))
        return self.case_automation_status()

    def run_due_auto_cases(self, accounts, now=None):
        """Claim each due batch transactionally; never issue multiple grants for one interval."""
        now=time.time() if now is None else float(now)
        with self._session() as db:
            row=db.execute('SELECT interval_seconds,amount,last_run FROM case_automation WHERE singleton=1').fetchone()
            if not row or not row['interval_seconds'] or now-row['last_run']<row['interval_seconds']:
                return None
            source='auto:'+str(int(now // row['interval_seconds']))
            db.execute('UPDATE case_automation SET last_run=? WHERE singleton=1',(now,))
            account_ids={str(a).strip() for a in accounts if a and 1<=len(str(a))<=128}
            account_ids.update(str(x[0]) for x in db.execute('SELECT account FROM links'))
            granted=0
            for account in sorted(account_ids):
                db.execute('INSERT OR IGNORE INTO case_credits(account,balance) VALUES (?,0)',(account,))
                result=db.execute('INSERT OR IGNORE INTO case_credit_ledger(account,source,amount,created) VALUES (?,?,?,?)',
                                  (account,source,row['amount'],now))
                if result.rowcount:
                    db.execute('UPDATE case_credits SET balance=balance+? WHERE account=?',(row['amount'],account))
                    granted+=1
            return {'credited':granted,'accounts':len(account_ids),'amount':int(row['amount']),'source':source}

    def open_welcome_case(self, telegram_id, donate_key='quarry'):
        """One free guaranteed welcome gift per linked game account, transactionally."""
        account=self.account_for(telegram_id)
        if not account:raise ValueError('Сначала привяжи игровой аккаунт')
        with self._session() as db:
            claimed=db.execute('SELECT 1 FROM free_welcome_cases WHERE account=?',(account,)).fetchone()
            now=time.time()
            if claimed:
                spent=db.execute('UPDATE case_credits SET balance=balance-1 WHERE account=? AND balance>=1',(account,))
                if not spent.rowcount:raise ValueError('Нет доступных бесплатных кейсов')
                source='free_case:'+account+':'+secrets.token_hex(12)
            else:
                source='free_welcome_case:'+account
                db.execute('INSERT INTO free_welcome_cases VALUES (?,?,?)',(account,donate_key,now))
            db.execute('INSERT INTO grants(account,kind,value,amount,source,created) VALUES (?,?,?,?,?,?)',
                       (account,'donate',donate_key,1,source,now))
            return {'account':account,'key':donate_key,'source':source}

    def credit_wallet_admin(self, telegram_id, coins, source):
        """Owner-only caller; signed Telegram ID resolved separately, transactional and idempotent."""
        account = self.account_for(telegram_id)
        if not account:
            raise ValueError('Сначала пользователь должен привязать игровой аккаунт')
        if type(coins) is not int or not 1 <= coins <= 1000000:
            raise ValueError('Некорректное количество монет бота')
        if not str(source).startswith('owner:') or len(str(source)) > 160:
            raise ValueError('Некорректный ID операции')
        with self._session() as db:
            self._welcome_bonus(db, account)
            insert = db.execute('INSERT OR IGNORE INTO bot_wallet_ledger(account,delta,source,note,created) '
                                'VALUES (?,?,?,?,?)',
                                (account,coins,source,'Пополнение владельцем',time.time()))
            if insert.rowcount:
                db.execute('UPDATE bot_wallets SET balance=balance+? WHERE account=?',(coins,account))
            else:
                row=db.execute('SELECT account,delta FROM bot_wallet_ledger WHERE source=?',(source,)).fetchone()
                if row is None or row['account']!=account or row['delta']!=coins:
                    raise ValueError('ID операции уже использован')
            balance=db.execute('SELECT balance FROM bot_wallets WHERE account=?',(account,)).fetchone()['balance']
        return {'account':account,'balance':int(balance),'credited':bool(insert.rowcount)}

    def credit_wallet_payment(self, telegram_id, account, coins, source):
        """Verified Telegram successful_payment only; idempotent settlement."""
        if self.account_for(telegram_id)!=account:
            raise ValueError('Не совпадает Telegram и игровой аккаунт')
        if not 1<=int(coins)<=100000:
            raise ValueError('Неверное количество монет')
        with self._session() as db:
            self._welcome_bonus(db,account)
            added=db.execute('INSERT OR IGNORE INTO bot_wallet_ledger(account,delta,source,note,created) '
                             'VALUES (?,?,?,?,?)', (account,int(coins),source,'Пополнение через Telegram Stars',time.time()))
            if added.rowcount:
                db.execute('UPDATE bot_wallets SET balance=balance+? WHERE account=?',(int(coins),account))
            return bool(added.rowcount)

    def purchase_fixed_donate(self, telegram_id, donate_key, cost=100):
        """Atomic debit + deterministic single-use grant. No chance / no cash-out."""
        account=self.account_for(telegram_id)
        if not account:raise ValueError('Сначала привяжи игровой аккаунт')
        if not 1<=int(cost)<=100000 or not donate_key or len(donate_key)>64:
            raise ValueError('Некорректный донат')
        with self._session() as db:
            self._welcome_bonus(db,account)
            if db.execute('SELECT 1 FROM bot_donate_purchases WHERE account=? AND donate_key=?',
                          (account,donate_key)).fetchone():
                raise ValueError('Этот донат уже приобретён. Дубликаты не продаются.')
            spent=db.execute('UPDATE bot_wallets SET balance=balance-? WHERE account=? AND balance>=?',
                             (int(cost),account,int(cost)))
            if not spent.rowcount:raise ValueError('Недостаточно монет бота')
            now=time.time()
            db.execute('INSERT INTO bot_donate_purchases VALUES (?,?,?)',(account,donate_key,now))
            db.execute('INSERT INTO bot_wallet_ledger(account,delta,source,note,created) VALUES (?,?,?,?,?)',
                       (account,-int(cost),'fixed_donate:'+account+':'+donate_key,'Гарантированный донат '+donate_key,now))
            db.execute('INSERT INTO grants(account,kind,value,amount,source,created) VALUES (?,?,?,?,?,?)',
                       (account,'donate',donate_key,1,'bot_wallet:'+account+':'+donate_key,now))
            return {'account':account,'key':donate_key,'cost':int(cost)}

    def unlink_telegram(self, telegram_id):
        """Remove the current V3 Telegram link (owner-only caller)."""
        from tg_link_access import unlink
        return unlink(self, telegram_id, 'owner')

    def account_for(self, telegram_id):
        """Only the verified V3 /link KOD mapping is authoritative."""
        from tg_link_access import account_for
        return account_for(self, telegram_id)

    def grant(self, account, kind, value, amount, source):
        if not isinstance(account,str) or not (1 <= len(account) <= 128) or any(c.isspace() for c in account):
            raise ValueError('Нужен точный PlayFab ID/аккаунт (без пробелов).')
        if kind not in ('coins','item','donate'):
            raise ValueError('Недопустимый тип награды.')
        if amount < 1 or amount > 2_000_000_000 or (kind=='item' and amount > 10000):
            raise ValueError('Недопустимое количество.')
        with self._session() as db:
            cur=db.execute('INSERT OR IGNORE INTO grants(account,kind,value,amount,source,created) VALUES(?,?,?,?,?,?)',
                           (account,kind,value,amount,source,time.time()))
            row=db.execute('SELECT id,account,kind,value,amount FROM grants WHERE source=?',(source,)).fetchone()
            if (row['account'],row['kind'],row['value'],row['amount']) != (account,kind,value,amount):
                raise ValueError('ID операции уже использован для другого начисления')
            return int(row['id']), bool(cur.rowcount)

    def pending(self,account):
        with self._session() as db:
            return [dict(row) for row in db.execute('SELECT * FROM grants WHERE account=? AND applied IS NULL ORDER BY id', (account,))]

    def mark_applied(self,grant_id):
        with self._session() as db:
            db.execute('UPDATE grants SET applied=? WHERE id=? AND applied IS NULL', (time.time(),grant_id))

    def invoice(self, telegram_id, account, sku, stars, kind, value, amount):
        nonce = secrets.token_urlsafe(20)
        with self._session() as db:
            latest=db.execute('SELECT MAX(created) AS t, COUNT(*) AS n FROM invoices WHERE telegram_id=? AND created>?',
                              (str(telegram_id),time.time()-3600)).fetchone()
            if latest and (latest['n']>=20 or (latest['t'] and time.time()-latest['t']<3)):
                raise ValueError('Слишком много заказов. Подожди перед повтором.')
            db.execute('INSERT INTO invoices(nonce,telegram_id,account,sku,stars,created,kind,value,amount) VALUES (?,?,?,?,?,?,?,?,?)',
                       (nonce,str(telegram_id),account,sku,int(stars),time.time(),kind,value,int(amount)))
        return nonce

    def validate_invoice(self,telegram_id,payload,stars,currency):
        if currency!='XTR': return None
        with self._session() as db:
            row=db.execute('SELECT * FROM invoices WHERE nonce=?',(payload,)).fetchone()
            if not row or row['telegram_id']!=str(telegram_id) or row['stars']!=int(stars): return None
            if time.time()-row['created']>86400 or row['charge_id']: return None
            return dict(row)

    def paid_invoice(self, telegram_id, payload, charge_id, stars, currency):
        # Only called for Telegram's successful_payment update, never on buyer text.
        with self._session() as db:
            row=db.execute('SELECT * FROM invoices WHERE nonce=?',(payload,)).fetchone()
            if row is None: raise ValueError('Неизвестный заказ')
            if row['telegram_id'] != str(telegram_id) or currency != 'XTR' or int(stars) != row['stars']:
                raise ValueError('Неверная сумма/получатель платежа')
            if row['charge_id'] and row['charge_id'] != charge_id:
                raise ValueError('Заказ уже оплачен другим платежом')
            other=db.execute('SELECT nonce FROM invoices WHERE charge_id=?',(charge_id,)).fetchone()
            if other and other['nonce']!=payload: raise ValueError('Платёж уже использован')
            db.execute('UPDATE invoices SET charge_id=? WHERE nonce=? AND charge_id IS NULL',(charge_id,payload))
            return dict(row)

    def settle_payment(self, telegram_id, payload, charge_id, stars, currency):
        """Commit verified Telegram purchase AND its grant in one SQLite transaction."""
        if not charge_id or len(charge_id)>256:
            raise ValueError('Invalid charge id')
        with self._session() as db:
            row=db.execute('SELECT * FROM invoices WHERE nonce=?',(payload,)).fetchone()
            if row is None or row['telegram_id'] != str(telegram_id) or currency != 'XTR' or int(stars)!=row['stars']:
                raise ValueError('Payment recipient, order or amount mismatch')
            if row['charge_id'] and row['charge_id'] != charge_id:
                raise ValueError('Invoice already paid with another charge')
            used=db.execute('SELECT nonce FROM invoices WHERE charge_id=?',(charge_id,)).fetchone()
            if used and used['nonce']!=payload:
                raise ValueError('Charge already used for another invoice')
            db.execute('UPDATE invoices SET charge_id=? WHERE nonce=? AND charge_id IS NULL',(charge_id,payload))
            source='stars:'+charge_id
            if row['kind']=='bot_coins':
                account=row['account']
                self._welcome_bonus(db,account)
                cur=db.execute('INSERT OR IGNORE INTO bot_wallet_ledger(account,delta,source,note,created) '
                               'VALUES (?,?,?,?,?)',(account,row['amount'],source,'Пополнение за Stars',time.time()))
                if cur.rowcount:
                    db.execute('UPDATE bot_wallets SET balance=balance+? WHERE account=?',(row['amount'],account))
                return dict(row),None,bool(cur.rowcount)
            cur=db.execute('INSERT OR IGNORE INTO grants(account,kind,value,amount,source,created) VALUES(?,?,?,?,?,?)',
                           (row['account'],row['kind'],row['value'],row['amount'],source,time.time()))
            record=db.execute('SELECT id FROM grants WHERE source=?',(source,)).fetchone()
            return dict(row),int(record['id']),bool(cur.rowcount)

    def revoke_pending_donation(self,account,value):
        """Prevent a previously queued donation from reappearing after owner revokes it."""
        with self._session() as db:
            if value=='*':
                db.execute("UPDATE grants SET applied=? WHERE account=? AND kind='donate' AND applied IS NULL",
                           (time.time(),account))
            else:
                db.execute("UPDATE grants SET applied=? WHERE account=? AND kind='donate' AND value=? AND applied IS NULL",
                           (time.time(),account,value))

    def new_ticket(self,telegram_id,message):
        with self._session() as db:
            recent=db.execute('SELECT MAX(created) AS t, COUNT(*) AS n FROM tickets WHERE telegram_id=? AND created>?',
                              (str(telegram_id),time.time()-3600)).fetchone()
            if recent and (recent['n']>=5 or (recent['t'] and time.time()-recent['t']<30)):
                raise ValueError('Подожди перед повторной заявкой.')
            cur=db.execute('INSERT INTO tickets(telegram_id,message,created) VALUES (?,?,?)',
                           (str(telegram_id),message[:3500],time.time()))
            return cur.lastrowid

    def tickets(self):
        with self._session() as db:
            return [dict(row) for row in db.execute('SELECT * FROM tickets WHERE reply IS NULL ORDER BY id DESC LIMIT 20')]

    def video_upload_allowed(self, telegram_id):
        with self._session() as db:
            now=time.time()
            hourly=db.execute('SELECT COUNT(*) FROM ticket_videos WHERE telegram_id=? AND created>?',
                              (str(telegram_id),now-3600)).fetchone()[0]
            unused=db.execute('SELECT COUNT(*) FROM ticket_videos WHERE telegram_id=? AND ticket_id IS NULL',
                              (str(telegram_id),)).fetchone()[0]
            if hourly>=6 or unused>=3:raise ValueError('Лимит загрузок видео. Подожди или отправь обращение.')

    def save_video(self, telegram_id, upload_id, filename, mime, size):
        with self._session() as db:
            db.execute('INSERT INTO ticket_videos (id,telegram_id,filename,mime,size,created) VALUES (?,?,?,?,?,?)',
                       (upload_id,str(telegram_id),filename,mime,int(size),time.time()))

    def expire_unused_videos(self, max_age=3600):
        with self._session() as db:
            rows=db.execute('SELECT filename FROM ticket_videos WHERE ticket_id IS NULL AND created<?',
                            (time.time()-max_age,)).fetchall()
            db.execute('DELETE FROM ticket_videos WHERE ticket_id IS NULL AND created<?',
                       (time.time()-max_age,))
        return [row['filename'] for row in rows]

    def video_for_ticket(self, ticket_id, telegram_id, admin=False):
        with self._session() as db:
            row=db.execute("""SELECT v.filename,v.mime,v.size,t.telegram_id
                 FROM ticket_videos v JOIN tickets t ON t.id=v.ticket_id
                 WHERE t.id=?""",(ticket_id,)).fetchone()
            if row is None:return None
            if not admin and row['telegram_id']!=str(telegram_id):return None
            return dict(row)

    def new_detailed_ticket(self, telegram_id, category, subject, message, player='', evidence='',
                            player_id='', video_id=''):
        """One transaction binds the private video to its owner and ticket."""
        content=f'[{category}] {subject}\n' + (f'Name: {player}\n' if player else '') + \
                (f'ID: {player_id}\n' if player_id else '') + \
                (f'Доказательство: {evidence}\n' if evidence else '') + message
        if video_id:content+='\nВидео приложено к обращению.'
        with self._session() as db:
            recent=db.execute('SELECT MAX(created) t, COUNT(*) n FROM tickets WHERE telegram_id=? AND created>?',
                              (str(telegram_id),time.time()-3600)).fetchone()
            if recent and (recent['n']>=5 or (recent['t'] and time.time()-recent['t']<30)):
                raise ValueError('Подожди перед повторной заявкой.')
            if video_id:
                video=db.execute('SELECT telegram_id,ticket_id,created FROM ticket_videos WHERE id=?',
                                 (video_id,)).fetchone()
                if not video or video['telegram_id']!=str(telegram_id) or video['ticket_id'] is not None or time.time()-video['created']>3600:
                    raise ValueError('Видео не найдено или срок его прикрепления истёк')
            cur=db.execute("""INSERT INTO tickets (telegram_id,message,created,category,subject,player,player_id,evidence,video_id)
                              VALUES (?,?,?,?,?,?,?,?,?)""",
                           (str(telegram_id),content[:3500],time.time(),category,subject,player,player_id,evidence,video_id or None))
            if video_id:
                db.execute('UPDATE ticket_videos SET ticket_id=? WHERE id=? AND ticket_id IS NULL',
                           (cur.lastrowid,video_id))
            return int(cur.lastrowid)

    def tickets_for(self, telegram_id):
        with self._session() as db:
            return [dict(row) for row in db.execute('''SELECT id,category,subject,message,player,player_id,evidence,video_id,created,reply
                  FROM tickets WHERE telegram_id=? ORDER BY id DESC LIMIT 50''',(str(telegram_id),))]

    def orders_for(self, telegram_id):
        with self._session() as db:
            return [dict(row) for row in db.execute('''SELECT sku,stars,created,charge_id,kind,value,amount
                  FROM invoices WHERE telegram_id=? ORDER BY created DESC LIMIT 40''',(str(telegram_id),))]

    def latest_paid_orders(self, limit=20):
        with self._session() as db:
            return [dict(row) for row in db.execute('''SELECT telegram_id,account,sku,stars,created,charge_id
                  FROM invoices WHERE charge_id IS NOT NULL ORDER BY created DESC LIMIT ?''',(int(limit),))]

    def audit(self, telegram_id, command, result):
        with self._session() as db:
            db.execute('INSERT INTO tg_admin_audit(telegram_id,command,result,created) VALUES(?,?,?,?)',
                       (str(telegram_id),str(command)[:600],str(result)[:800],time.time()))

    def audit_history(self, limit=30):
        with self._session() as db:
            return [dict(row) for row in db.execute('SELECT * FROM tg_admin_audit ORDER BY id DESC LIMIT ?',
                                                     (int(limit),))]

    def reply_ticket(self, ticket_id, reply):
        with self._session() as db:
            row=db.execute('SELECT telegram_id,reply FROM tickets WHERE id=?',(ticket_id,)).fetchone()
            if not row: raise ValueError('Заявка не найдена')
            if row['reply'] is not None: raise ValueError('На заявку уже ответили')
            db.execute('UPDATE tickets SET reply=? WHERE id=?',(reply,ticket_id))
            return row['telegram_id']


def sync_offline_coins(server, account):
    """Immediately persist coins into players.json when the player is NOT connected.

    No active or connecting session may exist: otherwise its later autosave could
    overwrite the offline credit. All grants stay in SQLite until durable ack.
    """
    if any(s.account==account for s in server.sessions.values()):
        return 0
    db=getattr(server,'tg_store',None)
    store=getattr(server,'store',None)
    if db is None or store is None or not hasattr(store,'_flush'):
        return 0
    pending=[g for g in db.pending(account) if g['kind']=='coins']
    if not pending:
        return 0
    key=store.key(account)
    rec=store.data.get(key)
    if rec is None:
        rec=dict(store.data.get(account) or {})
        store.data[key]=rec
    seen=rec.setdefault('tg_applied_grants',[])
    count=0
    for grant in pending:
        gid=grant['id']
        if gid not in seen:
            rec['coins']=min(2_000_000_000,max(0,int(rec.get('coins',0)))+int(grant['amount']))
            seen.append(gid)
            store._dirty.add(key)
            store._flush()  # atomic JSON replace, marker and coins in the same snapshot
            count+=1
        db.mark_applied(gid)
    return count


def apply_pending(server,player):
    """Apply all claims on GAME event loop, persist player snapshot BEFORE ack.

    Applied grant IDs are saved in players.json. If server exits before SQLite
    acknowledgment, next login sees the applied ID and does not grant twice.
    Items that do not fit stay pending (not dropped to public game world).
    """
    store = getattr(server,'tg_store',None)
    if store is None or not getattr(player,'initialized',False) or not getattr(player,'account',None):
        return []
    from config import Item
    applied=[]
    for grant in store.pending(player.account):
        gid=grant['id']
        key=server.store.key(player.account)
        rec=server.store.data.setdefault(key,{})
        seen=rec.setdefault('tg_applied_grants',[])
        if gid in seen:
            store.mark_applied(gid)
            continue
        kind,value,amount=grant['kind'],grant['value'],grant['amount']
        if kind=='coins':
            player.coins=min(2_000_000_000,int(player.coins)+int(amount))
        elif kind=='item':
            canon=server.canonical_item(value)
            if not canon:
                continue
            item=Item(canon,amount=int(amount))
            # can_fit() intentionally permits partial world pickup; purchases must be ALL OR NOTHING.
            stack=max(1,int(server.items.get(canon,{}).get('stack',1) or 1))
            capacity=sum(stack-held.amount for held in (player.slots.get(i) for i in range(30))
                         if held and held.name==canon and held.skin==item.skin and held.amount<stack)
            capacity+=sum(stack for i in range(30) if i not in player.slots)
            if capacity < item.amount:
                continue  # persists until player frees enough slots
            if player.give_item(item):
                continue  # do not acknowledge incomplete delivery
        elif kind=='donate':
            server.set_donor(player.account,value,True)
        else:
            continue
        seen.append(gid)
        server.store._dirty.add(key)
        if not server.store.save(player,flush=False):
            # Undo marker; claim remains pending if no valid player snapshot.
            seen.pop()
            continue
        # Critical: persist snapshot & dedup ID before marking SQL applied.
        server.store._flush()
        store.mark_applied(gid)
        if kind=='coins':
            player.send(player.rpc('Oxide.PlayerPurchases','TargetUpdateBalance',player.coins))
        applied.append(gid)
    return applied
