"""Local capabilities for a browser displaying one running copy of the original Desktop."""
from datetime import datetime
import hashlib
import re
from pathlib import Path

from quadtank import desktop
from quadtank.project_storage import NativeRun, REPORT_FILES, metadata
from quadtank.run_views import RunRecord, STATES


class BrowserWorkbench:
    def __init__(self, view):
        self.view = view
        self.app = app = view.app
        self.form = form = app.form
        self.example_titles=[entry.title for entry in form.entries if entry.kind=="template"]
        self.catalog = {}
        self.records = {}
        self.selected = None
        self.loaded = set()
        self.plans = {}
        self.pending_history = set()
        self.record_errors = {}
        self.plot_after_read = None
        self.forms = None
        self.port_names = None
        self.catalog_key = None
        self.blocked = False
        self.host_actions = {form.add_button:"external-file", form.new_button:"external-template",
                             form.python_button:"external-python", form.port_refresh:"refresh-ports",
                             form.firmware_button:"board", form.location:"project-folder", form.archive_button:"archive-folder"}
        self.original_render = app.render_result
        self.regions={app.config_card:"configuration",app.monitor_card:"monitor",app.result:"result",app.calibration:"calibration"}
        self.roles={app.config_card:"configuration",app.monitor_card:"monitor",app.result:"result",app.calibration:"calibration",
                    form.controller_picker:"external-choice",form.controller_detail:"external-status",
                    form.stage_editor.tree:"stages",form.stage_editor:"stage-group",
                    form.stage_editor.remove_button:"remove-stage",app.view_record:"view-record",app.plot_record:"plot-record",
                    app.repeat_button:"repeat",app.record_actions:"record-actions",form.pid_response:"response",
                    **{w:"route-"+str(i) for i,w in enumerate(form.routes)},
                    **{w:"edit-"+("duration" if k=="duration_s" else k) for k,w in form.stage_editor.entries.items()}}
        manual_panel=getattr(form,"pump_stages",None) or getattr(form,"manual_frame",None)
        if manual_panel is not None: self.roles[manual_panel]="manual-panel"
        app.render_result = self.render_record
        update_actions=app.update_history_actions
        def selection_actions():
            row=app.selected_history_row()
            selected=row.id if row else None
            if selected!=self.selected:
                self.record_errors.pop(selected,None)
                self.plot_after_read=None
            self.selected=selected
            self.request_record(row)
            update_actions()
        app.update_history_actions=selection_actions
        desktop.history_records = self.history
        app.lab.lookup = self.lookup
        app.can_repeat = lambda row: bool(row and row.kind == 1 and not app.lab.active)
        app.show_record_menu = lambda row,*_: self.action("recordMenu", id=row.id)
        app.repeat_experiment = lambda row: self.action("repeat",id=row.id) if row else None
        app.open_history_path = lambda path: self.action("openLocal",name=path.name,id=self.selected)
        app.plot_record_data = lambda row: self.action("plot",id=row.id) if row else None
        app.form.projects_dialog = lambda: self.action("projects")
        app.help = lambda topic=None: self.action("guide",topic="algorithm" if topic else "first")
        # Already bound Tk commands keep their original method object. Patch only native OS boundaries.
        for widget in app.end_button.master.winfo_children():
            if getattr(widget,"_browser_callback",None) == "help": self.host_actions[widget]="help"
        for widget in app.history_page.winfo_children():
            for item in self.descendants(widget):
                if getattr(item,"_browser_callback",None) == "open_acquisition": self.host_actions[item]="import-samples"
                elif getattr(item,"_browser_callback",None) == "history": self.host_actions[item]="history-refresh"
        for item in self.descendants(form.external_frame):
            if getattr(item,"_browser_callback",None) == "refresh_controllers": self.host_actions[item]="external-refresh"
        form.check_firmware = lambda **kw: None
        form.refresh_controllers = self.show_catalog
        form.controller_spec = self.controller
        form.controller_picker.bind("<<ComboboxSelected>>", lambda _: self.action("algorithm", index=form.controller_picker.current()))
        self.original_save = form.save
        form.save = self.save
        app.lab.start_board_pid = lambda cfg,port,project,**kw: self.start(project,port,cfg,**kw)
        app.lab.start_manual = lambda routes,project,port,**kw: self.start(project,port,
            dict(routes=routes,targets_cm={},duration_s=None,manual=True),**kw)
        app.lab.start_controller = lambda spec,routes,targets,seconds,project,port=None,**kw: self.start(project,port or "SIM",
            dict(routes=routes,targets_cm=targets,duration_s=seconds,external=True),**kw)
        app.lab.end = lambda ident: self.action("stop",run_id=ident)
        app.open_run = lambda run: None if run is None else app.begin_monitor(run)
        app.choose_save = lambda: self.action("review",run_id=view.monitor_id)
        app.open_calibration_report = self.calibration_report
        self.original_cal_report = desktop.Desktop.open_calibration_report

    @staticmethod
    def descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from BrowserWorkbench.descendants(child)

    def action(self, kind, **data):
        self.view.actions.append(dict(kind=kind,**data))

    def calibration_report(self,path):
        if re.fullmatch(r"[0-9a-f]{32}", path.parent.name):
            self.action("calReport", **{"round":path.parent.name,"file":path.name})

    def start(self, project, port, config, **kw):
        from quadtank.stages import total_duration
        if self.blocked or self.app.lab.active: raise ValueError("当前无法启动新的实验。")
        cfg = {k:v for k,v in config.items() if k in ("routes","targets_cm","duration_s","stages","response_s","drain_diameters_mm","external","manual")}
        cfg.update(kw,project_id=project["id"],port=port)
        if "duration_s" not in cfg:
            cfg["duration_s"]=total_duration(cfg["stages"])
        self.action("start",args=cfg)

    def show_catalog(self):
        f=self.form
        items=self.catalog.get("names",[]) if f.current_project() else self.example_titles
        f.controller_picker["values"]=items
        current=self.catalog.get("current",0)
        if 0<=current<len(items): f.controller_picker.current(current)
        else: f.controller_picker.set("")
        f.controller_detail.configure(text=self.catalog.get("detail",""))
        for b in (f.add_button,f.new_button,f.python_button):
            b.state(["!disabled" if f.current_project() else "disabled"])
        if f.mode.get()=="external" and f.current_project() and self.catalog.get("project")!=f.current_project()["id"]:
            self.action("catalog",id=f.current_project()["id"])

    def controller(self):
        idx=self.form.controller_picker.current()
        if idx<0: raise ValueError("请选择本机项目的 Python 算法。")
        return {"name":self.form.controller_picker.get()}

    def configure(self,data):
        f=self.form
        signature=(tuple((p["id"],p["name"]) for p in data["projects"]),data.get("active"))
        if signature!=self.forms:
            self.forms=signature
            self.plans=data.get("plans",{})
            projects=[self.view.projects[key] for key,_ in signature[0]]
            for p in projects:
                plan=self.plans.get(p["id"],{})
                for k in ("stages","pump_stages","control_mode"):
                    if k in plan: p[k]=plan[k]
            f.projects=projects
            f.last_id=data.get("active")
            self.app.config.update(projects=projects,active_project=f.last_id)
            f.stage_project=None
            f.refresh()
            self.restore_form(self.plans.get(f.last_id or "",{}))
            self.app.sync_history_projects(follow=True)
        if self.port_names!=tuple(self.view.port_names):
            self.port_names=tuple(self.view.port_names)
            f.refresh_ports(check=False)
            self.app.calibration.refresh_ports(guide=True)
        catalog=data.get("catalog",{})
        if self.catalog_key!=catalog:
            self.catalog_key=self.catalog=catalog
            self.show_catalog()
        self.blocked=bool(data.get("blocked"))
        self.app.update_controls()
        self.controls()

    def restore_form(self,plan):
        from quadtank.board_pid import DESTINATIONS
        f=self.form
        for field,key in zip(f.routes, plan.get("routes",[])):
            if key in DESTINATIONS: field.set(DESTINATIONS[key])
        for key,value in plan.get("drains",{}).items():
            if key in f.drain_inputs: f.drain_inputs[key].set(str(value))
        if "response" in plan: f.response_text.set(str(plan["response"] or ""))
        if plan.get("control_mode") in ("external","manual","pid"):
            f.mode.set(plan["control_mode"]); f.show_mode()
        if plan.get("stages"): f.stage_editor.load(plan["stages"])
        if plan.get("pump_stages") and hasattr(f,"pump_stages"): f.pump_stages.load(plan["pump_stages"])
        f.preview()

    def save(self):
        self.original_save()
        f=self.form
        p=f.current_project() or {}
        plan={"routes":f.route_selection(),"drains":{k:w.get() for k,w in f.drain_inputs.items()},
              "response":f.response_text.get(),"control_mode":f.mode.get()}
        if "stages" in p: plan["stages"]=p["stages"]
        elif self.app.config.get("pid_settings",{}).get("stages"):
            plan["stages"]=self.app.config["pid_settings"]["stages"]
        if "pump_stages" in (p or self.app.config): plan["pump_stages"]=(p or self.app.config)["pump_stages"]
        self.action("preferences",id=p.get("id",""),plan=plan)

    def controls(self):
        f=self.form
        available=f.controller_picker.current()>=0 and self.catalog.get("runnable",True)
        if self.blocked or not f.current_project() or f.device.current()<0 or (f.mode.get()=="external" and not available):
            f.start_button.state(["disabled"])
        if self.blocked or not f.current_project() or not available: f.simulate_button.state(["disabled"])

    def describe(self,w,row):
        if w in self.roles: row["role"]=self.roles[w]
        if w in self.host_actions: row["local"]=self.host_actions[w]
        if w is self.form.project: row["role"]="project"
        elif w is self.form.device: row["role"]="port"
        elif w is self.app.calibration.port_box: row["role"]="calibration-port"
        elif w is self.app.tree:
            row["role"]="history"
            row["recordIds"]=self.view.tree_ids[w]
        elif w is self.app.notebook:
            row["role"]="pages"
            names={str(self.app.workspace):"experiment",str(self.app.history_page):"history",str(self.app.calibration):"calibration"}
            row["pages"]=[names.get(tab) for tab in w.tabs()]
        elif w is self.app.fixed_stop: row["role"]="pump-stop"
        elif w is self.app.end_button: row["role"]="stop"
        elif w is self.form.start_button: row["role"]="start"
        elif w is self.form.simulate_button: row["role"]="simulate"
        elif w is self.app.live_status: row["role"]="run-state"

    def page(self):
        a=self.app
        return {str(a.workspace):"experiment",str(a.history_page):"history",str(a.calibration):"calibration"}.get(a.notebook.select(),"other")

    def display_root(self):
        a=self.app
        for name in reversed(a.root.tk.splitlist(a.root.tk.call("wm","stackorder","."))):
            if str(name)==".":
                continue
            try: w=a.root.nametowidget(str(name))
            except KeyError: continue
            if isinstance(w,self.view.tk.Toplevel): return w
        return a.root

    def history(self, lab, projects, selected_project):
        pairs=list(self.records.values())
        rows=[r for p,r in pairs if not selected_project or p==selected_project["id"]]
        return [r.run for _,r in pairs if r.run], sorted(rows,key=lambda r:(r.stamp,r.id),reverse=True)

    def lookup(self, key, **kw):
        return self.records[key][1].run if key in self.records else self.app.live_run

    def record_list(self, data):
        items=data.get("records",[])
        if not isinstance(items,list): raise ValueError("历史记录列表无效。")
        previous=self.records
        self.records={}
        for info in items:
            ident=info["id"]
            if not isinstance(ident,str) or not ident or len(ident)>4096: raise ValueError("历史记录标识无效。")
            key=hashlib.sha256(ident.encode()).hexdigest()
            directory=self.view.home/"records"/key
            stamp=datetime.fromisoformat(info["created_at"].replace("Z","+00:00")).astimezone()
            kind=int(info["kind"])
            run=native=None
            if kind==1:
                run={k:info.get(k) for k in ("id","project","project_label","scenario_label","algorithm_label","state","error","created_at",
                                              "scenario","settings","plan","recipe","plant_version","step_cm","replay")}
                run["kind"]=info.get("run_kind")
                run["recipe"]=run["recipe"] or {}
                run["directory"]=str(directory)
                if ident in previous and previous[ident][1].run:
                    run["record_path"]=previous[ident][1].run.get("record_path")
                run["result"]=metadata(directory/"result.json") or {"metrics":[],"charts":[]}
            elif kind in (2,3) and info["file"] in (*REPORT_FILES,"samples.csv"):
                name=info["file"]
                native=NativeRun(directory,directory/name,stamp.timestamp(),info["title"],"analysis" if kind==3 else "capture",info["state"],info["source"])
            else: continue
            record=RunRecord(ident,stamp,kind,info["title"],STATES.get(info["state"],info["state"]),
                             info["owner"],info["source"],directory,run=run,native=native,notes=info.get("notes",""))
            self.records[ident]=(info["project_id"],record)
            if ident in previous and previous[ident][1].state!=record.state: self.loaded.discard(ident)
            self.view.labels[str(directory)]=info.get("folder",info["title"])
        self.app.history()

    def request_record(self,row):
        if row and row.id not in self.loaded and row.id not in self.pending_history and row.id not in self.record_errors:
            self.pending_history.add(row.id)
            self.action("readRecord",id=row.id)

    def render_record(self,record):
        if not record or record.id in self.loaded:
            return self.original_render(record)
        self.request_record(record)
        self.original_render(None)
        labels=self.app.result.winfo_children()
        if labels:
            labels[0].configure(text=self.record_errors.get(record.id,"正在读取本机归档…"))

    def record(self,data):
        ident=data["id"]
        self.pending_history.discard(ident)
        if ident not in self.records: return
        row=self.records[ident][1]
        if data.get("error"):
            self.record_errors[ident]=data["error"]
            self.loaded.discard(ident)
        else:
            self.record_errors.pop(ident,None)
            if row.run:
                row.run["result"]=metadata(row.directory/"result.json") or {"metrics":[],"charts":[]}
                replay=data.get("replay")
                row.run["record_path"]=str(row.directory/"replay"/replay) if replay in ("input.csv","samples.csv") else None
            self.loaded.add(ident)
        if self.selected==ident:
            self.app.result_key=None
            self.app.on_history_selection()
            if self.plot_after_read==ident:
                self.plot_after_read=None
                if ident in self.loaded and row.can_plot:
                    self.app.plot_record_data(row)

    def directory(self, ident):
        if ident not in self.records: raise ValueError("本机记录已变化。")
        return self.records[ident][1].directory
