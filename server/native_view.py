"""Display original Tk widgets using geometry and drawing commands in one private browser session."""
import base64
from collections import deque
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from threading import Condition
from time import monotonic
from weakref import WeakKeyDictionary


def confine_view(home, source):
    """A selected record or widget value is never a path capability on the publisher."""
    def permit(path, importing=False):
        if isinstance(path,int) or path is None:
            return
        target=Path(os.fsdecode(path)).resolve()
        if importing and (target.is_relative_to(source/"program"/"quadtank") or target.is_relative_to(source/"runtime")):
            frame=sys._getframe(2)
            while frame:
                if frame.f_globals.get("__name__") in ("importlib._bootstrap_external","_frozen_importlib_external"):
                    return
                frame=frame.f_back
        if not target.is_relative_to(home):
            raise PermissionError("此窗口只能访问本次浏览器会话授权的数据。")

    def check(event, args):
        if event in {"open","os.listdir","os.scandir","os.remove","os.rmdir","os.mkdir","os.chmod","os.truncate"}:
            permit(args[0],event in ("os.listdir","os.scandir") or (event=="open" and args[1] in ("r","rb")))
        elif event in {"os.rename","os.link","os.symlink"}:
            permit(args[0]); permit(args[1])
        elif event in {"subprocess.Popen","os.startfile","os.system","socket.connect","socket.bind","os.chdir"}:
            raise PermissionError("此操作需要使用者电脑提供对应权限。")
    sys.addaudithook(check)


def isolated_desktop():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        from uuid import uuid4
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.CreateDesktopW.restype = wintypes.HANDLE
        desk = user.CreateDesktopW("TankView-" + uuid4().hex, None, None, 0, 0x01ff, None)
        if not desk or not user.SetThreadDesktop(wintypes.HANDLE(desk)):
            raise OSError("无法创建此浏览器专用的窗口。")


class CalibrationPort:
    """One acknowledged local USB connection owned by CalibrationBoard's I/O thread."""
    def __init__(self):
        self.cv = Condition()
        self.input = bytearray()
        self.out = deque()
        self.seq = self.ack = 0
        self.failed = ""
        self.opened = False
        self.open_notice = ""

    def send(self, kind, value):
        with self.cv:
            if self.failed:
                raise OSError(self.failed)
            self.seq += 1
            self.out.append(dict(kind=kind, value=value, seq=self.seq))
            if not self.cv.wait_for(lambda: self.ack == self.seq or self.failed, 3) or self.failed:
                raise OSError(self.failed or "本机串口未确认。")

    @contextmanager
    def connection(self, device):
        with self.cv:
            if self.open_notice: raise OSError(self.open_notice)
            self.failed = ""
            self.input.clear()
            self.ack = self.seq
        self.send("open", device)
        self.opened = True
        try:
            yield self
        finally:
            self.opened = False
            self.out.append(dict(kind="close"))

    @property
    def in_waiting(self):
        with self.cv:
            return len(self.input)

    def reset_input_buffer(self):
        with self.cv:
            self.input.clear()

    def write(self, payload):
        self.send("write", payload.decode("ascii"))
        return len(payload)

    def read(self, count):
        with self.cv:
            self.cv.wait_for(lambda: self.failed or self.input, .025)
            if self.failed:
                raise OSError(self.failed)
            data = bytes(self.input[:count])
            del self.input[:count]
            return data

    def receive(self, msg):
        with self.cv:
            if msg.get("failure"):
                reason=msg["failure"]
                self.failed = "使用者的串口读取或写入中断。" + (reason[:150] if isinstance(reason,str) else "")
            if "ack" in msg:
                if msg["ack"] != self.seq:
                    raise ValueError("串口回执顺序有误。")
                self.ack = self.seq
            if msg.get("bytes"):
                self.input.extend(base64.b64decode(msg["bytes"], validate=True))
                if len(self.input) > 262144:
                    self.failed = "串口数据积压。"
            self.cv.notify_all()


class NativeView:
    def __init__(self, root, home, window):
        import tkinter as tk
        from tkinter import commondialog, font, messagebox, ttk
        from quadtank import calibration_board, calibration_page, desktop, desktop_config
        from serial import Serial
        from serial.tools import list_ports
        self.tk, self.ttk, self.font = tk, ttk, font
        self.home, self.window = home, window
        self.port = CalibrationPort()
        self.port_names = []
        calibration_board.connection = self.port.connection
        list_ports.comports = lambda *a, **kw: []
        def unavailable(*a, **kw):
            raise OSError("请选择使用者电脑的串口。")
        Serial.open = unavailable
        def browser_dialog(*args, **kwargs):
            raise ValueError("请通过网页选择使用者电脑上的文件或目录。")
        commondialog.Dialog.show = browser_dialog
        desktop_config.ports = calibration_page.ports = lambda: [(p,p) for p in self.port_names]
        self.prompt = self.confirmed = self.error = None
        def ask(title, message, **kw):
            question = [str(title), str(message)]
            if self.confirmed == question:
                self.confirmed = None
                return True
            self.prompt = question
            return False
        messagebox.askyesno = messagebox.askokcancel = ask
        messagebox.showerror = messagebox.showwarning = messagebox.showinfo = lambda title, msg, **kw: setattr(self,"error",str(msg))
        from browser_workbench import BrowserWorkbench
        self.workbench_class = BrowserWorkbench
        original_button = ttk.Button.__init__
        def remember_callback(button,*args,**kw):
            original_button(button,*args,**kw)
            button._browser_callback = getattr(kw.get("command"), "__name__", "")
        ttk.Button.__init__ = remember_callback
        try:
            self.app = desktop.Desktop(window, home)
        finally:
            ttk.Button.__init__ = original_button
        window.after_cancel(self.app.poll_id)
        window.report_callback_exception = lambda t, value, tb: setattr(self,"error",str(value))
        self.projects = {}
        self.setup_running = False
        self.plot = self.monitor_id = None
        self.folder = home / "plot"
        self.folder.mkdir()
        self.mode = ""
        self.view = None
        self.shown = {}
        self.receipts = {}
        self.actions = []
        self.setups = {}
        self.buffers = {}
        self.labels = {}
        self.prompt_event = None
        self.widget_keys = WeakKeyDictionary()
        self.options_by_class = {}
        self.fonts = {}
        self.workbench = None
        self.widget_count = 0
        self.scene = {}
        self.scene_order = []
        self.scene_revision = 0
        self.last_paint = 0.
        self.cal_state = {}
        self.delivery = None
        self.delivery_seq = 0
        self.tree_ids = WeakKeyDictionary()
        self.scroll_receipts = WeakKeyDictionary()
        self.requested_round = None
        self.dirty = deque()
        self.app.calibration_available = lambda: not self.setup_running
        window.overrideredirect(True)
        window.deiconify()
        lab = self.app.lab
        def control(kind, run_id, **args):
            if self.monitor_id != run_id:
                raise ValueError("本轮运行已变化。")
            self.actions.append({"kind":kind,"run_id":run_id,"args":args})
        lab.pause_pumps=lambda run_id: control("pause",run_id)
        lab.choose_zero=lambda run_id,review,action: control("zero",run_id,review=review,action=action)
        lab.set_pumps=lambda run_id,revision,pwm,**kw: control("pumps",run_id,revision=revision,pwm=pwm,**kw)
        lab.set_targets=lambda run_id,revision,fields,**kw: control("targets",run_id,revision=revision,fields=fields,**kw)
        # Complete imports before restricting all subsequent file access to this private workspace.
        from quadtank import board_firmware, plot_window, plot_data, calibration_model, calibration_trace
        import codecs
        codecs.lookup("utf-8-sig")
        release=board_firmware.release()
        board_firmware.release=lambda:release.copy()
        confine_view(home.resolve(),root.resolve())

    def configure(self, data):
        self.last_paint=0.
        self.setup_running = bool(data.get("running"))
        ids = set()
        items = data.get("projects", [])
        if not isinstance(items,list) or len(items) > 256:
            raise ValueError("项目列表无效。")
        for row in items:
            key, label = row["id"], row["name"]
            if not re.fullmatch("[0-9a-f]{32}", key) or not isinstance(label,str) or len(label)>240:
                raise ValueError("项目标识无效。")
            path = self.home / key
            path.mkdir(exist_ok=True)
            self.projects.setdefault(key,{}).update(id=key,name=label,path=str(path),archive=str(path),captures="")
            ids.add(key)
        self.app.config.update(projects=[self.projects[k] for k in self.projects if k in ids],
                               active_project=data.get("active"))
        self.port_names = [n for n in data.get("ports",[]) if isinstance(n,str) and re.fullmatch(r"USB-\d{1,6}",n)]
        if data.get("pane")=="workbench" and self.workbench is None:
            self.workbench=self.workbench_class(self)
        if self.workbench:
            self.workbench.configure(data)
        else:
            self.app.calibration.refresh_ports(guide=True)

    def public_error(self, error):
        if isinstance(error,OSError) and error.filename:
            return error.strerror or "会话中的数据文件无法读取。"
        return str(error).replace(str(self.home),"本机数据")

    def path(self, file):
        if not isinstance(file,list):
            raise ValueError("数据文件无效。")
        if file==["input.csv"]:
            return self.folder/"input.csv"
        if len(file)==1 and file[0] in {"samples.csv","adc.csv","adc_raw.csv","control.csv","stages.csv","stage_events.jsonl","model.json","board.json","live.json","result.json","guided_result.json","summary.json","recording_summary.json","report.md","report.html","comparison.csv","metrics.csv","data.csv"}:
            return self.folder / file[0]
        if (len(file)==3 and (file[0] in self.projects or file[0]=="local") and re.fullmatch("[0-9a-f]{32}",file[1])
                and re.fullmatch(r"(draft\.json|report\.json|segment-\d+\.jsonl|[a-zA-Z_-]+-\d+\.json)",file[2])):
            root = self.app.lab.root if file[0]=="local" else Path(self.projects[file[0]]["path"])
            return root / "传感器标定" / file[1] / file[2]
        raise ValueError("工作台没有请求此数据文件。")

    def upload(self, data):
        path = self.path(data["file"])
        if "record" in data:
            if not self.workbench or len(data["file"])!=1: raise ValueError("记录文件无效。")
            directory=self.workbench.directory(data["record"])
            if data.get("replay"): directory=directory/"replay"
            path=directory/path.name
            if data.get("missing"):
                path.unlink(missing_ok=True)
                return {}
        offset = data["offset"]
        if type(offset) is not int or offset < 0:
            raise ValueError("文件位置无效。")
        payload = base64.b64decode(data["bytes"], validate=True)
        if len(payload)>262144:
            raise ValueError("请分段读取文件。")
        path.parent.mkdir(parents=True,exist_ok=True)
        target=path.with_suffix(path.suffix+".part") if "final" in data else path
        if offset and (not target.exists() or target.stat().st_size != offset):
            raise ValueError("数据分段不连续，请重新读取。")
        with target.open("ab" if offset else "wb") as f:
            f.write(payload)
        if "final" in data:
            if not data["final"]: return {}
            target.replace(path)
        if len(data["file"])==3:
            stat = path.stat()
            self.cal_state[path]=(stat.st_mtime_ns,stat.st_size)
        return {}

    def calibration_changes(self, receipt):
        if self.delivery and receipt==self.delivery_seq:
            for path,state in self.delivery[1]:
                self.cal_state[path]=state
            self.delivery=None
        if self.delivery:
            return self.delivery[0]
        changes,states=[],[]
        budget=196608
        roots = {"local":self.app.lab.root, **{k:Path(v["path"]) for k,v in self.projects.items()}}
        for key, root in roots.items():
            for path in sorted((root/"传感器标定").glob("*/*"),key=lambda p:(p.name=="draft.json",str(p))):
                if path.suffix==".part" or not path.is_file():
                    continue
                ident = [key,path.parent.name,path.name]
                if self.path(ident)!=path:
                    continue
                stat = path.stat()
                state=(stat.st_mtime_ns,stat.st_size)
                old=self.cal_state.get(path)
                if old==state:
                    continue
                offset=old[1] if old and path.suffix==".jsonl" and old[1]<state[1] else 0
                with path.open("rb") as f:
                    f.seek(offset)
                    block=f.read(max(0,budget))
                end=offset+len(block)
                states.append((path,(stat.st_mtime_ns,end)))
                changes.append(dict(file=ident,offset=offset,bytes=base64.b64encode(block).decode("ascii")))
                budget-=len(block)
                if budget<=0: break
            if budget<=0: break
        if changes:
            self.delivery_seq+=1
            self.delivery=changes,states
        return changes

    def setup(self, data):
        mode=data["mode"]
        if mode not in ("workbench","calibration","plot","live","tab","result"):
            raise ValueError("原版窗口无效。")
        self.mode="workbench" if self.workbench else mode
        self.size(data)
        if mode=="workbench":
            self.view=self.window
        elif mode=="tab":
            ident=data.get("nativeIndex")
            if type(ident) is not int or not 0<=ident<len(self.app.notebook.tabs()):
                raise ValueError("原版页签不存在。")
            name=self.app.notebook.tabs()[ident]
            if name in map(str,(self.app.workspace,self.app.history_page,self.app.calibration)):
                raise ValueError("请从工作台的对应入口打开。")
            self.app.notebook.select(ident)
            self.view=self.window.nametowidget(name)
        elif mode=="calibration":
            self.app.notebook.select(self.app.calibration)
            self.view=self.app.calibration
        elif mode=="result":
            from datetime import datetime
            from quadtank.run_views import RunRecord, STATES
            from quadtank.project_storage import NativeRun, metadata
            info=data["record"]
            kind=info["kind"]
            directory=self.folder
            stamp=datetime.fromisoformat(info["created_at"].replace("Z","+00:00"))
            run=native=None
            if kind==1:
                run={k:info.get(k,"") for k in ("id","project","scenario_label","algorithm_label","state","error")}
                run.update(result=metadata(directory/"result.json") or {"metrics":[],"charts":[]})
                self.app.lab.lookup=lambda ident:run if ident==run["id"] else None
            else:
                file=self.path([info["file"]])
                if kind==3 and not file.exists():
                    file.touch()
                native=NativeRun(directory,file,stamp.timestamp(),info["title"],"analysis" if kind==3 else "capture",info["state"],info["source"])
            record=RunRecord(info["id"],stamp,kind,info["title"],STATES.get(info["state"],info["state"]),
                             info["owner"],info["source"],directory,run=run,native=native,notes=info.get("notes",""))
            self.app.notebook.select(self.app.history_page)
            self.window.update()
            self.app.history_expanded=True
            self.app.layout_history()
            self.window.update()
            self.app.result_key=None
            self.app.render_result(record)
            self.app.open_history_path=lambda p:self.actions.append({"kind":"openLocal","name":p.name})
            def open_report(path):
                if re.fullmatch(r"[0-9a-f]{32}",path.parent.name) and re.fullmatch(r"(?:report|[a-zA-Z_-]+-\d+)\.json",path.name):
                    self.actions.append({"kind":"calReport","round":path.parent.name,"file":path.name})
            self.app.open_calibration_report=open_report
            self.app.plot_record_data=lambda _:self.actions.append({"kind":"plot"})
            self.view=self.app.result
        elif mode=="plot":
            from quadtank.plot_data import acquisition, from_archive
            from quadtank.plot_window import PlotWindow
            folder=self.folder
            if self.workbench and "id" in data:
                ident=data["id"]
                if self.workbench.selected!=ident or self.workbench.page()!="history":
                    return self.poll({})
                row=self.workbench.records[ident][1]
                replay=data.get("replay")
                if row.run and row.run["project"]=="replay":
                    row.run["record_path"]=str(row.directory/"replay"/replay) if replay in ("samples.csv","input.csv") else None
                plot_data=row.plot_data()
                from dataclasses import replace
                title=plot_data.title.replace(row.directory.name,self.labels[str(row.directory)])
                if replay=="input.csv" and title=="input.csv": title=str(data.get("replayName") or title)
                plot_data=replace(plot_data,title=title)
            elif (folder/"data.csv").is_file() and not (folder/"samples.csv").is_file():
                record=data.get("record",{})
                plot_data=from_archive({k:record[k] for k in ("project","kind","replay") if k in record} |
                                       {"directory":str(folder)})
            else:
                plot_data=acquisition(folder,simulated=bool(data.get("simulated")))
            if self.plot and self.plot.winfo_exists():
                self.plot.destroy()
            self.plot=PlotWindow(self.window,plot_data)
            self.plot.overrideredirect(True)
            self.plot.geometry(self.fit_geometry(self.plot,self.plot_width,self.plot_height))
            self.view=self.plot
        elif mode=="live":
            from quadtank.quick_lab import DRAFT
            m=data["request"]
            if not re.fullmatch("[0-9a-f]{32}",m["id"]):
                raise ValueError("运行 ID 无效。")
            self.monitor_id=m["id"]
            directory=self.app.lab.root/(DRAFT+self.monitor_id)
            directory.mkdir(parents=True,exist_ok=True)
            self.monitor=directory
            self.app.notebook.select(self.app.workspace)
            # The browser places this native card beside the configuration pane. Give the card its full pane width.
            if not self.workbench:
                self.app.workspace.body.unbind("<Configure>")
                self.app.config_card.grid_remove()
                self.app.workspace.body.columnconfigure(0,weight=1)
                self.app.workspace.body.columnconfigure(1,weight=0)
                self.app.monitor_card.grid_configure(row=0,column=0,columnspan=2,sticky="new")
            self.app.lab.active=self.monitor_id
            self.app.begin_monitor({**{k:m.get(k,"") for k in ("id","project","source","project_label","scenario_label","algorithm_label","port")}, "directory":str(directory)})
            self.view=self.app.monitor_card
        # Tk on Windows delivers the top-level resize before it lays out the canvas window's children.
        self.window.update()
        return self.poll({})

    def size(self, data):
        width,height=int(data.get("width",960)),int(data.get("height",680))
        self.plot_width,self.plot_height=int(data.get("plotWidth",width)),int(data.get("plotHeight",height))
        self.geometry=self.fit_geometry(self.window,width,height)
        self.window.geometry(self.geometry)
        if self.plot and self.plot.winfo_exists():
            self.plot.geometry(self.fit_geometry(self.plot,self.plot_width,self.plot_height))

    @staticmethod
    def fit_geometry(window,width,height):
        min_width,min_height=window.minsize()
        width=max(240,min(2500,width))
        actual=max(min_width,width)
        height=max(min_height,min(2400,round(height*actual/width)))
        return f"{actual}x{height}+0+0"

    def live(self,data):
        self.last_paint=0.
        from quadtank.protocol import replace_json
        if self.monitor_id!=data["id"]:
            raise ValueError("本轮运行已变化。")
        for name, chunk in data.get("chunks",{}).items():
            if name in ("samples.csv","stages.csv","adc.csv") and isinstance(chunk,str):
                with (self.monitor/name).open("a",encoding="utf-8",newline="") as f:
                    f.write(chunk)
        for name,value in data.get("documents",{}).items():
            if name in ("live.json","board.json"):
                replace_json(self.monitor/name,value)
        if data.get("signals") is not None:
            for name in ("pause","stop","zero_decision.json","target_request.json","pump_request.json"):
                flag=self.monitor/name
                if name in data["signals"]: flag.touch(exist_ok=True)
                else: flag.unlink(missing_ok=True)
        if "ended" in data:
            outcome=data["ended"]
            run={**(self.app.live_run or self.app.finished_run),"state":outcome["status"],
                 "pending_save":not outcome["saved"],"error":outcome.get("message","")}
            self.app.lab.active=None
            self.app.finish_monitor(run)
            self.app.review_button.configure(command=lambda:self.actions.append({"kind":"review","run_id":self.monitor_id}))
        elif self.mode in ("live","workbench") and self.app.live_run:
            self.app.update_monitor()
        return {}

    def font_style(self, w, name):
        if not name: return None
        key = str(name)
        if key in self.fonts: return self.fonts[key]
        try:
            values = w.tk.splitlist(w.tk.call("font", "actual", name))
            a = dict(zip(values[::2], values[1::2]))
            self.fonts[key] = [a["-family"], int(a["-size"]), a["-weight"], a["-slant"]]
            return self.fonts[key]
        except self.tk.TclError:
            return None

    def paint(self,c):
        out=[]
        for i in c.find_all():
            typ=c.type(i)
            if typ not in ("line","rectangle","polygon","oval","text","arc"): continue
            config=c.itemconfigure(i)
            row={"type":typ,"xy":c.coords(i)}
            for opt in ("fill","outline","width","dash","text","anchor","justify","start","extent","style","state"):
                if opt in config and (val:=c.itemcget(i,opt)):
                    row[opt]=val
            if typ=="text": row["font"]=self.font_style(c,c.itemcget(i,"font"))
            out.append(row)
        return out

    def snapshot(self):
        from quadtank.ui_layout import ScrollPane
        self.window.update_idletasks()
        base=self.view
        if not base: return []
        tk,ttk=self.tk,self.ttk
        self.shown={}
        rows=[]
        bx, by = base.winfo_rootx(), base.winfo_rooty()
        styles = {}
        self.fonts.clear()
        def visit(w, bounds=None, area=None, origin=(0,0), port=None):
            if not w.winfo_ismapped(): return
            if isinstance(w,tk.Toplevel) and w is not base: return
            pane=w.master if isinstance(w.master,ScrollPane) else None
            if pane and w is pane.bar:
                return  # The browser draws the working scrollbar inside this pane's own viewport.
            k=w.winfo_class()
            # Coordinates come from Tk, including the original scroll position and responsive layout.
            x=w.winfo_rootx()-bx-origin[0]; y=w.winfo_rooty()-by-origin[1]
            ww,hh=w.winfo_width(),w.winfo_height()
            scrollport=pane is not None and w is pane.canvas
            if scrollport: ww+=pane.bar.winfo_width()
            key=self.widget_keys.get(w)
            if key is None:
                self.widget_count+=1
                key=str(self.widget_count); self.widget_keys[w]=key
            widget={"id":key,"kind":k,"x":x,"y":y,"w":ww,"h":hh}
            if port: widget["port"]=port
            if self.workbench:
                area=self.workbench.regions.get(w,area)
                if area: widget["area"]=area
            left,top,right,bottom=x,y,x+ww,y+hh
            if bounds:
                left=max(left,bounds[0]); top=max(top,bounds[1])
                right=min(right,bounds[2]); bottom=min(bottom,bounds[3])
            if right<=left or bottom<=top: return
            widget["clip"]=[top-y,x+ww-right,y+hh-bottom,left-x]
            if k not in self.options_by_class: self.options_by_class[k]=set(w.keys())
            opts=self.options_by_class[k]
            if isinstance(w,(ttk.Button,tk.Button)): widget["press"]=bool(w.bind("<ButtonPress-1>"))
            if w.bind("<KeyPress-space>"): widget["space"]=True
            for name in ("text","background","foreground","anchor","justify","state","orient"):
                if name in opts: widget[name]=str(w.cget(name))
            if "font" in opts: widget["font"]=self.font_style(w,w.cget("font"))
            if isinstance(w,ttk.Widget):
                widget["disabled"]=w.instate(["disabled"])
                style=str(w.cget("style")) or k
                if style not in styles:
                    styles[style]={}
                    for opt in ("background","foreground","font"):
                        val=w.tk.call("ttk::style","lookup",style,"-"+opt)
                        if val: styles[style][opt]=self.font_style(w,val) if opt=="font" else str(val)
                for opt,val in styles[style].items():
                    if not widget.get(opt): widget[opt]=val
            if isinstance(w,ttk.Combobox): widget.update(values=list(w.cget("values")),value=w.get(),editable=str(w.cget("state"))=="normal")
            elif isinstance(w,(ttk.Menubutton,tk.Menubutton)) and w.cget("menu"):
                menu=w.nametowidget(str(w.cget("menu")))
                widget["menu"]=[[i,menu.entrycget(i,"label"),menu.entrycget(i,"state")!="disabled"]
                                for i in range((menu.index("end") if menu.index("end") is not None else -1)+1)
                                if menu.type(i)=="command"]
            elif isinstance(w,(tk.Entry,ttk.Entry,ttk.Scale,tk.Scale)):
                widget["value"]=w.get()
                if isinstance(w,(ttk.Scale,tk.Scale)):
                    widget.update(minimum=float(w.cget("from")),maximum=float(w.cget("to")))
            elif isinstance(w,tk.Text): widget["value"]=w.get("1.0","end-1c")
            elif isinstance(w,(ttk.Checkbutton,tk.Checkbutton,ttk.Radiobutton,tk.Radiobutton)):
                v=w.getvar(w.cget("variable")); widget["checked"]=str(v)==str(w.cget("onvalue") if "onvalue" in opts else w.cget("value"))
            elif isinstance(w,ttk.Treeview):
                widget["columns"]=[w.heading(col,"text") for col in w.cget("columns")]
                widget["widths"]=[w.column(col,"width") for col in w.cget("columns")]
                widget["treeView"]=[w.xview(),w.yview()]
                widget["scrollAck"]=self.scroll_receipts.get(w,0)
                mapping={hashlib.sha256(i.encode()).hexdigest()[:24]:i for i in w.get_children()}
                self.tree_ids[w]=mapping
                widget["rows"]=[[token,list(w.item(i,"values"))] for token,i in mapping.items()]
                widget["selection"]=[k for k,i in mapping.items() if i in w.selection()]
            elif isinstance(w,ttk.Notebook):
                widget["tabs"]=[w.tab(tab,"text") for tab in w.tabs()]
                widget["current"]=w.index("current")
            elif isinstance(w,tk.Canvas):
                if scrollport:
                    widget.update(scrollHeight=pane.body.winfo_height(),scrollTop=round(w.canvasy(0)),
                                  scrollAck=self.scroll_receipts.get(w,0))
                else:
                    widget["items"]=self.paint(w)
                    if w.bind("<Double-Button-1>"): widget["double"]=True
            if isinstance(w, (tk.Scrollbar,ttk.Scrollbar)): widget["fraction"]=w.get()
            if isinstance(w,(ttk.LabelFrame,tk.LabelFrame)): widget["border"]=True
            rows.append(widget); self.shown[key]=w
            if self.workbench: self.workbench.describe(w, widget)
            if scrollport:
                body=pane.body
                visit(body,None,area,(body.winfo_rootx()-bx,body.winfo_rooty()-by),key)
            else:
                for child in w.winfo_children(): visit(child,(left,top,right,bottom),area,origin,port)
        visit(base)
        return rows

    def event(self, data):
        w=self.shown.get(data.get("id"))
        if not w or not w.winfo_exists() or not w.winfo_ismapped(): return
        tk,ttk=self.tk,self.ttk
        if self.workbench and w is self.app.plot_record and data.get("kind")=="invoke":
            row=self.app.selected_history_row()
            if row and row.id in self.workbench.pending_history:
                self.workbench.plot_after_read=row.id
                return
        if isinstance(w,ttk.Widget):
            if w.instate(["disabled"]): return
        elif "state" in w.keys() and str(w.cget("state"))=="disabled": return
        op=data.get("kind"); v=data.get("value","")
        if op=="invoke" and isinstance(w,(ttk.Button,tk.Button,ttk.Checkbutton,tk.Checkbutton,ttk.Radiobutton,tk.Radiobutton)):
            w.invoke()
        elif op=="menu" and isinstance(w,(ttk.Menubutton,tk.Menubutton)) and type(v) is int:
            menu=w.nametowidget(str(w.cget("menu")))
            last=menu.index("end")
            if last is not None and 0<=v<=last and menu.type(v)=="command" and menu.entrycget(v,"state")!="disabled":
                menu.invoke(v)
        elif op=="focus":
            w.focus_force()
            if isinstance(w,ttk.Combobox) and w.cget("postcommand"):
                w.tk.call(*w.tk.splitlist(w.cget("postcommand")))
        elif op=="value" and isinstance(v,str) and len(v)<=16384:
            if isinstance(w,ttk.Combobox) and v in w.cget("values"):
                w.current(w.cget("values").index(v));w.event_generate("<<ComboboxSelected>>")
            elif isinstance(w,ttk.Combobox) and str(w.cget("state"))=="normal":
                w.set(v); w.event_generate("<KeyRelease>")
            elif isinstance(w,(tk.Entry,ttk.Entry)) and str(w.cget("state"))!="readonly":
                w.delete(0,"end");w.insert(0,v);w.event_generate("<KeyRelease>")
            elif isinstance(w,tk.Text):
                w.delete("1.0","end");w.insert("1.0",v)
            elif isinstance(w,(ttk.Scale,tk.Scale)):
                w.set(float(v)); w.event_generate("<ButtonRelease-1>")
        elif op=="tab" and isinstance(w,ttk.Notebook) and type(v)==int and 0<=v<len(w.tabs()): w.select(v)
        elif op in ("row","openrow","rowmenu") and isinstance(w,ttk.Treeview) and v in self.tree_ids.get(w,{}):
            v=self.tree_ids[w][v]
            if self.mode=="calibration" or (self.workbench and self.workbench.page()=="calibration"):
                record=Path(v)
                if record.parent.parent.name=="传感器标定" and re.fullmatch("[a-f0-9]{32}",record.parent.name):
                    base=record.parent.parent.parent
                    key=next((k for k,p in self.projects.items() if Path(p["path"])==base),
                             "local" if base==self.app.lab.root else None)
                    if key is not None:self.requested_round=[key,record.parent.name]
            w.selection_set(v);w.focus(v);w.see(v)
            if op=="openrow":
                if w is self.app.tree:
                    self.app.open_selected()
                else:
                    w.focus_force()
                    w.event_generate("<Return>")
            if op=="rowmenu" and w is self.app.tree: self.app.record_menu_at_selection(None)
        elif op=="scroll" and isinstance(w,(ttk.Scrollbar,tk.Scrollbar)):
            command=w.cget("command")
            if command: w.tk.call(*w.tk.splitlist(command),"moveto",max(0,min(1,float(v))))
        elif op=="viewport" and isinstance(w,(tk.Canvas,ttk.Treeview)):
            self.scroll_receipts[w]=int(data["seq"])
            w.yview_moveto(max(0,min(1,float(v))))
            if isinstance(w,ttk.Treeview): w.xview_moveto(max(0,min(1,float(data["left"]))))
        elif op=="double" and isinstance(w,tk.Canvas):
            binding=w.bind("<Double-Button-1>")
            if binding:
                w.tk.call("bind",str(w),"<<BrowserDoubleClick>>",binding)
                w.event_generate("<<BrowserDoubleClick>>",x=int(data["x"]),y=int(data["y"]))
        elif op in {"down","up","move","drag","rightdown","rightup","rightdrag","wheel","zoom","enter","escape","delete","spaceDown","spaceUp"}:
            events={"down":"<ButtonPress-1>","up":"<ButtonRelease-1>","move":"<Motion>","drag":"<B1-Motion>",
                    "rightdown":"<ButtonPress-3>","rightup":"<ButtonRelease-3>","rightdrag":"<B3-Motion>","wheel":"<MouseWheel>",
                    "zoom":"<Control-MouseWheel>","enter":"<Return>","escape":"<Escape>","delete":"<Delete>",
                    "spaceDown":"<KeyPress-space>","spaceUp":"<KeyRelease-space>"}
            args={"x":int(data.get("x",0)),"y":int(data.get("y",0))}
            args.update(rootx=w.winfo_rootx()+args["x"],rooty=w.winfo_rooty()+args["y"])
            if op in ("wheel","zoom"): args["delta"]=120 if float(v)>0 else -120
            if op in ("spaceDown","spaceUp","enter","escape","delete"): w.focus_force()
            if os.name=="nt" and "age" in data and op in ("spaceDown","down"):
                import ctypes
                args["time"]=(ctypes.windll.kernel32.GetTickCount()-max(0,min(60000,int(data["age"])))) & 0xffffffff
            w.event_generate(events[op], **args)
        if self.prompt: self.prompt_event=data

    def poll(self,data):
        if "size" in data: self.size(data["size"])
        if "openReport" in data:
            if self.workbench: self.workbench.original_cal_report(self.app,self.path(data["openReport"]))
            else: self.app.open_calibration_report(self.path(data["openReport"]))
        if data.get("disconnect") and self.app.calibration.worker:
            self.app.calibration.disconnect()
        self.port.receive(data.get("serial",{}))
        if data.get("fixedStop") and self.mode=="live" and self.app.live_run:
            self.app.fixed_stop.invoke()
        if "event" in data:
            self.prompt=None
            self.event(data["event"])
        if data.get("confirm") and self.prompt_event and self.prompt:
            self.confirmed,self.prompt=self.prompt,None
            event,self.prompt_event=self.prompt_event,None
            self.event(event);self.confirmed=None
        if self.workbench:
            if "selectedPort" in data:
                choice=data["selectedPort"]
                device=choice.get("port")
                widget=self.shown.get(choice.get("id"))
                if device in self.port_names and widget in (self.app.form.device,self.app.calibration.port_box) and not widget.instate(["disabled"]):
                    ids=self.app.form.port_ids if widget is self.app.form.device else widget.cget("values")
                    if device in ids:
                        widget.current(ids.index(device))
                        widget.event_generate("<<ComboboxSelected>>")
            if data.get("refreshCalibration"): self.app.calibration.refresh_sensor_ids()
            if data.get("experiment"): self.app.notebook.select(self.app.workspace)
            if data.get("showSelected"): self.app.open_selected()
            if data.get("selectRecord") in self.workbench.records:
                self.app.notebook.select(self.app.history_page)
                self.app.history(select_id=data["selectRecord"]); self.app.open_selected()
            if "records" in data: self.workbench.record_list(data)
            if data.get("reloadRecord") and self.workbench.selected:
                self.workbench.loaded.discard(self.workbench.selected)
                self.workbench.record_errors.pop(self.workbench.selected,None)
                self.app.on_history_selection()
            if "recordReady" in data: self.workbench.record({"id":data["recordReady"],"error":data.get("recordError"),"replay":data.get("replay")})
            if "restoreForm" in data: self.workbench.restore_form(data["restoreForm"])
            if data.get("closeOverlay") and self.view is not self.window and self.view.winfo_exists():
                close=self.view.protocol("WM_DELETE_WINDOW")
                if close: self.view.tk.call(*self.view.tk.splitlist(close))
                else: self.view.destroy()
            self.window.update_idletasks()
            self.view=self.workbench.display_root()
        else:
            self.window.update()
        if (self.mode=="live" and self.app.live_run) or self.workbench:
            self.app.update_controls()
        if self.workbench: self.workbench.controls()
        previous=str(self.scene_revision)
        client=data.get("revision")
        redraw=(client!=previous or monotonic()-self.last_paint>=.18 or
                any(k not in ("serial","delivered","revision","delta") for k in data))
        result={"actions":self.actions,"width":self.view.winfo_width() if self.view else 0,
                "height":self.view.winfo_height() if self.view else 0}
        if redraw:
            rows=self.snapshot()
            for row in rows:
                for key in ("text","value"):
                    if isinstance(row.get(key),str): row[key]=self.caption(row[key])
                for item in row.get("items",()):
                    if item.get("text"): item["text"]=self.caption(item["text"])
            scene={w["id"]:w for w in rows}
            order=list(scene)
            if scene!=self.scene or order!=self.scene_order:
                if self.workbench and client==previous and data.get("delta"):
                    result["patch"]=[w for w in rows if self.scene.get(w["id"])!=w]
                    if order!=self.scene_order: result["order"]=order
                else:
                    result["widgets"]=rows
                self.scene,self.scene_order=scene,order
                self.scene_revision+=1
            elif client!=previous: result["widgets"]=rows
            self.last_paint=monotonic()
        result["revision"]=str(self.scene_revision)
        self.actions=[]
        if self.workbench:
            result.update(page=self.workbench.page(), overlay=self.view.title() if self.view is not self.window else None,
                          activeProject=(self.app.form.current_project() or {}).get("id"),mode=self.app.form.mode.get())
            if self.view is not self.window:
                result["plotWindow"]=self.view is self.plot
                result["handlesEscape"]=bool(self.view.bind("<Escape>"))
        result["calibrating"]=bool(self.app.calibration.worker or self.app.calibration.writing)
        if self.mode in ("live","workbench"):
            result["pump"]={"text":self.app.fixed_stop.cget("text"),"enabled":bool(self.app.live_run and not self.app.fixed_stop.instate(["disabled"]))}
        if self.prompt and (data.get("event") or data.get("interaction") or data.get("confirm")): result["prompt"]=self.prompt
        if self.error: result["error"],self.error=self.error,None
        with self.port.cv:
            result["port"]=list(self.port.out);self.port.out.clear()
        if self.mode=="calibration" or (self.workbench and (self.workbench.page()=="calibration" or self.app.calibration.session or self.delivery)):
            result["files"]=([] if self.delivery and data.get("writingDelivery")==self.delivery_seq
                             else self.calibration_changes(data.get("delivered")))
            if result["files"]: result["delivery"]=self.delivery_seq
            if self.requested_round:
                result["readRound"],self.requested_round=self.requested_round,None
        if result.get("error"): result["error"]=self.caption(result["error"])
        return result

    def caption(self,value):
        if str(self.home) not in value: return value
        for key,name in self.labels.items():
            value=value.replace(key,name)
        for project in self.projects.values():
            value=value.replace(project["path"],project["name"])
        return value.replace(str(self.app.lab.root),"工作台本地").replace(str(self.home),"本机数据")

    def reset_plot(self,_):
        for f in self.folder.iterdir():
            if f.is_file(): f.unlink()
        return {}

    def close(self):
        self.port.receive({"failure":True})
        if self.app.calibration.worker: self.app.calibration.worker.stop()
        if self.app.calibration.session: self.app.calibration.session.end_segment()
        self.app.history_worker.shutdown(wait=True)
        self.app.lab.close()
