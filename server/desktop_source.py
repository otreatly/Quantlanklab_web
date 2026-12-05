"""Private bridge to the sibling portable workbench, pinned for one publication."""
import hashlib
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading


def source_root():
    if getattr(sys, "frozen", False):
        folder = Path(sys.executable).resolve().parent
        # Source builds can stage the executable in a nested build directory.
        web_root = next((p for p in (folder, *folder.parents) if (p / "workbench_server.py").is_file()),
                        folder.parent if folder.name.lower() == "dist" else folder)
    else:
        web_root = Path(__file__).resolve().parents[1]
    configured = os.environ.get("TANK_WORKBENCH_ROOT")
    relative = Path(configured or "../Quadtanklab_deployment")
    root = (web_root / relative).resolve()
    if (root / "program/quadtank/desktop.py").is_file() and (root / "runtime/python.exe").is_file():
        return root
    raise ValueError(f"找不到绿色版源码或随附 Python。请核对 Web 工程相对位置 {relative}，或设置 TANK_WORKBENCH_ROOT。")


class DesktopSource:
    """Only fixed, read-only workbench operations cross this private pipe."""
    def __init__(self, root=None, *, check_interfaces=True, help_only=False, pane=False, strict=True):
        self.root = source_root() if root is None else root
        self.interface_detail = ""
        self.lock = threading.Lock()
        self.responses = queue.Queue()
        script = Path(__file__).with_name("desktop_source.py")
        # PyInstaller configures Tcl for its own Tk build. The portable interpreter must
        # select the scripts that match its own Tcl/Tk DLLs.
        child_env = {k:v for k,v in os.environ.items()
                     if k.upper() not in ("TCL_LIBRARY", "TK_LIBRARY", "TCLLIBPATH", "PYTHONHOME", "PYTHONPATH")}
        self.proc = subprocess.Popen(
            [str(self.root / "runtime/python.exe"), "-I", "-B", "-X", "utf8", "-u", str(script), str(self.root),
             *(["--help-only"] if help_only else ["--pane"] if pane else [])],
            cwd=script.parent, env=child_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.reader = threading.Thread(target=self._receive, daemon=True)
        self.reader.start()
        if help_only or pane:
            return
        try:
            self.layout = self.call("layout")
            self.hardware = self.call("hardware")
            if check_interfaces:
                from .compatibility import verify
                try:
                    verify(self.root, self.layout, self.hardware)
                except ValueError as exc:
                    if strict: raise
                    self.interface_detail = str(exc)
        except BaseException:
            self.close()
            raise

    def _receive(self):
        try:
            for line in self.proc.stdout:
                self.responses.put(line)
        finally:
            self.responses.put(None)

    def call(self, action, data=None):
        with self.lock:
            if self.proc.poll() is not None:
                raise OSError("工作台源码进程已退出，请重新开启发布。")
            self.proc.stdin.write(json.dumps([action, data], allow_nan=False) + "\n")
            self.proc.stdin.flush()
            try:
                reading=(action=="open" and data.get("mode")=="plot") or (action=="poll" and data.get("recordReady"))
                line = self.responses.get(timeout=110 if reading else 12)
            except queue.Empty:
                self.proc.kill()
                raise OSError("工作台源码响应超时，请重新开启发布。") from None
            if not line:
                raise OSError("无法使用当前绿色版源码，请核对发布程序与工作台版本。")
            reply = json.loads(line)
            if "error" in reply:
                raise ValueError(reply["error"])
            return reply["value"]

    def close(self):
        with self.lock:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.reader.join()
            self.proc.stdout.close()


def desktop_layout(home):
    from quadtank import project_storage as storage
    from quadtank.controller_link import OBSERVATIONS, PRESSURE
    from quadtank.desktop_config import TEMPLATE
    scopes = storage.history_roots({"path":str(home),"archive":str(home)})
    return {"controllerInterface":{"observations":OBSERVATIONS,"defaultObservations":PRESSURE,"template":TEMPLATE.name},
            "historyDiscovery":{
        "roots":[list(p.relative_to(home).parts) for p in scopes if p!=home and p.is_relative_to(home)],
        "archive":storage.ARCHIVE_NAME, "skip":sorted(storage.SKIP_FOLDERS),
        "reports":storage.REPORT_FILES, "metadata":storage.METADATA_FILES,"states":storage.NATIVE_STATES}}


def preview(app, values):
    from quadtank import board_pid
    form = app.form
    routes = values["routes"]
    if not isinstance(routes, list) or len(routes) != len(form.routes):
        raise ValueError("请为各泵出口选择接收水箱。")
    for combo, key in zip(form.routes, routes, strict=True):
        if not isinstance(key, str) or key not in board_pid.DESTINATIONS:
            raise ValueError("接收水箱无效。")
        combo.set(board_pid.DESTINATIONS[key])
    drains = board_pid.normalize_drain_diameters(values.get("drain_diameters_mm"))
    for key, val in drains.items():
        form.drain_inputs[key].set(str(val))
    form.response_text.set(values.get("response_s") or "")
    editor = form.stage_editor
    editor.index = 0
    editor.rows = [{"targets_cm":values["targets_cm"], "duration_s":values.get("duration_s")}]
    # Keep the numeric fields used by earlier Web clients as well as the desktop table text.
    cfg = board_pid.calculate(routes, values["targets_cm"], values.get("response_s"), allow_rest=True,
                              drain_diameters_mm=drains)
    from quadtank import plant
    point = cfg["nominal"]
    gains = plant.nominal_pi_gains(plant.Routing.from_outlets(routes), cfg["targets_cm"],
                                   point["level0_cm"], cfg["response_s"], drain_diameters_mm=drains)
    form.preview()
    return {"pwm":point["pump_pwm"], "levels":dict(zip(plant.MODEL_LEVELS, point["level0_cm"], strict=True)),
            "gains":{k:{f:row[f] for f in ("kp","ki","response_s","at_minimum")} for k,row in gains.items()},
            "pumpCells":[[str(c.cget("text")) for c in row] for row in form.pump_cells.values()],
            "levelCells":[[str(c.cget("text")) for c in row] for row in form.level_cells.values()],
            "note":str(form.preview_note.cget("text"))}


def edit_stages(app, data):
    editor = app.form.stage_editor
    rows, index = data["stages"], data["index"]
    if (not isinstance(rows, list) or not rows or type(index) is not int or not 0 <= index < len(rows)
            or any(not isinstance(row, dict) or not isinstance(row.get("targets_cm"), dict)
                   or "duration_s" not in row for row in rows)):
        raise ValueError("无效的阶段草稿。")
    editor.rows = rows
    editor.pid = data["pid"] is True
    editor.redraw(index)
    action = data["operation"]
    if action == "add-stage":
        editor.add()
    elif action == "add-rest":
        editor.add(rest=True)
    elif action in ("up-stage", "down-stage"):
        editor.move(-1 if action == "up-stage" else 1)
    elif action == "remove-stage":
        editor.remove()
    elif action in ("rest", "target"):
        editor.mode_choice.current(int(action == "rest"))
        editor.change_mode()
    elif action != "view":
        raise ValueError("未知阶段操作。")
    return {"stages":editor.rows, "index":editor.index, "caption":str(editor.caption.cget("text")),
            "hint":str(editor.hint.cget("text")), "cells":[editor.row_values(i) for i in range(len(editor.rows))],
            "disabled":{key:widget.instate(["disabled"]) for key,widget in
                        (("up-stage",editor.up),("down-stage",editor.down),("remove-stage",editor.remove_button))}}


class NativeHelp:
    """Project the portable help reader's own text, styles, anchors and topic order."""
    def __init__(self, root, window):
        self.root, self.window = root.resolve(), window
        self.source = self.root / "program/quadtank/desktop_help.py"
        self.inputs = {}
        self.book = None

    @staticmethod
    def contents(path):
        try:
            if path.resolve(strict=True) == path and path.is_file():
                return path.read_bytes()
        except (OSError, RuntimeError):
            pass
        return None

    def read(self, previous):
        if not self.book or any(self.contents(p) != content for p, content in self.inputs.items()):
            try:
                self.build()
            except Exception as exc:
                raise ValueError("绿色版使用说明正在保存或暂时无法读取。") from exc
        if previous == self.book["revision"]:
            return {"revision": previous}
        return self.book

    def build(self):
        import importlib.util
        from pathlib import PureWindowsPath
        import tkinter as tk

        code = self.contents(self.source)
        if code is None:
            raise ValueError("缺少帮助入口")
        # Read the publisher-selected module afresh, including same-size edits within one second.
        spec = importlib.util.spec_from_file_location("quadtank.desktop_help", self.source)
        native = importlib.util.module_from_spec(spec)
        exec(compile(code, str(self.source), "exec"), native.__dict__)
        inputs = {self.source: code}
        docs, examples = (self.root / "program" / name for name in ("docs", "examples"))
        declared, pending, pages, topics = set(), {}, {}, []

        def destination(parent, raw, *, declared_topic=False):
            target = PureWindowsPath(raw)
            if target.drive or target.root or ":" in raw or "\0" in raw:
                return None
            try:
                lexical = Path(os.path.abspath(parent / target))
                path = lexical.resolve()
            except (OSError, RuntimeError):
                return None
            if lexical != path:
                return None
            if path.suffix.lower() == ".md" and (path.is_relative_to(docs)
                    or path.parent == self.root and (declared_topic or path in declared)):
                return path
            if not declared_topic and path.is_relative_to(examples) and path.suffix.lower() in (".py", ".json"):
                return path
            return None

        def register(path):
            key = hashlib.sha256(path.relative_to(self.root).as_posix().encode("utf8")).hexdigest()[:24]
            pending.setdefault(key, path)
            return key

        for label, relative in native.TOPICS:
            path = destination(self.root, relative, declared_topic=True)
            if path:
                declared.add(path)
                topics.append({"id":register(path), "title":str(label)})
        if not topics:
            raise ValueError("缺少帮助主题")
        algorithm = destination(self.root, native.ALGORITHM_GUIDE, declared_topic=True)
        while len(pages) < len(pending):
            key, path = next((k,p) for k,p in pending.items() if k not in pages)
            data = inputs[path] = self.contents(path)
            page = pages[key] = {"name":path.name}
            if data is None:
                page["error"] = "总机暂时无法读取这份说明文件。"
                continue
            if path.suffix.lower() != ".md":
                page["example"] = data.decode("utf-8-sig")
                continue
            view = tk.Text(self.window)
            try:
                # show_page is the Green reader. Tk itself resolves the overlapping style tags.
                native.show_page(view, path, lambda *_: None)
                spans, active = [], set()
                for kind, value, _ in view.dump("1.0", "end-1c", text=True, tag=True, mark=True):
                    if kind == "tagon":
                        active.add(value)
                    elif kind == "tagoff":
                        active.discard(value)
                    elif kind == "mark" and value.startswith("section:"):
                        spans.append({"anchor":value[8:]})
                    elif kind == "text":
                        span = {"text":value}
                        styles = sorted(active & {"title", "section", "strong", "code"})
                        if styles:
                            span["styles"] = styles
                        for tag in active:
                            if not tag.startswith("target:"):
                                continue
                            filename, _, anchor = tag[7:].partition("#")
                            dest = destination(path.parent, filename) if filename else path
                            if dest:
                                span.update(target=register(dest), section=anchor)
                            break
                        spans.append(span)
                page["spans"] = spans
            finally:
                view.destroy()
            if self.contents(path) != data:
                raise ValueError("文档正在更新")
        book = {"topics":topics, "pages":pages, "algorithm":register(algorithm) if algorithm in declared else None}
        book["revision"] = hashlib.sha256(json.dumps(book, ensure_ascii=False).encode("utf8")).hexdigest()
        self.inputs, self.book = inputs, book


def serve_requests(actions, *, public_error=str):
    for line in sys.stdin:
        try:
            action, data = json.loads(line)
            if action not in actions:
                raise ValueError("未知工作台操作。")
            reply = {"value":actions[action](data)}
        except (ValueError, KeyError, TypeError, ArithmeticError, OSError) as exc:
            reply = {"error":public_error(exc)}
        print(json.dumps(reply, allow_nan=False), flush=True)


def archive_name(data):
    from quadtank.project_storage import archive_description, archive_naming, available_archive_folders
    # Candidate generation only needs sibling names. Client paths never reach the host filesystem.
    configured = data["request"]
    naming = configured.get("archive_naming") or archive_naming(configured)
    label = archive_description({"archive_naming":naming}, data.get("description"))
    existing = data.get("occupied", ())
    if not isinstance(existing, list) or not all(isinstance(name, str) for name in existing):
        raise ValueError("归档目录清单无效。")
    taken = {s.casefold() for s in existing}
    with tempfile.TemporaryDirectory(prefix="tank-name-") as empty:
        for candidate in available_archive_folders(Path(empty), naming["timestamp"], label):
            if candidate.name.casefold() not in taken:
                return {"name":candidate.name, "description":label, "naming":naming}


def serve_view(window, view):
    """Keep dispatching browser input even inside a native Tk wait_window."""
    actions={"configure":view.configure,"open":view.setup,"poll":view.poll,"upload":view.upload,
             "live":view.live,"reset-plot":view.reset_plot}
    def reply(fn, data):
        try:
            value={"value":fn(data)}
        except Exception as exc:
            value={"error":view.public_error(exc)}
        print(json.dumps(value,allow_nan=False),flush=True)
    def dispatch(line):
        action,data=json.loads(line)
        if action in ("configure","poll","open"):
            view.port.open_notice=data.get("deviceNotice","")
        if action=="poll" and view.workbench and "event" in data:
            event=data.pop("event")
            data["interaction"]=True
            # A callback may wait for a modal. Tk services this reply inside the nested loop.
            window.after(1,lambda:reply(view.poll,data))
            view.prompt=None
            try: view.event(event)
            except Exception as exc: view.error=view.public_error(exc)
        else:
            reply(actions[action],data)
    def read():
        for line in sys.stdin: window.after(0,dispatch,line)
        window.after(0,window.destroy)
    window.after(0,lambda:threading.Thread(target=read,daemon=True).start())
    window.mainloop()


def serve_source(root, *, help_only=False, pane=False):
    # The portable interpreter and package come only from the publisher's local configuration.
    sys.path.insert(0, str(root / "program"))
    import _tkinter
    scripts = root / "runtime/tcl"
    for var, package, version, index in (("TCL_LIBRARY","tcl",_tkinter.TCL_VERSION,"init.tcl"),
                                         ("TK_LIBRARY","tk",_tkinter.TK_VERSION,"tk.tcl")):
        folder = scripts / (package + version)
        if (folder / index).is_file():
            os.environ[var] = str(folder)
    if pane:
        sys.path.insert(0,str(Path(__file__).parent))
        from native_view import NativeView, isolated_desktop
        isolated_desktop()
        import tkinter as tk
        with tempfile.TemporaryDirectory(prefix="tank-browser-view-") as home:
            window=tk.Tk()
            view=NativeView(root,Path(home),window)
            try:
                serve_view(window,view)
            finally:
                view.close()
        return
    import tkinter as tk
    if help_only:
        window = tk.Tk()
        window.withdraw()
        try:
            serve_requests({"help":NativeHelp(root, window).read})
        finally:
            window.destroy()
        return
    from tkinter import ttk
    from quadtank import __version__, board_pid, calibration_page, desktop, desktop_config, plant, stages
    from serial import Serial
    from serial.tools import list_ports
    def no_host_serial(*args, **kwargs):
        raise OSError("请在接板电脑的网页中选择本机串口。")
    Serial.open = no_host_serial
    list_ports.comports = lambda *args, **kwargs: []
    desktop_config.ports = calibration_page.ports = lambda: []
    with tempfile.TemporaryDirectory(prefix="tank-web-layout-") as home:
        home = Path(home)
        window = app = help_book = None
        def tk_root():
            nonlocal window
            if window is None:
                window=tk.Tk()
                window.withdraw()
            return window
        def legacy(fn, data):
            nonlocal app
            if app is None:
                app=desktop.Desktop(tk_root(),home)
                app.form.stage_editor.on_change=None
            return fn(app,data)
        def help_pages(data):
            nonlocal help_book
            if help_book is None: help_book=NativeHelp(root,tk_root())
            return help_book.read(data)
        layout=desktop_layout(home)
        hardware={"release":__version__,"model":plant.MODEL_ID,"max_pwm":plant.P["maxPwm"],
                  "qtl5":board_pid.QTL5,"adc":board_pid.ADC}
        try:
            serve_requests({"layout":lambda _:layout, "hardware":lambda _:hardware, "help":help_pages,
                "preview":lambda data:legacy(preview,data),"stages":lambda data:legacy(edit_stages,data),
                "plan":stages.normalize_stages,"archive-name":archive_name})
        finally:
            if app:
                app.history_worker.shutdown(wait=True)
                app.lab.close()
            if window: window.destroy()


if __name__ == "__main__":
    try:
        serve_source(Path(sys.argv[1]), help_only="--help-only" in sys.argv[2:], pane="--pane" in sys.argv[2:])
    except Exception as error:
        print(json.dumps({"error":"无法读取原版工作台。"+str(error)}), flush=True)
