"""Local HTTP/SQLite integration with a synthetic device and a controllable clock."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from server.httpd import Service, validate_origin
from server.store import Store


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 10_000.
        self.store = Store(Path(self.temp.name) / "store.sqlite3", lambda: self.now)
        self.store.create_user("user", "TestPasswordA1")
        self.listen()

    def listen(self, port=0):
        self.http = Service(("127.0.0.1", port), self.store)
        thread = Thread(target=self.http.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)
        self.port = self.http.server_port

    def request(self, method, path, body=None, cookie=None, bearer=None, headers=None):
        hdr = {"Content-Type": "application/json"}
        if path.startswith("/api/") and method == "POST":
            hdr.update({"Origin": f"http://127.0.0.1:{self.port}", "X-Workbench": "1"})
        if cookie:
            hdr["Cookie"] = cookie
        if bearer:
            hdr["Authorization"] = "Bearer " + bearer
        hdr.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request(method, path, json.dumps(body).encode() if body is not None else None, hdr)
            rsp = conn.getresponse()
            payload = rsp.read()
            return rsp.status, rsp.getheader("Set-Cookie"), json.loads(payload)
        finally:
            conn.close()

    def login(self, user="user"):
        code, cookie, _ = self.request("POST", "/api/login", {"username": user, "password": "TestPasswordA1"})
        self.assertEqual(code, 200)
        self.assertIn("HttpOnly", cookie)
        return cookie.split(";", 1)[0]

    def test_signup_requires_local_review(self):
        creds = {"username": "新实验员", "password": "A-new-user-password"}
        self.assertEqual(self.request("POST", "/api/register", {**creds, "approval":"approved"})[0], 400)
        self.assertEqual(self.request("POST", "/api/register", creds, headers={"Origin":"https://other.invalid"})[0], 403)
        self.assertEqual(self.request("POST", "/api/register", creds), (200, None, {"status":"pending"}))
        self.assertEqual(self.store.pending_users(), [creds["username"]])
        code, cookie, error = self.request("POST", "/api/login", creds)
        self.assertEqual((code, cookie), (403, None))
        self.assertIn("等待", error["error"])
        self.assertEqual(self.request("POST", "/api/login", {**creds, "password":"wrong"})[0], 401)
        self.assertEqual(self.request("GET", "/api/state")[0], 401)
        self.assertEqual(self.request("POST", "/api/local-device", {})[0], 404)
        self.assertEqual(self.request("POST", "/api/review", {"username":creds["username"], "approve":True},
                                      cookie=self.login())[0], 404)
        self.store.end_publication()
        reopened = Store(self.store.path, self.store.clock)
        self.assertEqual(reopened.pending_users(), [creds["username"]])
        reopened.review_user(creds["username"], True)
        self.assertEqual(self.store.pending_users(), [])
        status, cookie, _ = self.request("POST", "/api/login", creds)
        self.assertEqual(status, 200)
        self.assertEqual(self.request("GET", "/api/state", cookie=cookie.split(";",1)[0])[0], 200)

        other = {**creds, "username":"其他实验员"}
        self.assertEqual(self.request("POST", "/api/register", other)[0], 200)
        self.store.review_user(other["username"], False)
        self.assertEqual(self.store.pending_users(), [])
        with self.assertRaises(ValueError):
            self.store.review_user(other["username"], True)
        status, cookie, body = self.request("POST", "/api/login", other)
        self.assertEqual((status,cookie), (403,None))
        self.assertIn("未获通过", body["error"])
        with self.store.db() as db:
            self.assertIsNone(db.execute("SELECT id FROM sessions WHERE user=?", (other["username"],)).fetchone())

    def test_self_service_account_retains_its_browser_identity(self):
        name = "甲"
        self.assertEqual(self.request("POST", "/api/register", {"username":name, "password":"1"})[0],200)
        self.store.review_user(name, True)
        def sign(user, password):
            return self.request("POST","/api/login",{"username":user,"password":password})
        cookie = sign(name,"1")[1].split(";",1)[0]
        second = sign(name,"1")[1].split(";",1)[0]
        browser_id = self.request("GET","/api/state",cookie=cookie)[2]["browser_id"]
        new_name, new_password = "试验 "*35, "液"*300
        update = {"username":new_name, "current_password":"1", "new_password":new_password}
        self.assertEqual(self.request("POST","/api/account",dict(update,current_password="wrong"),cookie)[0],403)
        self.assertEqual(self.request("POST","/api/account",dict(update,username="user"),cookie)[0],409)
        self.assertEqual(self.request("POST","/api/account",update,cookie)[0],200)
        self.assertEqual(sign(name,"1")[0],401)
        self.assertEqual(sign(new_name,"1")[0],401)
        self.assertEqual(sign(new_name,new_password)[0],200)
        self.assertEqual(self.request("GET","/api/state",cookie=second)[0],401)
        data = self.request("GET","/api/state",cookie=cookie)[2]
        self.assertEqual((data["username"], data["browser_id"]), (new_name, browser_id))
        self.assertNotIn("devices", data)
        self.assertNotEqual(self.request("GET", "/api/state", cookie=self.login())[2]["browser_id"], browser_id)
        self.assertEqual(self.request("POST","/api/account",{"username":"乙","current_password":new_password},cookie)[0],200)
        self.assertEqual(sign("乙",new_password)[0],200)
        self.assertEqual(self.request("POST","/api/pair-code",{},cookie)[0],404)

    def test_registration_retries_and_throttle(self):
        name = "同名申请"
        passwords = ("Registration-alpha", "Registration-bravo")
        def register(password):
            return self.request("POST", "/api/register", {"username":name, "password":password})[0]
        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(register, passwords))
        self.assertCountEqual(results, [200,409])
        self.assertEqual(self.store.pending_users(), [name])
        self.store.review_user(name, True)
        for status,password in zip(results, passwords):
            login = self.request("POST", "/api/login", {"username":name, "password":password})
            self.assertEqual(login[0], 200 if status == 200 else 401)
        with self.store.db() as db:
            saved = db.execute("SELECT salt,hash FROM users WHERE name=?", (name,)).fetchone()
            self.assertEqual((len(saved["salt"]),len(saved["hash"])), (16,64))
        invalid = {"username":"new","password":None}
        for _ in range(14):
            self.assertEqual(self.request("POST", "/api/register", invalid)[0], 400)
        self.assertEqual(self.request("POST", "/api/register", invalid)[0], 429)
        self.now += 61
        self.assertEqual(self.request("POST", "/api/register", invalid)[0], 400)

    def test_legacy_accounts_and_publisher_settings(self):
        import sqlite3
        path = Path(self.temp.name) / "prior.sqlite3"
        with self.store.db() as db:
            credentials = db.execute("SELECT name,salt,hash FROM users WHERE name='user'").fetchone()
        conn = sqlite3.connect(path)
        try:
            conn.execute("CREATE TABLE users (name TEXT PRIMARY KEY, salt BLOB, hash BLOB)")
            conn.execute("INSERT INTO users VALUES (?,?,?)", tuple(credentials))
            conn.commit()
        finally:
            conn.close()
        migrated = Store(path, self.store.clock)
        self.assertEqual(migrated.pending_users(), [])
        sid = migrated.login("user", "TestPasswordA1", "local")
        self.assertEqual(migrated.state(sid)["username"], "user")
        self.assertEqual(migrated.public_origin(), "")
        migrated.remember_public_origin("https://lab.example.org")
        reopened = Store(path, self.store.clock)
        self.assertEqual(reopened.public_origin(), "https://lab.example.org")
        self.assertEqual(reopened.state(sid)["username"], "user")

    def test_browser_serial_requires_current_session_origin_and_source(self):
        origin = {"Origin": f"http://127.0.0.1:{self.port}"}
        route = "/api/browser-serial"
        cookie = self.login()
        self.assertEqual(self.request("GET", route, headers=origin)[0], 401)
        self.assertEqual(self.request("GET", route, cookie=cookie, headers={"Origin": "https://another.invalid"})[0], 403)
        with patch.object(self.http, "source_notice", "等待适配"):
            self.assertEqual(self.request("GET", route, cookie=cookie, headers=origin)[0], 409)

    def test_http_boundaries(self):
        creds = {"username":"user","password":"TestPasswordA1"}
        self.assertEqual(self.request("POST", "/api/login", creds, headers={"Origin":"https://other.invalid"})[0],403)
        self.assertEqual(self.request("POST", "/api/login", creds, headers={"X-Workbench":""})[0],403)
        self.assertEqual(self.request("GET", "/api/state", headers={"Host":"wrong.example"})[0],403)
        for path in ("/agent/connect", "/agent/sync", "/api/local-device", "/api/command"):
            self.assertEqual(self.request("POST", path, {})[0], 404)
        self.assertEqual(self.request("GET", "/downloads/device-agent.exe")[0], 404)
        self.assertEqual(self.request("GET", "/server/store.py")[0],404)
        self.assertEqual(self.request("GET", "/../server/store.py")[0],404)
        self.http.origin = "https://tanks.example"
        code,cookie,_ = self.request("POST","/api/login",creds,headers={"Origin":self.http.origin})
        self.assertEqual(code,200)
        self.assertIn("Secure",cookie)

    def test_public_origin_matches_browser_serialization(self):
        creds = {"username":"user", "password":"TestPasswordA1"}
        for configured, browser in (
                ("HTTPS://Tanks.Example:443/", "https://tanks.example"),
                ("https://tanks.example:8443/", "https://tanks.example:8443"),
                ("https://[2001:0db8:0:0::1]:443", "https://[2001:db8::1]"),
                ("https://[2001:db8::1]:9443", "https://[2001:db8::1]:9443")):
            with self.subTest(configured=configured):
                self.http.origin = validate_origin(configured)
                self.assertEqual(self.http.origin, browser)
                code,cookie,_ = self.request("POST","/api/login",creds,headers={"Origin":browser})
                self.assertEqual(code, 200)
                self.assertIn("Secure",cookie)
        for bad in ("https://local host", "https://lo\tcalhost", "https://test\\lab",
                    "https://[::1]bad", "https://test:", "https://test:0",
                    "https://test:65536", "https://test:abc", "https://test/path"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_origin(bad)


if __name__ == "__main__":
    unittest.main()
