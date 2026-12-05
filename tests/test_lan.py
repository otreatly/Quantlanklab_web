"""Use temporary authorities and connected local sockets without changing OS trust."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
import os
from pathlib import Path
import socket
import ssl
import tempfile
import unittest

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID

from server.lan import server_context
from server.store import Store


def peer_certificate(listener_context, client_context, host):
    client, server = socket.socketpair()
    client.settimeout(3)
    server.settimeout(3)
    def serve():
        try:
            with listener_context.wrap_socket(server, server_side=True) as conn:
                conn.sendall(conn.recv(1))
        except (ssl.SSLError, ConnectionError):
            pass  # A client rejecting the certificate terminates the handshake.
    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(serve)
        try:
            with client_context.wrap_socket(client, server_hostname=host) as conn:
                cert = conn.getpeercert(binary_form=True)
                conn.sendall(b"x")
                if conn.recv(1) != b"x":
                    raise OSError("TLS echo failed")
                return x509.load_der_x509_certificate(cert)
        finally:
            worker.result(5)


@unittest.skipUnless(os.name == "nt", "DPAPI is scoped to a Windows user")
class LanTlsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "local.sqlite3"
        self.store = Store(self.path)

    def test_concurrent_first_publish_and_reopen(self):
        hosts = ["127.0.0.1","127.0.0.2"]
        with ThreadPoolExecutor(2) as pool:
            credentials = list(pool.map(lambda ip: server_context(self.store,ip), hosts))
        ctx, der = credentials[0]
        self.assertEqual(der, credentials[1][1])
        root = x509.load_der_x509_certificate(der)
        self.assertTrue(root.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
        client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client.load_verify_locations(cadata=der)
        cert = peer_certificate(ctx, client, hosts[0])
        cert.verify_directly_issued_by(root)
        self.assertEqual(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
                         .get_values_for_type(x509.IPAddress), [ip_address(hosts[0])])
        self.assertEqual(list(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value),
                         [ExtendedKeyUsageOID.SERVER_AUTH])
        self.assertLessEqual(cert.not_valid_after_utc, datetime.now(timezone.utc)+timedelta(days=90))
        self.assertFalse(cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
        with self.assertRaises(ssl.SSLCertVerificationError):
            peer_certificate(ctx,client,hosts[1])
        with self.assertRaises(ssl.SSLCertVerificationError):
            peer_certificate(ctx,ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),hosts[0])
        other = peer_certificate(credentials[1][0],client,hosts[1])
        self.assertNotEqual(other.serial_number, cert.serial_number)
        reopened, old_root = server_context(Store(self.path), hosts[0])
        self.assertEqual(der,old_root)
        self.assertNotEqual(peer_certificate(reopened,client,hosts[0]).serial_number, cert.serial_number)
        with self.store.db() as db:
            encrypted = db.execute("SELECT protected_key FROM lan_authority").fetchone()[0]
        with self.assertRaises(ValueError):
            serialization.load_der_private_key(encrypted, password=None)

    def test_invalid_address_and_unreadable_signing_key(self):
        for bad in ("example.test","224.1.2.3","0.0.0.0","::"):
            with self.subTest(ip=bad), self.assertRaises(ValueError):
                server_context(self.store,bad)
        with self.store.db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='lan_authority'").fetchone())
        _, der = server_context(self.store,"127.0.0.1")
        with self.store.db(True) as db:
            db.execute("UPDATE lan_authority SET protected_key=?", (b"corrupt",))
        with self.assertRaisesRegex(ValueError, "Windows"):
            server_context(self.store,"127.0.0.1")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT certificate FROM lan_authority").fetchone()[0], der)
