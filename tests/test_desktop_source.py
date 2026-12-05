"""Verify that a normal publication consumes changed native source without changing the Web files."""
import ast
import http.client
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from server.desktop_source import DesktopSource, source_root
from server.httpd import Service
from server.store import Store


def source_fixture(real, root):
    """Use the installed runtime in place. Only the sources exercised by mutation tests need private files."""
    import subprocess
    root.mkdir(parents=True)
    runtime=root/"runtime"
    if os.name=="nt":
        subprocess.run(["cmd.exe","/d","/c","mklink","/J",str(runtime),str(real/"runtime")],
                       stdout=subprocess.DEVNULL,check=True)
    else:
        runtime.symlink_to(real/"runtime",target_is_directory=True)
    shutil.copytree(real/"program",root/"program",ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(real/"使用说明.md",root/"使用说明.md")


class SourceTest(unittest.TestCase):
    def setUp(self):
        real = source_root()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.fixture = self.base / "测试用原版"
        source_fixture(real,self.fixture)
        self.package = self.fixture / "program/quadtank"
        config = patch.dict(os.environ, TANK_WORKBENCH_ROOT=str(self.fixture))
        config.start()
        self.addCleanup(config.stop)
        self.db = Store(self.base / "private.db")
        self.db.create_user("甲","一")

    def test_relative_override_uses_web_folder_for_source_and_release(self):
        # The fixture and the mock release share a parent independent of the process cwd.
        web = self.base / "改名后的 Web"
        (web / "dist").mkdir(parents=True)
        with patch.dict(os.environ, TANK_WORKBENCH_ROOT="../测试用原版"):
            with patch("server.desktop_source.__file__", str(web / "server/desktop_source.py")):
                self.assertEqual(source_root(), self.fixture)
            with patch("sys.frozen", True, create=True), patch("sys.executable", str(web / "dist/publisher.exe")):
                self.assertEqual(source_root(), self.fixture)

    def publish(self):
        service = Service(("127.0.0.1", 0), self.db)
        thread = threading.Thread(target=service.serve_forever, kwargs={"poll_interval":.02})
        thread.start()
        def close():
            service.shutdown()
            service.server_close()
            thread.join()
        self.addCleanup(close)
        return service

    def fetch(self, service, url, *, session=None, body=None, etag=None):
        conn = http.client.HTTPConnection("127.0.0.1", service.server_port, timeout=5)
        headers = {"Content-Type":"application/json", "X-Workbench":"1", "Origin":f"http://127.0.0.1:{service.server_port}"}
        if session:
            headers["Cookie"] = "tank_session=" + session
        if etag:
            headers["If-None-Match"] = '"' + etag + '"'
        try:
            conn.request("GET" if body is None else "POST", url, body=None if body is None else json.dumps(body), headers=headers)
            with conn.getresponse() as res:
                return res.status, res.read()
        finally:
            conn.close()

    def change(self, filename, old, new):
        path = self.package / filename
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old,new), encoding="utf-8")

    def append_to_method(self, filename, classname, method, statement):
        path = self.package / filename
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        node = next(cls for cls in ast.parse("".join(lines)).body if isinstance(cls, ast.ClassDef) and cls.name == classname)
        function = next(m for m in node.body if isinstance(m, ast.FunctionDef) and m.name == method)
        lines.insert(function.end_lineno, " " * (function.col_offset + 4) + statement + "\n")
        path.write_text("".join(lines), encoding="utf-8")

    def test_same_web_package_reads_new_title_editor_and_working_point_on_republish(self):
        first = self.publish()
        session = self.db.login("甲","一","127.0.0.1")
        first.direct_sessions.add("正在采集")
        self.assertEqual(self.fetch(first,"/api/desktop")[0],401)
        original = json.loads(self.fetch(first,"/api/desktop",session=session)[1])
        stamp=first.source_revision
        self.assertIn("historyDiscovery",original)
        self.assertNotIn(str(self.fixture),json.dumps(original,ensure_ascii=False))
        body={"routes":list("aBbA"),"targets_cm":{"L2":6,"L4":6}}
        before = json.loads(self.fetch(first,"/api/preview",session=session,body=body)[1])
        self.change("plant.py", 'design["review_available"] = review_available',
                    'design["review_available"] = review_available\n        design["kp"] *= 2')
        self.change("desktop.py", '"水箱实验工作台"', '"测试台甲"')
        with (self.package/"plant.py").open("a", encoding="utf8") as plant:
            plant.write("\ndef new_native_formula(value):\n    return value * 2\n")
        (self.package/"native_model_helper.py").write_text("GAIN = 1\n",encoding="utf8")
        with (self.package/"simulator.py").open("a",encoding="utf-8") as native_model:
            native_model.write("\nMODEL_NOTE = '使用更新后的原版仿真'\n")
        with (self.fixture / "使用说明.md").open("a", encoding="utf-8") as guide:
            guide.write("\n仅桌面可读的使用说明。\n")
        self.append_to_method("stage_editor.py","StageEditor","feedback",
                              'self.hint.configure(text=self.hint.cget("text") + "原版阶段回读甲")')
        self.append_to_method("desktop_config.py","BenchForm","preview",
                              'self.preview_note.configure(text=self.preview_note.cget("text") + "原版预览甲")')
        second = self.publish()
        # An in-flight publication keeps its own model. A new one uses the modified source.
        self.assertEqual(first.source_revision,stamp)
        v=DesktopSource(pane=True)
        try:
            v.call("configure",{"pane":"workbench","projects":[],"ports":[]})
            page=v.call("open",{"mode":"workbench"})
            self.assertIn("测试台甲",[w.get("text") for w in page["widgets"]])
        finally: v.close()
        self.assertEqual(self.fetch(first,"/app.js")[1],self.fetch(second,"/app.js")[1])
        preview = json.loads(self.fetch(second,"/api/preview",session=session,body=body)[1])
        self.assertIn("原版预览甲",preview["note"])
        self.assertEqual(preview["gains"]["A"]["kp"], 2 * before["gains"]["A"]["kp"])
        self.assertEqual(preview["pumpCells"][0][0], format(2 * before["gains"]["A"]["kp"],".5g"))
        stages = {"index":0,"pid":True,"operation":"view","stages":[{"targets_cm":{"L2":6,"L4":6},"duration_s":None}]}
        edited = json.loads(self.fetch(second,"/api/stages",session=session,body=stages)[1])
        self.assertIn("原版阶段回读甲",edited["hint"])
        for uri in ("/server/desktop_source.py","/program/quadtank/desktop.py","/server/desktop-interfaces.json"):
            self.assertEqual(self.fetch(second,uri)[0],404)
        self.assertFalse(list(self.package.rglob("*.pyc")))
        self.assertFalse((self.fixture/"工作台设置.json").exists())
        first.direct_sessions.discard("正在采集")
        deadline = time.monotonic() + 20
        while first.source_revision == stamp and time.monotonic() < deadline:
            time.sleep(.1)
        self.assertNotEqual(first.source_revision,stamp,first.source_detail)
        self.assertEqual(self.fetch(first,"/api/desktop",session=session)[0],200)

    def test_live_native_docs_examples_and_private_files(self):
        service = self.publish()
        self.assertEqual(self.fetch(service, "/api/help")[0],401)
        token = self.db.login("甲","一","127.0.0.1")
        def read():
            status, raw = self.fetch(service,"/api/help",session=token)
            self.assertEqual(status,200,raw)
            return json.loads(raw)
        original = read()
        self.assertEqual([t["title"] for t in original["topics"]], ["快速使用","项目算法接入","板卡与运行记录"])
        self.assertEqual(self.fetch(service,"/api/help",session=token,etag=original["revision"]), (304,b""))
        examples = {p["name"]:p["example"] for p in original["pages"].values() if "example" in p}
        self.assertEqual(set(examples), {"algorithm_template.py","controller-example.json","board_controller.py"})
        for name, content in examples.items():
            self.assertEqual(content,(self.fixture/"program/examples"/name).read_bytes().decode("utf-8-sig"))
        path = self.fixture / "使用说明.md"
        with path.open("a",encoding="utf-8") as stream:
            stream.write("\n## 本次改动\n打开 [内部文件](program/quadtank/desktop.py) 或 [外部地址](https://example.invalid/)。\n")
        sample = self.fixture/"program/examples/algorithm_template.py"
        with sample.open("a",encoding="utf-8") as stream:
            stream.write("\n# 本机示例变更\n")
        updated = read()
        self.assertNotEqual(updated["revision"], original["revision"])
        self.assertEqual(len(updated["pages"]),len(original["pages"]))
        page = updated["pages"][updated["topics"][0]["id"]]
        self.assertIn("本次改动", "".join(p.get("text","") for p in page["spans"]))
        self.assertFalse(any("target" in p and p.get("text") in ("内部文件","外部地址") for p in page["spans"]))
        self.assertTrue(any("本机示例变更" in p.get("example","") for p in updated["pages"].values()))
        for url in ("/使用说明.md","/program/examples/algorithm_template.py","/program/quadtank/desktop.py"):
            from urllib.parse import quote
            self.assertEqual(self.fetch(service,quote(url),session=token)[0],404)

    def test_new_native_action_executes_and_changed_device_protocol_is_detected(self):
        path = self.package / "desktop.py"
        original = path.read_bytes()
        self.change(path.name, '        self.notebook = ttk.Notebook(outer)',
                    '        ttk.Button(heading, text="新操作", command=self.help_new).pack(side="right")\n'
                    '        self.notebook = ttk.Notebook(outer)')
        self.change(path.name, "    def help(", "    def help_new(self):\n        self.live_phase.configure(text='源回调')\n\n    def help(")
        v=DesktopSource(pane=True)
        try:
            v.call("configure",{"pane":"workbench","projects":[],"ports":[]})
            initial=v.call("open",{"mode":"workbench"})
            button=next(w for w in initial["widgets"] if w.get("text")=="新操作")
            changed=v.call("poll",{"event":{"id":button["id"],"kind":"invoke"}})
            self.assertIn("源回调",[w.get("text") for w in changed["widgets"]])
        finally:v.close()
        path.write_bytes(original)
        self.change("board_pid.py", "GAP_MS = 40", "GAP_MS = 60")
        source=DesktopSource()
        source.close()  # The browser now runs the original raw ADC window.
        self.change("board_pid.py", 'QTL5 = ', 'QTL5 = ["new_wire_word"] + ')
        with self.assertRaises((ValueError, TypeError)):
            DesktopSource()

    def test_config_uses_native_grid(self):
        self.change("desktop_config.py","model.grid(row=4,", "model.grid(row=5,")
        self.change("desktop_config.py","modes.grid(row=5,", "modes.grid(row=4,")
        v=DesktopSource(pane=True)
        try:
            v.call("configure",{"pane":"workbench","projects":[],"ports":[]})
            page=v.call("open",{"mode":"workbench"})
            labels={w.get("text"):w["y"] for w in page["widgets"] if w.get("text")}
            self.assertLess(labels["控制方式"],labels["台架设置"])
        finally:v.close()

    def test_changed_wire_contract_keeps_accounts_available_and_recovers_for_logged_in_users(self):
        path = self.package / "board_pid.py"
        original = path.read_bytes()
        self.change(path.name,'QTL5 = ','QTL5 = ["new_board_signal"] + ')
        server = self.publish()
        self.assertIsNotNone(server.desktop)
        self.assertIn("板卡",server.source_detail)
        self.assertEqual(self.fetch(server, "/")[0], 200)
        self.assertEqual(self.fetch(server, "/api/register", body={"username":"乙", "password":"二"})[0], 200)
        self.assertEqual(self.db.pending_users(), ["乙"])
        self.db.review_user("乙", True)
        self.assertEqual(self.fetch(server, "/api/login", body={"username":"乙", "password":"二"})[0], 200)
        session = self.db.login("乙", "二", "127.0.0.1")
        state = json.loads(self.fetch(server, "/api/state", session=session)[1])
        self.assertTrue(state["source_ready"])
        self.assertTrue(state["source_notice"])
        self.assertNotIn("new_board_signal", state["source_notice"])
        self.assertEqual(self.fetch(server, "/api/desktop", session=session)[0], 200)
        view={"view":"a"*32}
        self.assertEqual(self.fetch(server,"/api/view",session=session,body={**view,"action":"configure",
                             "data":{"client":"b"*32,"pane":"workbench","ports":[],"projects":[]}})[0],200)
        status,body=self.fetch(server,"/api/view",session=session,body={**view,"action":"open","data":{"mode":"workbench"}})
        self.assertEqual(status,200,body)
        self.assertIn("port",[w.get("role") for w in json.loads(body)["widgets"]])
        self.assertEqual(self.fetch(server,"/api/help")[0],401)
        status, body = self.fetch(server,"/api/help",session=session)
        self.assertEqual(status,200,body)
        old_book = json.loads(body)
        with (self.fixture/"使用说明.md").open("a",encoding="utf8") as guide:
            guide.write("\n## 新接口验收期间的最新版说明\n")
        status, body = self.fetch(server,"/api/help",session=session,etag=old_book["revision"])
        self.assertEqual(status,200,body)
        self.assertIn("新接口验收期间的最新版说明",body.decode("utf8"))
        self.assertEqual(self.fetch(server, "/api/account", session=session,
                                   body={"username":"丙", "current_password":"二"})[0], 200)
        path.write_bytes(original)
        deadline = time.monotonic() + 20
        while server.source_notice and time.monotonic() < deadline:
            self.fetch(server, "/api/state", session=session)
            time.sleep(.2)
        ready = json.loads(self.fetch(server, "/api/state", session=session)[1])
        self.assertTrue(ready["source_ready"], server.source_detail)
        self.assertNotEqual(ready["publication"], state["publication"])
        self.assertEqual(self.fetch(server, "/api/desktop", session=session)[0], 200)

    def test_explicit_missing_source_has_no_fallback(self):
        with patch.dict(os.environ, TANK_WORKBENCH_ROOT=str(self.base/"missing")):
            with self.assertRaisesRegex(ValueError,"找不到绿色版"):
                DesktopSource()
