"""Accounts, browser sessions and publication settings in SQLite."""
from contextlib import contextmanager
import hashlib
import hmac
from pathlib import Path
import secrets
import sqlite3
import time


WEB_HEARTBEAT_TTL = 12
SESSION = 8 * 3600


class Rejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def token():
    return secrets.token_urlsafe(32)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 << 20)


def string(value, limit=128):
    return isinstance(value, str) and 0 < len(value) <= limit and all(ord(c) >= 32 for c in value)


def account_field(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class Store:
    def __init__(self, path, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, salt BLOB, hash BLOB);
                CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, user TEXT, expires REAL, heartbeat REAL);
                CREATE TABLE IF NOT EXISTS attempts (key TEXT PRIMARY KEY, since REAL, count INTEGER);
                CREATE TABLE IF NOT EXISTS publication (id INTEGER PRIMARY KEY CHECK(id=1), origin TEXT NOT NULL);
            """)
        # Old releases issued every account locally. Their approvals survive the upgrade.
        with self.db(True) as db:
            if "approval" not in {column["name"] for column in db.execute("PRAGMA table_info(users)")}:
                db.execute("""ALTER TABLE users ADD COLUMN approval TEXT NOT NULL DEFAULT 'approved'
                              CHECK(approval IN ('approved','pending','rejected'))""")
            if "browser_id" not in {column["name"] for column in db.execute("PRAGMA table_info(users)")}:
                db.execute("ALTER TABLE users ADD COLUMN browser_id TEXT")
                db.execute("UPDATE users SET browser_id=lower(hex(randomblob(16)))")

            columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
            for column, kind in (("registered", "REAL"), ("last_login", "REAL"),
                                 ("disabled", "INTEGER NOT NULL DEFAULT 0")):
                if column not in columns:
                    db.execute(f"ALTER TABLE users ADD COLUMN {column} {kind}")

    @contextmanager
    def db(self, write=False):
        conn = sqlite3.connect(self.path, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def public_origin(self):
        with self.db() as db:
            row = db.execute("SELECT origin FROM publication WHERE id=1").fetchone()
        return row["origin"] if row else ""

    def remember_public_origin(self, origin):
        with self.db(True) as db:
            db.execute("""INSERT INTO publication(id,origin) VALUES (1,?)
                          ON CONFLICT(id) DO UPDATE SET origin=excluded.origin""", (origin,))

    def _insert_user(self, name, password, approval):
        if not account_field(name) or not account_field(password):
            raise ValueError("请填写用户名和密码。")
        salt = secrets.token_bytes(16)
        hashed = password_hash(password, salt)
        with self.db(True) as db:
            return db.execute("""INSERT INTO users(name,salt,hash,approval,browser_id,registered) VALUES (?,?,?,?,lower(hex(randomblob(16))),?)
                                 ON CONFLICT(name) DO NOTHING""", (name, salt, hashed, approval, self.clock())).rowcount == 1

    def create_user(self, name, password):
        if not self._insert_user(name, password, "approved"):
            raise ValueError("用户名已存在。")

    def register(self, name, password, peer):
        self.limit("register:" + peer, 16, 60)
        try:
            created = self._insert_user(name, password, "pending")
        except ValueError as exc:
            raise Rejected(400, str(exc)) from None
        if not created:
            raise Rejected(409, "该用户名已被使用。若曾提交申请，请使用原密码登录查看审核结果。")
        return {"status": "pending"}

    def pending_users(self):
        with self.db() as db:
            return [row["name"] for row in db.execute(
                "SELECT name FROM users WHERE approval='pending' ORDER BY rowid")]

    def review_user(self, name, approve):
        if type(approve) is not bool:
            raise ValueError("请选择通过或拒绝。")
        decision = "approved" if approve else "rejected"
        with self.db(True) as db:
            changed = db.execute("UPDATE users SET approval=? WHERE name=? AND approval='pending'", (decision, name))
            if not changed.rowcount:
                raise ValueError("该申请已处理或不存在，请刷新列表。")

    def accounts(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("""
                SELECT browser_id, name, approval, disabled, registered, last_login
                FROM users ORDER BY approval='pending' DESC, rowid""")]

    def manage_account(self, account, *, name=None, password=None, disabled=None):
        """Local publisher only. Match the selected identity even if a login name is reused."""
        if name is not None and not account_field(name):
            raise ValueError("登录名不能为空。")
        if password is not None:
            if not account_field(password):
                raise ValueError("新密码不能为空。")
            salt = secrets.token_bytes(16)
            hashed = password_hash(password, salt)
        with self.db(True) as db:
            current = db.execute("""SELECT name, disabled FROM users WHERE browser_id=? AND name=?
                                    AND approval='approved' AND disabled=?""",
                                 (account["browser_id"], account["name"], account["disabled"])).fetchone()
            if not current:
                raise ValueError("账户已变化，请重新选择。")
            old = current["name"]
            if name is not None and old != name:
                if db.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
                    raise ValueError("登录名已被使用。")
                db.execute("UPDATE users SET name=? WHERE name=?", (name, old))
            else:
                name = old
            if password is not None:
                db.execute("UPDATE users SET salt=?, hash=? WHERE name=?", (salt, hashed, name))
            if disabled is not None:
                db.execute("UPDATE users SET disabled=? WHERE name=?", (disabled, name))
            if disabled or password is not None or name != old:
                db.execute("DELETE FROM sessions WHERE user=?", (old,))

    def limit(self, key, maximum, window):
        now = self.clock()
        with self.db(True) as db:
            db.execute("DELETE FROM attempts WHERE since<=?", (now-window,))
            count = db.execute("SELECT count FROM attempts WHERE key=?", (key,)).fetchone()
            if count and count[0] >= maximum:
                raise Rejected(429, "尝试次数过多，请稍后再试")
            db.execute("""INSERT INTO attempts VALUES (?,?,1)
                          ON CONFLICT(key) DO UPDATE SET count=count+1""", (key, now))

    def login(self, name, password, peer):
        if not account_field(name) or not account_field(password):
            raise Rejected(401, "用户名或密码有误")
        self.limit("login:" + peer, 32, 60)
        self.limit("user:" + digest(name), 10, 60)
        with self.db() as db:
            user = db.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
        actual = password_hash(password, user["salt"] if user else bytes(16))
        if not user or not hmac.compare_digest(actual, user["hash"]):
            raise Rejected(401, "用户名或密码有误")
        if user["approval"] == "pending":
            raise Rejected(403, "注册申请正在等待总机审核，通过后即可登录。")
        if user["approval"] != "approved":
            raise Rejected(403, "注册申请未获通过，请联系发布者。")
        if user["disabled"]:
            raise Rejected(403, "该账户已停用，请联系发布者。")
        sid, now = token(), self.clock()
        with self.db(True) as db:
            if not db.execute("UPDATE users SET last_login=? WHERE name=? AND hash=? AND approval='approved' AND disabled=0",
                              (now, name, user["hash"])).rowcount:
                raise Rejected(401, "账号信息已更新，请重新登录。")
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            db.execute("INSERT INTO sessions VALUES (?,?,?,?)", (digest(sid), name, now+SESSION, now))
        return sid

    def update_account(self, raw, body):
        name, current, password = (body.get(k) for k in ("username", "current_password", "new_password"))
        if set(body) - {"username", "current_password", "new_password"} or not account_field(name) or not account_field(current):
            raise Rejected(400, "请填写登录名和当前密码。")
        if password is not None and not account_field(password):
            raise Rejected(400, "新密码不能为空。")
        with self.db() as db:
            session = self.session(db, raw)
            user = db.execute("SELECT * FROM users WHERE name=?", (session["user"],)).fetchone()
        self.limit("account:" + session["id"], 20, 60)
        if not user or not hmac.compare_digest(password_hash(current, user["salt"]), user["hash"]):
            raise Rejected(403, "当前密码有误。")
        salt = secrets.token_bytes(16) if password is not None else user["salt"]
        hashed = password_hash(password, salt) if password is not None else user["hash"]
        with self.db(True) as db:
            s = self.session(db, raw)
            if s["user"] != user["name"]:
                raise Rejected(409, "账号信息已更新，请重新打开账号设置。")
            try:
                changed = db.execute("UPDATE users SET name=?,salt=?,hash=? WHERE name=? AND hash=?",
                                     (name, salt, hashed, user["name"], user["hash"]))
            except sqlite3.IntegrityError:
                raise Rejected(409, "该登录名已被使用。") from None
            if not changed.rowcount:
                raise Rejected(409, "账号信息已更新，请重新打开账号设置。")
            if name != user["name"]:
                db.execute("UPDATE sessions SET user=? WHERE user=?", (name, user["name"]))
            if password is not None:
                db.execute("DELETE FROM sessions WHERE user=? AND id<>?", (name, s["id"]))
        return {"username": name}

    def session(self, db, raw):
        session = db.execute("SELECT * FROM sessions WHERE id=? AND expires>?", (digest(raw), self.clock())).fetchone()
        if not session:
            raise Rejected(401, "请重新登录")
        return session

    def logout(self, raw):
        with self.db(True) as db:
            session = self.session(db, raw)
            db.execute("DELETE FROM sessions WHERE id=?", (session["id"],))

    def end_publication(self):
        with self.db(True) as db:
            db.execute("DELETE FROM sessions")

    def source_in_use(self):
        now = self.clock()
        with self.db() as db:
            return db.execute("SELECT 1 FROM sessions WHERE expires>? AND heartbeat>? LIMIT 1",
                              (now, now - WEB_HEARTBEAT_TTL)).fetchone() is not None

    def state(self, raw):
        with self.db(True) as db:
            session = self.session(db, raw)
            db.execute("UPDATE sessions SET heartbeat=? WHERE id=?", (self.clock(), session["id"]))
            browser_id = db.execute("SELECT browser_id FROM users WHERE name=?", (session["user"],)).fetchone()[0]
            return {"username": session["user"], "browser_id": browser_id}
