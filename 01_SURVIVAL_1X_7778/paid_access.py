"""Unified game gate V3. Linked Telegram identity + bot referral entitlement required."""
from __future__ import annotations
import asyncio
import logging
import os
import sqlite3
import time
import tg_link_access as link

LOG=logging.getLogger('paid_access')
initialize=link.initialize
status=link.status
grant=link.grant_account
revoke=link.revoke_account


def denial(server, account):
    if os.environ.get('REVOKED_PAID_ACCESS','1')=='0':return None
    try:
        from config import ADMIN_ACCOUNTS
        if account in ADMIN_ACCOUNTS:return None
    except Exception:pass
    store=getattr(server,'tg_store',None)
    if store is None:
        return 'Telegram-база недоступна. Обратитесь к администрации.'
    try:
        state,_=status(store,account)
        if state=='unlinked':
            code=link.code_for_login(store,account)
            # /link may commit between the status read and the code request.
            if code is None:state,_=status(store,account)
            else:return ('Привяжите аккаунт к Telegram! Код: '+code+
                ' | Напишите боту /link '+code+
                ' | Код действует 5 минут. Если время уже оплачено, повторная покупка не нужна. ID: '+account)
        if state=='active':return None
        if state=='expired':return 'Срок проходки истёк. Проверьте /profile в боте.'
        return 'Telegram привязан, но время доступа не начислено. Проверьте /profile в боте.'
    except sqlite3.Error:
        LOG.exception('Access DB unavailable')
        return 'База проходок временно недоступна. Повторите вход; покупать новую проходку не нужно.'
    except ValueError:
        LOG.exception('Access identity conflict or invalid ID')
        return 'Не удалось проверить привязку аккаунта. Обратитесь к администрации.'


async def monitor(server):
    while True:
        await asyncio.sleep(5)
        if not getattr(server,'tg_store',None):continue
        seen=set()
        for session in tuple(server.sessions.values()):
            if id(session) in seen or not getattr(session,'authenticated',False) or not getattr(session,'account',''):
                continue
            seen.add(id(session))
            try:
                state,expiry=await asyncio.to_thread(status,server.tg_store,session.account)
                if state!='active':
                    if not session.writer.is_closing():
                        reason=await asyncio.to_thread(denial,server,session.account)
                        if reason is None:continue
                        if reason.startswith('База проходок временно'):continue
                        session.send_priority(session.rpc('Oxide.PlayerManager','TargetKick',reason))
                        asyncio.get_running_loop().call_later(0.5,session.writer.close)
                    continue
                if expiry is not None and 0<expiry-time.time()<=300 and getattr(session,'_pass_warned_expiry',None)!=expiry:
                    session._pass_warned_expiry=expiry
                    session.send_priority(session.rpc('Oxide.PlayerManager','RpcSay','SERVER','Время доступа заканчивается менее чем через 5 минут.'))
            except (sqlite3.Error,ValueError,RuntimeError):
                LOG.exception('Telegram V3 gate monitor error netId=%s',session.net_id)
