"""Delegated mail access using registered desktop clients and a loopback PKCE callback."""
import base64
import hashlib
import hmac
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

AUTHORITY = 'https://login.microsoftonline.com/common/oauth2/v2.0/'
SCOPES = 'offline_access https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send'


PROVIDERS = {
    'ms_oauth': ('Microsoft', AUTHORITY + 'authorize', AUTHORITY + 'token', SCOPES),
    'google_oauth': ('Google', 'https://accounts.google.com/o/oauth2/v2/auth',
                     'https://oauth2.googleapis.com/token', 'https://mail.google.com/'),
}


def client_id(provider):
    name = PROVIDERS[provider][0]
    value = os.environ.get(f'SALES_MANAGER_{name.upper()}_CLIENT_ID', '').strip()
    if not value:
        raise ValueError(f'Администратору приложения нужно настроить регистрацию OAuth2 у {name}.')
    return value


def tokens(provider, fields, tls):
    name, _, endpoint, scope = PROVIDERS[provider]
    data = {**fields, 'client_id': client_id(provider)}
    if provider == 'ms_oauth':
        data['scope'] = scope
    elif secret := os.environ.get('SALES_MANAGER_GOOGLE_CLIENT_SECRET'):
        data['client_secret'] = secret
    with httpx.Client(verify=tls, timeout=15, trust_env=False) as client:
        response = client.post(endpoint, data=data)
        if response.status_code != 200:
            raise RuntimeError(f'{name} отклонил авторизацию. Подключите ящик повторно и разрешите доступ к почте.')
        data = response.json()
        if not data.get('access_token'):
            raise RuntimeError(f'{name} не предоставил доступ к почте.')
        return data


def authorize(provider, email, tls, cancel):
    name, endpoint, _, scope = PROVIDERS[provider]
    registered = client_id(provider)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    result = {}
    class Callback(BaseHTTPRequestHandler):
        timeout = 2

        def log_message(self, *_):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            fields = parse_qs(path.query)
            if path.path != '/' or not hmac.compare_digest(fields.get('state', [''])[0], state):
                self.send_error(400)
                return
            result.update(fields)
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=UTF-8')
            self.end_headers()
            self.wfile.write('Можно закрыть вкладку и вернуться в программу.'.encode())

    with HTTPServer(('127.0.0.1', 0), Callback) as server:
        server.timeout = .3
        host = 'localhost' if provider == 'ms_oauth' else '127.0.0.1'
        redirect = f'http://{host}:{server.server_port}/'
        params = dict(client_id=registered, response_type='code', redirect_uri=redirect, scope=scope,
                      state=state, login_hint=email, code_challenge_method='S256', code_challenge=challenge)
        if provider == 'google_oauth':
            params.update(access_type='offline', prompt='consent')
        url = endpoint + '?' + urlencode(params)
        if not webbrowser.open(url):
            raise RuntimeError(f'Не удалось открыть браузер для входа {name}.')
        until = time.monotonic() + 180
        while not result and not cancel.is_set() and time.monotonic() < until:
            server.handle_request()
    if cancel.is_set() or not result.get('code'):
        raise RuntimeError(f'Вход {name} отменён или время ожидания истекло.')
    data = tokens(provider, dict(grant_type='authorization_code', code=result['code'][0],
                       redirect_uri=redirect, code_verifier=verifier), tls)
    if not data.get('refresh_token'):
        raise RuntimeError(f'{name} не разрешил возобновление доступа. Проверьте согласие на автономный доступ.')
    return data
