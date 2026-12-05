"""Replay the wire protocol without opening a serial port."""

import threading
import time
import unittest
from types import SimpleNamespace

from server import board as hw


CONFIG = {"routes": ["a", "B", "b", "A"], "targets_cm": {"L2": 6, "L4": 6}, "duration_s": .5}


def frame(rev, stamp, active=False, zero=15, route="aBbA", valid=15, targets=None):
    fields = [stamp, rev]
    slots = [(int(t[1]), v) for t, v in (targets or CONFIG["targets_cm"]).items()] if active else []
    slots += [(0, 0)] * (4 - len(slots))
    for tank, target in slots[:2]:
        fields += [tank, 3, int(active), f"{target:.6f}", f"{target:.3f}", 8 if active else 0, 200, 0]
    fields += [1.25, 2.25, 3.25, 4.25 if valid == 15 else "", valid, 0, zero, 0, 0]
    fields += [9, 9, 9, 9, 0, 0, 0, 0, 1, 1]
    for tank, target in slots[2:]:
        fields.extend([tank, f"{target:.6f}"])
    fields.append(route)
    return "QTL5," + ",".join(map(str, fields))


class FakeSerial:
    def __init__(self, **changes):
        self.commands = []
        self.pending = bytearray()
        self.release = "1.0.0"
        self.zero = 15
        self.bad_state = False
        self.bad_ack = False
        self.lose_stop = False
        self.silent_after_start = False
        self.lose_start_ack = False
        self.rest_only = False
        self.bad_output = False
        self.booting = False
        self.drop_first_stop = False
        self.route = "aBbA"
        self.targets = {}
        self.__dict__.update(changes)

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        pass

    def reset_input_buffer(self):
        self.pending.clear()

    @property
    def in_waiting(self):
        return len(self.pending)

    def read(self, size):
        size = min(37, size)  # Replies can span many fragmented USB reads.
        data = self.pending[:size]
        del self.pending[:size]
        if not data:
            time.sleep(.001)
        return bytes(data)

    def reply(self, *lines):
        self.pending.extend(("\r\n".join(lines) + "\r\n").encode("ascii"))

    def write(self, data):
        cmd = data.decode("ascii").strip()
        self.commands.append(cmd)
        verb, *args = cmd.split()
        if verb == "BENCHCAP":
            self.reply("BENCH CAP 1 QTL5 54c7085a59bb7bfb 200 500 1480 1 7 0 0")
        elif verb == "FWINFO":
            self.reply("BENCH FW " + self.release)
        elif verb == "INFO":
            pass  # The native capture also requests calibration readback on ESTCAP boards.
        elif verb == "PIDCAP":
            self.reply("PID CAP 3")
        elif verb == "DRAINCAP":
            self.reply("DRAIN CAP 1")
        elif verb == "PITUNECAP":
            self.reply("PI TUNE CAP 1")
        elif verb == "ESTCAP":
            self.reply("EST CAP 1")
            if self.booting:
                self.reply(frame(1, 2500, valid=7))
            self.reply(frame(1, 3000, zero=self.zero))
        elif verb == "JHELLO":
            self.route = args[1]
            self.reply("JOINT READY " + " ".join(args), frame(2, 3500, route=self.route))
            if self.rest_only:
                self.reply(frame(2, 4000), frame(2, 4500))
        elif verb == "PIDCFG":
            self.targets = {"L" + c:float(v) for c, v in zip(args[1::2], args[2::2])}
            self.reply("PID CONFIGURED 3 48.379 48.379 " + " ".join(args[1:]))
        elif verb == "PIDGO":
            if self.lose_start_ack:
                raise OSError("USB write completion unknown")
            self.reply("PID STARTED 4")
            if not self.silent_after_start:
                self.reply("PID OUTPUT 4 8 8 0 1 1 1 1 2 2 2 " + ("NaN" if self.bad_output else "2") + " 10",
                           frame(4, 0xfffffff0, active=True, route=self.route, targets=self.targets),
                           frame(4, 484, active=True, route="AAAA" if self.bad_state else self.route, targets=self.targets))
        elif verb == "S":
            if self.lose_stop:
                raise OSError("USB lost")
            if not self.drop_first_stop or self.commands.count("S") > 1:
                self.reply("JOINT STOPPED", frame(5, 6000, active=self.bad_ack))
        elif verb != "PIDKEEP":
            raise AssertionError(cmd)
        return len(data)


class HardwareTest(unittest.TestCase):
    def replay(self, port, *, event=None, on_sample=None, config=None):
        samples, board = [], []
        result = hw.run(port, config or CONFIG, event or threading.Event(), on_sample or samples.append, board.append)
        return result, samples, board

    def test_run_tracks_pressure_board_time_and_stop_readback(self):
        port = FakeSerial()
        result, rows, board = self.replay(port)
        self.assertTrue(result["stop_confirmed"])
        self.assertEqual([r["t_s"] for r in rows], [0., .5])
        self.assertEqual(rows[-1]["L2_cm"], 2.25)
        self.assertEqual(rows[-1]["pwm_B"], 8)
        self.assertEqual(board[0]["calibration_sequence"], 7)
        self.assertEqual(port.commands[-4:], ["PIDCFG 0 2 6.000000 4 6.000000", "PIDGO 3", "PIDKEEP 4", "S"])
        self.assertIn("JHELLO 54c7085a59bb7bfb aBbA 4000 2000 4000 2000", port.commands)

    def test_level_estimate_and_recent_uninterrupted_adc_are_distinct(self):
        conversions = ",".join(["12000", "12002", "12001"] * 4)
        packets = [f"ADC,{100 + i * 20},{i},2,0,0,{conversions}" for i in range(15)]
        lines = iter([*packets, frame(2, 395), frame(2, 880)])
        wire = SimpleNamespace(stop=threading.Event(), line=lambda: next(lines))
        rows = []
        hw._track(wire, 2, "aBbA", {}, .485, rows.append)
        self.assertEqual(rows[0]["L1_cm"], 1.25)
        self.assertEqual(rows[0]["L1_est_cm"], 9.)
        self.assertEqual(rows[0]["L1_adc_median"], 12001)
        self.assertNotIn("L1_adc_median", rows[1])

    def test_modified_drains_and_response(self):
        port = FakeSerial()
        self.replay(port, config={**CONFIG, "drain_diameters_mm": dict(zip(hw.TANKS, [1.23, 3.02, 4., 2.])),
                                  "response_s": 6.})
        self.assertIn("JHELLO 54c7085a59bb7bfb aBbA 1230 3020 4000 2000", port.commands)
        self.assertTrue(any(c.startswith("PIDCFG 6 ") for c in port.commands))

    def test_pressure_warmup_and_mixed_targets_with_independent_hoses(self):
        port = FakeSerial(booting=True)
        result, samples, _ = self.replay(port, config={**CONFIG, "routes": list("aabb"),
                                          "targets_cm": {"L2": 0, "L4": 6.123456}})
        self.assertTrue(result["stop_confirmed"])
        self.assertIn("PIDCFG 0 2 0.000000 4 6.123456", port.commands)
        self.assertEqual(len(samples), 2)

    def test_retry_only_terminal_stop_after_lost_first_ack(self):
        port = FakeSerial(drop_first_stop=True)
        result, _, _ = self.replay(port)
        self.assertTrue(result["stop_confirmed"])
        self.assertEqual(port.commands.count("PIDGO 3"), 1)
        self.assertEqual(port.commands[-2:], ["S", "S"])

    def test_old_release_missing_calibration_and_close_before_start(self):
        for port in (FakeSerial(release="2.2.0"), FakeSerial(zero=7)):
            with self.subTest(port=port), self.assertRaises(hw.HardwareError):
                self.replay(port)
            self.assertFalse(any(c.startswith(("PIDGO", "INIT", "S")) for c in port.commands))

    def test_stale_readback_and_lost_start_ack_still_stop(self):
        for port in (FakeSerial(bad_state=True), FakeSerial(lose_start_ack=True), FakeSerial(bad_output=True)):
            with self.subTest(port=port), self.assertRaises(hw.HardwareError) as fail:
                self.replay(port)
            self.assertTrue(fail.exception.stop_confirmed)
            self.assertEqual(port.commands[-1], "S")

    def test_stop_needs_confirmed_zero_outputs(self):
        for port in (FakeSerial(bad_ack=True), FakeSerial(lose_stop=True)):
            with self.subTest(port=port), self.assertRaises(hw.HardwareError) as fail:
                self.replay(port)
            self.assertFalse(fail.exception.stop_confirmed)

    def test_loss_of_readback_stops_keepalive(self):
        port = FakeSerial(silent_after_start=True)
        with self.assertRaises(hw.HardwareError) as fail:
            self.replay(port)
        self.assertTrue(fail.exception.stop_confirmed)
        self.assertEqual(port.commands[-1], "S")
        self.assertGreater(port.commands.count("PIDKEEP 4"), 1)

    def test_cancel_indefinite_run(self):
        port, stop = FakeSerial(), threading.Event()
        result, _, _ = self.replay(port, config={**CONFIG, "duration_s": None}, event=stop,
                                   on_sample=lambda row: stop.set())
        self.assertTrue(result["stop_confirmed"])
        self.assertEqual(port.commands[-1], "S")

    def test_cancel_before_identification_does_not_claim_confirmed_stop(self):
        port, stop = FakeSerial(), threading.Event()
        stop.set()
        with self.assertRaises(hw.HardwareError) as fail:
            self.replay(port, event=stop)
        self.assertFalse(fail.exception.stop_confirmed)
        self.assertFalse(any(c.startswith(("PIDGO", "S")) for c in port.commands))

    def test_zero_or_empty_targets_remain_idle_and_collect(self):
        for targets in ({"L1": 0, "L4": 0}, {}):
            port = FakeSerial(rest_only=True)
            result, samples, _ = self.replay(port, config={**CONFIG, "targets_cm": targets})
            self.assertTrue(result["stop_confirmed"])
            self.assertEqual([r["pwm_A"] for r in samples], [0, 0])
            self.assertFalse(any(c.startswith(("PIDCFG", "PIDGO", "PIDKEEP")) for c in port.commands))
            self.assertEqual(port.commands[-1], "S")

    def test_sensor_preview_reads_fourteen_bit_adc_without_pump_or_calibration_commands(self):
        class IdleBoard(FakeSerial):
            def write(self, data):
                size = super().write(data)
                if data == b"ESTCAP\n":
                    self.reply("ADC,295,1,2,0,0," + ",".join(["12001","12000","12002"]*4), frame(2,300))
                return size
        port, stop, values = IdleBoard(), threading.Event(), []
        def receive(sample):
            values.append(sample)
            if "L3_adc" in sample:
                stop.set()
        hw.read_sensors(port, stop, receive)
        self.assertEqual(values[-1]["L3_adc"],12001)
        self.assertEqual(values[-1]["L3_cm"],3.25)
        self.assertEqual(port.commands,["BENCHCAP","FWINFO","PIDCAP","DRAINCAP","PITUNECAP","ESTCAP"])


if __name__ == "__main__":
    unittest.main()
