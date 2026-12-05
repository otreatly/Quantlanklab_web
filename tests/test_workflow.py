"""Exercise authenticated browser sessions over a real socket with a replayed QTL5 board."""
from pathlib import Path
import json
import socket
import tempfile
import threading
import unittest

from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, Request, TextMessage

from server.httpd import Service
from server.store import Store
from tests.test_hardware import CONFIG, FakeSerial, frame


class BrowserWorkflow(unittest.TestCase):
    def replay_disconnect(self, pause):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "test.sqlite3")
            store.create_user("实验", "1")
            token = store.login("实验", "1", "local")
            server = Service(("127.0.0.1", 0), store)
            self.assertIsNotNone(server.desktop, server.source_detail)
            host = f"127.0.0.1:{server.server_port}"
            serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            serving.start()
            pausing = None
            try:
                with socket.create_connection(server.server_address, timeout=4) as sock:
                    wire = WSConnection(ConnectionType.CLIENT)
                    def send(event):
                        sock.sendall(wire.send(event))
                    def message(**fields):
                        send(TextMessage(data=json.dumps(fields)))
                    send(Request(host=host, target="/api/browser-serial", extra_headers=[
                        (b"origin", ("http://" + host).encode()), (b"cookie", ("tank_session=" + token).encode())]))
                    board = FakeSerial()
                    result = None
                    stop_requested = False
                    local_stamp = 484
                    text = ""
                    while result is None:
                        data = sock.recv(32768)
                        self.assertTrue(data, "closed before final status")
                        wire.receive_data(data)
                        for event in wire.events():
                            if isinstance(event, AcceptConnection):
                                message(op="begin", mode="run", name="实验", args={
                                    **CONFIG, "port":"USB-1", "duration_s":None, "project_id":"local-project"})
                            elif isinstance(event, CloseConnection):
                                self.assertIsNotNone(result)
                            elif isinstance(event, TextMessage):
                                text += event.data
                                if not event.message_finished:
                                    continue
                                reply = json.loads(text)
                                text = ""
                                if reply["op"] == "archive":
                                    message(op="archived", batch=reply["batch"])
                                elif reply["op"] == "prepare":
                                    message(op="ready")
                                elif reply["op"] == "write":
                                    command = reply["data"]
                                    board.write(command.encode("ascii"))
                                    if command.startswith("PIDKEEP"):
                                        local_stamp += 350
                                        board.reply(f"PID OUTPUT 4 8 8 {local_stamp} 1 1 1 1 2 2 2 2 10",
                                                    frame(4, local_stamp, active=True))
                                    if board.pending:
                                        send(BytesMessage(data=bytes(board.pending)))
                                        board.pending.clear()
                                    message(op="written", seq=reply["seq"])
                                    if command.startswith("PIDKEEP") and not stop_requested:
                                        stop_requested = True
                                        if pause:
                                            pausing = threading.Thread(target=server.pause_publication)
                                            pausing.start()
                                        else:
                                            store.logout(token)
                                elif reply["op"] == "end":
                                    result = reply["run"]
                    self.assertTrue(stop_requested)
                    self.assertEqual(result["status"], "failed")
                    self.assertTrue(result["stop_confirmed"])
                    self.assertIn("暂停" if pause else "登录会话", result["message"])
                    self.assertEqual(board.commands.count("PIDGO 3"), 1)
                    self.assertEqual(board.commands[-1], "S")
            finally:
                if pausing:
                    pausing.join(timeout=9)
                    self.assertFalse(pausing.is_alive())
                else:
                    server.shutdown()
                    server.server_close()
                serving.join(timeout=4)

    def test_pause_waits_for_board_zero_output(self):
        self.replay_disconnect(pause=True)

    def test_revoked_session_stops_board(self):
        self.replay_disconnect(pause=False)
