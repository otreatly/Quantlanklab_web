"""Local publishing window and command-line entry point for the private server."""
import argparse
import os
import http.client
import hashlib
import ipaddress
from pathlib import Path
import queue
import socket
import sqlite3
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, simpledialog, ttk
from urllib.parse import urlsplit
import psutil

from server.__main__ import default_database, main
from server.httpd import Service, loopback, validate_origin
from server.lan import server_context
from server.store import Store

TITLE = "水箱工作台 · 发布管理"


def lan_addresses():
    interfaces = psutil.net_if_stats()
    addresses = {}
    for name, entries in psutil.net_if_addrs().items():
        if name not in interfaces or not interfaces[name].isup:
            continue
        for entry in entries:
            if entry.family != socket.AF_INET or not entry.netmask:
                continue
            interface = ipaddress.IPv4Interface(f"{entry.address}/{entry.netmask}")
            if not (interface.ip.is_loopback or interface.ip.is_multicast or interface.ip.is_unspecified):
                addresses[entry.address] = interface.network
    return addresses


def check_origin(origin, instance_id):
    url = urlsplit(origin)
    connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=4)
    try:
        connection.request("GET", "/")
        with connection.getresponse() as response:
            return response.status == 200 and response.getheader("X-Workbench-Instance") == instance_id
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


class Publisher:
    def __init__(self, root, store, port=8765, origin=""):
        self.root, self.store, self.port = root, store, port
        self.service = self.thread = None
        self.pausing = self.closing = self.was_paused = False
        self.completed = queue.Queue()
        origin = origin or store.public_origin()
        self.interfaces = lan_addresses()
        self.lan_ip = tk.StringVar(root, next(iter(self.interfaces), ""))
        self.lan_certificate = None
        self.mode = tk.StringVar(root, "https" if origin else ("lan" if self.interfaces else "local"))
        self.origin = tk.StringVar(root, origin)
        self.address = tk.StringVar(root)
        self.status = tk.StringVar(root, "尚未发布")
        self.source_info = tk.StringVar(root, "工作台源码在开启发布时从总机载入。")
        self.hint = tk.StringVar(root)
        self.review_dialog = None
        self.review_timer = None
        root.title(TITLE)
        root.protocol("WM_DELETE_WINDOW", self.hide_or_close)
        root.columnconfigure(0, weight=1)
        body = ttk.Frame(root, padding=(24, 18))
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)
        top = ttk.Frame(body)
        top.grid(row=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        ttk.Label(top, text="工作台发布管理", font=("Microsoft YaHei UI", 17, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Button(top, text="如何使用", command=self.help).grid(row=0, column=1)
        state = ttk.Label(body, textvariable=self.status, foreground="#155a50",
                          font=("Microsoft YaHei UI", 11, "bold"))
        state.grid(row=1, sticky="w", pady=(8, 14))
        ttk.Label(body, textvariable=self.source_info, wraplength=515, foreground="#425d61").grid(row=8, sticky="w", pady=(4,0))

        group = ttk.LabelFrame(body, text="访问范围", padding=(12, 8))
        group.grid(row=2, sticky="ew")
        group.columnconfigure(0, weight=1)
        self.radios = []
        for i, (value, label) in enumerate((("lan", "实验室局域网"), ("local", "本机使用"), ("https", "已有 HTTPS 入口"))):
            button = ttk.Radiobutton(group, text=label, variable=self.mode, value=value, command=self.refresh)
            button.grid(row=0, column=i, sticky="w", padx=(0, 12), pady=2)
            self.radios.append(button)
        self.origin_label = ttk.Label(group, text="已配置的网站地址")
        self.origin_input = ttk.Entry(group, textvariable=self.origin)
        self.origin_label.grid(row=2, sticky="w", pady=(5, 1))
        self.origin_input.grid(row=3, columnspan=3, sticky="ew", ipady=3)
        self.lan_row = ttk.Frame(group)
        self.lan_row.grid(row=2, columnspan=3, sticky="ew", pady=(6, 2))
        ttk.Label(self.lan_row, text="总机网卡 IPv4").pack(side="left")
        self.lan_select = ttk.Combobox(self.lan_row, textvariable=self.lan_ip, state="readonly", width=18)
        self.lan_select.pack(side="left", padx=8)
        self.export_button = ttk.Button(self.lan_row, text="导出信任证书", command=self.export_certificate)
        self.export_button.pack(side="left")
        self.scope = ttk.Label(group, wraplength=515)
        self.scope.grid(row=4, columnspan=3, sticky="w", pady=(4, 2))

        actions = ttk.Frame(body)
        actions.grid(row=3, sticky="ew", pady=(16, 12))
        self.start_button = ttk.Button(actions, text="开启发布", command=self.start)
        self.pause_button = ttk.Button(actions, text="暂停发布", command=self.pause)
        self.start_button.pack(side="left", ipadx=10, ipady=4)
        self.pause_button.pack(side="left", padx=8, ipady=4)
        self.review_button = ttk.Button(actions, text="账户管理", command=self.open_reviews)
        self.review_button.pack(side="left", ipady=4)
        ttk.Button(actions, text="退出发布器", command=self.exit_publisher).pack(side="right", ipady=4)
        ttk.Label(body, text="发布中点 × 转入后台。双击「工作台发布管理.cmd」可重新打开管理窗口。",
                  foreground="#425d61", wraplength=520).grid(row=9, sticky="w", pady=(8,0))

        ttk.Label(body, text="工作台网址").grid(row=4, sticky="w")
        url = ttk.Frame(body)
        url.grid(row=5, sticky="ew", pady=(4, 8))
        url.columnconfigure(0, weight=1)
        ttk.Entry(url, textvariable=self.address, state="readonly", width=34).grid(row=0, column=0, sticky="ew", ipady=4)
        self.open_button = ttk.Button(url, text="打开工作台", command=lambda: webbrowser.open(self.address.get()))
        self.copy_button = ttk.Button(url, text="复制网址", command=self.copy)
        self.open_button.grid(row=0, column=1, padx=(8, 4), ipady=3)
        self.copy_button.grid(row=0, column=2, ipady=3)
        ttk.Separator(body).grid(row=6, sticky="ew", pady=(6, 6))
        ttk.Label(body, textvariable=self.hint, wraplength=520, justify="left").grid(row=7, sticky="w")
        self.hint.set("开启发布后，使用者可自行注册。在这里点击「账户管理」处理申请。")
        self.refresh()
        self.poll_reviews()
        root.bind("<Destroy>", self.cancel_review_timer, add=True)
        root.update_idletasks()
        root.minsize(max(560, root.winfo_reqwidth()), root.winfo_reqheight())

    def refresh(self):
        running = self.service is not None
        editable = not running and not self.pausing
        remote = self.mode.get() == "https"
        for widget in self.radios:
            widget.configure(state="normal" if editable else "disabled")
        if remote:
            self.origin_label.grid()
            self.origin_input.grid()
        else:
            self.origin_label.grid_remove()
            self.origin_input.grid_remove()
        self.origin_input.configure(state="normal" if editable else "disabled")
        if self.mode.get() == "lan":
            self.lan_row.grid()
            if editable:
                self.interfaces = lan_addresses()
                if self.lan_ip.get() not in self.interfaces:
                    self.lan_ip.set(next(iter(self.interfaces), ""))
            self.lan_select.configure(values=list(self.interfaces), state="readonly" if editable else "disabled")
            self.export_button.configure(state="normal" if self.lan_certificate else "disabled")
            self.scope.configure(text="用所选网卡自动生成 HTTPS 网址，同一子网的电脑可访问。首次连接请信任总机导出的证书。")
        else:
            self.lan_row.grid_remove()
            self.scope.configure(text=(f"填写学校分配或你管理的网址，并将其转发到 127.0.0.1:{self.port}。"
                                       "开启后会核对该网址是否连到本工作台。" if remote else "本机网址自动生成，仅供这台电脑使用。"))
        self.start_button.configure(text="恢复发布" if self.was_paused else "开启发布",
                                    state="normal" if editable else "disabled")
        self.pause_button.configure(state="normal" if running and not self.pausing else "disabled")
        for widget in (self.open_button, self.copy_button):
            widget.configure(state="normal" if running and not self.pausing and self.address.get() else "disabled")

    def cancel_review_timer(self, event):
        if event.widget == self.root and self.review_timer is not None:
            self.root.after_cancel(self.review_timer)
            self.review_timer = None

    def poll_reviews(self):
        if self.service:
            detail = self.service.source_detail or "已载入，与当前 Web 适配相符。"
            self.source_info.set("工作台源码  " + str(self.service.source_root) + "\n" +
                                 detail)
        if self.root.state() != "withdrawn":
            self.refresh_reviews()
        self.review_timer = self.root.after(1500, self.poll_reviews)

    def refresh_reviews(self):
        visible = self.review_dialog and self.review_dialog.winfo_exists()
        try:
            if visible:
                rows = self.store.accounts()
                count = sum(a["approval"] == "pending" for a in rows)
            else:
                count = len(self.store.pending_users())
        except sqlite3.Error:
            if visible:
                self.review_result.set("读取账户失败，稍后自动重试。")
            return
        self.review_button.configure(text=f"账户管理（{count} 待审）" if count else "账户管理")
        if not visible:
            return
        accounts = {a["browser_id"]: a for a in rows}
        if accounts != self.accounts:
            tree = self.review_names
            selection = tree.selection()
            position = tree.yview()[0]
            tree.delete(*tree.get_children())
            self.accounts = accounts
            def stamp(value):
                return time.strftime("%Y-%m-%d %H:%M", time.localtime(value)) if value is not None else "—"
            for key, row in accounts.items():
                status = {"pending":"待审核", "approved":"已通过", "rejected":"已拒绝"}[row["approval"]]
                tree.insert("", "end", iid=key, values=(row["name"], "已停用" if row["disabled"] else status,
                                                       stamp(row["registered"]), stamp(row["last_login"])))
            if selection and selection[0] in accounts:
                tree.selection_set(selection[0])
            tree.yview_moveto(position)
        self.review_status.set(f"共 {len(accounts)} 个账户，{count} 个待审核。时间为总机本地时间，— 表示暂无记录。")
        self.update_review_actions()

    def selected_account(self):
        selected = self.review_names.selection()
        return self.accounts.get(selected[0]) if selected else None

    def update_review_actions(self, event=None):
        row = self.selected_account()
        for index, button in enumerate(self.review_actions):
            approval = "pending" if index < 2 else "approved"
            button.configure(state="normal" if row and row["approval"] == approval else "disabled")
        self.review_actions[-1].configure(text="启用" if row and row["disabled"] else "停用")

    def manage(self, action):
        row = self.selected_account()
        if not row:
            return
        name = row["name"]
        parent = self.review_dialog
        try:
            if action in ("通过", "拒绝"):
                self.store.review_user(name, action == "通过")
            else:
                changes = {}
                if action == "修改登录名":
                    value = simpledialog.askstring(action, "新登录名", initialvalue=name, parent=parent)
                    if value is None or value == name:
                        return
                    changes["name"] = value
                elif action == "重置密码":
                    value = simpledialog.askstring(action, f"为「{name}」设置新密码", show="*", parent=parent)
                    if value is None:
                        return
                    if not value or value != simpledialog.askstring(action, "再次输入新密码", show="*", parent=parent):
                        self.review_result.set("密码为空或两次输入不一致，未修改。")
                        return
                    changes["password"] = value
                else:
                    changes["disabled"] = not row["disabled"]
                    action = "停用" if changes["disabled"] else "启用"
                if action != "启用" and not messagebox.askokcancel(
                        action, f"「{name}」的现有登录将失效，可能中断实验。请确认该账户已结束实验。\n继续{action}？",
                        parent=parent):
                    return
                self.store.manage_account(row, **changes)
        except (ValueError, sqlite3.Error) as exc:
            self.review_result.set(str(exc))
        else:
            self.review_result.set(f"「{name}」已{action}。")
        self.refresh_reviews()

    def open_reviews(self):
        if self.review_dialog and self.review_dialog.winfo_exists():
            self.review_dialog.lift()
            return
        dialog = self.review_dialog = tk.Toplevel(self.root)
        dialog.title("账户管理")
        dialog.transient(self.root)
        panel = ttk.Frame(dialog, padding=16)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        self.review_status = tk.StringVar(dialog)
        ttk.Label(panel, textvariable=self.review_status).grid(row=0, columnspan=2, sticky="w")
        self.accounts = {}
        columns = ("登录名", "状态", "注册时间", "最近登录")
        tree = self.review_names = ttk.Treeview(panel, columns=columns, show="headings", selectmode="browse", height=12)
        for label, width in zip(columns, (210, 90, 168, 168)):
            tree.heading(label, text=label, anchor="w")
            tree.column(label, width=width, stretch=label == "登录名")
        tree.grid(row=1, column=0, sticky="nsew", pady=8)
        scroll = ttk.Scrollbar(panel, command=tree.yview)
        scroll.grid(row=1, column=1, sticky="ns", pady=8)
        tree.configure(yscrollcommand=scroll.set)
        actions = ttk.Frame(panel)
        actions.grid(row=2, columnspan=2, sticky="w")
        self.review_actions = []
        for label in ("通过", "拒绝", "修改登录名", "重置密码", "停用"):
            button = ttk.Button(actions, text=label, command=lambda op=label: self.manage(op), state="disabled")
            button.pack(side="left", padx=(0, 6))
            self.review_actions.append(button)
        self.review_result = tk.StringVar(dialog)
        ttk.Label(panel, textvariable=self.review_result, wraplength=610).grid(row=3, columnspan=2, sticky="w", pady=(8,0))
        tree.bind("<<TreeviewSelect>>", self.update_review_actions)
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        self.refresh_reviews()
        tree.focus_set()

    def start(self):
        if self.service or self.pausing:
            return
        origin = None
        stage = "检查发布地址"
        try:
            if self.mode.get() == "https":
                origin = validate_origin(self.origin.get().strip())
                url = urlsplit(origin)
                if url.scheme != "https" or loopback(url.hostname):
                    raise ValueError("请填写其他电脑可以访问的 HTTPS 网址，例如 https://tank.example.edu。")
            if self.mode.get() == "lan":
                host = self.lan_ip.get()
                networks = lan_addresses()
                if host not in networks:
                    self.refresh()
                    raise ValueError("当前网卡没有可用地址。请连接实验室网络，重新选择总机网卡。")
                stage = "准备局域网 HTTPS"
                context, certificate = server_context(self.store, host)
                stage = "开启局域网发布"
                service = Service((host, self.port), self.store, tls_context=context, local_subnet=networks[host])
                self.lan_certificate = certificate
            else:
                stage = "开启本机服务"
                service = Service(("127.0.0.1", self.port), self.store, origin)
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.status.set("开启失败")
            self.hint.set(f"{stage}失败。" + (f"端口 {self.port} 已被占用，请检查原发布窗口或命令行服务。" if
                          getattr(exc, "winerror", None) == 10048 else str(exc)))
            return
        self.service = service
        self.thread = threading.Thread(target=service.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
        self.thread.start()
        self.address.set(service.origin or f"http://127.0.0.1:{service.server_port}")
        self.status.set("后端已开启 · 正在核对对外网址" if origin else "已开启发布 · 本机使用")
        self.hint.set("正在通过 HTTPS 访问这个网址，核对它是不是本次发布的工作台。" if origin
                      else "点「打开工作台」即可注册或登录。本机设置下只有这台电脑可以使用。")
        if self.mode.get() == "lan":
            self.status.set("已开启发布 · 实验室局域网")
            self.hint.set("点「复制网址」发给实验者。首次连接的电脑请先导入总机通过可信渠道交付的证书，再打开网址注册。")
        self.refresh()
        if origin:
            result = queue.Queue(maxsize=1)
            def probe():
                result.put(check_origin(origin, service.instance_id))
            def finish():
                if self.service is not service or self.pausing:
                    return
                try:
                    matched = result.get_nowait()
                except queue.Empty:
                    self.root.after(150, finish)
                    return
                if matched:
                    self.status.set("已开启发布 · 对外网址已由本机验证")
                    self.hint.set("该网址已连到本工作台。可复制给实验者注册，首次使用请从对方网络核对能否打开。")
                    try:
                        self.store.remember_public_origin(origin)
                    except sqlite3.Error:
                        self.hint.set("网址已核对。本机未能保存这项设置，下次开启时请重新填写。")
                else:
                    self.status.set("后端已开启 · 对外网址尚未验证")
                    self.hint.set("从本机访问该网址未能确认是本工作台。请核对域名、证书和反向代理；"
                                  "若内外网解析不同，请在使用者的网络打开核对。")
            threading.Thread(target=probe, daemon=True).start()
            self.root.after(150, finish)

    def pause(self):
        if not self.service or self.pausing:
            return
        self.pausing = True
        self.status.set("正在暂停发布…")
        self.refresh()
        service, thread = self.service, self.thread
        def stop():
            try:
                service.pause_publication()
                thread.join()
            except Exception as exc:
                self.completed.put(str(exc))
            else:
                self.completed.put(None)
        threading.Thread(target=stop, daemon=True).start()
        self.root.after(50, self.finish_pause)

    def finish_pause(self):
        try:
            error = self.completed.get_nowait()
        except queue.Empty:
            self.root.after(50, self.finish_pause)
            return
        self.pausing = False
        self.address.set("")
        if error is not None:
            self.closing = False
            self.status.set("暂停未完成")
            self.hint.set(f"请再次点击「暂停发布」。{error}")
        else:
            self.service = self.thread = None
            self.was_paused = True
            if self.closing:
                self.root.destroy()
                return
            self.status.set("已暂停发布")
            self.source_info.set("已暂停。恢复发布时重新读取总机绿色版源码。")
            self.hint.set("网站访问已暂停。请在台架核对停泵情况，恢复发布后重新登录。")
        self.refresh()

    def hide_or_close(self):
        if self.service and not self.pausing:
            if self.review_dialog and self.review_dialog.winfo_exists():
                self.review_dialog.destroy()
            self.root.withdraw()
        else:
            self.close()

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.refresh_reviews()

    def exit_publisher(self):
        if not self.service or messagebox.askokcancel(
                "退出发布器", "退出将停止网站并断开所有会话。请确认实验已结束。\n仅关闭管理窗口请点 ×。",
                parent=self.root):
            self.close()

    def close(self):
        if self.service:
            self.closing = True
            self.pause()
        else:
            self.root.destroy()

    def export_certificate(self):
        if not self.lan_certificate:
            return
        target = filedialog.asksaveasfilename(parent=self.root, title="导出局域网公共根证书",
                                               initialfile="水箱工作台局域网.cer", defaultextension=".cer",
                                               filetypes=[("Windows 证书", "*.cer")])
        if target:
            try:
                Path(target).write_bytes(self.lan_certificate)
            except OSError as exc:
                self.hint.set(f"证书导出失败。{exc}")
                return
            fingerprint = hashlib.sha256(self.lan_certificate).hexdigest().upper()
            self.hint.set(f"已导出公有证书。请通过可信渠道交付，并在安装前核对 SHA-256：{fingerprint}")

    def copy(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.address.get())
        self.hint.set("网址已复制。" + ("此地址仅供本机使用。" if self.mode.get() == "local" else "请与使用者分享此网址。"))

    def help(self):
        messagebox.showinfo("如何使用水箱工作台",
            "1. 选好访问范围后点击「开启发布」，使用者可在登录页自行注册和设置密码。\n\n"
            "2. 同一实验室网络选「实验室局域网」，开启后显示可分享的网址。首次使用时，"
            "在接板电脑上信任总机导出的证书。在这台电脑上试用可选「本机使用」。\n\n"
            "3. 在本窗口点「账户管理」，选中登录名并通过或拒绝。通过后，使用者用自己的密码登录，"
            "在插板电脑用桌面版 Edge 或 Chrome 打开网址，在实验面板的「串口」下拉框点「选择本机串口…」，选择板子的 COM 口。"
            "再到「管理项目」新建项目、选择本机资料目录和归档目录，保存后即可开始实验。\n\n"
            "4. 本窗口的「暂停发布」会停止网站访问并撤销实验控制。只结束一轮实验时，"
            "在实验页点「结束实验」。点击「恢复发布」后重新登录，已有项目和记录可继续使用。",
            parent=self.root)


def launch():
    if len(sys.argv) > 1 and sys.argv[1] != "manage":
        main()
        return
    options = argparse.ArgumentParser(description="打开本机发布管理窗口")
    options.add_argument("--port", type=int, default=8765)
    options.add_argument("--start", action="store_true", help="打开窗口并开启发布")
    args = options.parse_args(sys.argv[2:])
    if not 0 <= args.port <= 65535:
        options.error("端口须为 0 至 65535，0 由系统分配空闲端口")
    wake = None
    if os.name == "nt":
        # Opening the ordinary launcher again should bring back its controls.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateEventW.restype = wintypes.HANDLE
        key = hashlib.sha256(os.path.normcase(str(default_database().resolve())).encode()).hexdigest()
        wake = wintypes.HANDLE(kernel.CreateEventW(None, False, False, "Local\\WaterTankPublisher-" + key))
        if not wake:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel.SetEvent(wake)
            kernel.CloseHandle(wake)
            return
    root = tk.Tk()
    root.withdraw()
    try:
        store = Store(default_database())
        publisher = Publisher(root, store, port=args.port, origin=os.getenv("TANK_WEB_ORIGIN", ""))
    except (OSError, sqlite3.Error) as exc:
        messagebox.showerror(TITLE, f"无法打开发布管理。{exc}", parent=root)
        root.destroy()
        return
    root.deiconify()
    if args.start:
        root.after_idle(publisher.start_button.invoke)
    if wake:
        def check_launcher():
            if kernel.WaitForSingleObject(wake, 0) == 0:
                publisher.show()
            root.after(300, check_launcher)
        check_launcher()
    try:
        root.mainloop()
    finally:
        if wake:
            kernel.CloseHandle(wake)


if __name__ == "__main__":
    launch()
