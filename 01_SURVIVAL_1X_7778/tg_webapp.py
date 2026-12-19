"""Telegram Mini App: authenticated HTTP interface over the existing game server.

Only static assets are public; all game/account APIs validate the Telegram initData
signature and age. The game state is accessed ONLY on the game asyncio loop.
No shell, arbitrary Python execution, or trusted Telegram IDs from web JSON.
"""
from __future__ import annotations
import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import shlex
import socket
import struct
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from telegram_admin import (api as telegram_api, catalogue, duration, SAFE_RESOURCE_ITEMS,
                            shop_enabled, set_shop_enabled, save_shop_product, remove_shop_product)
from tg_store import apply_pending, sync_offline_coins
from bot_wallet_settings import get_settings as wallet_settings, update_settings as set_wallet_settings
from rate_control import get_rates, set_rates
from tg_moderators import ModeratorRegistry

LOG = logging.getLogger('telegram.webapp')
HERE = Path(__file__).resolve().parent
STATIC = HERE / 'miniapp'
MAX_BODY = 12_000
MAX_VIDEO_BYTES = 100 * 1024 * 1024
VIDEO_CHUNK_BYTES = 384 * 1024  # below default 1 MB Nginx client body limit
VIDEO_DIR = HERE / ".tg_ticket_videos"

class ApiError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def verify_init_data(raw, token, max_age=86400, now=None):
    """Verify raw Telegram Mini App initData using official bot-token HMAC scheme."""
    if not isinstance(raw, str) or len(raw) > 8192 or not token:
        raise ApiError('Открой приложение через кнопку в Telegram.', 401)
    try:
        fields = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
        parsed = dict(fields)
        if len(fields) != len(parsed) or not parsed.get('hash') or not parsed.get('user'):
            raise ValueError('Missing or duplicate fields')
        signature = parsed.pop('hash')
        if not re.fullmatch(r'[0-9a-fA-F]{64}', signature):
            raise ValueError('Invalid signature')
        check = '\n'.join(f'{key}={value}' for key, value in sorted(parsed.items()))
        secret = hmac.new(b'WebAppData', token.encode('utf-8'), hashlib.sha256).digest()
        actual = hmac.new(secret, check.encode('utf-8'), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(actual, signature.lower()):
            raise ValueError('Signature mismatch')
        stamp = int(parsed.get('auth_date', 0))
        current = time.time() if now is None else now
        if stamp <= 0 or stamp > current + 90 or current - stamp > max_age:
            raise ValueError('Expired authorization')
        user = json.loads(parsed['user'])
        if not isinstance(user, dict) or not isinstance(user.get('id'), int) or user['id'] < 1:
            raise ValueError('Invalid user')
        return {'id': str(user['id']), 'first_name': str(user.get('first_name',''))[:80],
                'username': str(user.get('username',''))[:80]}
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise ApiError('Авторизация Telegram недействительна. Перезапусти Mini App.', 401) from None


class Limit:
    def __init__(self):
        self.lock = threading.Lock()
        self.hits = defaultdict(deque)
    def check(self, key, limit=20, window=60):
        now=time.monotonic()
        with self.lock:
            q=self.hits[key]
            while q and now-q[0] > window:q.popleft()
            if len(q)>=limit:raise ApiError('Слишком много запросов. Попробуй позже.',429)
            q.append(now)
            if len(self.hits) > 8000:
                for k in list(self.hits)[:3000]:
                    if self.hits[k] and now-self.hits[k][-1] > 2*window:self.hits.pop(k,None)


def trimmed(value, max_chars=200):
    s=str(value or '').strip()
    if len(s)>max_chars:raise ApiError('Слишком длинный текст')
    return s


class MiniApp:
    def __init__(self, server, loop, token, owner):
        self.server=server
        self.loop=loop
        self.token=token
        self.owner=str(owner)
        self.limit=Limit()
        self.roles=ModeratorRegistry()
        self.upload_lock=threading.RLock()
        self.upload_sessions={}
        self.host=os.environ.get('TG_WEBAPP_HOST','127.0.0.1')
        self.port=int(os.environ.get('TG_WEBAPP_PORT','8765'))
        self.httpd=None
        self.thread=None

    def start(self):
        app=self
        class Handler(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(self, fmt, *args):
                LOG.debug('HTTP %s - %s',self.address_string(),fmt % args)
            def respond(self, code, payload, content_type='application/json; charset=utf-8'):
                if isinstance(payload,(dict,list)):
                    data=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode('utf-8')
                elif isinstance(payload,str):data=payload.encode('utf-8')
                else:data=payload
                self.send_response(code)
                self.send_header('Content-Type',content_type)
                self.send_header('Content-Length',str(len(data)))
                self.send_header('Cache-Control','no-store' if content_type.startswith(('application/json','text/html','text/javascript','text/css')) else 'public, max-age=120')
                self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Referrer-Policy','no-referrer')
                self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; img-src 'self' data: https:; connect-src 'self'; font-src 'self'; media-src 'self' blob:; base-uri 'none'; object-src 'none'; frame-ancestors https://web.telegram.org https://*.telegram.org")
                self.end_headers()
                self.wfile.write(data)
            def handle_error(self, err):
                if isinstance(err, ApiError):self.respond(err.status,{'ok':False,'error':str(err)})
                elif isinstance(err,(ValueError,TypeError)):
                    self.respond(400,{'ok':False,'error':str(err)[:220]})
                else:
                    LOG.exception('Mini App request failed')
                    self.respond(500,{'ok':False,'error':'Внутренняя ошибка сервера'})
            def user(self):
                raw=self.headers.get('X-Telegram-Init-Data','')
                user=verify_init_data(raw,app.token)
                app.roles.register_seen(user)
                return user
            def send_video(self, ticket_id, user):
                info=app.server.tg_store.video_for_ticket(ticket_id,user['id'],app.roles.role(user,app.owner)!='user')
                if not info:raise ApiError('Видео не найдено',404)
                target=VIDEO_DIR/info['filename']
                if not target.is_file():raise ApiError('Файл видео отсутствует на диске',404)
                size=target.stat().st_size
                first,last=0,size-1
                range_header=self.headers.get('Range','')
                if range_header:
                    match=re.fullmatch(r'bytes=(\d*)-(\d*)',range_header.strip())
                    if not match or (not match[1] and not match[2]):
                        raise ApiError('Неверный диапазон видео',416)
                    if match[1]:
                        first=int(match[1])
                        last=int(match[2]) if match[2] else size-1
                    else:
                        first=max(0,size-int(match[2]))
                    if first>=size or last<first:
                        raise ApiError('Недоступный диапазон видео',416)
                    last=min(last,size-1)
                chunk_len=last-first+1
                self.send_response(206 if range_header else 200)
                self.send_header('Content-Type',info['mime'])
                self.send_header('Content-Length',str(chunk_len))
                self.send_header('Accept-Ranges','bytes')
                if range_header:
                    self.send_header('Content-Range',f'bytes {first}-{last}/{size}')
                self.send_header('Cache-Control','private, no-store')
                self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Content-Disposition','inline; filename="ticket-video"')
                self.end_headers()
                with target.open('rb') as f:
                    f.seek(first)
                    remaining=chunk_len
                    while remaining:
                        chunk=f.read(min(256*1024,remaining))
                        if not chunk:break
                        self.wfile.write(chunk)
                        remaining-=len(chunk)

            def do_GET(self):
                try:
                    path=urlsplit(self.path).path
                    if path in ('/','/index.html','/app.js','/style.css'):
                        name='index.html' if path=='/' else path.lstrip('/')
                        file=STATIC/name
                        self.respond(200,file.read_bytes(),{'index.html':'text/html; charset=utf-8',
                                'style.css':'text/css; charset=utf-8','app.js':'text/javascript; charset=utf-8'}[name]);return
                    if path.startswith('/assets/'):
                        name=path.split('/assets/',1)[1]
                        file=(STATIC/'assets'/name).resolve()
                        assets=(STATIC/'assets').resolve()
                        if assets not in file.parents or not file.is_file():
                            raise ApiError('Не найдено',404)
                        mime,_=mimetypes.guess_type(str(file))
                        self.respond(200,file.read_bytes(),(mime or 'application/octet-stream'));return
                    if not path.startswith('/api/'):
                        raise ApiError('Не найдено',404)
                    user=self.user()
                    app.limit.check((user['id'],'GET'),limit=180)
                    match=re.fullmatch(r'/api/tickets/video/(\d{1,12})',path)
                    if match:
                        self.send_video(int(match.group(1)),user)
                        return
                    self.respond(200,{'ok':True,'data':app.get(path,user)} )
                except Exception as exc:self.handle_error(exc)
            def do_POST(self):
                try:
                    if not urlsplit(self.path).path.startswith('/api/'):
                        raise ApiError('Не найдено',404)
                    path=urlsplit(self.path).path
                    user=self.user()
                    if path=='/api/tickets/video/chunk':
                        app.limit.check((user['id'],'VIDEO_CHUNK'),limit=1000,window=3600)
                    else:
                        app.limit.check((user['id'],'POST'),limit=60)
                    try:length=int(self.headers.get('Content-Length','0'))
                    except ValueError:raise ApiError('Некорректный размер запроса',400) from None
                    if path=='/api/tickets/video/chunk':
                        if not 0<length<=VIDEO_CHUNK_BYTES:
                            raise ApiError('Неверный размер части видео',413)
                        result=app.write_chunk(user,self.headers.get('X-Upload-Id',''),
                            self.headers.get('X-Chunk-Index',''),length,self.rfile)
                        self.respond(200,{'ok':True,'data':result})
                        return
                    if path=='/api/tickets/video':
                        app.limit.check((user['id'],'VIDEO'),limit=6,window=3600)
                        if not 12<=length<=MAX_VIDEO_BYTES:raise ApiError('Выбери видео от 12 байт до 100 МБ',413)
                        mime=self.headers.get('Content-Type','').split(';')[0].strip().lower()
                        data=app.save_uploaded_video(user,length,self.rfile,mime)
                        self.respond(200,{'ok':True,'data':data})
                        return
                    if 'application/json' not in self.headers.get('Content-Type',''):
                        raise ApiError('Ожидается JSON',415)
                    if not 0<length<=MAX_BODY:raise ApiError('Недопустимый размер запроса',413)
                    try:body=json.loads(self.rfile.read(length))
                    except (ValueError,UnicodeError):raise ApiError('Некорректный JSON',400) from None
                    if not isinstance(body,dict):raise ApiError('Неверный формат данных')
                    if path=='/api/tickets/video/start':
                        app.limit.check((user['id'],'VIDEO_START'),limit=5,window=3600)
                        data=app.start_chunk_upload(user,body)
                    elif path=='/api/tickets/video/finish':
                        data=app.finish_chunk_upload(user,body)
                    else:
                        data=app.post(path,user,body)
                    self.respond(200,{'ok':True,'data':data})
                except Exception as exc:self.handle_error(exc)
        self.httpd=ThreadingHTTPServer((self.host,self.port),Handler)
        self.httpd.daemon_threads=True
        self.thread=threading.Thread(target=self.httpd.serve_forever,daemon=True,name='tg-miniapp-http')
        self.thread.start()
        LOG.info('Telegram Mini App listening on http://%s:%s (reverse proxy HTTPS required)',self.host,self.port)

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd=None

    def game(self, func):
        async def perform():return func()
        try:
            return asyncio.run_coroutine_threadsafe(perform(),self.loop).result(timeout=12)
        except FutureTimeout:
            raise ApiError('Игровой сервер занят. Попробуй ещё раз.',503) from None

    def telegram(self, method, **kwargs):
        try:
            return telegram_api(self.token,method,kwargs)
        except Exception:
            LOG.exception('Telegram API failed: %s',method)
            raise ApiError('Не удалось связаться с Telegram. Попробуй ещё раз.',502) from None

    def notice(self, telegram_id, text):
        async def task():
            try:
                await asyncio.to_thread(telegram_api,self.token,'sendMessage',{'chat_id':telegram_id,'text':text[:3900]})
            except Exception:LOG.exception('Telegram notification failed')
        self.loop.call_soon_threadsafe(lambda:asyncio.create_task(task()))

    def save_uploaded_video(self, user, length, stream, mime):
        """Raw binary video upload. Stored privately and bound to a ticket via SQLite."""
        if mime not in ('video/mp4','video/webm','video/quicktime','video/x-m4v','application/octet-stream',''):
            raise ApiError('Поддерживаются MP4, WebM и MOV',415)
        db=self.server.tg_store
        VIDEO_DIR.mkdir(mode=0o700,parents=True,exist_ok=True)
        for filename in db.expire_unused_videos():
            if re.fullmatch(r'[a-zA-Z0-9_-]{20,40}\.(mp4|webm|mov)',filename):
                (VIDEO_DIR/filename).unlink(missing_ok=True)
        db.video_upload_allowed(user['id'])
        upload_id=secrets.token_urlsafe(20)
        # Determine final format from the actual file signature, not WebView MIME guesses.
        filename=upload_id+'.pending'
        output=VIDEO_DIR/filename
        try:
            # No user filename is used as a path. File mode 0600, never public via Nginx.
            with output.open('xb') as target:
                os.chmod(output,0o600)
                remaining=length;header=b''
                while remaining:
                    block=stream.read(min(256*1024,remaining))
                    if not block:raise ApiError('Загрузка прервана',400)
                    if len(header)<16:header=(header+block)[:16]
                    target.write(block)
                    remaining-=len(block)
                target.flush()
                os.fsync(target.fileno())
            is_mp4=(len(header)>=12 and header[4:8]==b'ftyp')
            is_webm=header.startswith(bytes.fromhex('1a45dfa3'))
            if not (is_mp4 or is_webm):
                raise ApiError('Не удалось распознать видео. Используй MP4, WebM или MOV.',415)
            if is_webm:
                ext,stored_mime='webm','video/webm'
            elif mime=='video/quicktime':
                ext,stored_mime='mov','video/quicktime'
            else:
                ext,stored_mime='mp4','video/mp4'
            new_name=upload_id+'.'+ext
            new_path=VIDEO_DIR/new_name
            output.rename(new_path)
            output=new_path
            db.save_video(user['id'],upload_id,new_name,stored_mime,length)
            LOG.info('Telegram complaint video stored uid=%s bytes=%d',user['id'],length)
            return {'video_id':upload_id,'size':length}
        except Exception:
            output.unlink(missing_ok=True)
            raise

    def _drop_expired_uploads(self):
        expired=[key for key,s in self.upload_sessions.items() if time.monotonic()-s['updated']>1800]
        for key in expired:
            session=self.upload_sessions.pop(key)
            session['path'].unlink(missing_ok=True)

    def start_chunk_upload(self,user,body):
        try: size=int(body.get('size',0))
        except (TypeError,ValueError):raise ApiError('Неверный размер файла') from None
        if not 12<=size<=MAX_VIDEO_BYTES:raise ApiError('Видео должно быть не больше 100 МБ',413)
        mime=trimmed(body.get('mime',''),80).split(';')[0].lower()
        if mime not in ('video/mp4','video/quicktime','video/webm','video/x-m4v','application/octet-stream',''):
            raise ApiError('Поддерживаются MP4, MOV и WebM',415)
        self.server.tg_store.video_upload_allowed(user['id'])
        VIDEO_DIR.mkdir(mode=0o700,parents=True,exist_ok=True)
        with self.upload_lock:
            self._drop_expired_uploads()
            for key,s in list(self.upload_sessions.items()):
                if s['user']==user['id']:
                    s['path'].unlink(missing_ok=True)
                    del self.upload_sessions[key]
            if len(self.upload_sessions)>=20:raise ApiError('Сервер занят загрузками, повтори позже',503)
            upload_id=secrets.token_urlsafe(22)
            path=VIDEO_DIR/('.'+upload_id+'.part')
            with path.open('xb') as f:
                os.chmod(path,0o600)
            self.upload_sessions[upload_id]={'user':user['id'],'size':size,'received':0,
                                             'next':0,'mime':mime,'updated':time.monotonic(),'path':path}
        return {'upload_id':upload_id,'chunk_bytes':VIDEO_CHUNK_BYTES,'size':size}

    def write_chunk(self,user,upload_id,index,length,stream):
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,44}',upload_id):
            raise ApiError('Неверный ID загрузки',400)
        try:index=int(index)
        except (TypeError,ValueError):raise ApiError('Неверный номер части') from None
        with self.upload_lock:
            session=self.upload_sessions.get(upload_id)
            if session is None or session['user']!=user['id']:
                raise ApiError('Загрузка истекла, выбери видео заново',404)
            if index<session['next']:
                # Idempotent retry after an HTTP response was lost. Drain the body
                # before responding so keep-alive connections remain in sync.
                remaining=length
                while remaining:
                    chunk=stream.read(min(65536,remaining))
                    if not chunk:raise ApiError('Повторная передача прервана',400)
                    remaining-=len(chunk)
                return {'next_index':session['next'],'received':session['received']}
            if index!=session['next'] or session['received']+length>session['size']:
                raise ApiError('Части видео идут не по порядку',409)
            # Read bounded chunks only. Do not trust body size to allocate arbitrary memory.
            data=stream.read(length)
            if len(data)!=length:raise ApiError('Передача части видео прервана',400)
            with session['path'].open('ab') as f:
                f.write(data)
            session['received']+=length
            session['next']+=1
            session['updated']=time.monotonic()
            return {'next_index':session['next'],'received':session['received']}

    def finish_chunk_upload(self,user,body):
        upload_id=trimmed(body.get('upload_id',''),50)
        with self.upload_lock:
            session=self.upload_sessions.get(upload_id)
            if session is None or session['user']!=user['id']:
                raise ApiError('Неизвестная загрузка',404)
            if session['received']!=session['size']:
                raise ApiError('Видео загружено не полностью',409)
            path=session['path']
            with path.open('rb') as f:header=f.read(16)
            is_mp4=(len(header)>=12 and header[4:8]==b'ftyp')
            is_webm=header.startswith(bytes.fromhex('1a45dfa3'))
            if not(is_mp4 or is_webm):
                raise ApiError('Файл не похож на MP4, MOV или WebM',415)
            mime='video/webm' if is_webm else ('video/quicktime' if session['mime']=='video/quicktime' else 'video/mp4')
            ext='webm' if is_webm else ('mov' if mime=='video/quicktime' else 'mp4')
            filename=upload_id+'.'+ext
            destination=VIDEO_DIR/filename
            path.replace(destination)
            try:
                self.server.tg_store.save_video(user['id'],upload_id,filename,mime,session['size'])
            except Exception:
                destination.unlink(missing_ok=True)
                raise
            del self.upload_sessions[upload_id]
            return {'video_id':upload_id,'size':session['size']}

    def static_revision(self):
        values=[]
        for filename in ('index.html','app.js','style.css'):
            try:
                stat=(STATIC/filename).stat()
                values.append(str(stat.st_mtime_ns)+':'+str(stat.st_size))
            except OSError:values.append('0')
        return hashlib.sha256('|'.join(values).encode()).hexdigest()[:16]

    @staticmethod
    def session_rtt_ms(player):
        """Linux TCP_INFO smoothed transport RTT. Not the game's own latency counter."""
        try:
            writer=player.writer
            sock=writer.get_extra_info('socket')
            if not sock or not hasattr(socket,'TCP_INFO'):return None
            stats=sock.getsockopt(socket.IPPROTO_TCP,socket.TCP_INFO,104)
            # Linux struct tcp_info: tcpi_rtt is uint32 microseconds at byte 68.
            rtt=struct.unpack_from('=I',stats,68)[0]/1000
            return round(rtt) if 0.1<=rtt<=12000 else None
        except (AttributeError,ValueError,OSError,TypeError,struct.error):return None

    def online_direct(self):
        seen=set();players=[]
        for p in self.server.sessions.values():
            account=str(getattr(p,'account','') or '')
            if (not account or not getattr(p,'initialized',False) or
                    getattr(p,'_private_gate',False) or account in seen):continue
            seen.add(account)
            players.append({'name':str(getattr(p,'name','Игрок'))[:70],
                            'account':account,'net_id':getattr(p,'net_id',None),
                            'ping_ms':self.session_rtt_ms(p)})
        return sorted(players,key=lambda row:row['name'].casefold())[:150]

    def online(self):
        return self.game(self.online_direct)

    def get(self,path,user):
        db=self.server.tg_store
        uid=user['id'];role=self.roles.role(user,self.owner);is_owner=role=='owner'
        account=db.account_for(uid)
        if path=='/api/bootstrap':
            from paid_access import status as pass_status
            pass_state, pass_expiry = pass_status(db, account) if account else ('unlinked',None)
            return {'pass_state':pass_state, 'pass_expiry':pass_expiry, 'user':user,'is_admin':role!='user','role':role,'revision':self.static_revision(),'account':account,
                    'shop_enabled':shop_enabled(),
                    'products':catalogue() if shop_enabled() else {},
                    'pending':len(db.pending(account)) if account else 0,
                    'ticket_count':len(db.tickets_for(uid)),
                    'online':len(self.online())}
        if path=='/api/live':
            result={'online':len(self.online()),'role':role,'revision':self.static_revision(),
                    'shop_enabled':shop_enabled(),'products':catalogue() if shop_enabled() else {}}
            if role!='user':result['ticket_count']=len(db.tickets())
            return result
        if path=='/api/wallet':
            return {'wallet':db.wallet(uid),'settings':wallet_settings(),
                    'welcome_case':{'opened':True,'linked':False},'case_rewards':[]}
        if path=='/api/admin/rates':
            if not is_owner:raise ApiError('Доступно только владельцу',403)
            return {'rates':get_rates(),'wallet':wallet_settings()}
        if path=='/api/tickets/upload-info':return {'max_bytes':MAX_VIDEO_BYTES,'extensions':['mp4','mov','webm'],'chunk_bytes':VIDEO_CHUNK_BYTES}
        if path=='/api/tickets':return db.tickets_for(uid)
        if path=='/api/orders':return db.orders_for(uid)
        if path=='/api/pending':return db.pending(account) if account else []
        if path=='/api/admin/overview':
            if role=='user':raise ApiError('Нет доступа',403)
            result={'players':self.online(),'tickets':db.tickets()}
            if is_owner:
                result.update({'audit':db.audit_history(30),'orders':db.latest_paid_orders(20),
                               'products':catalogue(),'shop_enabled':shop_enabled(),
                               'allowed_items':sorted(getattr(self.server,'items',{}) or SAFE_RESOURCE_ITEMS),
                               'moderators':self.roles.moderators()})
            return result
        if path=='/api/admin/moderators':
            if not is_owner:raise ApiError('Только владелец',403)
            return self.roles.moderators()
        raise ApiError('Не найдено',404)

    def post(self,path,user,body):
        uid=user['id'];db=self.server.tg_store
        role=self.roles.role(user,self.owner)
        if path=='/api/link':
            code=trimmed(body.get('code'),24)
            from tg_link_access import link_by_code
            try:
                return {'account':link_by_code(db,uid,code)}
            except ValueError as exc:
                raise ApiError(str(exc),400) from None
        if path=='/api/wallet/welcome-case':
            raise ApiError('Кейсы отключены',410)
        if path=='/api/wallet/invoice':
            raise ApiError('Пополнение только через @NextWare',403)
        if path=='/api/wallet/donate':
            if not shop_enabled():raise ApiError('Магазин выключен',403)
            settings=wallet_settings()
            def buy():
                account=db.account_for(uid)
                if not account:raise ApiError('Привяжи игровой аккаунт',403)
                key=settings['donate_key']
                if self.server.donor_has(account,key):
                    raise ApiError('Этот донат у тебя уже есть. Повторная покупка не требуется.')
                result=db.purchase_fixed_donate(uid,key,settings['donate_price'])
                # Persist entitlement on the game thread and also keep an offline grant.
                self.server.set_donor(account,key,True)
                player=next((s for s in self.server.sessions.values()
                             if s.account==account and s.initialized),None)
                if player:apply_pending(self.server,player)
                return result
            result=self.game(buy)
            return {'purchase':result,'wallet':db.wallet(uid)}
        if path=='/api/admin/wallet/credit':
            if role!='owner':raise ApiError('Только владелец может начислять монеты бота',403)
            username=trimmed(body.get('username'),40)
            amount=body.get('amount')
            request_id=trimmed(body.get('request_id'),80)
            if type(amount) is not int or not 1<=amount<=1000000:
                raise ApiError('Количество: 1–1 000 000')
            if not re.fullmatch(r'[a-zA-Z0-9_-]{8,80}',request_id):
                raise ApiError('Некорректный ID операции')
            recipient=self.roles.resolve_seen_username(username)
            result=db.credit_wallet_admin(recipient,amount,'owner:'+uid+':'+request_id)
            db.audit(uid,'botcoins @'+username+' '+str(amount),str(result['credited']))
            return {'wallet_credit':result}
        if path=='/api/admin/rates/save':
            if role!='owner':raise ApiError('Доступно только владельцу',403)
            result=set_rates(body.get('gather'),body.get('craft'))
            db.audit(uid,'server rates',str(result))
            return {'rates':result}
        if path=='/api/admin/wallet/save':
            if role!='owner':raise ApiError('Доступно только владельцу',403)
            result=set_wallet_settings(body)
            db.audit(uid,'wallet settings',result['donate_key'])
            return {'settings':result}
        if path=='/api/tickets':
            category=trimmed(body.get('category'),30)
            if category not in ('Жалоба на игрока','Ошибка игры','Покупка','Другое'):
                raise ApiError('Неизвестная категория')
            subject=trimmed(body.get('subject'),100)
            description=trimmed(body.get('message'),2500)
            player=trimmed(body.get('player'),80)
            player_id=trimmed(body.get('player_id'),80)
            video_id=trimmed(body.get('video_id'),100)
            evidence=trimmed(body.get('evidence'),300)
            if len(description)<15:raise ApiError('Описание: минимум 15 символов.')
            if category=='Жалоба на игрока':
                if not player or not player_id or not video_id:
                    raise ApiError('Для жалобы обязательны Name, ID игрока и видео.')
                if not re.fullmatch(r'[a-zA-Z0-9_-]{2,80}',player_id):
                    raise ApiError('Некорректный ID игрока')
                subject=subject or 'Жалоба на игрока: '+player
            if not subject:raise ApiError('Укажи тему обращения.')
            if video_id and not re.fullmatch(r'[a-zA-Z0-9_-]{20,40}',video_id):
                raise ApiError('Некорректный ID видео')
            if evidence and not evidence.startswith(('https://','http://')):
                raise ApiError('Ссылка на доказательство должна начинаться с https://')
            ticket=db.new_detailed_ticket(uid,category,subject,description,player,evidence,player_id,video_id)
            self.notice(self.owner,f'📨 Заявка #{ticket}\n{category} / {subject}\nName: {player} / ID: {player_id}\nВидео: {"да" if video_id else "нет"}\nTG {uid}\n{description[:900]}\nОтвет: /reply {ticket} текст')
            return {'id':ticket}
        if path=='/api/invoice':
            raise ApiError('Оплата в Mini App отключена. Напиши @NextWare',403)
        if path=='/api/claim':
            account=db.account_for(uid)
            if not account:raise ApiError('Привяжи игровой аккаунт',403)
            def deliver():
                p=next((s for s in self.server.sessions.values() if s.account==account and s.initialized),None)
                if p:apply_pending(self.server,p)
                else:sync_offline_coins(self.server,account)
                return {'pending':len(db.pending(account)), 'online':bool(p)}
            return self.game(deliver)
        if path.startswith('/api/admin/') and role=='user':
            raise ApiError('Нет доступа',403)
        if path=='/api/admin/tickets/reply':
            try:ticket_id=int(body.get('id'))
            except (TypeError,ValueError):raise ApiError('Неверный номер жалобы') from None
            reply=trimmed(body.get('reply'),2900)
            if ticket_id<1 or len(reply)<2:raise ApiError('Напиши ответ на жалобу (минимум 2 символа)')
            target=db.reply_ticket(ticket_id,reply)
            db.audit(uid,'ticket reply '+str(ticket_id),'Ответ отправлен ('+role+')')
            self.notice(target,'Ответ поддержки по обращению #'+str(ticket_id)+':\n'+reply)
            return {'id':ticket_id,'message':'Ответ отправлен'}
        if path=='/api/admin/moderators/add':
            if role!='owner':raise ApiError('Только владелец',403)
            record=self.roles.add(body.get('username',''),self.owner)
            db.audit(uid,'moderator add '+record['username'],'Модератор назначен')
            return {'moderators':self.roles.moderators()}
        if path=='/api/admin/moderators/remove':
            if role!='owner':raise ApiError('Только владелец',403)
            target=trimmed(body.get('id'),32)
            self.roles.remove(target)
            db.audit(uid,'moderator remove '+target,'Модератор удалён')
            return {'moderators':self.roles.moderators()}
        if path.startswith('/api/admin/shop/') and role!='owner':
            raise ApiError('Редактор магазина доступен только владельцу',403)
        if path=='/api/admin/shop/save':
            sku=trimmed(body.get('sku'),40)
            product=body.get('product')
            item=save_shop_product(sku,product)
            db.audit(uid,'shop save '+sku,'Товар сохранён')
            return {'sku':sku,'product':item,'products':catalogue()}
        if path=='/api/admin/shop/delete':
            sku=trimmed(body.get('sku'),40)
            remove_shop_product(sku)
            db.audit(uid,'shop delete '+sku,'Товар удалён')
            return {'products':catalogue()}
        if path=='/api/admin/shop/toggle':
            enabled=set_shop_enabled(body.get('enabled'))
            db.audit(uid,'shop '+('enable' if enabled else 'disable'),'Магазин переключён')
            return {'shop_enabled':shop_enabled()}
        if path=='/api/admin/player-action':
            action=trimmed(body.get('action'),24)
            if role=='moderator' and action not in ('ban','mute','kick'):
                raise ApiError('Модератору доступны только бан, мут и кик',403)
            account=trimmed(body.get('account'),128)
            rid=trimmed(body.get('request_id'),80)
            if not re.fullmatch(r'[a-zA-Z0-9_-]{8,80}',rid):raise ApiError('Неверный ID операции')
            if not re.fullmatch(r'[a-zA-Z0-9_.*:-]{1,128}',account):raise ApiError('Неверный ID игрока')
            if role=='moderator' and account==db.account_for(self.owner):
                raise ApiError('Модератор не может применять наказания к владельцу',403)
            reason=trimmed(body.get('reason'),180) or 'Решение администрации'
            period=trimmed(body.get('duration'),12) or '1h'
            kind=trimmed(body.get('kind'),12)
            value=trimmed(body.get('value'),64)
            amount=body.get('amount')
            q=shlex.quote
            if action in ('ban','mute'):
                duration(period) # validate before entering event loop
                command=f'{action} {q(account)} {q(period)} {q(reason)}'
            elif action=='kick':command=f'kick {q(account)} {q(reason)}'
            elif action in ('unban','unmute'):command=f'{action} {q(account)}'
            elif action=='revoke':
                if not re.fullmatch(r'[a-z0-9.*_-]{1,64}',value):raise ApiError('Неверный донат')
                command=f'revoke {q(account)} {q(value)}'
            elif action=='grant':
                if kind=='coins':
                    if type(amount) is not int or not 1<=amount<=1000000:raise ApiError('Монеты: 1–1 000 000')
                    command=f'grant {q(account)} coins {amount}'
                elif kind=='item':
                    if not self.server.canonical_item(value):raise ApiError('Предмет не найден в серверном каталоге')
                    if type(amount) is not int or not 1<=amount<=10000:raise ApiError('Ресурсы: 1–10000')
                    command=f'grant {q(account)} item {q(value)} {amount}'
                elif kind=='donate':
                    if not re.fullmatch(r'[a-z0-9.*_-]{1,64}',value):raise ApiError('Неверный донат')
                    command=f'grant {q(account)} donate {q(value)}'
                else:raise ApiError('Выбери тип награды')
            else:raise ApiError('Действие не поддерживается')
            return {'message':self.game(lambda:self.admin_execute(uid,command,rid))}
        if path=='/api/admin/execute':
            if role!='owner':raise ApiError('Нет доступа',403)
            command=trimmed(body.get('command'),600)
            request_id=trimmed(body.get('request_id'),80)
            if not re.fullmatch(r'[a-zA-Z0-9_-]{8,80}',request_id):raise ApiError('Неверный ID действия')
            return {'message':self.game(lambda:self.admin_execute(uid,command,request_id))}
        raise ApiError('Не найдено',404)

    def admin_execute(self,uid,command,request_id):
        """Allowlisted GAME commands ONLY; never execute OS commands."""
        parts=shlex.split(command)
        if not parts:raise ApiError('Введи команду')
        cmd=parts[0].lower().lstrip('/')
        args=parts[1:]
        if uid!=self.owner and cmd not in ('ban','mute','kick'):
            raise ApiError('Модератору разрешены только бан, мут и кик',403)
        db=self.server.tg_store;s=self.server
        if cmd=='help':
            return 'online, rates, tickets, balance ID, grant ID coins N, grant ID item NAME N, grant ID donate KEY, revoke ID KEY, ban ID 7d причина, unban ID, mute ID 1h причина, unmute ID, kick ID причина, announce текст, save, reply TICKET текст'
        if cmd=='online':return 'Онлайн: '+', '.join(p['name'] for p in self.online_direct())[:1200]
        if cmd=='rates':
            from config import RATE_GATHER
            return 'GATHER x'+str(get_rates()['gather'])
        if cmd=='tickets':return '\n'.join(f'#{t["id"]} {t["message"][:75]}' for t in db.tickets()) or 'Нет обращений'
        if cmd=='balance':
            if len(args)!=1:raise ApiError('balance PLAYFAB_ID')
            record=s.store._record(args[0]);return f'{args[0]}: {record.get("coins",0)} монет'
        if cmd=='grant':
            if len(args)<3:raise ApiError('grant PLAYFAB_ID coins N | item NAME N | donate KEY')
            account,kind=args[:2]
            if kind=='coins' and len(args)==3:amount=int(args[2]);value='coins'
            elif kind=='item' and len(args)==4:
                value=s.canonical_item(args[2]);amount=int(args[3])
                if not s.canonical_item(value):raise ApiError('Предмет отсутствует в каталоге')
            elif kind=='donate' and len(args)==3:
                value=args[2].lower();amount=1
                if not re.fullmatch(r'[a-z0-9.*_-]{1,64}',value):raise ApiError('Неверное имя доната')
            else:raise ApiError('Неверные аргументы grant')
            gid,created=db.grant(account,kind,value,amount,'webadmin:'+str(uid)+':'+request_id)
            if kind=='donate' and created:s.set_donor(account,value,True)
            p=next((p for p in s.sessions.values() if p.account==account and p.initialized),None)
            if p:apply_pending(s,p)
            elif kind=='coins':sync_offline_coins(s,account)
            result=f'Начисление #{gid} для {account} '+('создано' if created else 'уже существует')
        elif cmd=='revoke' and len(args)==2:
            db.revoke_pending_donation(args[0],args[1]);s.set_donor(args[0],args[1],False)
            result='Донат отозван: '+args[0]
        elif cmd in ('ban','mute') and len(args)>=3:
            account=args[0];expires=duration(args[1]);reason=' '.join(args[2:])[:300]
            if cmd=='ban':
                p=next((p for p in s.sessions.values() if p.account==account),None)
                s.punish(p,'ban',reason,expires,by='Telegram Web',by_account='TG-WEB:'+uid,account=account)
            else:
                s.load_mutes()[account]={'reason':reason,'expires':expires,'by':'TG-WEB:'+uid}
                s.save_mutes();s.announce_punish(f'Telegram Web замутил {account}. Причина: {reason}')
                from moderation_v2 import moderation_audit
                moderation_audit(HERE, 'mute', 'Telegram Web', 'TG-WEB:'+uid, account, account, reason, expires)
            result=f'{cmd}: {account}'
        elif cmd=='unban' and len(args)==1:
            entry=s.load_bans().pop(args[0],None)
            if entry is None:raise ApiError('Бан не найден')
            s.save_bans()
            if isinstance(entry,dict):asyncio.create_task(s.playfab_unban(args[0],entry.get('pf') or []))
            result='Бан снят: '+args[0]
        elif cmd=='unmute' and len(args)==1:
            s.load_mutes().pop(args[0],None);s.save_mutes()
            result='Мут снят: '+args[0]
        elif cmd=='kick' and args:
            p=next((p for p in s.sessions.values() if p.account==args[0]),None)
            if not p:raise ApiError('Игрок не онлайн')
            s.punish(p,'kick',' '.join(args[1:]) or 'Решение администратора',by='Telegram Web',by_account='TG-WEB:'+uid)
            result='Игрок отключён: '+args[0]
        elif cmd=='save' and not args:
            s.save_world(force=True);result='Мир сохранён'
        elif cmd=='announce' and args:
            s.announce_punish(' '.join(args)[:500]);result='Объявление отправлено'
        elif cmd=='reply' and len(args)>=2:
            target=db.reply_ticket(int(args[0]),' '.join(args[1:])[:3000]);result='Ответ отправлен: '+args[0]
            self.notice(target,'Ответ поддержки по обращению #'+args[0]+':\n'+' '.join(args[1:])[:3000])
        else:raise ApiError('Команда не поддерживается. Напиши help.')
        db.audit(uid,command[:600],result)
        LOG.warning('MINIAPP ADMIN %s command=%s',uid,cmd)
        return result


def start_webapp(server, loop):
    token=(os.environ.get('TG_BOT_TOKEN') or os.environ.get('TELEGRAM_BOT_TOKEN') or '').strip()
    if not token:
        LOG.info('Mini App disabled: no TG_BOT_TOKEN')
        return None
    app=MiniApp(server,loop,token,os.environ.get('TG_OWNER_ID',''))
    app.start()
    return app
