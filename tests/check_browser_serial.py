"""Exercise the install-free browser workflow with real browser files and a replayed serial board."""
import ipaddress
import json
from pathlib import Path
import subprocess
import tempfile
import threading

from server.httpd import Service
from server.lan import server_context
from server.store import Store
from tests.test_hardware import FakeSerial, frame
from server.board import QTL

ROOT = Path(__file__).resolve().parents[1]


def exercise(origin, folder):
    board = FakeSerial()
    commands = ["BENCHCAP", "FWINFO", "PIDCAP", "DRAINCAP", "PITUNECAP", "ESTCAP",
                "JHELLO 54c7085a59bb7bfb aBbA 4000 2000 4000 2000",
                "PIDCFG 0 2 6.000000 4 6.000000", "PIDGO 3", "PIDKEEP 4", "S"]
    replies = {}
    for line in commands:
        board.write((line + "\n").encode("ascii"))
        replies[line] = board.pending.decode("ascii")
        board.pending.clear()
    # The native stage clock measures continuous board time from the first active frame.
    replies["PIDGO 3"] = replies["PIDGO 3"].replace("QTL5,4294967280,", "QTL5,4000,").replace("QTL5,484,", "QTL5,4500,")
    replies["INFO"] = ""
    replies["CALCAP"] = "CAL CAP 1 " + "0123456789ABCDEF"*2 + "\r\n"
    replies["CAL-INFO"] = "STATUS active=0 PWM=0,0 Calibrating=0 CalSave=0\r\n" + "".join(
        f"SENSOR L{i} Zero=0.1 Gain=1 StoredGain=1 Cal=1 Curve=linear\r\n" for i in range(1,5))
    replies["cal-frame"] = frame(2,3600)
    fixture = folder / "replies.json"
    fixture.write_text(json.dumps(replies), encoding="utf8")
    subprocess.run(["node", str(ROOT / "tests/browser_history.cjs"), origin], cwd=ROOT, check=True, timeout=180)
    subprocess.run(["node", str(ROOT / "tests/browser_serial.cjs"), origin, str(fixture)],
                   cwd=ROOT, check=True, timeout=150)
    def active(stamp, a, b):
        words = frame(3,stamp,active=True).split(",")
        for label, value in (("pwm_A",a),("pwm_B",b)):
            words[1 + QTL.index(label)] = str(value)
        return ",".join(words)
    replies.update({"INFO":"", "JSTART 2 6.000000 4 6.000000":
        "JOINT TARGET 3 2 6.000000 4 6.000000\r\n" + active(4000,0,0) + "\r\n",
        "JOUT 3 2 3 4000":"JOINT OUTPUT 3 2 3 4010\r\n" + active(4500,2,3) + "\r\n"})
    fixture.write_text(json.dumps(replies), encoding="utf8")
    subprocess.run(["node", str(ROOT / "tests/browser_python.cjs"), origin, str(fixture)], cwd=ROOT,check=True,timeout=150)


def check():
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        db = Store(folder / "test.db")
        db.create_user("串口验收", "1")
        db.create_user("其他账户", "2")
        tls, _ = server_context(db, "127.0.0.1")
        server = Service(("127.0.0.1", 0), db, tls_context=tls, local_subnet=ipaddress.ip_network("127.0.0.0/8"))
        assert server.desktop is not None, server.source_detail
        serve = threading.Thread(target=server.serve_forever, daemon=True)
        serve.start()
        try:
            exercise(server.origin, folder)
        finally:
            server.shutdown()
            server.server_close()
            serve.join()


if __name__ == "__main__":
    check()
