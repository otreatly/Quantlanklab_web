"""Windows signing identity and TLS listener credentials for the LAN publisher."""
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
import secrets
import ssl
from tempfile import TemporaryDirectory

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


class _Blob(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(value, *, protect):
    """Wrap/unwrap in the current Windows user's DPAPI scope, without UI."""
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    operation.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    operation.restype = wintypes.BOOL
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    buf = ctypes.create_string_buffer(value)
    source = _Blob(len(value), ctypes.addressof(buf))
    output = _Blob()
    try:
        if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            error = ctypes.get_last_error()
            raise ValueError(f"Windows 无法处理局域网证书私钥（错误 {error}），请使用原 Windows 用户与发布数据库。")
        return ctypes.string_at(output.data, output.length)
    finally:
        ctypes.memset(ctypes.addressof(buf), 0, len(buf))
        if output.data:
            ctypes.memset(output.data, 0, output.length)
            kernel.LocalFree(output.data)


def _builder(subject, issuer, key, issuer_key, start, end, *, ca):
    usage = x509.KeyUsage(digital_signature=not ca, content_commitment=False, key_encipherment=False,
                          data_encipherment=False, key_agreement=False, key_cert_sign=ca,
                          crl_sign=ca, encipher_only=False, decipher_only=False)
    return (x509.CertificateBuilder()
            .subject_name(subject).issuer_name(issuer).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(start).not_valid_after(end)
            .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), critical=True)
            .add_extension(usage, critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False))


def _authority(store, now):
    with store.db(True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS lan_authority
                      (id INTEGER PRIMARY KEY CHECK(id=1), certificate BLOB NOT NULL, protected_key BLOB NOT NULL)""")
        row = db.execute("SELECT certificate,protected_key FROM lan_authority WHERE id=1").fetchone()
        if row:
            cert = x509.load_der_x509_certificate(row["certificate"])
            if now < cert.not_valid_before_utc:
                raise ValueError("局域网根证书尚未生效，请核对发布电脑的日期和时间。")
            if now < cert.not_valid_after_utc:
                raw = _dpapi(row["protected_key"], protect=False)
                key = serialization.load_der_private_key(raw, password=None)
                if not isinstance(key, ec.EllipticCurvePrivateKey) or key.public_key() != cert.public_key():
                    raise ValueError("发布数据库内的局域网签发密钥与根证书不匹配。")
                return key, cert

        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Water Tank Workbench LAN CA")])
        cert = _builder(subject, subject, key, key, now - timedelta(minutes=5), now + timedelta(days=3650),
                        ca=True).sign(key, hashes.SHA256())
        raw = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        db.execute("INSERT OR REPLACE INTO lan_authority VALUES (1,?,?)",
                   (cert.public_bytes(serialization.Encoding.DER), _dpapi(raw, protect=True)))
        return key, cert


def server_context(store, address: str) -> tuple[ssl.SSLContext, bytes]:
    """Return an IP-specific server context and the public DER root for users to trust."""
    ip = ip_address(address)
    if ip.is_unspecified or ip.is_multicast or getattr(ip, "scope_id", None):
        raise ValueError("请选择网卡的具体 IP 地址。")
    now = datetime.now(timezone.utc)
    ca_key, root = _authority(store, now)
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ip.compressed)])
    cert = (_builder(subject, root.subject, key, ca_key, max(root.not_valid_before_utc, now - timedelta(minutes=5)),
                     min(root.not_valid_after_utc, now + timedelta(days=90)), ca=False)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Python's ssl API reads identities from a file. Only an encrypted, short-lived
    # leaf key enters the temporary file; the CA key stays in memory.
    password = secrets.token_urlsafe(36).encode("ascii")
    with TemporaryDirectory(prefix="tank-web-tls-") as directory:
        chain = Path(directory) / "listener.pem"
        chain.write_bytes(cert.public_bytes(serialization.Encoding.PEM) +
                          key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.BestAvailableEncryption(password)))
        context.load_cert_chain(chain, password=password)
    return context, root.public_bytes(serialization.Encoding.DER)
