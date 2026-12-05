"""Run the existing board driver over the operator's explicitly selected browser port."""
from datetime import datetime
import base64
import json
import math
from pathlib import Path
import queue
import re
import select
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
from uuid import uuid4

from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, Ping, TextMessage
from wsproto.utilities import LocalProtocolError, RemoteProtocolError

from . import board
from .store import Rejected, string


FIELDS = ("t_s", "L1_cm", "L2_cm", "L3_cm", "L4_cm", "pwm_A", "pwm_B")
OBSERVATIONS = tuple(f"L{i}_{signal}" for i in range(1,5) for signal in ("est_cm", "adc_median"))
SAMPLE_COLUMNS = (*FIELDS, "board_ms", "board_ms_raw", *(f"target_L{i}_cm" for i in range(1, 5)), *OBSERVATIONS)


def validate_run(args):
    required = {"project_id", "port", "targets_cm", "routes", "duration_s"}
    if (not isinstance(args, dict) or not required <= args.keys()
            or args.keys() - required - {"response_s", "drain_diameters_mm", "algorithm", "stages", "manual", "zero_before_start"}):
        raise Rejected(400, "实验参数不完整或含有未知字段。")
    if not string(args["project_id"]) or not string(args["port"]):
        raise Rejected(400, "请选择本机项目和串口。")
    if any(type(args.get(key, False)) is not bool for key in ("zero_before_start", "manual")):
        raise Rejected(400, "请确认本轮运行方式和零点选择。")
    if args.get("manual") and ("algorithm" in args or args["port"] == "SIM"):
        raise Rejected(400, "直接控制泵需要实物串口。")
    targets, routes, duration = args["targets_cm"], args["routes"], args["duration_s"]
    def numeric(x):
        return type(x) in (int, float) and abs(x) < 1e100 and math.isfinite(x)
    channels = ("L1", "L2", "L3", "L4")
    if not isinstance(targets, dict) or (not targets and not (args.get("manual") or "algorithm" in args or args.get("stages"))) or set(targets) - set(channels):
        raise Rejected(400, "液位通道无效")
    if not all(numeric(v) and 0 <= v <= 25 for v in targets.values()):
        raise Rejected(400, "液位值无效")
    if not isinstance(routes, (list, str)) or len(routes) != 4 or not all(v in ("a", "A", "b", "B") for v in routes):
        raise Rejected(400, "接管配置无效")
    if duration is not None and (not numeric(duration) or duration <= 0):
        raise Rejected(400, "实验时长无效")
    if "drain_diameters_mm" in args:
        holes = args["drain_diameters_mm"]
        if isinstance(holes, dict) and set(holes) == set(channels):
            holes = [holes[c] for c in channels]
        if not isinstance(holes, list) or len(holes) != 4 or not all(numeric(x) and .001 <= x <= 44.45 for x in holes):
            raise Rejected(400, "排水孔径无效")
        args["drain_diameters_mm"] = holes
    response = args.get("response_s")
    if response is not None and (not numeric(response) or response < 0):
        raise Rejected(400, "期望响应时间无效")
    if "algorithm" in args:
        spec = args["algorithm"]
        if (not isinstance(spec, dict) or set(spec) != {"name", "variant", "source_sha256", "observes"}
                or not string(spec["name"], 80) or not isinstance(spec["variant"], str) or len(spec["variant"]) > 80
                or not isinstance(spec["source_sha256"], str) or not re.fullmatch("[a-f0-9]{64}", spec["source_sha256"])
                or not isinstance(spec["observes"], list) or len(spec["observes"]) > 10
                or not all(string(key, 24) for key in spec["observes"]) or len(set(spec["observes"])) != len(spec["observes"])):
            raise Rejected(400, "本机算法声明无效。")
    stage_field="pwm" if args.get("manual") else "targets_cm"
    if "stages" in args and (not isinstance(args["stages"], list)
            or not args["stages"] or any(not isinstance(row, dict) or not {stage_field, "duration_s"} <= row.keys()
            or row.keys() - {stage_field, "duration_s", "mode"} for row in args["stages"])):
        raise Rejected(400, "本轮阶段设置无效。")


def run_manifest(config, workspace, ident):
    pid = config["project_id"]
    born = datetime.now().astimezone().isoformat(timespec="microseconds")
    info = dict(id=ident, project_id=pid, status="running", saved=False, created_at=born,
                stop_confirmed=False, source="uno-r4", message="", targets_cm=dict(config["targets_cm"]))
    settings = {key: config[key] for key in ("routes", "targets_cm", "duration_s",
                                             "response_s", "drain_diameters_mm", "stages") if key in config}
    tank_order = ("L1", "L2", "L3", "L4")
    if isinstance(settings.get("drain_diameters_mm"), (list, tuple)):
        settings["drain_diameters_mm"] = dict(zip(tank_order, settings["drain_diameters_mm"], strict=True))
    request = dict(id=ident, project="board-pid", project_id=pid,
                   workspace=workspace, project_label=workspace["name"], scenario_label="板载自整定 PI",
                   algorithm="board-pid",
                   algorithm_label="板载自整定 PI", created_at=born, source="板端实测",
                   zero_before_start=config.get("zero_before_start", False), port=config["port"], pid=settings)
    if config.get("manual"):
        request.update(project="board-manual", algorithm="manual-pwm", algorithm_label="直接控制泵",
                       scenario_label="双泵零输出启动 · 手动调节 PWM")
    info["algorithm_label"] = request["algorithm_label"]
    files = {"request.json": request, "status.json": {"state": "running"}}
    return info, files


def finish_manifest(run, status, confirmed, message):
    ended = datetime.now().astimezone().isoformat(timespec="seconds")
    run.update(status=status, stop_confirmed=bool(confirmed), message=message, finished_at=ended)
    desktop_state = "complete" if status == "complete" else "failed"
    record = dict(state=desktop_state, web_status=status, stop_confirmed=bool(confirmed),
                  message=message, finished_at=ended)
    if desktop_state == "failed":
        record["error"] = message
    result = {"note": f"板端实测。{message}。停泵{'已确认' if confirmed else '未确认'}。",
              "metrics": [{"label": "停泵确认（1 表示已确认）", "value": int(bool(confirmed)), "unit": ""}],
              "charts": []}
    return {"status.json":record, "result.json":result}


class PortReadError(OSError):
    """The selected port stopped producing bytes; the native driver decides whether reopening is safe."""


class BrowserPort:
    """The driver only sees this byte stream. Each write waits for its local USB write receipt."""
    def __init__(self):
        self.condition = threading.Condition()
        self.buffer = bytearray()
        self.messages = queue.Queue(maxsize=96)
        self.stop = threading.Event()
        self.closed = False
        self.read_error = ""
        self.sequence = self.written = self.skipped = 0

    def emit(self, op, **fields):
        try:
            self.messages.put_nowait({"op":op, **fields})
        except queue.Full:
            raise OSError("浏览器未能及时接收数据。") from None

    @property
    def in_waiting(self):
        with self.condition:
            return len(self.buffer)

    def reset_input_buffer(self):
        with self.condition:
            self.buffer.clear()

    def receive(self, data):
        with self.condition:
            if len(self.buffer) + len(data) > 65536:
                raise ValueError("串口数据积压，本轮已中断。")
            self.buffer.extend(data)
            self.condition.notify_all()

    def read(self, size):
        with self.condition:
            self.condition.wait_for(lambda: self.closed or self.read_error or self.buffer, .025)
            if self.closed:
                raise OSError("浏览器串口已断开。")
            if self.read_error:
                raise PortReadError(self.read_error)
            chunk = bytes(self.buffer[:size])
            del self.buffer[:size]
            return chunk

    def write(self, data):
        with self.condition:
            if self.closed:
                raise OSError("本轮串口通信已停止。")
            if self.stop.is_set() and data != b"S\n":
                raise board.Cancelled()
            self.sequence += 1
            query = data in (b"BENCHCAP\n", b"PIDCAP\n", b"FWINFO\n", b"DRAINCAP\n",
                             b"PITUNECAP\n", b"ESTCAP\n", b"CALCAP\n", b"INFO\n")
            self.emit("write", seq=self.sequence, data=data.decode("ascii"), query=query,
                      arm=data == b"JARM\n" or data.startswith((b"PIDGO ", b"JSTART ", b"JOUT ")))
            # USB write completion can lag an already received board response. Keep control deadlines
            # tight, but allow the LAN hop for setup queries and the single stopped-pump INIT write.
            timeout = 3.0 if query or data == b"INIT EMPTY\n" else .85
            if not self.condition.wait_for(lambda: self.written == self.sequence or self.closed, timeout) or self.closed:
                raise TimeoutError(f"本机串口未及时确认写入 {data.decode('ascii').strip().split()[0]}。")
            if self.skipped == self.sequence:
                raise board.Cancelled()
        return len(data)

    def acknowledge(self, sequence, *, skipped=False):
        with self.condition:
            if type(sequence) is not int or sequence > self.sequence or sequence != self.written + 1:
                raise ValueError("串口写入回执顺序有误。")
            if skipped:
                if not self.stop.is_set():
                    raise ValueError("本轮未请求停止。")
                self.skipped = sequence
            self.written = sequence
            self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self.stop.set()
            self.condition.notify_all()


class Operation:
    archive_window = 12

    def __init__(self, root=None):
        self.port = BrowserPort()
        self.config = self.run = self.mode = self.worker = None
        self.reason = ""
        self.root = root
        self.algorithm = None
        self.python_seq = 0
        self.python_reply = None
        self.python_pending = False
        self.batch = self.saved_batch = 0
        self.archive_progress = 0.
        self.actions = []
        self.control_sequence = 0
        self.calibration_home = None
        self.calibration_files = set()

    def begin(self, data):
        if self.mode is not None or self.port.stop.is_set():
            raise ValueError("这次连接已使用。")
        self.mode = data.get("mode")
        if self.mode == "sensors":
            self.port.emit("prepare")
        elif self.mode == "run":
            cfg = data.get("args")
            validate_run(cfg)
            self.algorithm = cfg.get("algorithm")
            if (cfg["port"] == "SIM" and not self.algorithm) or not string(data.get("name")):
                raise ValueError("请选择本机实物串口和项目。")
            self.run, files = run_manifest(cfg, {"id":cfg["project_id"], "name":data["name"]}, uuid4().hex)
            self.config = files["request.json"]["pid"]
            if self.algorithm:
                simulated = cfg["port"] == "SIM"
                spec = self.algorithm
                if "stages" in cfg:
                    self.config["stages"] = cfg["stages"]
                self.run.update(source="simulation" if simulated else "uno-r4", algorithm_label=spec["name"])
                files["request.json"].update(project="controller-sim" if simulated else "board-external",
                    algorithm="python-file-v1", algorithm_label=spec["name"], controller=spec,
                    algorithm_version=spec["source_sha256"], scenario_label=spec["name"],
                    source="四箱仿真" if simulated else "板端实测", port=None if simulated else cfg["port"])
                if simulated:
                    files["request.json"].pop("zero_before_start", None)
            self.manifest = files["request.json"]
            if data.get("sharedCalibration") is True:
                self.manifest["shared_calibration_archive"] = True
            self.port.emit("prepare", run=self.run.copy(), files=files, columns=SAMPLE_COLUMNS, native=True)
        else:
            raise ValueError("未知的串口操作。")

    def start(self):
        if self.worker is not None or self.mode is None or self.port.stop.is_set():
            raise ValueError("本轮尚未准备好，或已经启动。")
        if self.calibration_files:
            raise ValueError("标定资料还未读取完整。")
        self.worker = threading.Thread(target=self.capture, daemon=True, name="browser-board")
        self.worker.start()

    def calibration_file(self, msg):
        if self.worker or self.mode!="run" or not self.manifest.get("port"):
            raise ValueError("本轮未请求标定资料。")
        ident,name,offset=msg.get("round"),msg.get("name"),msg.get("offset")
        if (not isinstance(ident,str) or not re.fullmatch("[a-f0-9]{32}",ident)
                or name not in ("draft.json","report.json") or type(offset) is not int or offset<0):
            raise ValueError("标定资料标识无效。")
        block=base64.b64decode(msg["bytes"],validate=True)
        if self.calibration_home is None:
            self.calibration_home=TemporaryDirectory(prefix="tank-browser-cal-")
        folder=Path(self.calibration_home.name)/"传感器标定"/ident
        folder.mkdir(exist_ok=True,parents=True)
        file=folder/name
        if offset!=(file.stat().st_size if file.is_file() else 0):
            raise ValueError("标定资料分段不连续。")
        with file.open("ab") as stream: stream.write(block)
        if msg.get("last") is True: self.calibration_files.discard(file)
        else: self.calibration_files.add(file)

    def cancel(self, reason):
        if not self.port.stop.is_set():
            self.reason = reason
            self.port.stop.set()

    def receive_python(self, data):
        with self.port.condition:
            if not self.python_pending or type(data.get("seq")) is not int or data["seq"] != self.python_seq:
                raise ValueError("算法回执未对应当前请求。")
            self.python_reply = {"error":True} if data.get("error") else {"value":data.get("value")}
            self.python_pending = False
            self.port.condition.notify_all()

    def control(self, msg):
        kind, args, seq = msg.get("kind"), msg.get("args"), msg.get("seq")
        allowed = {"pause": set(), "zero": {"action","review"}, "pumps": {"revision","pwm","resume","stage","edit","prepare","pump_state"},
                   "targets": {"revision","fields","stage","edit","resume","prepare","pump_state"}}
        if (not self.worker or not self.run or self.port.stop.is_set() or msg.get("id") != self.run["id"]
                or not isinstance(kind, str) or kind not in allowed or not isinstance(args, dict)
                or args.keys() - allowed[kind] or type(seq) is not int or seq != self.control_sequence + 1):
            raise ValueError("操作与正在采集的本轮实验不一致。")
        with self.port.condition:
            if len(self.actions) >= 8:
                raise ValueError("请等待前一项操作回执。")
            self.control_sequence = seq
            self.actions.append(dict(kind=kind, args=args, seq=seq))

    def native_io(self, msg):
        op = msg["op"]
        if op == "archive_wait":
            # Only the final drain (after the native capture has stopped) may wait on client storage.
            with self.port.condition:
                if not self.port.condition.wait_for(lambda: self.batch-self.saved_batch < self.archive_window or self.port.closed, 12) or self.port.closed:
                    raise OSError("本机归档持续未确认，末批数据未全部写入。")
            return None
        if op == "pulse":
            return None
        if op == "ask":
            with self.port.condition:
                self.python_pending = True
                self.python_reply = None
                self.python_seq += 1
                self.port.emit("python", seq=self.python_seq, action=msg["action"],
                               payload=msg["payload"], timeout_ms=msg["timeout_ms"])
                return self.python_seq
        if op == "poll":
            with self.port.condition:
                self.port.condition.wait_for(lambda: self.python_reply is not None or self.port.stop.is_set(), .01)
                return self.python_reply
        if op == "waiting":
            return self.port.in_waiting
        if op in ("close_port", "open_port"):
            with self.port.condition:
                if self.port.stop.is_set():
                    raise board.Cancelled()
                if op == "open_port":
                    self.port.read_error = ""
                    self.port.buffer.clear()
                self.port.sequence += 1
                self.port.emit(op, seq=self.port.sequence)
                if not self.port.condition.wait_for(lambda: self.port.written == self.port.sequence or self.port.closed, 4) or self.port.closed:
                    raise OSError("本机串口重连未得到确认。")
            return None
        if op == "reset":
            return self.port.reset_input_buffer()
        if op == "read":
            return base64.b64encode(self.port.read(msg["count"])).decode("ascii")
        if op == "write":
            return self.port.write(msg["data"].encode("ascii"))
        raise ValueError("未知的工作台设备操作。")

    def native_capture(self):
        script = Path(__file__).with_name("native_run.py")
        cmd = [str(self.root / "runtime/python.exe"), "-I", "-B", "-X", "utf8", "-u", str(script), str(self.root)]
        if self.calibration_home is not None: cmd.append(self.calibration_home.name)
        process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, encoding="utf-8", cwd=script.parent,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        def answer(value):
            process.stdin.write(json.dumps(value, allow_nan=False) + "\n")
            process.stdin.flush()
        try:
            answer(self.manifest)
            for line in process.stdout:
                msg = json.loads(line)
                if self.port.closed:
                    break
                if msg["op"] == "archive":
                    with self.port.condition:
                        if self.batch == self.saved_batch:
                            self.archive_progress = time.monotonic()
                        self.batch += 1
                        self.port.emit("archive", batch=self.batch, chunks=msg["chunks"], documents=msg["documents"], signals=msg.get("signals"))
                elif msg["op"] == "control":
                    self.port.emit(**msg)
                elif msg["op"] == "done":
                    return msg
                else:
                    try:
                        value = self.native_io(msg)
                        with self.port.condition:
                            actions, self.actions = self.actions, []
                        answer({"value":value, "stop":self.port.stop.is_set(), "actions":actions,
                                "archive_limit":self.saved_batch+self.archive_window})
                    except PortReadError as exc:
                        answer({"serial_error":str(exc)})
                    except board.Cancelled:
                        answer({"cancelled":True, "stop":True})
                    except OSError as exc:
                        answer({"error":str(exc), "stop":True})
            raise OSError("绿色版实验进程已结束。")
        finally:
            process.stdin.close()
            if process.poll() is None:
                try:
                    process.wait(.7)
                except subprocess.TimeoutExpired:
                    process.kill()
            process.wait()
            process.stdout.close()
            if self.calibration_home is not None: self.calibration_home.cleanup()

    def capture(self):
        confirmed, error, native = False, "", {}
        def sample(row):
            self.port.emit("sample", row=row)
        try:
            if self.mode == "sensors":
                board.read_sensors(self.port, self.port.stop, sample)
            else:
                native = self.native_capture()
                confirmed, error = native.get("confirmed", False), native.get("error", "")
        except Exception as exc:
            confirmed, error = getattr(exc, "stop_confirmed", False), str(exc)
        if self.port.closed:
            return
        message = " ".join(filter(None, (self.reason, error))) or "实验已结束"
        if self.run:
            files = finish_manifest(self.run, "failed" if error or self.reason else "complete", confirmed, message)
            if native.get("startup_cancelled") and not error:
                self.run["status"] = files["status.json"]["state"] = "startup_cancelled"
            if native:
                files["result.json"] = native.get("result") or {"note":message, "metrics":[], "charts":[]}
            self.port.emit("end", run=self.run.copy(), files=files)
        else:
            self.port.emit("end", error=error or self.reason)


def exchange(handler, raw_session):
    """The authenticated HTTP handler owns the socket; the board thread never opens a host COM."""
    ws = WSConnection(ConnectionType.SERVER)
    try:
        ws.initiate_upgrade_connection([(k.encode("ascii"), v.encode("latin1")) for k,v in handler.headers.items()],
                                       handler.path.encode("ascii"))
        list(ws.events())
        handshake = ws.send(AcceptConnection())
    except (LocalProtocolError, RemoteProtocolError, ValueError, UnicodeError):
        raise Rejected(400, "需要有效的浏览器串口连接。") from None
    connection, operation = handler.connection, Operation(handler.server.source_root)
    handler.close_connection = True
    connection.settimeout(1.5)
    connection.sendall(handshake)
    fragment = bytearray()
    began = last_alive = last_auth = time.monotonic()
    stop_deadline = None
    def send(event):
        connection.sendall(ws.send(event))
    try:
        while True:
            now = time.monotonic()
            reason = ""
            if (not operation.port.stop.is_set() and operation.batch-operation.saved_batch >= operation.archive_window
                    and now-operation.archive_progress > 12):
                operation.cancel("本机归档持续未确认，已请求结束实验。")
            if handler.server.source_stop.is_set():
                reason = "总机暂停发布。"
            elif now - last_alive > 4:
                reason = "浏览器心跳中断。"
            elif now - last_auth >= 1:
                last_auth = now
                try:
                    with handler.server.store.db() as db:
                        handler.server.store.session(db, raw_session)
                except Rejected:
                    reason = "登录会话已结束。"
            if reason and stop_deadline is None:
                operation.cancel(reason)
                stop_deadline = now + 4
            if (stop_deadline and (now > stop_deadline or not operation.worker)) or (
                    operation.worker is None and now - began > 30):
                raise ValueError(reason or "串口连接等待超时。")

            while not operation.port.messages.empty():
                msg = operation.port.messages.get_nowait()
                if msg["op"] == "write" and operation.port.stop.is_set() and msg["data"] != "S\n":
                    operation.port.acknowledge(msg["seq"], skipped=True)
                    continue
                send(TextMessage(data=json.dumps(msg, ensure_ascii=False, allow_nan=False)))
                if msg["op"] == "end":
                    send(CloseConnection(code=1000, reason="finished"))
                    return
            if not (getattr(connection, "pending", lambda: 0)() or select.select([connection], [], [], .012)[0]):
                continue
            data = connection.recv(32768)
            if not data:
                return
            ws.receive_data(data)
            for event in ws.events():
                if isinstance(event, CloseConnection):
                    return
                if isinstance(event, Ping):
                    send(event.response())
                    continue
                if isinstance(event, BytesMessage):
                    if not operation.worker:
                        raise ValueError("串口尚未开始读取。")
                    operation.port.receive(event.data)
                    continue
                if not isinstance(event, TextMessage):
                    continue
                fragment.extend(event.data.encode("utf8"))
                if len(fragment) > 16384:
                    raise ValueError("串口请求过长。")
                if not event.message_finished:
                    continue
                msg = json.loads(fragment)
                fragment.clear()
                op = msg.get("op") if isinstance(msg, dict) else None
                if op == "alive":
                    last_alive = now
                elif op == "begin":
                    operation.begin(msg)
                elif op == "ready":
                    operation.start()
                elif op == "read_error" and operation.worker and operation.mode=="run":
                    with operation.port.condition:
                        operation.port.read_error="接板电脑串口读取中断。"+str(msg.get("detail",""))[:150]
                        operation.port.condition.notify_all()
                elif op == "calibration":
                    operation.calibration_file(msg)
                    began = now
                elif op == "python":
                    operation.receive_python(msg)
                elif op == "control":
                    operation.control(msg)
                elif op == "archived":
                    with operation.port.condition:
                        number = msg.get("batch")
                        if type(number) is not int or number != operation.saved_batch + 1 or number > operation.batch:
                            raise ValueError("归档写入回执顺序有误。")
                        operation.saved_batch = number
                        operation.archive_progress = now
                        operation.port.condition.notify_all()
                elif op in ("written", "skipped"):
                    operation.port.acknowledge(msg.get("seq"), skipped=op == "skipped")
                elif op == "stop":
                    if not operation.worker:
                        raise ValueError("已取消串口准备。")
                    operation.port.stop.set()
                elif op == "failed":
                    operation.cancel("接板电脑的串口或归档写入失败。")
                    if not operation.worker:
                        raise ValueError(operation.reason)
                else:
                    raise ValueError("未知的串口消息。")
    except (Rejected, ValueError, OSError, LocalProtocolError, RemoteProtocolError) as exc:
        try:
            send(TextMessage(data=json.dumps({"op":"error", "message":str(exc)[:300]}, ensure_ascii=False)))
            send(CloseConnection(code=1011, reason="serial exchange ended"))
        except (ValueError, OSError, LocalProtocolError, RemoteProtocolError):
            pass
    finally:
        operation.port.close()
        if operation.worker:
            operation.worker.join(1)
        elif operation.calibration_home is not None:
            operation.calibration_home.cleanup()
