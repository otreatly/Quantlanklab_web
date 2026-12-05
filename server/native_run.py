"""Private original workbench run. Only the user's browser owns a serial port or an algorithm."""
import base64
from contextlib import nullcontext
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic


def send(op, **values):
    print(json.dumps(dict(op=op, **values), allow_nan=False), flush=True)


class BrowserIO:
    def __init__(self, directory, manifest):
        from quadtank.protocol import replace_json
        from quadtank.quick_lab import QuickLab
        self.directory = directory
        self.lab = QuickLab(directory.parent)
        self.lab.active = manifest["id"]
        replace_json(directory / "request.json", manifest)
        self.offsets = {}
        self.modified = {}
        self.next_flush = 0
        self.signal_state = None
        self.sent_batches = 0
        self.archive_limit = 1  # The first ordinary I/O reply supplies the current receiver window.

    def archive(self, **data):
        self.sent_batches += 1
        send("archive", **data)

    def flush(self, force=False):
        if not force and monotonic() < self.next_flush:
            return
        self.next_flush = monotonic() + .075
        while True:
            if self.sent_batches >= self.archive_limit:
                if not force:
                    return  # Keep unread bytes in the native run files while servicing the board.
                self.exchange("archive_wait")
            if not self.flush_batch() or not force:
                return

    def flush_batch(self):
        documents, chunks = {}, {}
        for path in self.directory.iterdir():
            if path.name in ("model.json", "controller.json", "board.json", "live.json"):
                changed = path.stat().st_mtime_ns
                if changed != self.modified.get(path.name):
                    value=json.loads(path.read_text(encoding="utf-8"))
                    if path.name=="board.json":
                        trace=value.get("sensor_calibration",{})
                        for group in ("checks","references","zero_references"):
                            for entry in trace.get(group,{}).values():
                                entry["report"]=entry["archive_relative"]
                    documents[path.name] = value
                    self.modified[path.name] = changed
            elif path.suffix in (".csv", ".jsonl", ".log"):
                offset = self.offsets.get(path.name, 0)
                if path.stat().st_size <= offset:
                    continue
                with path.open("rb") as f:
                    f.seek(offset)
                    block = f.read(65536)
                end = block.rfind(b"\n") + 1
                if end:
                    chunks[path.name] = block[:end].decode("utf-8")
                    self.offsets[path.name] = offset + end
        signals = [name for name in ("pause","stop","zero_decision.json","target_request.json","pump_request.json")
                   if (self.directory / name).exists()]
        if documents or chunks or signals != self.signal_state:
            self.signal_state = signals
            self.archive(documents=documents, chunks=chunks, signals=signals)
        return bool(chunks)

    def request(self, op, **values):
        self.flush()
        return self.exchange(op, **values)

    def exchange(self, op, **values):
        send(op, **values)
        response = json.loads(input())
        if "archive_limit" in response:
            self.archive_limit = response["archive_limit"]
        if response.get("stop"):
            self.lab.end(self.lab.active)
        for item in response.get("actions", ()):
            try:
                method = {"pause":"pause_pumps", "zero":"choose_zero", "pumps":"set_pumps", "targets":"set_targets"}[item["kind"]]
                getattr(self.lab, method)(self.lab.active, **item["args"])
                send("control", seq=item["seq"], ok=True)
            except (TypeError, ValueError, OSError, KeyError) as exc:
                send("control", seq=item["seq"], error=str(exc))
        if response.get("cancelled"):
            from quadtank.board_pid import Cancelled
            raise Cancelled()
        if "serial_error" in response:
            from serial import SerialException
            raise SerialException(response["serial_error"])
        if "error" in response:
            raise OSError(response["error"])
        return response.get("value")


class SelectedPort:
    def __init__(self, io, name):
        self.io, self.port = io, name

    @property
    def in_waiting(self):
        return self.io.request("waiting")

    def read(self, count):
        return base64.b64decode(self.io.request("read", count=count))

    def write(self, payload):
        return self.io.request("write", data=payload.decode("ascii"))

    def reset_input_buffer(self):
        self.io.request("reset")

    def close(self):
        self.io.request("close_port")

    def open(self):
        self.io.request("open_port")


def execute(io, manifest):
    from quadtank import board_control, board_pid, controller_link
    from quadtank.project_storage import archive_naming
    from quadtank.protocol import read_json, replace_json
    from serial import Serial

    def no_host_serial(*args, **kwargs):
        raise OSError("请选择接板电脑的串口。")
    Serial.open = no_host_serial
    board_pid.connection = lambda name: nullcontext(SelectedPort(io, name))
    directory = io.directory
    mode, cfg = manifest["project"], manifest["pid"]
    if mode == "board-pid":
        if not cfg.get("stages") and cfg["duration_s"] is not None:
            cfg["stages"] = [{"targets_cm":cfg["targets_cm"], "duration_s":cfg["duration_s"]}]
        cfg.update(board_pid.calculate(cfg["routes"], cfg["targets_cm"], cfg.get("response_s"),
                                       allow_rest=bool(cfg.get("stages")), drain_diameters_mm=cfg.get("drain_diameters_mm")))
    else:
        spec = manifest.get("controller") or {"observes":[]}
        if any(key not in controller_link.OBSERVATIONS for key in spec["observes"]):
            raise ValueError("算法声明了当前工作台不支持的观测通道。")
        manual=mode=="board-manual"
        model = board_control.model_snapshot(cfg["routes"], cfg["targets_cm"], cfg["duration_s"], spec,
                                             mode == "controller-sim", stages=None if manual else cfg.get("stages"),
                                             drain_diameters_mm=cfg.get("drain_diameters_mm"))
        if manual and "stages" in cfg:
            from quadtank.stages import normalize_stages,total_duration
            model["stages"]=normalize_stages(cfg["stages"],pumps=True)
            model["duration_s"]=total_duration(model["stages"])
            manifest["scenario_label"]=board_control.describe_pump_plan(model["stages"])
        if "source_sha256" in spec:
            model.update(variant=spec["variant"], algorithm_sha256=spec["source_sha256"])
        replace_json(directory / "model.json", model)
    manifest["archive_naming"] = archive_naming(manifest)
    replace_json(directory / "request.json", manifest)
    io.archive(documents={"request.json":manifest}, chunks={})

    class BrowserController(controller_link.Controller):
        sequence = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def receive(self, deadline, poll):
            while monotonic() < deadline:
                self.check_stop()
                reply = io.request("poll", seq=self.sequence)
                if reply is not None:
                    self.sequence = None
                    if reply.get("error"):
                        raise ValueError("接板电脑的 Python 算法运行失败，请查看本轮 algorithm.log。")
                    return reply["value"]
                if poll:
                    poll()
            raise TimeoutError("本机算法未在本拍允许的时间内响应。")

        def request(self, message, deadline, poll=None):
            if self.sequence is not None:
                self.receive(deadline, poll)
            init = message.get("type") == "prepare"
            payload = read_json(Path(message["model"])) if init else message
            self.sequence = io.request("ask", action="initialize" if init else "step", payload=payload,
                                       timeout_ms=max(1, round(1000*(deadline-monotonic()))))
            value = self.receive(deadline, poll)
            return {"type":"ready", "model_id":value, "run_id":message["run_id"]} if init else value

    board_control.Controller = BrowserController
    if mode == "board-pid":
        counts = board_pid.run_port(directory, manifest["port"], cfg, zero_before_start=manifest["zero_before_start"])
        return board_pid.result(directory, counts)
    # Finite simulations also poll the browser during rest segments with no algorithm calls.
    original = board_control.replace_json
    def publish(path, value):
        original(path, value)
        if mode == "controller-sim" and path.name == "live.json":
            io.request("pulse")
    board_control.replace_json = publish
    return board_control.execute(directory, manifest)


def main():
    root = Path(sys.argv[1])
    sys.path.insert(0, str(root / "program"))
    sys.path.append(str(root / "runtime/Lib/site-packages"))
    from quadtank.project_storage import metadata
    manifest = json.loads(input())
    home = nullcontext(sys.argv[2]) if len(sys.argv)>2 else TemporaryDirectory(prefix="tank-browser-control-")
    with home as temporary:
        directory = Path(temporary) / (".pending-" + manifest["id"])
        directory.mkdir()
        io = BrowserIO(directory, manifest)
        try:
            outcome = {"result":execute(io, manifest)}
        except Exception as exc:
            outcome = {"error":str(exc) or "本轮控制已终止。"}
        finally:
            try:
                io.flush(True)
            except OSError as exc:
                outcome={"error":" ".join(filter(None,(outcome.get("error"),str(exc))))}
            finally:
                io.lab.close()
        live = metadata(directory / "live.json")
        send("done", **outcome, confirmed=live.get("stop_confirmed") is True,
             startup_cancelled=live.get("startup_cancelled") is True)


if __name__ == "__main__":
    main()
