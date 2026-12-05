"""QTL5 board driver for the byte stream of the operator-authorized browser port."""

from collections import deque
import math
import threading
import time
from decimal import Decimal


TANKS = ("L1", "L2", "L3", "L4")
MODEL = "54c7085a59bb7bfb"
MAX_PWM = 200
MASK32 = 0xffffffff
QTL = ["board_ms", "revision"] + [
    f"{field}_{pump}" for pump in "AB"
    for field in ("tank", "mode", "auto", "target", "ramp", "pwm", "cap", "fault")
] + [f"{tank}_cm" for tank in TANKS] + [
    "valid", "span", "zero", "calibrating", "saving"
] + [f"{tank}_{kind}" for kind in ("estimate", "bias") for tank in TANKS] + [
    "gain_A", "gain_B", "tank_3", "target_3", "tank_4", "target_4", "routes"
]


class HardwareError(RuntimeError):
    def __init__(self, message, stop_confirmed=False):
        super().__init__(message)
        self.stop_confirmed = stop_confirmed


class Cancelled(Exception):
    pass


class _Wire:
    def __init__(self, port, stop):
        self.port, self.stop = port, stop
        self.buffer = bytearray()

    def send(self, cmd):
        data = (cmd + "\n").encode("ascii")
        if self.port.write(data) != len(data):
            raise OSError("串口命令写入不完整。")

    def line(self):
        if b"\n" not in self.buffer:
            self.buffer.extend(self.port.read(min(4096, self.port.in_waiting or 1)))
        end = self.buffer.find(b"\n")
        if end > 4096 or (end < 0 and len(self.buffer) > 4096):
            raise ValueError("串口行超过协议长度。")
        if end < 0:
            return ""
        data = self.buffer[:end]
        del self.buffer[:end + 1]
        return data.decode("ascii", errors="replace").rstrip("\r")

    def wait(self, prefix, timeout=2., *, terminal=False):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not terminal and self.stop.is_set():
                raise Cancelled()
            line = self.line()
            if not terminal and line.startswith(("ERROR:", "JOINT TIMEOUT", "MEASUREMENT LOST")):
                raise ValueError(line)
            if line.startswith(prefix):
                return line
        raise TimeoutError(f"等待 {prefix.strip()} 回执超时。")

    def query(self, cmd, prefix):
        self.send(cmd)
        return self.wait(prefix)


def _identify(wire):
    # Only the initial read-only command is repeated while the USB bridge starts.
    for attempt in range(3):
        wire.send("BENCHCAP")
        try:
            fields = wire.wait("BENCH CAP ", 1.).split()
            break
        except TimeoutError:
            if attempt == 2:
                raise
    if (len(fields) != 12 or fields[:8] !=
            ["BENCH", "CAP", "1", "QTL5", MODEL, "200", "500", "1480"]):
        raise ValueError("板端模型、接口或看门狗时限与 QTL5 台架不兼容。")
    timer, sequence, calibrating, saving = (int(v) for v in fields[8:])
    if not (timer in (0, 1) and 0 <= sequence <= MASK32 and 0 <= calibrating <= 15 and saving in (0, 1, 2)):
        raise ValueError("标定或看门狗能力回执无效。")
    commands = (("FWINFO", "BENCH FW 1.0.0"), ("PIDCAP", "PID CAP 3"), ("DRAINCAP", "DRAIN CAP 1"),
                ("PITUNECAP", "PI TUNE CAP 1"), ("ESTCAP", "EST CAP 1"))
    for cmd, expected in commands:
        answer = wire.query(cmd, expected.rsplit(" ", 1)[0] + " ")
        if answer != expected:
            raise ValueError(f"当前连接器要求 {expected}，实物报告 {answer}。")
    return {"firmware_release": "1.0.0", "rig_model_id": MODEL, "protocol": "QTL5",
            "pid_capability": 3, "watchdog_ms": 1480, "period_ms": 500, "watchdog_ready": timer,
            "calibration_sequence": sequence, "calibrating": calibrating, "saving": saving,
            "measurement_source": "板端压力换算液位", "simulated": False}


def _targets(values):
    if not isinstance(values, dict) or not set(values) <= set(TANKS):
        raise ValueError("液位目标须按 L1 至 L4 填写。")
    if any(type(v) not in (int, float) or not 0 <= v <= 25 for v in values.values()):
        raise ValueError("液位目标应在 0 至 25 cm 范围内。")
    return {tank: round(float(values[tank]), 6) for tank in TANKS if tank in values}


def _pi_settings(config):
    raw = config.get("drain_diameters_mm", dict(zip(TANKS, (4., 2., 4., 2.))))
    if not isinstance(raw, dict) or set(raw) != set(TANKS):
        raise ValueError("需提供四个排水孔径（mm）。")
    holes = []
    for tank in TANKS:
        if type(raw[tank]) not in (int, float) or not .001 <= raw[tank] <= 44.45:
            raise ValueError(f"{tank} 孔径须为 0.001 至 44.45 mm。")
        um = Decimal(str(raw[tank])) * 1000
        if um != int(um):
            raise ValueError(f"{tank} 孔径精度须为整微米。")
        holes.append(int(um))
    response = config.get("response_s")
    if response is None:
        response = 0
    if type(response) not in (int, float) or not math.isfinite(response) or response < 0:
        raise ValueError("期望响应时间须为非负有限秒数。")
    return holes, max(.5, response) if response else 0.


def _check_pairs(pairs, expected):
    values = {}
    if len(pairs) != 2 * len(expected):
        raise ValueError("板端回读目标数不匹配。")
    for channel, raw in zip(pairs[::2], pairs[1::2]):
        key = "L" + channel
        if key in values or key not in expected or not math.isclose(float(raw), expected[key], abs_tol=2e-6):
            raise ValueError("板端液位目标回读不匹配。")
        values[key] = float(raw)


def _frame(line):
    fields = line.split(",")[1:]
    if len(fields) != len(QTL):
        raise ValueError("QTL5 状态帧列数不正确。")
    return dict(zip(QTL, fields))


def _stopped(row):
    return all(row[k] == "0" for k in ("auto_A", "auto_B", "pwm_A", "pwm_B", "calibrating"))


def read_sensors(port, stop, publish):
    """Read the idle pressure and ADC streams using read-only board identification."""
    port.reset_input_buffer()
    wire = _Wire(port, stop)
    _identify(wire)
    adc, adc_stamp = {}, None
    first = None
    last = time.monotonic()
    while not stop.is_set():
        line = wire.line()
        if time.monotonic()-last > 3:
            raise TimeoutError("未收到有效的板端液位帧。")
        if line.startswith("ADC,"):
            fields = line.split(",")[1:]
            if len(fields) != 17:
                continue
            counts = list(map(int, fields[5:]))
            if any(int(x) for x in fields[3:5]) or any(not 0 <= x <= 16383 for x in counts):
                raise ValueError("ADC 回读异常或水泵正在运行。")
            adc_stamp = _uint32(fields[0])
            adc = {t+"_adc": sorted(counts[i*3:i*3+3])[1] for i,t in enumerate(TANKS)}
        elif line.startswith("QTL5,"):
            row = _frame(line)
            if not _stopped(row):
                raise ValueError("板卡正在启控或标定，请结束现场操作后再读数。")
            stamp = _uint32(row["board_ms"])
            if first is None:
                first = stamp
            data = {"t_s": ((stamp-first) & MASK32) / 1000}
            for i,tank in enumerate(TANKS):
                if int(row["valid"]) & (1 << i):
                    level = float(row[tank+"_cm"])
                    if math.isfinite(level):
                        data[tank+"_cm"] = level
            if adc_stamp is not None and ((stamp-adc_stamp) & MASK32) <= 40:
                data.update(adc)
            publish(data)
            last = time.monotonic()


def _check_sensors(row):
    if (row["valid"], row["zero"], row["calibrating"], row["saving"]) != ("15", "15", "0", "0"):
        raise ValueError("需要四路有效压力、已保存的四路零点，且标定及保存均已完成。")
    if any(not math.isfinite(float(row[f"{tank}_cm"])) for tank in TANKS):
        raise ValueError("板端压力换算液位无效。")


def _wait_idle(wire, route=None):
    # A newly opened board can stream QTL5 before all ADC filters have filled.
    # Only the signal validity mask may still be settling at this point.
    deadline = time.monotonic() + 3.
    while True:
        try:
            row = _frame(wire.wait("QTL5,", deadline - time.monotonic()))
        except TimeoutError as exc:
            raise TimeoutError("未在 3 秒内取得空闲状态及四路有效压力，请检查传感器和 USB。") from exc
        if not _stopped(row) or row["saving"] != "0":
            raise ValueError("板卡正在启控、标定或保存，请等待当前操作完成。")
        if route is not None and row["routes"] != route:
            raise ValueError("启控前板端接管回读不一致。")
        if row["zero"] != "15":
            raise ValueError("需先在板端完成并保存四路零点。")
        if row["valid"] == "15":
            _check_sensors(row)
            return row


def _stop_board(wire):
    # Only terminal stop is idempotent. The firmware can drop a serial line if its
    # output queue fills. Never repeat a start or assume the watchdog fired.
    deadline = time.monotonic() + 3.
    for attempt in range(2):
        wire.send("S")
        try:
            ack = wire.wait("JOINT STOPPED", min(1.5, deadline - time.monotonic()), terminal=True)
            break
        except TimeoutError:
            if attempt == 1:
                raise
    if ack != "JOINT STOPPED":
        raise ValueError("停泵回执格式错误。")
    row = _frame(wire.wait("QTL5,", deadline - time.monotonic(), terminal=True))
    if not _stopped(row):
        raise ValueError("停泵回执后双泵零输出状态未获确认。")


def _uint32(raw):
    value = int(raw)
    if not 0 <= value <= MASK32:
        raise ValueError("板端版本或时标超出范围。")
    return value


def _next_stamp(stamp, previous):
    delta = (stamp - previous) & MASK32
    if not 0 < delta < 0x80000000:
        raise ValueError("板端时标重复或倒退。")
    return delta


def _append_adc(packets, line):
    fields = line.split(",")[1:]
    try:
        stamp, sequence = _uint32(fields[0]), _uint32(fields[1])
        counts = tuple(map(int, fields[5:]))
        if len(counts) != 12 or any(not 0 <= value <= 16383 for value in counts):
            raise ValueError
    except (IndexError, ValueError):
        packets.clear()
        return
    if packets:
        previous_ms, previous_id, _ = packets[-1]
        if sequence != ((previous_id+1) & MASK32) or not 0 < ((stamp-previous_ms) & MASK32) < 40:
            packets.clear()
    packets.append((stamp, sequence, counts))


def _track(wire, revision, route, targets, duration, on_sample):
    started = last_status = last_receipt = time.monotonic()
    last_keep = started
    last_stamp = last_output = None
    first_stamp = None
    elapsed = 0
    active = any(targets.values())
    adc = deque(maxlen=15)
    if active:
        wire.send(f"PIDKEEP {revision}")
    while not wire.stop.is_set():
        line = wire.line()
        now = time.monotonic()
        if line.startswith(("ERROR:", "JOINT STOPPED", "JOINT TIMEOUT", "MEASUREMENT LOST")):
            raise ValueError(line)
        if now - last_status > 1.1 or (active and now - last_receipt > 1.1):
            raise TimeoutError("板端状态或本轮 PI 写泵回执超时。")
        if line.startswith("ADC,"):
            _append_adc(adc, line)
        elif line.startswith("PID OUTPUT "):
            fields = line.split()[2:]
            if not active or len(fields) != 13 or _uint32(fields[0]) != revision:
                raise ValueError("板载 PI 输出回执版本或格式不匹配。")
            if (any(not 0 <= int(v) <= MAX_PWM for v in fields[1:3]) or
                    any(not math.isfinite(float(v)) or float(v) < 0 for v in fields[4:]) or
                    any(not 0 <= int(v) <= 9 for v in fields[10:12])):
                raise ValueError("板载 PI 输出回执字段无效。")
            stamp = _uint32(fields[3])
            if last_output is not None:
                _next_stamp(stamp, last_output)
            last_receipt, last_output = now, stamp
        elif line.startswith("QTL5,"):
            row = _frame(line)
            if (row["routes"] != route or _uint32(row["revision"]) != revision or
                    (active and (row["auto_A"], row["auto_B"]) != ("1", "1")) or
                    (not active and not _stopped(row))):
                raise ValueError("板端运行状态、版本或接管与本轮不一致。")
            _check_sensors(row)
            pairs = [v for slot in ("A", "B", "3", "4") if row[f"tank_{slot}"] != "0"
                     for v in (row[f"tank_{slot}"], row[f"target_{slot}"])]
            if active:
                _check_pairs(pairs, targets)
            stamp = _uint32(row["board_ms"])
            if last_stamp is not None:
                elapsed += _next_stamp(stamp, last_stamp)
            else:
                first_stamp = stamp
            last_stamp, last_status = stamp, now
            sample = {f"{tank}_cm": float(row[f"{tank}_cm"]) for tank in TANKS}
            for i,tank in enumerate(TANKS):
                try:
                    estimate = float(row[tank+"_estimate"])
                    if math.isfinite(estimate):
                        sample[tank+"_est_cm"] = estimate
                except ValueError:
                    pass
                if len(adc) == adc.maxlen and ((stamp-adc[-1][0]) & MASK32) < 40:
                    counts = sorted(v for _,_,packet in adc for v in packet[3*i:3*i+3])
                    sample[tank+"_adc_median"] = counts[len(counts)//2]
            pwm = {f"pwm_{p}": int(row[f"pwm_{p}"]) for p in "AB"}
            if any(not 0 <= v <= MAX_PWM for v in pwm.values()):
                raise ValueError("状态帧中的泵输出超出范围。")
            on_sample({"t_s": elapsed / 1000, "board_ms": first_stamp + elapsed, "board_ms_raw": stamp,
                       **sample, **pwm})
            if duration is not None and elapsed >= duration * 1000:
                return
        if active and now - last_keep >= .35 and not wire.stop.is_set():
            wire.send(f"PIDKEEP {revision}")
            last_keep = now


def _physical(wire, route, targets, duration, holes, response, on_sample, on_board):
    board = _identify(wire)
    board.update(drain_diameters_mm={t: um / 1000 for t, um in zip(TANKS, holes)},
                 response_s=response, routes=list(route))
    on_board(board)
    if not board["watchdog_ready"] or board["calibrating"] or board["saving"]:
        raise ValueError("看门狗或标定状态未就绪。")
    _wait_idle(wire)
    # Values are micrometres in physical L1..L4 order (upper, lower, upper, lower).
    settings = f"{MODEL} {route} " + " ".join(map(str, holes))
    if wire.query("JHELLO " + settings, "JOINT READY ") != "JOINT READY " + settings:
        raise ValueError("板端模型、孔径或接管回读不一致。")
    idle = _wait_idle(wire, route)
    revision = _uint32(idle["revision"])
    # The selected board has confirmed idle. From here every exit requires stop readback.
    problem = None
    try:
        if any(targets.values()):
            words = " ".join(f"{tank[1]} {v:.6f}" for tank, v in targets.items())
            ack = wire.query(f"PIDCFG {response:.8g} " + words, "PID CONFIGURED ").split()
            prepared = (revision + 1) & MASK32
            if len(ack) < 5 or int(ack[2]) != prepared or any(not 0 <= float(v) <= MAX_PWM for v in ack[3:5]):
                raise ValueError("板载 PI 参数回读无效。")
            _check_pairs(ack[5:], targets)
            if wire.stop.is_set():
                raise Cancelled()
            revision = (prepared + 1) & MASK32
            wire.send(f"PIDGO {prepared}")
            if wire.wait("PID STARTED ", 1.) != f"PID STARTED {revision}":
                raise ValueError("启控回执的版本与当前请求不一致。")
        _track(wire, revision, route, targets, duration, on_sample)
    except Cancelled:
        pass
    except Exception as exc:
        problem = exc
    finally:
        try:
            _stop_board(wire)
        except Exception as exc:
            reason = f"{problem} " if problem is not None else ""
            raise HardwareError(f"{reason}双泵停止未获板端确认，请在台架现场核对。{exc}") from exc
    if problem is not None:
        raise HardwareError(f"{problem} 已收到板端双泵停止及零输出回读。", True) from problem
    return {"stop_confirmed": True, "simulated": False}


def run(port, config: dict, stop: threading.Event, on_sample, on_board) -> dict:
    try:
        targets = _targets(config["targets_cm"])
        routes = config["routes"]
        if len(routes) != 4 or any(r not in ("A", "a", "B", "b") for r in routes):
            raise ValueError("四个出口各需选择 A、a、B 或 b。")
        route = "".join(routes)
        holes, response = _pi_settings(config)
        duration = config.get("duration_s")
        if duration is not None and (type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0):
            raise ValueError("实验时长应为正秒数，或留空由操作者停止。")
        port.reset_input_buffer()
        return _physical(_Wire(port, stop), route, targets, duration, holes, response, on_sample, on_board)
    except HardwareError:
        raise
    except Cancelled:
        raise HardwareError("启动前已取消，本连接器未发送启泵命令，未取得停泵确认。") from None
    except Exception as exc:
        raise HardwareError(f"{exc} 本轮未取得板端停泵确认。") from exc
