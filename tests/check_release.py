"""Windows smoke check for the built publisher, outside the project directory."""
import argparse
import ctypes
from ctypes import wintypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

import psutil
from PyInstaller.archive.readers import CArchiveReader

from server.store import Store

ROOT = Path(__file__).resolve().parents[1]


def wait_window(proc, title):
    """Match a Tk window only inside this test's PyInstaller process tree."""
    user32 = ctypes.windll.user32
    find = user32.FindWindowExW
    find.argtypes = (wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
    find.restype = wintypes.HWND
    deadline = time.monotonic() + 22
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Frozen process exited before opening {title}")
        windows = {}
        hwnd = None
        while (hwnd := find(None, hwnd, "TkTopLevel", title)):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
            windows[pid.value] = hwnd
        if windows:
            if proc.pid in windows:
                return windows[proc.pid]
            for child in psutil.Process(proc.pid).children(recursive=True):
                if child.pid in windows:
                    return windows[child.pid]
        time.sleep(.15)
    raise RuntimeError(f"The test process did not open {title}")


def verify_publisher_https(hwnd, store, password, session=None):
    pid = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    gui = psutil.Process(pid.value)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        listener = next((item.laddr for item in gui.net_connections(kind="tcp4")
                         if item.status == psutil.CONN_LISTEN), None)
        if listener:
            break
        time.sleep(.1)
    else:
        raise RuntimeError("Frozen publisher did not open the LAN listener")
    with store.db() as connection:
        row = connection.execute("SELECT certificate FROM lan_authority WHERE id=1").fetchone()
    assert row is not None, "Frozen publisher did not create a LAN certificate"
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cadata=row["certificate"])
    conn = http.client.HTTPSConnection(listener.ip, listener.port, timeout=3, context=tls)
    try:
        conn.request("GET", "/")
        with conn.getresponse() as response:
            assert response.status == 200, response.status
            assert response.getheader("X-Workbench-Instance")
            assert response.read() == (ROOT / "web/index.html").read_bytes()
        if session is None:
            conn.request("POST", "/api/login", json.dumps({"username":"release-test", "password":password}),
                         {"Content-Type":"application/json", "X-Workbench":"1", "Origin":f"https://{listener.ip}:{listener.port}"})
            with conn.getresponse() as response:
                assert response.status == 200
                session = response.getheader("Set-Cookie").split(";", 1)[0]
                response.read()
        conn.request("GET", "/api/state", headers={"Cookie":session})
        with conn.getresponse() as response:
            state = json.load(response)
            assert state["source_ready"]
            return session, state["source_notice"]
    finally:
        conn.close()


def check(dist=ROOT / "dist", *, browser_serial=False):
    dist = Path(dist).resolve()
    # The bundled build interpreter adds a CA file lookup relative to ssl.py.
    assert [p.name for p in dist.glob("*.exe")] == ["workbench-server.exe"]
    server_archive = CArchiveReader(str(dist / "workbench-server.exe"))
    ssl_module = Path(ssl.__file__)
    policy_name = "codex-rejected-cas.pem"
    if policy_name in ssl_module.read_text(encoding="utf-8"):
        policy = ssl_module.with_name(policy_name).read_bytes()
        assert server_archive.extract(policy_name) == policy
    files = {p.replace("\\", "/") for p in server_archive.toc}
    assert {"server/desktop_source.py", "server/native_run.py", "server/native_view.py", "server/browser_workbench.py"} <= files
    assert all("quadtank" not in p and "tank-plant.json" not in p for p in server_archive.toc)
    pyz = server_archive.open_embedded_archive(next(p for p in server_archive.toc if p.lower().endswith(".pyz")))
    assert not any(p == "server.plant" or p.split(".")[0] in ("quadtank","agent","serial") for p in pyz.toc)
    with tempfile.TemporaryDirectory() as temporary:
        tmp = Path(temporary)
        db = tmp / "test.sqlite3"
        password = secrets.token_urlsafe(24)
        store = Store(db)
        store.create_user("release-test",password)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        env = dict(os.environ,TANK_WEB_DB=str(db))
        env.pop("TANK_WEB_ORIGIN",None)
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = 0
        active = []
        def launch(exe, *args):
            proc = subprocess.Popen([str(dist / exe), *args],cwd=tmp.parent,env=env,
                                    stderr=subprocess.DEVNULL,stdout=subprocess.DEVNULL,startupinfo=info)
            active.append(proc)
            return proc
        try:
            manager = launch("workbench-server.exe")
            manager_window = wait_window(manager, "水箱工作台 · 发布管理")
            # Only send WM_CLOSE after checking the owning PID. Other desktop windows may share this title.
            ctypes.windll.user32.PostMessageW(wintypes.HWND(manager_window), 0x0010, 0, 0)
            manager.wait(timeout=10)
            publisher = launch("workbench-server.exe", "manage", "--port", "0", "--start")
            window = wait_window(publisher, "水箱工作台 · 发布管理")
            session, notice = verify_publisher_https(window, store, password)
            ctypes.windll.user32.PostMessageW(wintypes.HWND(window), 0x0010, 0, 0)
            def wait_visible(expected):
                deadline = time.monotonic() + 8
                while bool(ctypes.windll.user32.IsWindowVisible(wintypes.HWND(window))) != expected:
                    assert publisher.poll() is None and time.monotonic() < deadline, "Publisher visibility"
                    time.sleep(.1)
            time.sleep(.4)
            wait_visible(False)
            assert verify_publisher_https(window, store, password, session) == (session, notice)
            second = launch("workbench-server.exe")
            assert second.wait(timeout=15) == 0
            wait_visible(True)
            assert verify_publisher_https(window, store, password, session) == (session, notice)
            print("Background HTTPS, session continuity and reopening the same manager passed.")
            assert not notice, notice
            # The standalone CLI check uses a separate database from the background listener.
            env["TANK_WEB_DB"] = str(tmp / "cli.sqlite3")
            store = Store(env["TANK_WEB_DB"])
            store.create_user("release-test", password)
            server = launch("workbench-server.exe","serve","--port",str(port))
            for _ in range(70):
                if server.poll() is not None:
                    raise RuntimeError("Frozen server exited unexpectedly")
                try:
                    with urllib.request.urlopen(url + "/",timeout=.5) as resp:
                        assert resp.read() == (ROOT / "web/index.html").read_bytes()
                    break
                except urllib.error.URLError:
                    time.sleep(.15)
            else:
                raise RuntimeError("Frozen server did not start")
            for route, file in (("/app.js",ROOT / "web/app.js"),("/style.css",ROOT / "web/style.css"),
                                ("/browser-device.js", ROOT / "web/browser-device.js"),
                                ("/native-view.js", ROOT / "web/native-view.js"),
                                ("/browser-python.js", ROOT / "web/browser-python.js")):
                with urllib.request.urlopen(url + route) as resp:
                    assert hashlib.sha256(resp.read()).digest() == hashlib.sha256(file.read_bytes()).digest()
            req = urllib.request.Request(url+"/api/login",json.dumps(dict(username="release-test",password=password)).encode(),
                                         {"Content-Type":"application/json","Origin":url,"X-Workbench":"1"})
            with urllib.request.urlopen(req) as resp:
                assert json.load(resp)["username"] == "release-test"
                session = resp.getheader("Set-Cookie").split(";",1)[0]
            with urllib.request.urlopen(urllib.request.Request(url+"/api/desktop",headers={"Cookie":session})) as response:
                descriptor = json.load(response)
                assert descriptor["historyDiscovery"]["archive"]
            with urllib.request.urlopen(urllib.request.Request(url+"/api/help",headers={"Cookie":session})) as response:
                help_book = json.load(response)
                assert help_book["topics"] and all(t["id"] in help_book["pages"] for t in help_book["topics"])
                assert any(p.get("example") for p in help_book["pages"].values())
            req = urllib.request.Request(url+"/api/preview",json.dumps({"routes":list("aBbA"),
                                         "targets_cm":{"L2":6,"L4":6}}).encode(),
                                         {"Content-Type":"application/json","Origin":url,"X-Workbench":"1","Cookie":session})
            with urllib.request.urlopen(req) as response:
                assert json.load(response)["pumpCells"][0][0] != "—"
            for route in ("/downloads/device-agent.exe", "/agent/connect", "/server/board.py", "/server/store.py","/server/plant.py","/server/tank-plant.json",
                          "/project/request.json","/dist/workbench-server.exe","/program/quadtank/plant.py",
                          "/server/native_run.py","/server/native_view.py","/server/browser_workbench.py","/program/examples/algorithm_template.py"):
                try:
                    urllib.request.urlopen(url+route)
                except urllib.error.HTTPError as exc:
                    assert exc.code == 404
                else:
                    raise AssertionError(route)
            if browser_serial:
                from tests.check_browser_serial import exercise
                store.create_user("串口验收", "1")
                store.create_user("其他账户", "2")
                exercise(url, tmp)
            print("Frozen single publisher: LAN HTTPS, login, web assets, private files and removed device endpoints passed.")
        finally:
            for proc in reversed(active):
                if proc.poll() is None:
                    subprocess.run(["taskkill","/PID",str(proc.pid),"/T","/F"],check=False,
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                proc.wait(timeout=8)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    parser.add_argument("--browser-serial", action="store_true", help="Run the browser and board replay against the frozen server")
    args = parser.parse_args()
    check(args.dist, browser_serial=args.browser_serial)

