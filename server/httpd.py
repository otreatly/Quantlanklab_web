"""HTTPS workspace and the authenticated browser serial endpoint."""
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import threading
from time import monotonic
from urllib.parse import urlsplit

from .store import Rejected, SESSION
from .compatibility import source_stamp
from .desktop_source import DesktopSource, source_root
from .browser_serial import exchange


ROOT = Path(__file__).resolve().parent.parent
FILES = {"/": ("web/index.html", "text/html; charset=utf-8"),
         "/app.js": ("web/app.js", "text/javascript; charset=utf-8"),
         "/native-view.js": ("web/native-view.js", "text/javascript; charset=utf-8"),
         "/browser-device.js": ("web/browser-device.js", "text/javascript; charset=utf-8"),
         "/style.css": ("web/style.css", "text/css; charset=utf-8")}
FRAME = "/python-frame.html"
PYTHON_FILES = {
    "browser-python.js":"text/javascript", "python-frame.html":"text/html", "python-frame.js":"text/javascript",
    "python-worker.js":"text/javascript", "python/pyodide.js":"text/javascript", "python/pyodide.asm.js":"text/javascript",
    "python/pyodide.asm.wasm":"application/wasm", "python/python_stdlib.zip":"application/zip",
    "python/pyodide-lock.json":"application/json", "python/LICENSE.txt":"text/plain",
    "python/numpy-2.0.2-cp312-cp312-pyodide_2024_0_wasm32.whl":"application/octet-stream",
}
PYTHON_ASSETS = {"/" + name.replace("python/", "python/0.27.7/"): ("web/" + name, mime)
                 for name, mime in PYTHON_FILES.items()}
FILES.update(PYTHON_ASSETS)
MAX_BODY = 1024 * 1024
DEVICE_UPDATE = "设备接口已更新，暂不能启动板卡操作。"


def loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def validate_origin(origin):
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in "\\?#%" for c in origin):
        raise ValueError("网址含空白或无效字符，请填写完整的网站地址。")
    url = urlsplit(origin)
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.password is not None or url.path not in ("", "/") or url.query or url.fragment
            or (url.scheme == "http" and not loopback(url.hostname))):
        raise ValueError("公开地址应为 HTTPS 源地址；HTTP 仅限本机回环地址。")
    host = url.hostname
    if url.netloc.startswith("["):
        if not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", url.netloc):
            raise ValueError("IPv6 地址或端口无效。")
        host = f"[{ipaddress.IPv6Address(host).compressed}]"
    else:
        host = host.encode("idna").decode("ascii").lower()
        if not re.fullmatch(r"[a-z0-9.-]+", host):
            raise ValueError("请核对网站域名。")
    try:
        port = url.port
    except ValueError:
        raise ValueError("端口须为 1 至 65535 的整数。") from None
    if port == 0 or url.netloc.endswith(":"):
        raise ValueError("端口须为 1 至 65535 的整数。")
    default_port = 443 if url.scheme == "https" else 80
    suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{url.scheme}://{host}{suffix}"


class Service(ThreadingHTTPServer):
    # server_close() waits for accepted HTTP handlers before revoking their sessions.
    daemon_threads = False
    request_queue_size = 64
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def __init__(self, address, store, origin=None, *, tls_context=None, local_subnet=None):
        if not loopback(address[0]) and not origin and not tls_context:
            raise ValueError("对外监听时须配置 TANK_WEB_ORIGIN，并通过 HTTPS 反向代理访问。")
        if tls_context and (local_subnet is None or ipaddress.ip_address(address[0]) not in local_subnet):
            raise ValueError("请重新选择总机的局域网网卡。")
        self.tls_context = tls_context
        self.local_subnet = local_subnet
        self.origin = validate_origin(origin) if origin else None
        self.instance_id = secrets.token_hex(16)
        self.store = store
        self.desktop = None
        self.help_reader = None
        self.source_lock = threading.RLock()
        self.direct_sessions = set()
        self.views = {}
        self.source_stop = threading.Event()
        self.source_watcher = None
        self.source_revision = self.instance_id
        self.source_notice = self.source_detail = ""
        super().__init__(address, Handler, bind_and_activate=False)
        try:
            self.server_bind()
            self.source_root = source_root()
            stamp = source_stamp(self.source_root)
            self.desktop = DesktopSource(self.source_root, strict=False)
            if source_stamp(self.source_root) != stamp:
                raise ValueError("绿色版正在保存，请在保存完成后开启发布。")
            self.loaded_stamp = stamp
            self.set_device_status()
            if tls_context:
                self.origin = validate_origin(f"https://{address[0]}:{self.server_port}")
            self.server_activate()
            self.source_watcher = threading.Thread(target=self.watch_source, args=(stamp,), name="portable-source", daemon=True)
            self.source_watcher.start()
        except BaseException:
            self.server_close()
            raise

    def verify_request(self, request, client_address):
        return self.local_subnet is None or ipaddress.ip_address(client_address[0]) in self.local_subnet

    def process_request_thread(self, request, client_address):
        # A stalled TLS handshake must not block the accept loop or the pause button.
        if self.tls_context is not None:
            try:
                request.settimeout(5)
                request = self.tls_context.wrap_socket(request, server_side=True)
            except OSError:
                request.close()
                return
        super().process_request_thread(request, client_address)

    def server_bind(self):
        # Windows SO_REUSEADDR permits two publishers on the same listening port.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def watch_source(self, initial_stamp):
        observed = failed = initial_stamp if self.desktop is None else None
        root = self.source_root
        while not self.source_stop.wait(2):
            try:
                self.expire_views()
                stamp = source_stamp(root)
                if stamp == self.loaded_stamp:
                    observed = failed = None
                    self.set_device_status()
                    continue
                if stamp != observed:
                    observed, failed = stamp, None
                    if self.desktop is not None:
                        self.source_notice = self.source_detail = "正在载入绿色版更新。当前实验结束后自动切换。"
                    continue
                if failed == stamp or self.using_native_io():
                    continue
                next_source = DesktopSource(root, strict=False)
                try:
                    with self.source_lock:
                        if (self.source_stop.is_set() or self.using_native_io()
                                or source_stamp(root) != stamp):
                            continue
                        old, self.desktop = self.desktop, next_source
                        reader, self.help_reader = self.help_reader, None
                        next_source = None
                        self.loaded_stamp = stamp
                        self.source_revision = secrets.token_hex(16)
                        self.set_device_status()
                    if old is not None:
                        old.close()
                    if reader is not None:
                        reader.close()
                finally:
                    if next_source is not None:
                        next_source.close()
            except ValueError as exc:
                failed = observed
                self.source_notice = "绿色版更新尚未载入，暂不能启动新实验。"
                self.source_detail = str(exc)
            except (OSError, sqlite3.Error):
                self.source_notice = self.source_detail = "暂时无法核对绿色版或使用状态，正在重试。"

    def set_device_status(self):
        self.source_detail = self.desktop.interface_detail
        self.source_notice = DEVICE_UPDATE if self.source_detail else ""

    def using_native_io(self):
        with self.source_lock:
            return bool(self.direct_sessions) or any(getattr(w,"calibrating",False) for w,_,_ in self.views.values())

    def expire_views(self, sid=None, *, all_views=False):
        with self.source_lock:
            keys = [key for key, (worker, last, revision) in self.views.items() if all_views or
                    (sid is not None and key[0] == sid) or revision != self.source_revision or
                    (monotonic() - last > 90 and not worker.lock.locked())]
            retired = [self.views.pop(key)[0] for key in keys]
        for worker in retired:
            worker.close()

    def view_call(self, sid, body):
        ident, action = body.get("view"), body.get("action")
        if (not isinstance(ident,str) or not re.fullmatch("[a-f0-9]{32}",ident)
                or action not in ("configure","open","poll","upload","reset-plot","live","close")
                or not isinstance(body.get("data"),dict)):
            raise Rejected(400,"窗口请求无效。")
        key = sid, ident
        retired = []
        with self.source_lock:
            if not self.desktop or self.source_stop.is_set():
                raise Rejected(503, "发布已暂停。")
            found = self.views.get(key)
            if not found:
                if action == "close": return {}
                if action != "configure": raise Rejected(409, "窗口会话已结束，请重新打开。")
                data = body["data"]
                client, pane = data.get("client"), data.get("pane")
                if not isinstance(client,str) or not re.fullmatch("[0-9a-f]{32}",client) or pane not in ("workbench","live","tab","calibration","plot","result"):
                    raise Rejected(400,"工作台窗口标识无效。")
                stale = [item for item,(other,_,_) in self.views.items() if item[0] == sid and
                         (other.client,other.pane) == (client,pane)]
                for item in stale:
                    retired.append(self.views.pop(item)[0])
                if sum(1 for item in self.views if item[0] == sid) >= 12:
                    raise Rejected(409, "请先关闭其他已打开的工作台窗口。")
                worker = DesktopSource(self.source_root, pane=True)
                worker.client,worker.pane = client,pane
            else:
                worker = found[0]
            if action == "close":
                self.views.pop(key,None)
            else:
                self.views[key] = worker, monotonic(), self.source_revision
        for other in retired:
            other.close()
        if action == "close":
            worker.close()
            return {}
        try:
            payload=body["data"]
            if action in ("configure","poll","open"):
                payload={**payload,"deviceNotice":self.source_notice}
            result=worker.call(action, payload) or {}
            if "calibrating" in result:
                worker.calibrating=result["calibrating"]
            with self.source_lock:
                current=self.views.get(key)
                if current and current[0] is worker:
                    self.views[key]=(worker,monotonic(),current[2])
            return result
        except ValueError as exc:
            raise Rejected(400,str(exc)) from None
        except OSError:
            with self.source_lock:
                self.views.pop(key,None)
            worker.close()
            raise Rejected(503,"原版窗口无法响应，请重新打开。") from None

    def source_call(self, action, payload):
        with self.source_lock:
            if self.source_stop.is_set():
                raise Rejected(503, "总机已暂停发布。")
            worker = self.desktop
            if worker is None and action == "help":
                if self.help_reader is None or self.help_reader.proc.poll() is not None:
                    if self.help_reader is not None:
                        self.help_reader.close()
                    self.help_reader = DesktopSource(self.source_root, help_only=True)
                worker = self.help_reader
        if worker is None:
            raise Rejected(503, "发布已暂停。")
        try:
            return worker.call(action, payload)
        except (OSError, ValueError):
            replacement = self.desktop
            if replacement is None or replacement is worker:
                raise
            # A reader which arrived during an idle swap may retry this stateless operation.
            return replacement.call(action, payload)

    def server_close(self):
        self.source_stop.set()
        self.expire_views(all_views=True)
        if self.source_watcher:
            self.source_watcher.join()
        try:
            super().server_close()
        finally:
            with self.source_lock:
                workers = self.desktop, self.help_reader
                self.desktop = self.help_reader = None
            for worker in workers:
                if worker is not None:
                    worker.close()

    def pause_publication(self):
        """Called by the publisher outside the serve_forever thread, before it allows resume."""
        self.shutdown()
        self.server_close()
        self.store.end_publication()


class Handler(BaseHTTPRequestHandler):
    disable_nagle_algorithm = True
    server_version = "TankWeb"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_request(self, code="-", size="-"):
        if code == 200 and self.path in ("/api/state","/api/view"):
            return
        super().log_request(code, size)

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError,ConnectionAbortedError,BrokenPipeError):
            pass

    def reply(self, status, content, mime, cookie=None, *, etag=None):
        self.send_response(status)
        if self.close_connection: self.send_header("Connection","close")
        self.send_header("Content-Type", mime)
        if status != 304:
            self.send_header("Content-Length", str(len(content)))
        if etag is not None:
            self.send_header("ETag", '"' + etag + '"')
        path = self.path.split("?", 1)[0]
        cached = status == 200 and path in PYTHON_ASSETS and path.startswith("/python/0.27.7/")
        self.send_header("Cache-Control", "public, max-age=31536000, immutable" if cached else "no-store")
        if self.path == "/" and status == 200:
            self.send_header("X-Workbench-Instance", self.server.instance_id)
        self.send_header("X-Content-Type-Options", "nosniff")
        if path != FRAME:
            self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if path == FRAME and status == 200:
            origin = self.browser_origin()
            policy = (f"sandbox allow-scripts; default-src 'none'; script-src {origin}/python-frame.js {origin}/python-worker.js "
                      f"{origin}/python/ 'wasm-unsafe-eval'; worker-src blob:; connect-src {origin}/python/; "
                      f"frame-ancestors {origin}; form-action 'none'; base-uri 'none'")
        else:
            policy = ("default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                      "img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("Content-Security-Policy", policy)
        if status == 200 and path in PYTHON_ASSETS and path != FRAME:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cross-Origin-Resource-Policy", "cross-origin")
        if cookie is not None:
            secure = "; Secure" if (self.server.origin or "").startswith("https://") else ""
            self.send_header("Set-Cookie", f"tank_session={cookie}; HttpOnly; SameSite=Strict; Path=/; "
                                          f"Max-Age={SESSION if cookie else 0}{secure}")
        self.end_headers()
        self.wfile.write(content)

    def payload(self):
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
            raise Rejected(400, "请求体长度无效")
        if self.headers.get_content_type() != "application/json":
            raise Rejected(415, "请求需要 JSON")
        try:
            size = int(self.headers["Content-Length"])
        except ValueError:
            raise Rejected(400, "请求体长度无效") from None
        if not 0 < size <= MAX_BODY:
            raise Rejected(413, "请求体大小超出限制")
        try:
            body = self.rfile.read(size)
            self.body_consumed = True
            if len(body) != size:
                raise ValueError
            def invalid(_):
                raise ValueError
            value = json.loads(body.decode("utf-8"), parse_constant=invalid)
            if not isinstance(value, dict):
                raise ValueError
            # Reject invalid surrogate characters and overflowing JSON numbers before storing them.
            json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, UnicodeError, RecursionError):
            raise Rejected(400, "无效 JSON 请求") from None
        return value

    def session_cookie(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        return cookies["tank_session"].value if "tank_session" in cookies else ""

    def browser_origin(self):
        origin = self.server.origin
        if not origin:
            # Only accept local Host values in development, including browser localhost aliases.
            host = self.headers.get("Host", "")
            try:
                origin = validate_origin("http://" + host)
                url = urlsplit(origin)
                valid = (url.port or 80) == self.server.server_port and "/" not in host
            except ValueError:
                raise Rejected(403, "本机服务地址无效") from None
            if not valid:
                raise Rejected(403, "本机服务地址无效")
        # A shared landing-page link can be opened from another site.
        landing = (self.command == "GET" and self.path.split("?", 1)[0] == "/"
                   and self.headers.get("Sec-Fetch-Mode") == "navigate"
                   and self.headers.get("Sec-Fetch-Dest") == "document")
        runtime = self.command == "GET" and self.path.split("?", 1)[0] in PYTHON_ASSETS
        if not (landing or runtime) and self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            raise Rejected(403, "来源无效")
        if self.command == "POST" and (self.headers.get("Origin", "").lower() != origin or
                                       self.headers.get("X-Workbench") != "1"):
            raise Rejected(403, "请求来源无效")
        return origin

    def dispatch(self):
        path = self.path.split("?", 1)[0]
        if self.command == "GET" and path == "/api/browser-serial":
            origin = self.browser_origin()
            if self.headers.get("Origin", "").lower() != origin:
                raise Rejected(403, "串口连接来源无效。")
            sid = self.session_cookie()
            with self.server.store.db() as db:
                session_id = self.server.store.session(db, sid)["id"]
            with self.server.source_lock:
                if self.server.desktop is None or self.server.source_notice or self.server.source_stop.is_set():
                    raise Rejected(409, self.server.source_notice or "总机已暂停。")
                if session_id in self.server.direct_sessions:
                    raise Rejected(409, "当前登录会话已有串口操作。")
                self.server.direct_sessions.add(session_id)
            try:
                exchange(self, sid)
            finally:
                with self.server.source_lock:
                    self.server.direct_sessions.discard(session_id)
            return
        if self.command == "GET" and path in FILES:
            self.browser_origin()
            rel, kind = FILES[path]
            f = ROOT / rel
            if not f.is_file():
                raise Rejected(404, "文件暂不可用")
            self.reply(200, f.read_bytes(), kind)
            return
        method, db, cookie = self.command, self.server.store, None
        if path.startswith("/api/"):
            self.browser_origin()
            sid = self.session_cookie()
            if method == "GET":
                if path == "/api/state":
                    with self.server.source_lock:
                        obj = db.state(sid)
                        obj.update(publication=self.server.source_revision, source_notice=self.server.source_notice,
                                   source_ready=self.server.desktop is not None)
                elif path == "/api/help":
                    with db.db() as conn:
                        db.session(conn, sid)
                    previous = self.headers.get("If-None-Match", "").strip('"')
                    try:
                        book = self.server.source_call("help", previous)
                    except (ValueError, OSError):
                        raise Rejected(503, "总机暂时无法读取绿色版使用说明，请稍后重试。") from None
                    same = book["revision"] == previous
                    self.reply(304 if same else 200, b"" if same else json.dumps(book, ensure_ascii=False).encode("utf8"),
                               "application/json; charset=utf-8", etag=book["revision"])
                    return
                elif path == "/api/desktop":
                    with db.db() as conn:
                        db.session(conn, sid)
                    with self.server.source_lock:
                        if self.server.desktop is None:
                            raise Rejected(503, "发布已暂停。")
                        obj = self.server.desktop.layout
                else:
                    raise Rejected(404, "接口不存在")
            else:
                body = self.payload()
                if path == "/api/register":
                    if body.keys() != {"username", "password"}:
                        raise Rejected(400, "注册时请提交用户名和密码。")
                    obj = db.register(body["username"], body["password"], self.client_address[0])
                elif path == "/api/login":
                    cookie = db.login(body.get("username"), body.get("password"), self.client_address[0])
                    obj = {"username": body["username"]}
                elif path == "/api/logout":
                    db.logout(sid)
                    self.server.expire_views(sid)
                    cookie, obj = "", {}
                elif path == "/api/view":
                    with db.db() as conn:
                        db.session(conn,sid)
                    obj = self.server.view_call(sid,body)
                elif path == "/api/account":
                    obj = db.update_account(sid, body)
                elif path in ("/api/preview", "/api/plan", "/api/stages", "/api/archive-name"):
                    with db.db() as conn:
                        db.session(conn, sid)
                    try:
                        action = path.split("/")[-1]
                        obj = self.server.source_call(action, body.get("stages") if action == "plan" else body)
                    except ValueError as exc:
                        raise Rejected(400, str(exc)) from None
                    except OSError:
                        raise Rejected(503, "总机暂时无法读取工作台，请联系发布者重新开启发布。") from None
                else:
                    raise Rejected(404, "接口不存在")
        else:
            raise Rejected(404, "接口不存在")
        self.reply(200, json.dumps(obj, ensure_ascii=False, allow_nan=False).encode(),
                   "application/json; charset=utf-8", cookie)

    def handle_request(self):
        self.body_consumed=False
        try:
            self.dispatch()
        except Rejected as exc:
            self.close_connection = True
            self.reply(exc.status, json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json")
            if self.command=="POST" and not self.body_consumed:
                length=self.headers.get("Content-Length","")
                if length.isdigit() and len(length)<9 and int(length)<=MAX_BODY:
                    self.connection.settimeout(.2)
                    try: self.rfile.read(int(length))
                    except OSError: pass
        except (TimeoutError, ConnectionError):
            return
        except sqlite3.OperationalError:
            self.log_error("database unavailable")
            self.reply(503, b'{"error":"Service unavailable"}', "application/json")

    do_GET = handle_request
    do_POST = handle_request
