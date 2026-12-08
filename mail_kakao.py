"""Kakao OAuth and KakaoTalk self-message transport."""

from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
import sqlite3
from time import monotonic, time
from urllib.parse import parse_qs, urlencode, urlsplit


CALLBACK = "http://localhost:8765/kakao/callback"
TEXT_LIMIT = 200
TOKEN_DB = Path(".mail-agent/kakao-auth.sqlite3")


def post_form(host, path, fields, access_token=None):
    headers = {"Content-Type": "application/x-www-form-urlencoded;charset=utf-8"}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    conn = http.client.HTTPSConnection(host, timeout=10)
    try:
        conn.request("POST", path, urlencode(fields), headers)
        response = conn.getresponse()
        try:
            payload = json.loads(response.read(65_536))
        except (ValueError, UnicodeError):
            payload = {}
        return response.status, payload if isinstance(payload, dict) else {}
    finally:
        conn.close()


class KakaoAuthError(ValueError):
    pass


class KakaoAccount:
    def __init__(self, rest_api_key, client_secret=None, token_db=TOKEN_DB):
        self.key = rest_api_key.strip()
        self.secret = client_secret
        self.token_db = token_db
        if not self.key:
            raise ValueError("[kakao]의 rest_api_key를 설정하세요.")

    def _db(self):
        self.token_db.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.token_db, timeout=15)
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS kakao_tokens (
                    app_key TEXT PRIMARY KEY, access TEXT NOT NULL,
                    refresh TEXT NOT NULL, expires REAL NOT NULL
                )
            """)
        except sqlite3.Error:
            db.close()
            raise
        return db

    def _request_token(self, db, fields, fallback_refresh=None):
        fields["client_id"] = self.key
        if self.secret:
            fields["client_secret"] = self.secret
        status, data = post_form("kauth.kakao.com", "/oauth/token", fields)
        if status == 429 or status >= 500:
            raise OSError("카카오 토큰 서버에 일시적인 오류가 발생했습니다.")
        if status != 200:
            raise KakaoAuthError("카카오 토큰 요청이 거부됐습니다. REST API 키, 시크릿과 로그인 설정을 확인한 뒤 kakao-connect를 실행하세요.")
        scope = data.get("scope")
        if isinstance(scope, str) and "talk_message" not in scope.split():
            raise KakaoAuthError("카카오톡 메시지 전송 권한(talk_message)에 동의해야 합니다.")
        access = data.get("access_token")
        refresh = data.get("refresh_token") or fallback_refresh
        expires = data.get("expires_in")
        if not access or not refresh or type(expires) is not int or expires <= 0:
            raise KakaoAuthError("카카오 토큰 응답을 확인할 수 없습니다.")
        db.execute("INSERT OR REPLACE INTO kakao_tokens VALUES (?, ?, ?, ?)",
                   (self.key, access, refresh, time() + expires))
        return access

    def connect(self):
        code = authorize(self.key)
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._request_token(db, {"grant_type": "authorization_code", "code": code,
                                     "redirect_uri": CALLBACK})

    def access_token(self, rejected=None):
        if not self.token_db.is_file():
            raise KakaoAuthError("먼저 kakao-connect로 카카오 계정을 연결하세요.")
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            record = db.execute("SELECT access, refresh, expires FROM kakao_tokens WHERE app_key = ?",
                                (self.key,)).fetchone()
            if record is None:
                raise KakaoAuthError("현재 카카오 앱 키로 kakao-connect를 실행하세요.")
            access, refresh, expires = record
            if expires > time() + 30 and access != rejected:
                return access
            return self._request_token(db, {"grant_type": "refresh_token", "refresh_token": refresh},
                                       fallback_refresh=refresh)


def authorize(rest_api_key):
    state = secrets.token_urlsafe(32)
    callback = urlsplit(CALLBACK)
    query = urlencode({"client_id": rest_api_key, "redirect_uri": CALLBACK,
                       "response_type": "code", "scope": "talk_message", "state": state})
    result = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            target = urlsplit(self.path)
            params = parse_qs(target.query)
            if target.path != callback.path:
                self.send_error(404)
                return
            if params.get("state") != [state]:
                self.send_error(400, "Invalid OAuth state")
                return
            result["code"] = params.get("code", [""])[0]
            message = ("카카오 로그인 응답을 받았습니다. PowerShell에서 연결 결과를 확인하세요."
                       if result["code"] else "카카오 로그인이 취소되었거나 동의하지 않았습니다.")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(message.encode("utf-8"))

    try:
        server = HTTPServer(("127.0.0.1", callback.port), CallbackHandler)
    except OSError as error:
        raise ValueError(f"카카오 로그인 콜백 포트 {callback.port}를 열 수 없습니다.") from error
    with server:
        print("이 PC의 브라우저에서 아래 링크를 열고 카카오톡 메시지 전송에 동의하세요.", flush=True)
        print(f"https://kauth.kakao.com/oauth/authorize?{query}", flush=True)
        deadline = monotonic() + 300
        server.timeout = 1
        while not result and monotonic() < deadline:
            server.handle_request()
    if not result.get("code"):
        raise KakaoAuthError("카카오 로그인 동의가 완료되지 않았습니다. kakao-connect를 다시 실행하세요.")
    return result["code"]


def make_kakao_sender(account, link_url):
    link = urlsplit(link_url)
    if link.scheme != "https" or not link.hostname or link.username or link.password:
        raise ValueError("[kakao]의 link_url에 앱에 등록한 HTTPS 주소를 지정하세요.")
    account.access_token()

    def send(_notification_id, text):
        if len(text) > TEXT_LIMIT:
            text = text[:TEXT_LIMIT - 1] + "…"
        template = {
            "object_type": "text",
            "text": text,
            "link": {"web_url": link_url, "mobile_web_url": link_url},
            "button_title": "자세히 보기",
        }
        fields = {"template_object": json.dumps(template, ensure_ascii=False)}
        try:
            access = account.access_token()
            status, data = post_form("kapi.kakao.com", "/v2/api/talk/memo/default/send", fields, access)
            if status == 401:
                access = account.access_token(rejected=access)
                status, data = post_form("kapi.kakao.com", "/v2/api/talk/memo/default/send", fields, access)
        except KakaoAuthError:
            return 401, 0
        if 200 <= status < 300:
            return (status, 0) if data.get("result_code") == 0 else (502, 0)
        return status, 0

    return send
