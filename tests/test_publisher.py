"""Exercise the publisher's Tk controls against a temporary SQLite file and HTTP listener."""
import gc
import http.client
import ipaddress
import json
import os
from pathlib import Path
import ssl
import tempfile
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from server.store import Store
from workbench_server import Publisher


def descendants(parent, kind):
    for widget in parent.winfo_children():
        if isinstance(widget, kind):
            yield widget
        yield from descendants(widget, kind)


def button(parent, label):
    return next(w for w in descendants(parent, ttk.Button) if w.cget("text") == label)


class PublisherTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        local = patch.dict(os.environ, LOCALAPPDATA=self.temp.name)
        local.start()
        self.addCleanup(local.stop)
        interfaces = patch("workbench_server.lan_addresses",
                           return_value={"127.0.0.1": ipaddress.ip_network("127.0.0.0/8")})
        interfaces.start()
        self.addCleanup(interfaces.stop)
        self.db = Store(Path(self.temp.name) / "accounts.db")
        self.root = tk.Tk()
        self.root.withdraw()
        self.p = Publisher(self.root, self.db, port=0)
        self.p.mode.set("local")
        self.p.refresh()
        self.addCleanup(self.close)

    def wait_paused(self):
        deadline = time.monotonic() + 4
        while self.p.pausing:
            self.assertLess(time.monotonic(), deadline)
            self.root.update()
            time.sleep(.015)

    def close(self):
        try:
            if self.p.service:
                self.p.pause()
                self.wait_paused()
        finally:
            self.root.destroy()
            # Collect Tk callback cycles on their creating thread before the next HTTP worker runs.
            del self.p, self.root
            gc.collect()

    def http(self, port, path, cookie="", name=None, origin=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            payload = json.dumps({"username":name,"password":"Temporary-test-password"}) if name else None
            headers = {"Content-Type":"application/json", "X-Workbench":"1", "Cookie":cookie}
            if name:
                headers["Origin"] = origin or f"http://127.0.0.1:{port}"
            conn.request("POST" if name else "GET", path, payload, headers)
            response = conn.getresponse()
            response.read()
            return response.status, response.getheader("Set-Cookie")
        finally:
            conn.close()

    def test_local_lifecycle_and_accounts(self):
        self.assertEqual(self.root.title(),"水箱工作台 · 发布管理")
        for label in ("开启发布","暂停发布","账户管理","退出发布器","如何使用","打开工作台","复制网址"):
            self.assertIsNotNone(button(self.root,label))
        self.assertTrue(self.p.pause_button.instate(["disabled"]))
        self.p.start_button.invoke()
        address = self.p.address.get()
        port = urlsplit(address).port
        self.assertEqual(self.http(port, "/")[0],200)
        self.assertTrue(self.p.start_button.instate(["disabled"]))
        with patch("workbench_server.webbrowser.open") as launch:
            self.p.open_button.invoke()
            launch.assert_called_once_with(address)
        with patch.object(self.root, "clipboard_clear"), patch.object(self.root, "clipboard_append") as copy:
            self.p.copy_button.invoke()
            copy.assert_called_once_with(address)
        with patch("workbench_server.messagebox.showinfo") as help_dialog:
            button(self.root,"如何使用").invoke()
            help_dialog.assert_called_once()
        # Tk delivers keyboard/list selection events only to mapped windows.
        self.root.geometry("+20000+20000")
        self.root.deiconify()
        self.root.update()
        self.p.review_button.invoke()
        popup, = descendants(self.root, tk.Toplevel)
        popup.geometry("+20000+20000")
        self.root.update()
        self.assertFalse(list(descendants(popup, ttk.Entry)))
        self.assertTrue(button(popup,"通过").instate(["disabled"]))
        self.assertIn(self.http(port,"/api/register",name="first")[0],(200,201,202))
        self.assertEqual(self.http(port,"/api/login",name="first")[0],403)
        self.assertIn(self.http(port,"/api/register",name="second")[0],(200,201,202))
        deadline = time.monotonic() + 4
        while len(self.p.review_names.get_children()) != 2 and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.02)
        self.assertEqual(len(self.p.review_names.get_children()),2)
        self.assertIn("2", self.p.review_button.cget("text"))
        def select(name):
            names = self.p.review_names
            names.selection_set(next(i for i, row in self.p.accounts.items() if row["name"] == name))
            names.event_generate("<<TreeviewSelect>>")
            self.root.update()
            self.assertTrue(button(popup,"通过").instate(["!disabled"]))
        select("first")
        # A second registration arriving during review must preserve the selected identity.
        self.assertIn(self.http(port,"/api/register",name="another")[0],(200,201,202))
        self.p.refresh_reviews()
        button(popup,"通过").invoke()
        self.assertTrue(button(popup,"拒绝").instate(["disabled"]))
        select("second")
        button(popup,"拒绝").invoke()
        self.assertEqual(self.db.pending_users(),["another"])
        self.assertEqual(self.http(port,"/api/login",name="second")[0],403)
        self.assertEqual(self.http(port,"/api/login",name="another")[0],403)
        status, cookie = self.http(port,"/api/login",name="first")
        self.assertEqual(status,200)
        sid = cookie.split(";",1)[0]
        self.assertEqual(self.http(port, "/api/state", sid)[0],200)
        self.p.hide_or_close()
        self.root.update()
        self.assertEqual(self.root.state(), "withdrawn")
        self.assertEqual(self.http(port, "/api/state", sid)[0], 200)
        self.p.show()
        self.root.update()
        self.assertEqual(self.root.state(), "normal")
        self.p.pause_button.invoke()
        self.wait_paused()
        self.assertEqual(self.p.status.get(),"已暂停发布")
        self.assertFalse(self.p.address.get())
        with self.assertRaises(OSError):
            self.http(port,"/")
        self.assertEqual(self.p.start_button.cget("text"),"恢复发布")
        self.p.start_button.invoke()
        port = urlsplit(self.p.address.get()).port
        self.assertEqual(self.http(port, "/api/state", sid)[0],401)
        self.assertEqual(self.http(port,"/api/login",name="first")[0],200)
        self.assertEqual(self.db.pending_users(),["another"])

    def test_manage_accounts(self):
        from server.store import Rejected
        self.db.create_user("甲", "1")
        self.db.create_user("乙", "2")
        session = self.db.login("甲", "1", "test")
        other = self.db.login("乙", "2", "test")
        self.p.open_reviews()
        dialog = self.p.review_dialog
        row = self.db.accounts()[0]
        self.assertFalse({"salt", "hash"} & row.keys())
        self.assertTrue(row["registered"] and row["last_login"])
        key = row["browser_id"]
        self.p.review_names.selection_set(key)
        self.p.update_review_actions()
        with patch("workbench_server.messagebox.askokcancel", return_value=True), patch(
                "workbench_server.simpledialog.askstring", side_effect=["乙","丙","3","3"]):
            button(dialog, "修改登录名").invoke()
            self.assertIn("已被使用", self.p.review_result.get())
            self.assertEqual(self.db.state(session)["username"], "甲")
            button(dialog, "修改登录名").invoke()
            self.assertEqual(self.p.selected_account()["name"], "丙")
            with self.assertRaises(Rejected):
                self.db.state(session)
            session = self.db.login("丙", "1", "test")
            button(dialog, "重置密码").invoke()
            with self.assertRaises(Rejected):
                self.db.state(session)
            with self.assertRaises(Rejected):
                self.db.login("丙", "1", "test")
            session = self.db.login("丙", "3", "test")
            button(dialog, "停用").invoke()
            with self.assertRaises(Rejected):
                self.db.state(session)
            with self.assertRaises(Rejected):
                self.db.login("丙", "3", "test")
            button(dialog, "启用").invoke()
            self.db.login("丙", "3", "test")
            self.assertEqual(self.db.state(other)["username"], "乙")
            self.assertEqual(self.p.selected_account()["browser_id"], key)

    def test_https_configuration(self):
        self.db.create_user("first", "Temporary-test-password")
        self.p.mode.set("https")
        self.p.refresh()
        for invalid in ("http://example.invalid", "https://127.0.0.1", "https://example.invalid/path"):
            self.p.origin.set(invalid)
            self.p.start_button.invoke()
            self.assertIsNone(self.p.service)
            self.assertFalse(self.p.address.get())
        origin = "https://tank.example.invalid"
        self.p.origin.set(origin)
        self.p.start_button.invoke()
        self.assertEqual(self.p.address.get(),origin)
        self.assertEqual(self.p.service.server_address[0],"127.0.0.1")
        status, cookie = self.http(self.p.service.server_port, "/api/login", name="first", origin=origin)
        self.assertEqual(status,200)
        self.assertIn("Secure",cookie)

    def test_lan_certificate_registration_and_resume(self):
        self.p.mode.set("lan")
        self.p.refresh()
        self.p.start_button.invoke()
        uri = urlsplit(self.p.address.get())
        self.assertEqual((uri.scheme, uri.hostname), ("https", "127.0.0.1"), self.p.hint.get())
        self.assertEqual(uri.port, self.p.service.server_port)
        self.assertEqual(self.p.service.server_address[0], "127.0.0.1")
        export = Path(self.temp.name) / "workbench-ca.cer"
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(export)):
            button(self.root, "导出信任证书").invoke()
        ca = export.read_bytes()
        self.assertEqual(ca, self.p.lan_certificate)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

        def request(path, body=None, cookie=None, bearer=None):
            url = urlsplit(self.p.address.get())
            conn = http.client.HTTPSConnection(url.hostname, url.port, context=tls, timeout=3)
            data = json.dumps(body).encode() if body is not None else None
            headers = {"Content-Type": "application/json"}
            if path.startswith("/api/"):
                headers.update({"Origin": self.p.address.get(), "X-Workbench": "1"})
            if cookie:
                headers["Cookie"] = cookie
            if bearer:
                headers["Authorization"] = "Bearer " + bearer
            try:
                conn.request("GET" if data is None else "POST", path, data, headers)
                response = conn.getresponse()
                return response.status, response.getheader("Set-Cookie"), json.loads(response.read())
            finally:
                conn.close()

        with self.assertRaises(ssl.SSLCertVerificationError):
            request("/api/state")
        tls.load_verify_locations(cadata=ca)
        user = {"username": "lab-user", "password": "test-account-password"}
        self.assertEqual(request("/api/register", user)[2], {"status": "pending"})
        self.assertEqual(request("/api/login", user)[0], 403)
        self.db.review_user("lab-user", True)
        status, cookie, _ = request("/api/login", user)
        self.assertEqual(status, 200)
        self.assertIn("Secure", cookie)
        session = cookie.split(";",1)[0]
        identity = request("/api/state", cookie=session)[2]["browser_id"]
        self.assertTrue(identity)
        self.assertEqual(request("/downloads/device-agent.exe")[0], 404)
        self.p.pause_button.invoke()
        self.wait_paused()
        with self.assertRaises(OSError):
            self.http(uri.port, "/")
        self.p.start_button.invoke()
        self.assertEqual(self.p.lan_certificate, ca)
        self.assertEqual(request("/api/state", cookie=session)[0], 401)
        self.assertEqual(request("/api/login", user)[0], 200)
        new_session = request("/api/login", user)[1].split(";", 1)[0]
        self.assertEqual(request("/api/state", cookie=new_session)[2]["browser_id"], identity)


if __name__ == "__main__":
    unittest.main()
