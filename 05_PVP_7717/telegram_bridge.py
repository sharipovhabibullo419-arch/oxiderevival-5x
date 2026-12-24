"""Local cross-process Telegram command bridge. Only loopback filesystem SQLite, no exposed port."""
import asyncio, json, logging, os, socket, sqlite3, threading, time, re, uuid, fcntl
from pathlib import Path
from contextlib import closing, contextmanager
DB=Path(os.environ.get('REVOKED_BOT_BRIDGE_DB','/home/opc/SERVERREVOKE/telegram_bridge.sqlite3'))
MODES={'1x':'01_SURVIVAL_1X_7778','3x':'02_SURVIVAL_3X_CHEATS_7777','fun':'03_FUN_NO_CHEATS_7779','hvh':'04_FUN_CHEATS_7771','pvp':'05_PVP_7717'}
ALIASES={'7778':'1x','7777':'3x','7779':'fun','7771':'hvh','7717':'pvp'}
SAFE_COMMANDS={'online','kick','ban','unban','mute','unmute','item','give','coins','givecoins','heal','save'}
MOD_COMMANDS={'online','kick','ban','mute'}
_SCHEMA_LOCK=threading.Lock()
_SCHEMA_READY_FOR=None
# Lease-based ownership for claimed ('running') requests. A request is
# recovered only when its owner's lease has expired (owner process dead or
# hung), never merely because its 'updated' timestamp is old: the owning
# worker renews the lease from a dedicated thread for as long as it is
# executing/finishing the command, however long that takes.
_LEASE_TTL=30.0            # seconds a claim stays valid without renewal
_LEASE_RENEW_INTERVAL=10.0 # renewal thread period (TTL/3)
# Legacy running rows are assigned a one-time grace lease during migration;
# every recovery thereafter is based solely on lease_expires.
_LEGACY_STALE_SECONDS=120.0
_FINISH_ATTEMPTS=4         # 1 initial write + 3 retries (DB write only)

@contextmanager
def _exclusive_worker_lock():
    """Cross-process fence shared by every worker using this SQLite DB.

    The lock is held across the ownership check, game side-effect and finish.
    A paused/zombie worker therefore cannot be overtaken by lease recovery: a
    competing worker must acquire this OS lock before it can recover/claim.
    The kernel releases the lock on process death (including SIGKILL).
    This relies on the configured single-host Railway volume's flock semantics.
    """
    DB.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(str(DB)+'.worker.lock',os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        yield fd
    finally:
        try:fcntl.flock(fd,fcntl.LOCK_UN)
        finally:os.close(fd)

def _acquire_worker_lock():
    """Acquire the process fence in a DB thread and return its open fd."""
    DB.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(str(DB)+'.worker.lock',os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        return fd
    except BaseException:
        os.close(fd)
        raise

def _release_worker_lock(fd):
    """Release/close a lock fd; safe to call from a different thread."""
    try:fcntl.flock(fd,fcntl.LOCK_UN)
    finally:os.close(fd)
def connect():
    global _SCHEMA_READY_FOR
    DB.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(str(DB),timeout=10)
    c.execute('PRAGMA busy_timeout=10000')
    if _SCHEMA_READY_FOR!=str(DB):
        with _SCHEMA_LOCK:
            if _SCHEMA_READY_FOR!=str(DB):
                # Whole schema init/migration in one IMMEDIATE transaction:
                # either everything lands or nothing does (rollback on error).
                # Additive and idempotent: nullable columns only, existing
                # rows/columns untouched, safe to run on every startup.
                # Mixed old/new workers are NOT safe: old code ignores the
                # cross-process lock and may execute side effects concurrently.
                # Deployment must stop the old instance before starting this one.
                try:
                    c.execute('BEGIN IMMEDIATE')
                    c.execute('CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT NOT NULL, command TEXT NOT NULL, args TEXT NOT NULL, actor TEXT NOT NULL, state TEXT NOT NULL DEFAULT "pending", result TEXT, created REAL NOT NULL, updated REAL NOT NULL, worker_id TEXT, lease_expires REAL)')
                    c.execute('CREATE INDEX IF NOT EXISTS req_mode_state ON requests(mode,state,id)')
                    cols={row[1] for row in c.execute('PRAGMA table_info(requests)')}
                    for col,ddl in (('worker_id','ALTER TABLE requests ADD COLUMN worker_id TEXT'),('lease_expires','ALTER TABLE requests ADD COLUMN lease_expires REAL')):
                        if col not in cols:
                            try:c.execute(ddl)
                            except sqlite3.OperationalError as exc:
                                # A concurrent process may have added it first.
                                if 'duplicate column' not in str(exc).lower():raise
                    # Convert pre-lease running rows to a one-time grace lease.
                    # Subsequent recovery is based ONLY on lease_expires, never updated age.
                    c.execute("UPDATE requests SET lease_expires=updated+? WHERE state='running' AND worker_id IS NULL AND lease_expires IS NULL",(_LEGACY_STALE_SECONDS,))
                    c.execute('CREATE INDEX IF NOT EXISTS req_mode_state_lease ON requests(mode,state,lease_expires)')
                    c.execute('CREATE TABLE IF NOT EXISTS heartbeat (mode TEXT PRIMARY KEY, online INTEGER NOT NULL, max_players INTEGER NOT NULL, players TEXT NOT NULL, updated REAL NOT NULL)')
                    c.commit()
                except Exception:
                    c.rollback();raise
                _SCHEMA_READY_FOR=str(DB)
    return c
def _new_worker_id():
    """Unique owner id for one worker() invocation. A restarted process
    always gets a fresh id, so rows claimed by a dead predecessor can never
    be mistaken for (or finished by) the new worker."""
    try:host=socket.gethostname()
    except Exception:host='unknown'
    return f'{host}:{os.getpid()}:{uuid.uuid4().hex}'
def normalize(s):
    s=s.lower().strip();s=ALIASES.get(s,s)
    if s not in MODES:raise ValueError('Сервер: 1x, 3x, fun, hvh, pvp или all')
    return s
# Sync API below is for the separate bot process. From async code call via asyncio.to_thread().
def submit(mode,cmd,args,actor):
    mode=normalize(mode)
    cmd=cmd.lower().strip()
    if cmd not in SAFE_COMMANDS:raise ValueError('Команда недоступна через межсерверную панель')
    with closing(connect()) as c, c:
        cur=c.execute('INSERT INTO requests(mode,command,args,actor,created,updated) VALUES(?,?,?,?,?,?)',(mode,cmd,json.dumps(args,ensure_ascii=False),str(actor),time.time(),time.time()))
        return cur.lastrowid
def status(ids):
    if not ids:return []
    with closing(connect()) as c, c:
        return c.execute('SELECT id,mode,state,result FROM requests WHERE id IN ('+','.join('?'*len(ids))+')',ids).fetchall()
def overview():
    with closing(connect()) as c, c:
        rows={r[0]:r for r in c.execute('SELECT mode,online,max_players,players,updated FROM heartbeat')}
    result=[]
    for mode in MODES:
        row=rows.get(mode)
        if not row or time.time()-row[4]>25:result.append(f'{mode}: ⚫ нет связи')
        else:result.append(f'{mode}: 🟢 {row[1]}/{row[2]}')
    return '\n'.join(result)
def online_players(server):
    seen={id(p):p for p in server.sessions.values()}
    return [{'name':str(getattr(p,'name','?'))[:80],'account':str(getattr(p,'account',''))[:128]} for p in seen.values() if getattr(p,'spawned',False) and not getattr(p,'is_test_bot',False) and not getattr(p,'_private_gate',False)]
async def execute(server,cmd,args,actor):
    from telegram_admin import duration
    players=online_players(server)
    if cmd=='online':return f'Онлайн {len(players)}/{server.max_players}\n'+'\n'.join(f"{p['name']} ({p['account']})" for p in players[:50])
    if cmd in {'kick','ban','unban','mute','unmute'}:
        from moderation_v2 import clean_notice
        if not args:raise ValueError('Нужен PlayFab ID или ник игрока')
        account=str(args[0]);
        if not re.fullmatch(r'[A-Za-z0-9_.*:-]{1,128}',account):raise ValueError('Некорректный аккаунт')
        sessions={id(p):p for p in server.sessions.values()}
        matches=[p for p in sessions.values() if getattr(p,'spawned',False) and (str(getattr(p,'account',''))==account or (cmd=='kick' and str(getattr(p,'name','')).lower()==account.lower()))]
        if len(matches)>1:raise ValueError('Несколько совпадений: укажи PlayFab ID')
        target=matches[0] if matches else None
        if target:account=target.account
        if cmd=='kick':
            if not target:raise ValueError('Игрок не онлайн на этом сервере')
            server.punish(target,'kick',clean_notice(' '.join(args[1:]) or 'Нарушение правил'),by='Telegram',by_account='TG:'+actor)
        elif cmd in ('ban','mute'):
            if len(args)<2:raise ValueError('Формат: ban/mute ID 7d причина')
            expires=duration(args[1]);reason=clean_notice(' '.join(args[2:]) or 'Нарушение правил')
            if cmd=='ban':server.punish(target,'ban',reason,expires,by='Telegram',by_account='TG:'+actor,account=account)
            else:
                server.load_mutes()[account]={'reason':reason,'expires':expires,'by':'TG:'+actor}
                server.save_mutes();server.announce_punish('Telegram выдал мут '+account)
        elif cmd=='unban':
            record=server.load_bans().pop(account,None)
            if record is None:raise ValueError('Бан не найден')
            server.save_bans()
            asyncio.create_task(server.playfab_unban(account,record.get('pf',[]) if isinstance(record,dict) else []))
        elif cmd=='unmute':
            if server.load_mutes().pop(account,None) is None:raise ValueError('Мут не найден')
            server.save_mutes()
        return f'{cmd}: {account} — выполнено'
    # Existing game command parser: never trust a Telegram ID as a game admin.
    sessions={id(p):p for p in server.sessions.values()}
    admins=[p for p in sessions.values() if getattr(p,'spawned',False) and getattr(p,'is_admin',False) and callable(getattr(p,'handle_chat_command',None))]
    if not admins:raise ValueError('Для выдачи нужен игровой администратор онлайн на этом сервере')
    p=admins[0];old=(p.admin,p.tag,p.admin_say);replies=[]
    try:
        p.admin_say=lambda value:replies.append(str(value))
        p.handle_chat_command([cmd]+args)
    finally:p.admin,p.tag,p.admin_say=old
    return '\n'.join(replies) if replies else 'Команда передана игровому обработчику'
def _poll_and_claim(mode,players,max_players,worker_id=None):
    """SQLite poll executed in a worker thread. Owns its connection end-to-end.

    One BEGIN IMMEDIATE transaction does heartbeat + recovery + claim, so
    two concurrent workers can never claim (and thus execute) the same row:
    the second blocks on the write lock and then sees state='running'.

    Recovery: a 'running' row is marked error/'recovered...' WITHOUT
    re-executing it (the command may already have run) only when its owner's
    lease has expired -- i.e. the owner process is really gone, because a
    live owner renews its lease in a dedicated thread (see
    _lease_renewal_loop) for as long as it executes/finishes, however long
    that takes. 'updated' age alone never recovers a lease-owned row.
    Legacy running rows receive a one-time grace lease during migration.
    'pending' rows are never touched by recovery.

    Claims AT MOST ONE request per poll (LIMIT 1): the next request is
    claimed only after this worker has finished the current one, so a
    claimed-but-not-yet-executing row can never sit waiting while its
    lease ticks down behind a batch queue. Returns a list with the single
    claimed (id,command,args,actor,worker_id) tuple, or an empty list."""
    if not worker_id:worker_id=_new_worker_id()
    now=time.time();expires=now+_LEASE_TTL;tasks=[]
    with _exclusive_worker_lock():
      with closing(connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('INSERT INTO heartbeat(mode,online,max_players,players,updated) VALUES(?,?,?,?,?) ON CONFLICT(mode) DO UPDATE SET online=excluded.online,max_players=excluded.max_players,players=excluded.players,updated=excluded.updated',(mode,len(players),int(max_players),json.dumps(players,ensure_ascii=False),now))
        # Recovery is exclusively lease-expiry based. Pending rows are never touched.
        swept=c.execute("UPDATE requests SET state='error',result='recovered: stale running after restart',lease_expires=NULL,updated=? WHERE mode=? AND state='running' AND lease_expires IS NOT NULL AND lease_expires<?",(now,mode,now))
        if swept.rowcount:
            logging.getLogger('telegram.bridge').warning('bridge: recovered %s request(s) with expired lease for mode %s',swept.rowcount,mode)
        candidates=c.execute('SELECT id,command,args,actor FROM requests WHERE mode=? AND state="pending" ORDER BY id LIMIT 1',(mode,)).fetchall()
        for rid,cmd,args,actor in candidates:
            # Conditional claim: only a still-pending row becomes ours.
            claimed=c.execute('UPDATE requests SET state="running",worker_id=?,lease_expires=?,updated=? WHERE id=? AND state="pending"',(worker_id,expires,now,rid))
            if claimed.rowcount==1:tasks.append((rid,cmd,args,actor,worker_id))
    return tasks
def _finish_request(rid,state,result,worker_id):
    """Single-attempt conditional result write. Owns its connection.

    worker_id is REQUIRED -- there is no bypass: the UPDATE only lands if
    the row is still 'running' AND still owned by exactly this worker, so
    one worker can never finish another's request and a recovered row is
    never resurrected. A missing worker_id writes nothing. Returns True
    iff the row was updated."""
    if not worker_id:
        logging.getLogger('telegram.bridge').error('bridge: finish write refused for request %s: missing worker_id (ownership not proven)',rid)
        return False
    with closing(connect()) as c, c:
        cur=c.execute('UPDATE requests SET state=?,result=?,updated=?,lease_expires=NULL WHERE id=? AND state="running" AND worker_id=?',(state,result[:3000],time.time(),rid,worker_id))
        return cur.rowcount==1
def _release_lease(rid,worker_id):
    """Expire our own lease immediately (used after finish retries are
    exhausted) so the next poll's recovery sweep can safely terminalize
    the row instead of waiting for natural lease expiry. The row itself
    stays 'running' until that atomic sweep runs. Returns True if released."""
    if not worker_id:return False
    with closing(connect()) as c, c:
        cur=c.execute("UPDATE requests SET lease_expires=0,updated=? WHERE id=? AND state='running' AND worker_id=?",(time.time(),rid,worker_id))
        return cur.rowcount==1
def _finish_with_retry(rid,state,result,worker_id):
    """Write the already-computed result with retries. This only retries
    the DB write, never the command itself, so nothing executes twice.
    Each attempt opens/closes its own connection. A definitive rejection
    (row recovered or owned by someone else) is not retried. On persistent
    DB failure the lease is released so recovery can terminalize the row;
    the command is never re-executed by any of this."""
    log=logging.getLogger('telegram.bridge')
    if not worker_id:
        log.error('bridge: finish write refused for request %s: missing worker_id (ownership not proven)',rid);return False
    last=None
    for attempt in range(_FINISH_ATTEMPTS):
        try:
            # Every attempt re-checks running+owner inside _finish_request.
            if _finish_request(rid,state,result,worker_id):return True
            log.error('bridge: finish write for request %s worker %s rejected: no longer running/owned by this worker (recovered or finished elsewhere)',rid,worker_id)
            return False
        except Exception as exc:
            last=exc
            log.warning('bridge: finish write failed for request %s worker %s (attempt %d/%s): %s',rid,worker_id,attempt+1,_FINISH_ATTEMPTS,exc)
            if attempt<_FINISH_ATTEMPTS-1:time.sleep(0.2*(attempt+1))
    log.error('bridge: finish write failed for request %s worker %s after retries (%s); releasing lease for recovery',rid,worker_id,last)
    try:
        if _release_lease(rid,worker_id):
            log.warning('bridge: released lease of request %s worker %s; next poll will recover it as error',rid,worker_id)
    except Exception:
        log.exception('bridge: failed to release lease of request %s worker %s (natural lease expiry still applies)',rid,worker_id)
    return False
def _check_ownership(rid,worker_id):
    """Fencing check executed in a DB thread immediately before execute().

    Returns True only if the row is still 'running', still owned by exactly
    this worker, and its lease is still in the future. worker_id (unique per
    worker() invocation) is the fencing token: once recovery terminalizes a
    row it never returns to 'pending', so a paused/zombie worker that lost
    its lease can never pass this check nor overwrite the outcome -- and the
    recoverer never re-executes it. No separate generation column is needed
    because ownership can never silently come back to a previous worker."""
    if not worker_id:return False
    with closing(connect()) as c, c:
        row=c.execute('SELECT state,worker_id,lease_expires FROM requests WHERE id=?',(rid,)).fetchone()
    return bool(row and row[0]=='running' and row[1]==worker_id and row[2] is not None and row[2]>time.time())
def _renew_lease(rid,worker_id):
    """Push our claim's lease expiry forward by _LEASE_TTL. Conditional on
    still running+owned, so it can never resurrect a recovered/finished row.
    Runs only in the renewal thread; touches no game objects."""
    if not worker_id:return False
    with closing(connect()) as c, c:
        now=time.time()
        cur=c.execute("UPDATE requests SET lease_expires=?,updated=? WHERE id=? AND state='running' AND worker_id=? AND lease_expires>?",(now+_LEASE_TTL,now,rid,worker_id,now))
        if cur.rowcount==1:return True
        # Expiry alone is not ownership loss while the caller holds the OS
        # execution fence: no cooperating worker can recover/steal this row.
        row=c.execute("SELECT state,worker_id FROM requests WHERE id=?",(rid,)).fetchone()
        return bool(row and row[0]=='running' and row[1]==worker_id)
def _lease_renewal_loop(rid,worker_id,stop,lost):
    """Dedicated thread per claimed request. It keeps renewing while the
    owner executes/finishes -- even if the event loop is blocked for a long
    time by a synchronous game command, because a thread is not starved by
    the loop. If the process dies (SIGKILL) this thread dies with it and the
    lease expires, which is exactly what recovery keys on. A definitive
    loss (row no longer running+owned) sets `lost` so the worker can skip
    finishing; a transient DB error is logged and retried next tick."""
    log=logging.getLogger('telegram.bridge')
    while not stop.wait(float(_LEASE_RENEW_INTERVAL)):
        try:
            if not _renew_lease(rid,worker_id):
                if stop.is_set():return  # finish raced us to the terminal state; not a loss
                lost.set()
                log.warning('bridge: lease for request %s worker %s lost (row recovered/finished elsewhere); stopping renewal',rid,worker_id);return
        except Exception:
            log.exception('bridge: lease renewal failed for request %s worker %s (will retry)',rid,worker_id)
def _start_lease_renewal(rid,worker_id):
    stop=threading.Event();lost=threading.Event()
    thread=threading.Thread(target=_lease_renewal_loop,args=(rid,worker_id,stop,lost),daemon=True,name=f'tg-bridge-lease-{rid}')
    thread.start()
    return stop,thread,lost
async def _stop_lease_renewal(stop,thread,rid,worker_id=None):
    """Signal the renewal thread and join it off-loop, uninterruptibly.

    The join runs via _db_await (shielded), so repeated cancellation cannot
    abandon it. The join is unbounded intentionally: shutdown does not claim
    completion while the renewal thread or its SQLite connection is alive."""
    log=logging.getLogger('telegram.bridge')
    stop.set()
    try:await _db_await(lambda: asyncio.to_thread(thread.join))
    except asyncio.CancelledError:raise
    except Exception:
        log.exception('bridge: error joining lease renewal thread for request %s worker %s',rid,worker_id)
    if thread.is_alive():
        # Defensive assertion: unbounded join above must have completed.
        raise RuntimeError(f'lease renewal thread still alive for request {rid} worker {worker_id}')
def _fail_claimed_sync(claimed):
    """Mark claimed requests terminal after worker cancellation (run in
    thread). Each request is isolated in its own try/except: one DB error
    must not stop the remaining requests. Failures are logged per request."""
    log=logging.getLogger('telegram.bridge')
    for row in claimed:
        rid=row[0];owner=row[-1] if len(row)>4 else None
        if not owner:
            # No proven ownership -> must not finish (would need the bypass
            # we removed). The row's lease will expire and recovery will
            # terminalize it safely; log loudly instead of guessing.
            log.error('bridge: cannot mark claimed request %s as error after cancellation: owner worker_id missing (left to lease recovery)',rid);continue
        try:_finish_with_retry(rid,'error','cancelled: worker shutdown',owner)
        except Exception:
            log.exception('bridge: failed to mark claimed request %s worker %s as error after cancellation',rid,owner)
async def _db_await(make_fut,on_cancel=None):
    """Await a DB thread operation without abandoning it on cancellation.

    make_fut: zero-arg callable returning a fresh asyncio.to_thread()
    awaitable, wrapped in a Task once (coroutines cannot be awaited twice).
    The inner Task is shielded, so cancelling the awaiting task never
    cancels the DB thread. On cancellation we repeatedly uncancel
    (absorbing any number of repeated cancellations) and keep waiting
    until the thread finishes and its connection is closed, optionally
    run on_cancel(result), then re-raise CancelledError. Shutdown
    therefore never completes while a DB operation is still in flight."""
    log=logging.getLogger('telegram.bridge')
    inner=asyncio.ensure_future(make_fut())
    try:
        return await asyncio.shield(inner)
    except asyncio.CancelledError:
        task=asyncio.current_task()
        result=None;done=False
        while not done:
            if task is not None:
                while task.cancelling():
                    try:task.uncancel()
                    except Exception:break
            try:
                result=await asyncio.shield(inner);done=True
            except asyncio.CancelledError:
                continue
            except Exception:
                log.exception('bridge: DB thread failed during cancellation cleanup');break
        if done and on_cancel is not None:
            # Absorb repeated cancellations during cleanup too: retry the
            # cleanup coroutine until it actually completes (it is
            # idempotent/conditional), so claimed rows are never abandoned
            # half-cleaned. Errors are logged, never swallowed silently.
            while True:
                if task is not None:
                    while task.cancelling():
                        try:task.uncancel()
                        except Exception:break
                try:await on_cancel(result);break
                except asyncio.CancelledError:continue
                except Exception:
                    log.exception('bridge: cancellation cleanup failed');break
        raise
async def _fail_claimed(claimed):
    await _db_await(lambda: asyncio.to_thread(_fail_claimed_sync,claimed))
async def worker(server,mode):
    mode=normalize(mode)
    log=logging.getLogger('telegram.bridge')
    worker_id=_new_worker_id()
    log.info('bridge worker started mode=%s worker_id=%s',mode,worker_id)
    while True:
        claimed=False
        try:
            players=online_players(server)
            try:
                tasks=await _db_await(lambda: asyncio.to_thread(_poll_and_claim,mode,players,int(server.max_players),worker_id),on_cancel=_fail_claimed)
            except asyncio.CancelledError:raise
            claimed=bool(tasks)
            for rid,cmd,args,actor,owner in tasks:
                # The renewal thread owns only DB access (no game objects)
                # and keeps this claim's lease alive for the whole
                # execute+finish span, however long it takes. It is stopped
                # in finally, after the conditional finish has been attempted.
                stop,renewal,lost=_start_lease_renewal(rid,owner)
                lock_fd=None
                try:
                    # Acquire a cross-process execution fence BEFORE checking ownership.
                    # Poll/recovery also take this lock, closing the check/action TOCTOU.
                    lock_fd=await _db_await(lambda: asyncio.to_thread(_acquire_worker_lock),on_cancel=lambda fd: asyncio.to_thread(_release_worker_lock,fd))
                    # Fencing: prove running+owner+lease BEFORE any game
                    # action. On failure: no execute(), no game objects, no
                    # status write -- the row belongs to recovery now.
                    owned=await _db_await(lambda rid=rid,owner=owner: asyncio.to_thread(_check_ownership,rid,owner))
                    if not owned:
                        log.warning('bridge: ownership/lease lost before execute for request %s worker %s; skipping execution, status left to recovery',rid,owner)
                        continue
                    try:result=await execute(server,cmd,json.loads(args),actor);state='done'
                    except asyncio.CancelledError:
                        # Cancelled mid-execute: the command did not
                        # complete, so it must not end up 'done'. Absorb the
                        # cancellation, conditionally write 'error' while we
                        # still own the lease, then re-raise.
                        task=asyncio.current_task()
                        if task is not None:
                            while task.cancelling():
                                try:task.uncancel()
                                except Exception:break
                        try:await _db_await(lambda rid=rid,owner=owner: asyncio.to_thread(_finish_with_retry,rid,'error','cancelled: worker shutdown',owner))
                        except Exception:
                            log.exception('bridge: failed to write cancellation result for request %s worker %s',rid,owner)
                        raise
                    except Exception as exc:result=f'{type(exc).__name__}: {str(exc)[:250]}';state='error'
                    if lost.is_set():
                        # Renewal definitively lost ownership during execute
                        # (recovered/finished elsewhere): do not touch the
                        # row -- a conditional finish would be rejected
                        # anyway, and the other owner may already have it.
                        log.warning('bridge: lease lost during execute for request %s worker %s; skipping finish (status owned by recovery/other worker)',rid,owner)
                        continue
                    try:
                        await _db_await(lambda rid=rid,state=state,result=result,owner=owner: asyncio.to_thread(_finish_with_retry,rid,state,result,owner))
                    except asyncio.CancelledError:raise
                    except Exception:
                        log.exception('bridge: failed to write result for request %s worker %s',rid,owner)
                finally:
                    cleanup_cancelled=False
                    if lock_fd is not None:
                        try:await _db_await(lambda fd=lock_fd: asyncio.to_thread(_release_worker_lock,fd))
                        except asyncio.CancelledError:cleanup_cancelled=True
                    try:await _stop_lease_renewal(stop,renewal,rid,owner)
                    except asyncio.CancelledError:cleanup_cancelled=True
                    if cleanup_cancelled:raise asyncio.CancelledError
        except asyncio.CancelledError:raise
        except Exception:
            log.exception('bridge worker error')
        # Idle polls keep the original 2s cadence (heartbeat freshness);
        # a busy worker polls again immediately for the next single claim.
        if not claimed:await asyncio.sleep(2)
