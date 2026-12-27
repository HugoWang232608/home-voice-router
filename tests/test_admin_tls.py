"""仅使用临时证书和内存中的 TLS 连接，不开放端口。"""
from hashlib import sha256
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from admin_tls import ensure_certificate, _openssl


IP = "192.168.7.21"


def handshake(cert, key, ip):
    c = ssl.create_default_context(cafile=str(cert))
    s = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    s.load_cert_chain(cert, key)
    forward, reply = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = c.wrap_bio(reply, forward, server_hostname=ip)
    server = s.wrap_bio(forward, reply, server_side=True)
    for _ in range(4):
        for side in (client, server):
            try:
                side.do_handshake()
            except ssl.SSLWantReadError:
                pass
    return client.getpeercert(binary_form=True)


class TLS(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "mobile"

    def test_reuse_leaf_and_handshake(self):
        cert, key, fp = ensure_certificate(self.path, IP)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)
        for path in (cert, key):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((cert, key, fp), ensure_certificate(self.path, IP))
        fields = _openssl("x509", "-in", cert, "-noout", "-text")
        for item in ("CA:FALSE", "TLS Web Server Authentication", "IP Address:" + IP,
                     "sha256WithRSAEncryption", "Public-Key: (2048 bit)"):
            self.assertIn(item, fields)
        self.assertNotIn("CA:TRUE", fields)
        der = handshake(cert, key, IP)
        self.assertEqual(fp, sha256(der).digest().hex(":").upper())
        with self.assertRaises(ssl.SSLCertVerificationError):
            handshake(cert, key, "192.168.7.22")

    def test_renewal_and_ip_change(self):
        def short(*args):
            args = list(args)
            if args[0] == "req":
                args[args.index("-days") + 1] = "3"
            return _openssl(*args)
        with patch("admin_tls._openssl", side_effect=short), patch("admin_tls.RENEW", 0):
            old = ensure_certificate(self.path, IP)[2]
        renewed = ensure_certificate(self.path, IP)[2]
        self.assertNotEqual(old, renewed)
        next_ip = "192.168.7.22"
        cert, key, fp = ensure_certificate(self.path, next_ip)
        self.assertNotEqual(fp, renewed)
        self.assertTrue(handshake(cert, key, next_ip))

    def test_reject_unsafe_locations(self):
        for addr in ("127.0.0.1", "0.0.0.0", "203.0.113.1", "fe80::1", IP + ",DNS:x"):
            with self.assertRaises(ValueError):
                ensure_certificate(self.path, addr)
        self.assertFalse(self.path.exists())
        self.path.symlink_to(self.path.parent)
        with self.assertRaises(PermissionError):
            ensure_certificate(self.path, IP)
        self.path.unlink()
        self.path.mkdir()
        self.path.chmod(0o755)
        with self.assertRaises(PermissionError):
            ensure_certificate(self.path, IP)
        self.path.chmod(0o700)
        target = self.path / "demo"
        target.touch(mode=0o600)
        key = self.path / "server.key"
        key.symlink_to(target)
        with self.assertRaises(PermissionError):
            ensure_certificate(self.path, IP)
        key.unlink()
        key.hardlink_to(target)
        with self.assertRaises(PermissionError):
            ensure_certificate(self.path, IP)
        self.assertEqual(target.read_bytes(), b"")
        key.unlink()
        key.touch()
        key.chmod(0o644)
        with self.assertRaises(PermissionError):
            ensure_certificate(self.path, IP)
