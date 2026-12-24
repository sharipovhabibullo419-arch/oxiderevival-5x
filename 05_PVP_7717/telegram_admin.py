"""Unified Telegram Bot API polling, owner controls and safe shop configuration.

Run ONLY from game server's serve() task. Do not start the legacy bot.py polling
against the same token: Telegram getUpdates has a single consumer.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import secrets
import shlex
import time
import urllib.parse
import urllib.request
from pathlib import Path

LOG = logging.getLogger('telegram.admin')
HERE = Path(__file__).resolve().parent
ROLE_FILE = HERE / 'telegram_roles.json'
SHOP_PATH = HERE / 'tg_shop.json'
SHOP_SETTINGS_PATH = HERE / 'tg_shop_settings.json'
SAFE_RESOURCE_ITEMS = ('wood', 'stone', 'metal.ore', 'sulfur.ore', 'scrap', 'cloth', 'lowgradefuel')
MOD_COMMANDS = {'ban','kick','mute'}
OWNER_COMMANDS = {'ban','unban','banlist','kick','mute','unmute','list','item','give','coins',
                  'givecoins','donate','event','save','heal','kill','tp','tphere','spawn','day',
                  'night','time','god','skins','kitpvp','repair','ammo','crates','animal',
                  'zone','zones','pos','map','tpspawn','healall','bringall','moderator','privilege'}
SHOP_KIND = {'coins','item','donate'}


def roles_load():
    try:
        data=json.loads(ROLE_FILE.read_text('utf-8'))
        return {str(k):str(v) for k,v in data.items() if v=='moderator'}
    except (OSError,ValueError,TypeError):return {}


def roles_save(roles):
    tmp=ROLE_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(roles,ensure_ascii=False,indent=2),encoding='utf-8')
    tmp.replace(ROLE_FILE)


def api(token,method,params):
    fields={k:json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list,bool)) else v
            for k,v in params.items()}
    data=urllib.parse.urlencode(fields).encode()
    req=urllib.request.Request('https://api.telegram.org/bot'+token+'/'+method,data=data)
    with urllib.request.urlopen(req,timeout=38) as response:
        payload=json.load(response)
    if not payload.get('ok'):
        raise RuntimeError(payload.get('description','Telegram API error'))
    return payload.get('result')


def duration(value):
    """Absolute expiration timestamp (None for permanent); validated CLI input."""
    raw=str(value).lower().strip()
    if raw in {'forever','perm','permanent','навсегда','0'}:
        return None
    found=re.fullmatch(r'(\d{1,4})([smhdw])',raw)
    if not found:raise ValueError('Срок: 30m, 2h, 7d, 1w либо perm')
    seconds=int(found[1])*{'s':1,'m':60,'h':3600,'d':86400,'w':604800}[found[2]]
    if seconds<60 or seconds>365*86400:
        raise ValueError('Срок: от минуты до года')
    return time.time()+seconds


def _json_read(path, default):
    try:
        data=json.loads(Path(path).read_text(encoding='utf-8'))
        return data if isinstance(data,dict) else default
    except (OSError,ValueError,TypeError):
        return default


def _json_write(path, data):
    path=Path(path)
    tmp=path.with_name('.'+path.name+'.'+secrets.token_hex(4)+'.tmp')
    try:
        with tmp.open('x',encoding='utf-8') as handle:
            os.fchmod(handle.fileno(),0o600)
            json.dump(data,handle,ensure_ascii=False,indent=2)
            handle.flush();os.fsync(handle.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def catalogue():
    # Never silently copy the sample into an existing real shop file.
    source=SHOP_PATH if Path(SHOP_PATH).is_file() else HERE/'tg_shop.example.json'
    return _json_read(source,{})


def shop_enabled():
    settings=_json_read(SHOP_SETTINGS_PATH,{})
    if 'enabled' in settings:return settings['enabled'] is True
    return os.environ.get('TG_SHOP_ENABLED','true').strip().lower() not in {'0','false','off','no'}


def set_shop_enabled(enabled):
    if type(enabled) is not bool:raise ValueError('enabled должен быть true/false')
    obj=_json_read(SHOP_SETTINGS_PATH,{})
    obj['enabled']=enabled
    _json_write(SHOP_SETTINGS_PATH,obj)
    return enabled


def save_shop_product(sku,product):
    if not isinstance(sku,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{2,40}',sku):
        raise ValueError('Неверный SKU')
    if not isinstance(product,dict):raise ValueError('Неверный товар')
    title=product.get('title');description=product.get('description','')
    kind=product.get('kind');value=product.get('value');amount=product.get('amount',1)
    stars=product.get('stars',0)
    if not isinstance(title,str) or not 2<=len(title.strip())<=90:raise ValueError('Название 2–90 символов')
    if not isinstance(description,str) or len(description)>500:raise ValueError('Описание слишком длинное')
    if kind not in SHOP_KIND:raise ValueError('Неизвестный тип товара')
    if not isinstance(value,str) or not re.fullmatch(r'[a-zA-Z0-9._*-]{1,80}',value):
        raise ValueError('Неверный код товара')
    if type(amount) is not int or not 1<=amount<=1000000:raise ValueError('Неверное количество')
    if type(stars) is not int or not 0<=stars<=100000:raise ValueError('Неверная цена')
    if kind=='donate' and amount!=1:raise ValueError('Донат выдаётся по одной привилегии')
    if kind=='coins' and value!='coins':raise ValueError('Неверный код монет')
    obj={'title':title.strip(),'description':description,'kind':kind,'value':value,'amount':amount,'stars':stars}
    items=catalogue();items[sku]=obj
    _json_write(SHOP_PATH,items)
    return obj


def remove_shop_product(sku):
    products=catalogue()
    if sku not in products:raise ValueError('SKU не найден')
    products.pop(sku)
    _json_write(SHOP_PATH,products)


def menu_for(role):
    rows = [
        [{'text':'🔗 /link КОД из игры','callback_data':'self:link'},
         {'text':'👤 Аккаунт / время','callback_data':'self:pass'}],
        [{'text':'🖥 Серверы','callback_data':'self:servers'},
         {'text':'💰 Монеты','callback_data':'self:wallet'}],
        [{'text':'🛒 Магазин','callback_data':'self:shop'}],
    ]
    if role=='owner':
        rows.extend([
            [{'text':'🎟 Реферал 7 дней','callback_data':'owner:ref:7d'},
             {'text':'🎟 Реферал 30 дней','callback_data':'owner:ref:30d'}],
            [{'text':'♾ Вечный реферал','callback_data':'owner:ref:perm'},
             {'text':'👥 Онлайн','callback_data':'owner:online'}],
            [{'text':'💎 Выдать монеты','callback_data':'owner:coin'},
             {'text':'📋 Команды','callback_data':'owner:help'}],
        ])
    return {'inline_keyboard':rows}


async def telegram_loop(server):
    """One polling consumer; owner actions are verified from Telegram sender ID."""
    token=(os.environ.get('TG_BOT_TOKEN') or os.environ.get('TELEGRAM_BOT_TOKEN') or '').strip()
    owner=os.environ.get('TG_OWNER_ID','').strip()
    group_id=int(os.environ.get('TG_ACCESS_GROUP_ID','-1004376057448'))
    import tg_group_access as group_access
    if not token or not owner.isdecimal():
        LOG.warning('Telegram bot disabled: set TG_BOT_TOKEN and TG_OWNER_ID')
        return
    from tg_moderators import ModeratorRegistry
    registry=ModeratorRegistry()
    roles=roles_load()
    offset=0
    pending_inputs={}
    # No legacy HTTP key activation or Telegram-group access in V3.
    from tg_link_access import initialize as init_tg_v3
    init_tg_v3(server.tg_store)
    bot_username = (os.environ.get('TG_BOT_USERNAME') or '').lstrip('@').strip()
    try:
        bot_data=await asyncio.to_thread(api,token,'getMe',{})
        bot_username=str(bot_data.get('username') or '')
        if not re.fullmatch(r'[A-Za-z0-9_]{5,32}',bot_username):
            raise RuntimeError('Telegram getMe did not return bot username')
    except Exception:
        if re.fullmatch(r'[A-Za-z0-9_]{5,32}',bot_username):
            LOG.warning('getMe unavailable, using configured TG_BOT_USERNAME')
        else:
            bot_username=''
            LOG.exception('Telegram bot username unavailable; /ref disabled until recovered')
    last_group_housekeeping = 0.0

    async def _pf(path, body):
        return await asyncio.to_thread(server._playfab_admin_call,path,body)

    async def _resolve_playfab(query):
        query=str(query).strip().lstrip('@')
        if not 1 <= len(query) <= 100:
            raise ValueError('Укажи игровой ник или PlayFab ID')
        # Prefer an exact PlayFab ID, then resolve by display nickname.
        for key in ('PlayFabId','TitleDisplayName'):
            try:
                data=await _pf('Admin/GetUserAccountInfo',{key:query})
                info=(data.get('data') or {}).get('UserInfo') or {}
                account=info.get('PlayFabId')
                if account:
                    return str(account)
            except Exception as exc:
                LOG.info('PlayFab lookup (%s) failed: %s',key,type(exc).__name__)
        raise ValueError('PlayFab не нашёл такой игровой ник/ID')

    async def _set_reg(account, enabled):
        # Optional PlayFab compatibility flag. SQLite V2 is authoritative;
        # failure of this request must not revoke a paid invitation.
        result=await _pf('Admin/UpdateUserReadOnlyData',
                         {'PlayFabId':account,'Data':{'reg':'true' if enabled else None}})
        if result.get('code') != 200:
            raise RuntimeError('PlayFab не подтвердил обновление флага reg')

    async def _try_sync_playfab(account, enabled=True):
        try:
            await _set_reg(account, enabled)
        except Exception:
            LOG.exception('Optional PlayFab reg sync failed account=%s',account)

    async def _remove_group_member(uid):
        # Telegram ban+unban removes the user, but permits a later NEW paid join.
        await asyncio.to_thread(api,token,'banChatMember',
                {'chat_id':group_id,'user_id':int(uid),'revoke_messages':False})
        await asyncio.to_thread(api,token,'unbanChatMember',
                {'chat_id':group_id,'user_id':int(uid),'only_if_banned':True})

    async def _group_housekeeping():
        # PlayFab legacy reg flags are best-effort cleaned; the V2 SQLite gate
        # has already revoked access, so API outages cannot restore access.
        from paid_access import status as access_status
        for old_account in group_access.pending_pf_resets(server.tg_store):
            try:
                if access_status(server.tg_store,old_account)[0]!='active':
                    await _set_reg(old_account,False)
                group_access.mark_pf_reset(server.tg_store,old_account)
            except Exception:
                LOG.warning('PlayFab old reg cleanup pending account=%s',old_account)
        # Owner-requested reset: remove old group members gradually so they can
        # join again using the newly issued invitation links.
        for old_uid in group_access.pending_reset_kicks(server.tg_store):
            try:
                try:
                    group_access.enrollment(server.tg_store,old_uid)
                    # A user who already joined again must not be kicked.
                    group_access.mark_reset_kicked(server.tg_store,old_uid)
                    continue
                except ValueError:
                    pass
                await _remove_group_member(old_uid)
                group_access.mark_reset_kicked(server.tg_store,old_uid)
            except Exception:
                LOG.exception('Old TG member cleanup retry uid=%s',old_uid)
        for row in group_access.expire_due(server.tg_store):
            LOG.info('ACCESS V2 expired tg=%s account=%s',row['telegram_id'],row['account'])
            server.tg_store.audit('system','access-v2-expired '+row['telegram_id'],row['account'] or '-')
        for row in group_access.pending_group_kicks(server.tg_store):
            try:
                await _remove_group_member(row['telegram_id'])
                group_access.mark_group_kicked(server.tg_store,row['telegram_id'])
            except Exception:
                LOG.exception('Cannot remove expired TG group member uid=%s',row['telegram_id'])

    async def _on_admitted(uid, fresh):
        if not fresh:
            return
        try:
            linked=group_access.existing_link(server.tg_store,uid)
            if linked:
                # Secure old account-to-Telegram binding permits zero-step grant.
                group_access.register_known_link(server.tg_store,uid,linked)
                await _try_sync_playfab(linked)
                await send(group_id,'✅ Проходка активирована. Telegram ID '+uid+
                           ' — аккаунт '+linked+' уже имеет доступ к X3 и HVH.')
                return
        except Exception:
            LOG.exception('Auto-register linked player failed tg=%s',uid)
        await send(group_id,'✅ Проходка активна для Telegram ID '+uid+
                   '. Зайди в игру: там покажет одноразовый код. Отправь боту /reg КОД. '
                   'Команда /tgcode не нужна. После /reg откроются и X3, и HVH.')

    async def _accept_invite(uid,url,date=None,via_request=False):
        if not uid.isdecimal() or uid==owner or not url:
            return
        result,exhausted=group_access.admit(server.tg_store,uid,url,now=date or time.time())
        if result=='unknown':
            LOG.warning('Ignored unmanaged TG invite tg=%s',uid)
            return
        if result=='full':
            if via_request:
                await asyncio.to_thread(api,token,'declineChatJoinRequest',
                                        {'chat_id':group_id,'user_id':int(uid)})
            else:
                await _remove_group_member(uid)
            return
        if via_request:
            try:
                await asyncio.to_thread(api,token,'approveChatJoinRequest',
                                        {'chat_id':group_id,'user_id':int(uid)})
            except Exception:
                if result=='new':
                    group_access.release_failed_join(server.tg_store,uid,url)
                raise
        if exhausted:
            try:
                await asyncio.to_thread(api,token,'revokeChatInviteLink',
                                        {'chat_id':group_id,'invite_link':url})
            except Exception:
                LOG.exception('Invite reached quota: cannot revoke link')
        await _on_admitted(uid,result=='new')

    async def _handle_join_request(event):
        if str((event.get('chat') or {}).get('id'))!=str(group_id):return
        person=event.get('from') or {}
        uid=str(person.get('id',''))
        if person.get('username'):
            registry.register_seen(person)
        url=(event.get('invite_link') or {}).get('invite_link','')
        await _accept_invite(uid,url,date=event.get('date'),via_request=True)

    async def _handle_member_event(event):
        if str((event.get('chat') or {}).get('id'))!=str(group_id):return
        before=event.get('old_chat_member') or {}
        after=event.get('new_chat_member') or {}
        def present(member):
            return member.get('status') in ('member','administrator','creator') or (
                member.get('status')=='restricted' and member.get('is_member') is True)
        if present(before) or not present(after):return
        person=after.get('user') or {}
        uid=str(person.get('id',''))
        if person.get('username'):
            registry.register_seen(person)
        url=(event.get('invite_link') or {}).get('invite_link','')
        await _accept_invite(uid,url,date=event.get('date'),via_request=False)

    async def _group_reg(msg):
        person=msg.get('from') or {}
        uid=str(person.get('id',''))
        if not uid.isdecimal():return
        chat_id=(msg.get('chat') or {}).get('id',group_id)
        args=str(msg.get('text','')).strip().split(maxsplit=1)
        if len(args)<2:
            await send(chat_id,'Формат: /reg КОД из окна входа в игру (10 символов)')
            return
        current=group_access.enrollment(server.tg_store,uid)
        if current['account']:
            await send(chat_id,'Уже зарегистрирован: '+current['account']+' (X3 + HVH)')
            return
        account,expiry=group_access.register_by_code(server.tg_store,uid,args[1])
        await _try_sync_playfab(account)
        server.tg_store.audit(uid,'access-v2-register '+account,'tg-invite')
        term='навсегда' if expiry is None else time.strftime('%d.%m.%Y %H:%M',time.localtime(expiry))
        await send(chat_id,'✅ Готово: '+account+' имеет доступ к X3 и HVH до '+term)

    async def send(chat_id,message,reply_markup=None):
        for i in range(0,len(message),3900):
            params={'chat_id':chat_id,'text':message[i:i+3900]}
            if reply_markup is not None:params['reply_markup']=reply_markup
            await asyncio.to_thread(api,token,'sendMessage',params)

    async def answer(query_id):
        await asyncio.to_thread(api,token,'answerCallbackQuery',{'callback_query_id':query_id})

    async def perform_owner_coins(uid,username,amount,source):
        if username.isdecimal() and 3 <= len(username) <= 20:
            # Numeric Telegram IDs are stable and support offline recipients;
            # the DB still requires that account to have been linked.
            tg_id=username
        else:
            if not re.fullmatch(r'@?[A-Za-z0-9_]{5,32}',username):
                raise ValueError('Формат: @username 100 либо TELEGRAM_ID 100')
            tg_id=registry.resolve_seen_username(username)
        receipt=server.tg_store.credit_wallet_admin(tg_id,amount,'owner:'+uid+':'+source)
        server.tg_store.audit(uid,'botcoins '+username+' '+str(amount),str(receipt['credited']))
        return 'Баланс '+username+': '+str(receipt['balance'])+' монет бота'+(' (повтор операции)' if not receipt['credited'] else '')

    def server_list():
        unique={id(p):p for p in server.sessions.values()}
        online=sum(1 for p in unique.values() if getattr(p,'spawned',False) and not getattr(p,'is_test_bot',False) and not getattr(p,'_private_gate',False))
        return f'🖥 REVOKED SURVIVAL PRIVATE\n🟢 Онлайн: {online}/{server.max_players}\n🔗 Вход: /link КОД + реферальная ссылка бота'

    def pass_info(uid):
        from tg_link_access import telegram_profile
        profile=telegram_profile(server.tg_store,uid)
        account=profile['account']
        if profile.get('conflicts'):
            return 'Обнаружен конфликт привязок. Обратитесь к администрации; повторно покупать проходку не нужно.'
        if not account:
            if profile['active']:
                ending='навсегда' if profile['permanent'] else time.strftime('%d.%m.%Y %H:%M',time.localtime(profile['expires']))
                return ('🎟 Время начислено до: '+ending+'\n'
                        '👤 Игровой аккаунт ещё не привязан.\n'
                        'Зайди на сервер, получи 5-символьный код из кика и отправь /link КОД.')
            return ('👤 Игровой аккаунт ещё не привязан.\n'
                    'Зайди на сервер, скопируй 5-символьный код из кика и отправь /link КОД.\n'
                    'Время можно получить по реферальной ссылке даже до привязки.')
        if profile['active']:
            ending='навсегда' if profile['permanent'] else time.strftime('%d.%m.%Y %H:%M',time.localtime(profile['expires']))
            return '✅ Аккаунт: '+account+'\n🎟 X3 и HVH: доступ открыт\n⏳ До: '+ending
        return '⛔ Аккаунт: '+account+'\nВремя доступа неактивно. Открой реферальную ссылку владельца.'

    def pass_account(token):
        token=str(token).strip()
        if token.startswith('@') or token.isdecimal():
            uid=token if token.isdecimal() else registry.resolve_seen_username(token)
            account=server.tg_store.account_for(uid)
            if not account:raise ValueError('Telegram не привязан через /link КОД')
            return account
        if not re.fullmatch(r'[A-Za-z0-9_.*:-]{1,128}',token):
            raise ValueError('Неверный PlayFab ID')
        return token

    async def handle_callback(q):
        uid=str((q.get('from') or {}).get('id',''))
        query_id=q.get('id')
        chat=(q.get('message') or {}).get('chat') or {}
        if not query_id or chat.get('type')!='private':return
        await answer(query_id)
        chat_id=chat['id']
        role='owner' if uid==owner else roles.get(uid,'user')
        data=str(q.get('data',''))
        if data in {'self:case','owner:cases','owner:auto'} or data.startswith(('owner:caseall:', 'owner:period:', 'owner:autocount:')):
            await send(chat_id,'Кейсы отключены.');return
        if data=='self:link':
            pending_inputs[uid]='link'
            await send(chat_id,'Зайди на сервер, получи 5-символьный код в сообщении кика и отправь /link КОД.')
            return
        if data=='self:activate':
            await send(chat_id,'Старые ключи отключены. Получи время по реферальной ссылке владельца.')
            return
        if data=='self:servers':
            await send(chat_id,server_list());return
        if data=='self:shop':
            from private_shop import SHOP_TEXT, SHOP_BUTTONS
            await send(chat_id,SHOP_TEXT,SHOP_BUTTONS);return
        if data=='self:pass':
            await send(chat_id,pass_info(uid));return
        if data.startswith('owner:ref:') and role=='owner':
            period=data.split(':',2)[2]
            if period not in ('7d','30d','perm'):raise ValueError('Неверный срок')
            pending_inputs[uid]=('ref',period)
            await send(chat_id,'Реферальная ссылка на '+period+'. Сколько пользователей? Напиши число от 1 до 100000.')
            return
        if data=='owner:help' and role=='owner':
            await send(chat_id,'/ref 7d 10 — бот-ссылка на 10 человек (по 7 дней). '
                       '/reflinks — список, /refcancel ID — отключить. '
                       '/pass PlayFabID 7d — ручная выдача, /unpass ID — отзыв. '
                       '/botcoins @username 100 — монеты. Старые /key и /activate отключены.')
            return
        if data=='owner:pass' and role=='owner':
            await send(chat_id,'Выдача: /pass НИК_ИЛИ_ID 1m|2h|7d|30d|1y|perm\nОтмена: /unpass НИК_ИЛИ_ID\nСсылки: /ref 7d 10 CONFIRM');return
        if data=='self:wallet':
            wallet=server.tg_store.wallet(uid)
            await send(chat_id,'💰 Монеты бота: '+str(wallet['balance']))
            return
        if role!='owner' or not data.startswith('owner:'):
            await send(chat_id,'Только владелец может управлять выдачами')
            return
        pieces=data.split(':')
        action=pieces[1] if len(pieces)>1 else ''
        if action=='coin':
            pending_inputs[uid]='coins'
            await send(chat_id,'Напиши одним сообщением: @username 500 или TELEGRAM_ID 500\nПолучатель должен привязать игровой аккаунт через /link.')
        elif action=='online':
            players=[s.name for s in set(server.sessions.values()) if getattr(s,'spawned',False) and not getattr(s,'is_test_bot',False) and not getattr(s,'_private_gate',False)]
            await send(chat_id,'Онлайн: '+str(len(players))+'\n'+'\n'.join(players[:60]))
        else:
            await send(chat_id,'Кнопка устарела. Открой /start')

    async def handle_message(msg):
        chat0=msg.get('chat') or {}
        if str(chat0.get('id'))==str(group_id):
            raw0=str(msg.get('text','')).strip()
            # Group messages no longer authorize access; bot private chat only.
            return
        sender=msg.get('from') or {}
        uid=str(sender.get('id',''))
        chat=msg.get('chat') or {}
        if not uid.isdecimal():return
        is_private = chat.get('type') == 'private'
        if not is_private:
            # Only owner unlink requests are accepted in groups.
            preview = str(msg.get('text','')).strip().split(maxsplit=1)
            if uid != owner or not preview or preview[0][1:].split('@')[0].lower() != 'unprivate':
                return
        chat_id=chat['id']
        username=sender.get('username','')
        if username:
            registry.register_seen({'id':uid,'username':username,'first_name':sender.get('first_name','')})
        raw=str(msg.get('text','')).strip()
        role='owner' if uid==owner else roles.get(uid,'user')
        try:
            if pending_inputs.get(uid)=='coins' and raw and not raw.startswith('/'):
                if role!='owner':pending_inputs.pop(uid,None);return
                chunks=raw.split()
                if len(chunks)!=2 or not chunks[1].isdigit():raise ValueError('Формат: @username 100')
                amount=int(chunks[1]);pending_inputs.pop(uid,None)
                await send(chat_id,await perform_owner_coins(uid,chunks[0],amount,'message:'+str(msg['message_id'])))
                return
            if not raw.startswith('/'):
                pending=pending_inputs.pop(uid,None)
                if pending=='link':
                    raw='/link '+raw
                elif isinstance(pending,tuple) and pending[0]=='ref':
                    raw='/ref '+pending[1]+' '+raw
                else:
                    await send(chat_id,'Команды и кнопки доступны через /start')
                    return
            parts=shlex.split(raw)
            cmd=parts[0][1:].split('@')[0].lower()
            args=parts[1:]
            if cmd in {'start','help'}:
                if cmd=='start' and args and args[0].startswith('r_'):
                    from tg_link_access import redeem_referral
                    result=redeem_referral(server.tg_store,uid,args[0][2:])
                    end=('навсегда' if result['active'] and result['expires'] is None else
                         time.strftime('%d.%m.%Y %H:%M',time.localtime(result['expires'])) if result['expires'] is not None else 'нет активного времени')
                    await send(chat_id,('✅ Время начислено!' if result['new'] else 'ℹ️ Эта ссылка уже использована.')+
                               '\nТекущий срок доступа: '+end+'\nОсталось мест: '+str(result['remaining'])+
                               '\n'+pass_info(uid),menu_for(role))
                    return
                await send(chat_id,'REVOKED PRIVATE\n'
                           '1. Зайди в игру, в кике увидишь 5-символьный код.\n'
                           '2. В личке бота напиши /link КОД.\n'
                           '3. Перейди по реферальной ссылке владельца — время начислится автоматически.\n'
                           '4. Перезайди в игру. Доступ общий для X3 и HVH.\n'
                           'Проверить: /profile. Ключи и /activate больше не используются.',menu_for(role))
                return
            if cmd in {'resetregs','reg','confirm','activate','key','keys','keycancel'}:
                raise ValueError('Старая система отключена. Используй /link КОД и реферальную ссылку владельца.')
            if cmd in {'ref','invite'}:
                if role!='owner' or not is_private:
                    raise ValueError('Реферальные ссылки создаёт только владелец в личке бота')
                if len(args)!=2:raise ValueError('Формат: /ref 7d 10 (срок, количество пользователей)')
                from tg_link_access import create_referral
                if not bot_username:raise ValueError('Не удалось узнать username бота. Проверь getMe и перезапусти.')
                try: seats=int(args[1])
                except ValueError:raise ValueError('Укажи количество числом')
                ref_id,ref_token=create_referral(server.tg_store,args[0],seats,uid)
                url='https://t.me/'+bot_username+'?start=r_'+ref_token
                await send(chat_id,'🎟 Реферальная ссылка #'+str(ref_id)+'\n'+url+
                           '\nСрок каждому: '+args[0]+'\nКоличество пользователей: '+str(seats)+
                           '\nСрок начисляется при нажатии Start в боте.\n'
                           'Привязка игрового аккаунта: /link КОД.')
                return
            if cmd=='reflinks':
                if role!='owner':raise ValueError('Только владелец')
                from tg_link_access import list_referrals
                rows=list_referrals(server.tg_store)
                await send(chat_id,'Реферальные ссылки:\n'+
                    ('\n'.join('#'+str(r['id'])+' '+str(r['used'])+'/'+str(r['max_users'])+
                       (' [закрыта]' if r['revoked'] else '') for r in rows) if rows else 'Пока нет ссылок'))
                return
            if cmd=='refcancel':
                if role!='owner' or len(args)!=1:raise ValueError('Формат: /refcancel ID')
                from tg_link_access import revoke_referral
                revoke_referral(server.tg_store,args[0],uid)
                await send(chat_id,'Ссылка #'+args[0]+' отключена. Ранее выданное время сохранено.')
                return
            if cmd=='link':
                if not is_private:raise ValueError('Отправь /link КОД в личные сообщения бота')
                if len(args)!=1:raise ValueError('Формат: /link ABC23 — 5 символов из кика')
                from tg_link_access import link_by_code
                account=link_by_code(server.tg_store,uid,args[0])
                await send(chat_id,'✅ Telegram привязан к игровому аккаунту '+account+'\n'+pass_info(uid))
                return
            if cmd in {'servers','serverlist','online'}:
                await send(chat_id,server_list());return
            if cmd=='shop':
                from private_shop import SHOP_TEXT, SHOP_BUTTONS
                await send(chat_id,SHOP_TEXT,SHOP_BUTTONS);return
            if cmd in {'profile','me','passinfo','subscription'}:
                await send(chat_id,pass_info(uid));return
            if cmd=='unprivate':
                if role!='owner':raise ValueError('Только владелец может отвязывать аккаунты')
                if len(args)>1:raise ValueError('Формат: /unprivate @username или TELEGRAM_ID; можно ответом на сообщение')
                target_uid=None
                if args:
                    target=args[0].strip()
                    if target.isdecimal():
                        target_uid=target
                    elif re.fullmatch(r'@[A-Za-z0-9_]{5,32}',target):
                        target_uid=registry.resolve_seen_username(target)
                        if not target_uid:raise ValueError('Telegram username неизвестен боту. Используй Telegram ID или ответ на сообщение')
                    else:
                        raise ValueError('Укажи @username или числовой Telegram ID')
                else:
                    replied=msg.get('reply_to_message') or {}
                    target_uid=str((replied.get('from') or {}).get('id',''))
                    if not target_uid.isdecimal():
                        raise ValueError('Формат: /unprivate @username или TELEGRAM_ID; можно ответом на сообщение')
                from tg_link_access import unlink
                account=unlink(server.tg_store,target_uid,uid)
                server.tg_store.audit(uid,'unprivate '+target_uid,'unlinked '+account)
                await send(chat_id,'Привязка снята: Telegram '+target_uid+' → '+account+'\nНовая привязка: /link КОД. Время и покупки Telegram сохранены.')
                return
            # Legacy pass keys are intentionally disabled above.
            if cmd in {'pass','unpass'}:
                if role!='owner':raise ValueError('Только владелец выдаёт проходки')
                if not args:raise ValueError('Формат: /pass НИК_ИЛИ_ID 7d или /unpass НИК_ИЛИ_ID')
                raw_account=pass_account(args[0])
                account=await _resolve_playfab(raw_account)
                from paid_access import grant,revoke
                if cmd=='pass':
                    if len(args)!=2:raise ValueError('Формат: /pass НИК_ИЛИ_ID 1m|2h|7d|30d|1y|perm')
                    expiry=grant(server.tg_store,account,args[1],'TG:'+uid)
                    await send(chat_id,'✅ Доступ к X3 и HVH выдан: '+account+' — '+
                               ('навсегда' if expiry is None else time.strftime('%d.%m.%Y %H:%M',time.localtime(expiry))))
                else:
                    revoke(server.tg_store,account,'TG:'+uid)
                    await send(chat_id,'⛔ Доступ к X3 и HVH отозван: '+account)
                return
            if cmd=='wallet':
                wallet=server.tg_store.wallet(uid)
                await send(chat_id,'💰 Монеты бота: '+str(wallet['balance']))
                return
            if cmd=='online':
                players=[s.name for s in set(server.sessions.values()) if getattr(s,'spawned',False) and not getattr(s,'is_test_bot',False) and not getattr(s,'_private_gate',False)]
                await send(chat_id,'Онлайн: '+str(len(players))+'\n'+'\n'.join(players[:70]));return
            if cmd=='botcoins':
                if role!='owner':raise ValueError('Только владелец')
                if len(args)!=2:raise ValueError('Формат: /botcoins @username 100')
                await send(chat_id,await perform_owner_coins(uid,args[0],int(args[1]),'message:'+str(msg['message_id'])))
                return
            if cmd in {'case','cases','autocases'}:
                await send(chat_id,'Кейсы отключены.');return
            if cmd in {'moderator','unmoderator'}:
                if role!='owner' or len(args)!=1 or not args[0].isdecimal():raise ValueError('Только владелец: /moderator TELEGRAM_ID')
                if args[0]==owner:raise ValueError('Нельзя изменить роль владельца')
                if cmd=='moderator':roles[args[0]]='moderator'
                else:roles.pop(args[0],None)
                roles_save(roles)
                await send(chat_id,'Права обновлены: '+args[0]);return
            if cmd not in (OWNER_COMMANDS if role=='owner' else MOD_COMMANDS):
                raise ValueError('Нет прав на эту команду')
            if cmd in {'ban','mute','kick','unban','unmute'}:
                # Offline moderation must not depend on a player being online
                # or on temporarily granting privileges to somebody else's session.
                from moderation_v2 import clean_notice, moderation_audit
                if not args:raise ValueError('Укажи точный PlayFab ID (для кика также доступен ник)')
                account=args[0]
                if not re.fullmatch(r'[A-Za-z0-9_.*:-]{1,128}',account):
                    raise ValueError('Неверный ID игрока')
                matching=[p for p in server.sessions.values()
                          if (p.account==account or (cmd=='kick' and p.name.lower()==account.lower()))
                          and p.spawned]
                target=matching[0] if len(matching)==1 else None
                if target is not None:account=target.account
                owner_game=server.tg_store.account_for(owner)
                if role!='owner' and (account==owner_game or (target is not None and target.is_admin)):
                    raise ValueError('Модератор не может наказать владельца или администратора')
                if cmd=='kick':
                    if target is None:raise ValueError('Кик возможен только для игрока онлайн; укажи точный ник/ID')
                    reason=' '.join(args[1:]) or 'Нарушение правил'
                    server.punish(target,'kick',clean_notice(reason),by='Telegram',by_account='TG:'+uid)
                    await send(chat_id,'Игрок кикнут: '+target.name)
                elif cmd in {'ban','mute'}:
                    if len(args)<2:raise ValueError(f'Формат: /{cmd} PLAYFAB_ID 7d причина')
                    expires=duration(args[1])
                    reason=clean_notice(' '.join(args[2:]) or 'Нарушение правил')
                    if cmd=='ban':
                        server.punish(target,'ban',reason,expires,by='Telegram',
                                      by_account='TG:'+uid,account=account)
                    else:
                        server.load_mutes()[account]={'reason':reason,'expires':expires,'by':'TG:'+uid}
                        server.save_mutes()
                        server.announce_punish('Telegram выдал мут '+account+'. Причина: '+reason)
                        moderation_audit(HERE,'mute','Telegram','TG:'+uid,
                                         target.name if target else account,account,reason,expires)
                    await send(chat_id,cmd+': '+account)
                elif cmd=='unmute':
                    if server.load_mutes().pop(account,None) is None:raise ValueError('Мут не найден')
                    server.save_mutes();server.announce_punish('Telegram снял мут с '+account)
                    await send(chat_id,'Мут снят: '+account)
                elif cmd=='unban':
                    record=server.load_bans().pop(account,None)
                    if record is None:raise ValueError('Бан не найден')
                    server.save_bans()
                    ids=record.get('pf',[]) if isinstance(record,dict) else []
                    asyncio.create_task(server.playfab_unban(account,ids))
                    server.announce_punish('Telegram снял бан с '+account)
                    await send(chat_id,'Бан снят: '+account)
                LOG.info('TELEGRAM MOD uid=%s role=%s cmd=%s account=%s',uid,role,cmd,account)
                return
            # Reuse the existing game command parser while preserving the
            # session's original privileges. No Telegram user ID is trusted
            # as a game account ID and no callback can write these fields.
            sessions=[s for s in server.sessions.values() if callable(getattr(s,'handle_chat_command',None)) and getattr(s,'account',None) and s.spawned]
            if not sessions:raise ValueError('Для этой игровой команды нужен хотя бы один игрок онлайн')
            actor=next((s for s in sessions if s.is_admin),sessions[0])
            old_admin,old_tag,old_say=actor.admin,actor.tag,actor.admin_say
            replies=[]
            try:
                actor.admin=True;actor.tag='Admin'
                actor.admin_say=lambda value:replies.append(str(value))
                actor.handle_chat_command([cmd]+args)
            finally:
                actor.admin,actor.tag,actor.admin_say=old_admin,old_tag,old_say
            await send(chat_id,'\n'.join(replies) if replies else 'Команда выполнена (результат смотри в игре)')
        except (ValueError,KeyError,TypeError) as exc:
            await send(chat_id,'Ошибка: '+str(exc)[:250])

    while True:
        try:
            if time.monotonic()-last_group_housekeeping>=5:
                # V3 uses deep links, not Telegram-group membership.
                last_group_housekeeping=time.monotonic()
            updates=await asyncio.to_thread(api,token,'getUpdates',{
                'offset':offset,'timeout':6,'allowed_updates':['message','callback_query']})
            for update in updates:
                offset=max(offset,update['update_id']+1)
                try:
                    if 'callback_query' in update:
                        await handle_callback(update['callback_query'])
                    elif 'message' in update:
                        await handle_message(update['message'])
                except asyncio.CancelledError:raise
                except Exception as exc:
                    LOG.exception('Telegram update failed id=%s',update.get('update_id'))
                    obj=update.get('message') or (update.get('callback_query',{}).get('message') or {})
                    chat=obj.get('chat') or {}
                    if chat.get('type')=='private':
                        await send(chat['id'],'Ошибка: '+str(exc)[:220])
        except asyncio.CancelledError:raise
        except Exception:
            LOG.exception('Telegram polling failed, retrying')
            await asyncio.sleep(5)
