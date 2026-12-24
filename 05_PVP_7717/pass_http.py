"""HTTPS-facing V3 redeem endpoint. Bind to loopback; reverse proxy over HTTPS.

POST /pass/redeem {"key":"XXXX-...","ticket":"PlayFab SessionTicket"}
PlayFab ticket is verified server-side. No client-supplied PlayFab ID is trusted.
"""
import asyncio
import json
import logging
import os
import threading
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pass_keys import initialize, redeem, validate_unused


LOG=logging.getLogger('pass_http')


def resolve_playfab_account(game_server, login):
    """Resolve nickname or PlayFab ID using PlayFab Admin, never local guesses.

    Returns a verified canonical PlayFabId, or None when neither lookup exists.
    """
    import urllib.error
    login=str(login).strip()
    if not 1<=len(login)<=100 or any(ord(ch)<32 for ch in login):
        raise ValueError('Неверный ник или PlayFab ID')
    # PlayFabId takes precedence when both an ID and someone's nickname match.
    for field in ('PlayFabId','TitleDisplayName'):
        try:
            data=game_server._playfab_admin_call('Admin/GetUserAccountInfo', {field:login})
        except urllib.error.HTTPError as exc:
            if exc.code in (400,404):
                continue  # Unknown account is a normal PlayFab API failure.
            raise
        user=(data.get('data') or {}).get('UserInfo') or {}
        account=user.get('PlayFabId')
        if isinstance(account,str) and account.strip():
            return account.strip()
    return None


def _backend_error(game_server):
    """Report readiness without preventing the HTTP listener from starting.

    A failed PlayFab/SQLite configuration must produce actionable HTTP 503 JSON
    rather than nginx 502 (connection refused) and must not consume any keys.
    """
    store = getattr(game_server, 'tg_store', None)
    if store is None:
        return 'sqlite_unavailable'
    try:
        initialize(store)
    except Exception:
        LOG.exception('PASS API: SQLite key tables are unavailable')
        return 'sqlite_unavailable'
    try:
        if not game_server._playfab_secret():
            return 'playfab_secret_missing'
        from config import PLAYFAB_TITLE_ID
        if not PLAYFAB_TITLE_ID:
            return 'playfab_title_missing'
    except Exception:
        LOG.exception('PASS API: PlayFab configuration check failed')
        return 'playfab_config_error'
    return None


def start_pass_api(game_server):
    if os.environ.get('REVOKED_PASS_API_ENABLE','1')!='1':
        LOG.warning('PASS API explicitly disabled via REVOKED_PASS_API_ENABLE')
        return None
    # Bind the health endpoint even if a backend dependency is unavailable.
    # Previously the function returned before binding, causing HTTP 502.
    host='127.0.0.1'
    port=int(os.environ.get('REVOKED_PASS_API_PORT','8766'))
    throttle={}
    guard=threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version='RevokedPass/3'
        def log_message(self, fmt,*args):
            LOG.info('PASS HTTP %s '+fmt,self.client_address[0],*args)
        def reply(self, status, payload):
            raw=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Length',str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        def do_GET(self):
            if self.path=='/pass/health':
                issue=_backend_error(game_server)
                return self.reply(503 if issue else 200, {
                    'ok':not bool(issue),
                    'service':'revoked-pass-v4',
                    **({'error':issue} if issue else {})
                })
            if self.path=='/pass/ui':
                page=(__import__('pathlib').Path(__file__).resolve().parent/'pass_login.html').read_bytes()
                self.send_response(200)
                self.send_header('Content-Type','text/html; charset=utf-8')
                self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'self'")
                self.send_header('Cache-Control','no-store')
                self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Content-Length',str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return
            return self.reply(404,{'ok':False,'error':'not_found'})
        def do_POST(self):
            if self.path not in ('/pass/redeem','/pass/redeem-claim','/pass/redeem-account'):return self.reply(404,{'ok':False,'error':'not_found'})
            issue=_backend_error(game_server)
            if issue:
                return self.reply(503,{'ok':False,'error':issue})
            ip=self.client_address[0]
            # Nginx forwards every request from 127.0.0.1. Rate-limit the
            # original client address, but trust this header ONLY on loopback.
            if ip in ('127.0.0.1','::1'):
                import ipaddress
                forwarded=self.headers.get('X-Real-IP','').strip()
                try:
                    ip=str(ipaddress.ip_address(forwarded))
                except ValueError:
                    pass
            now=time.monotonic()
            with guard:
                # Fixed 60-second window, at most ten activation attempts per source IP.
                prev,count=throttle.get(ip,(now,0))
                if now-prev>60:prev,count=now,0
                throttle[ip]=(prev,count+1)
                if len(throttle)>10000:
                    for addr, (started,_) in list(throttle.items()):
                        if now-started>120:throttle.pop(addr,None)
                allowed=count<10
            if not allowed:return self.reply(429,{'ok':False,'error':'rate_limited'})
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 2<=size<=2048:return self.reply(413,{'ok':False,'error':'invalid_size'})
                if 'application/json' not in self.headers.get('Content-Type',''):
                    return self.reply(415,{'ok':False,'error':'json_required'})
                data=json.loads(self.rfile.read(size).decode('utf-8'))
                if not isinstance(data,dict):raise ValueError('invalid json')
                code=data.get('key')
                if not isinstance(code,str) or len(code)>32:
                    raise ValueError('invalid key')
                if self.path=='/pass/redeem-account':
                    login=data.get('login')
                    if not isinstance(login,str) or not 1<=len(login.strip())<=100:
                        raise ValueError('invalid login')
                elif self.path=='/pass/redeem-claim':
                    claim=data.get('claim')
                    if not isinstance(claim,str) or not __import__('re').fullmatch(r'[0-9A-Fa-f]{10}',claim):
                        raise ValueError('invalid claim')
                else:
                    ticket=data.get('ticket')
                    if not isinstance(ticket,str) or not 8<=len(ticket)<=1024:
                        raise ValueError('invalid ticket')
            except (ValueError,UnicodeError,json.JSONDecodeError):
                return self.reply(400,{'ok':False,'error':'invalid_request'})
            try:
                if self.path=='/pass/redeem-account':
                    validate_unused(game_server.tg_store,code)
                    account=resolve_playfab_account(game_server,login)
                    if account is None:
                        return self.reply(404,{'ok':False,'error':'account_not_found'})
                elif self.path=='/pass/redeem-claim':
                    # The claim was minted after the game verified the PlayFab ticket.
                    # Never trust account or nickname supplied by the client.
                    with game_server.tg_store._session() as db:
                        row=db.execute('SELECT account FROM access_v2_claim_codes WHERE code=? AND expires>?',
                                       (claim.upper(),time.time())).fetchone()
                    if row is None:
                        return self.reply(401,{'ok':False,'error':'Код входа истёк или неверен. Зайди в игру ещё раз.'})
                    account=row['account']
                else:
                    # Original API for compatible Unity clients with PlayFab SessionTicket.
                    account=game_server._playfab_verify_sync(ticket)
                    if not account:return self.reply(401,{'ok':False,'error':'invalid_playfab_ticket'})
                requested_id=data.get('playfab_id') if self.path!='/pass/redeem-account' else None
                if requested_id and (not isinstance(requested_id,str) or requested_id.strip()!=account):
                    return self.reply(403,{'ok':False,'error':'PlayFab ID не совпадает с подтверждённым аккаунтом'})
                if game_server.ban_reason(account):
                    return self.reply(403,{'ok':False,'error':'account_banned'})
                expiry,already=redeem(game_server.tg_store,code,account)
                if self.path=='/pass/redeem-claim':
                    with game_server.tg_store._session() as db:
                        db.execute('DELETE FROM access_v2_claim_codes WHERE code=? AND account=?',
                                   (claim.upper(),account))
                return self.reply(200,{'ok':True,'expires':expiry,'already_used':already})
            except ValueError as exc:
                return self.reply(400,{'ok':False,'error':str(exc)[:120]})
            except Exception:
                LOG.exception('PASS activation backend failure')
                return self.reply(503,{'ok':False,'error':'try_later'})

    try:
        httpd=ThreadingHTTPServer((host,port),Handler)
    except OSError:
        LOG.exception('PASS API cannot listen on %s:%s; check whether port is occupied',host,port)
        raise
    httpd.daemon_threads=True
    thread=threading.Thread(target=httpd.serve_forever,name='revoked-pass-http',daemon=True)
    thread.start()
    issue=_backend_error(game_server)
    if issue:
        LOG.error('PASS API listening on %s:%s but activation unavailable: %s',host,port,issue)
    else:
        LOG.info('PASS API ready http://%s:%s (HTTPS via nginx required)',host,port)
    return httpd
