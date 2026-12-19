"""Local cross-process Telegram command bridge. Only loopback filesystem SQLite, no exposed port."""
import asyncio, json, os, sqlite3, time, re
from pathlib import Path
DB=Path(os.environ.get('REVOKED_BOT_BRIDGE_DB') or
        (Path(__file__).resolve().parent.parent/'telegram_bridge.sqlite3'))
MODES={'1x':'01_SURVIVAL_1X_7778','3x':'02_SURVIVAL_3X_CHEATS_7777','fun':'03_FUN_NO_CHEATS_7779','hvh':'04_FUN_CHEATS_7771','pvp':'05_PVP_7717'}
ALIASES={'7778':'1x','7777':'3x','7779':'fun','7771':'hvh','7717':'pvp'}
SAFE_COMMANDS={'online','kick','ban','unban','mute','unmute','item','give','coins','givecoins','heal','save'}
MOD_COMMANDS={'online','kick','ban','mute'}
def connect():
    DB.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(str(DB),timeout=10)
    c.execute('PRAGMA busy_timeout=10000')
    c.execute('CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT NOT NULL, command TEXT NOT NULL, args TEXT NOT NULL, actor TEXT NOT NULL, state TEXT NOT NULL DEFAULT "pending", result TEXT, created REAL NOT NULL, updated REAL NOT NULL)')
    c.execute('CREATE INDEX IF NOT EXISTS req_mode_state ON requests(mode,state,id)')
    c.execute('CREATE TABLE IF NOT EXISTS heartbeat (mode TEXT PRIMARY KEY, online INTEGER NOT NULL, max_players INTEGER NOT NULL, players TEXT NOT NULL, updated REAL NOT NULL)')
    c.commit();return c
def normalize(s):
    s=s.lower().strip();s=ALIASES.get(s,s)
    if s not in MODES:raise ValueError('Сервер: 1x, 3x, fun, hvh, pvp или all')
    return s
def submit(mode,cmd,args,actor):
    mode=normalize(mode)
    cmd=cmd.lower().strip()
    if cmd not in SAFE_COMMANDS:raise ValueError('Команда недоступна через межсерверную панель')
    with connect() as c:
        cur=c.execute('INSERT INTO requests(mode,command,args,actor,created,updated) VALUES(?,?,?,?,?,?)',(mode,cmd,json.dumps(args,ensure_ascii=False),str(actor),time.time(),time.time()))
        return cur.lastrowid
def status(ids):
    if not ids:return []
    with connect() as c:
        return c.execute('SELECT id,mode,state,result FROM requests WHERE id IN ('+','.join('?'*len(ids))+')',ids).fetchall()
def overview():
    with connect() as c:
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
async def worker(server,mode):
    mode=normalize(mode)
    while True:
        try:
            players=online_players(server)
            with connect() as c:
                c.execute('INSERT INTO heartbeat(mode,online,max_players,players,updated) VALUES(?,?,?,?,?) ON CONFLICT(mode) DO UPDATE SET online=excluded.online,max_players=excluded.max_players,players=excluded.players,updated=excluded.updated',(mode,len(players),int(server.max_players),json.dumps(players,ensure_ascii=False),time.time()))
                tasks=c.execute('SELECT id,command,args,actor FROM requests WHERE mode=? AND state="pending" ORDER BY id LIMIT 12',(mode,)).fetchall()
                for rid,cmd,args,actor in tasks:c.execute('UPDATE requests SET state="running",updated=? WHERE id=?',(time.time(),rid))
            for rid,cmd,args,actor in tasks:
                try:result=await execute(server,cmd,json.loads(args),actor);state='done'
                except Exception as exc:result=f'{type(exc).__name__}: {str(exc)[:250]}';state='error'
                with connect() as c:c.execute('UPDATE requests SET state=?,result=?,updated=? WHERE id=?',(state,result[:3000],time.time(),rid))
        except asyncio.CancelledError:raise
        except Exception:
            import logging;logging.getLogger('telegram.bridge').exception('bridge worker error')
        await asyncio.sleep(2)
