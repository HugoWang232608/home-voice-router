"""局域网控制台的自签服务器证书。只在本机私有目录中保存，不写系统钥匙串。"""
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
import os
from pathlib import Path
import ssl
import stat
import subprocess
from tempfile import TemporaryDirectory
import time


NETWORKS = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
DAY = 86400
RENEW = 14 * DAY


def _private(path, directory=False):
    try:
        meta = path.lstat()
    except FileNotFoundError:
        if directory:
            raise
        return False
    expected = (stat.S_IFDIR | 0o700) if directory else (stat.S_IFREG | 0o600)
    if (meta.st_uid != os.getuid() or meta.st_mode != expected
            or not directory and (meta.st_nlink != 1 or meta.st_size > 16384)):
        raise PermissionError("请核对手机证书目录和文件的类型、所有者与权限。")
    return True


def _openssl(*args):
    try:
        return subprocess.run(["/usr/bin/openssl", *args], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=15, check=True, text=True, env={"LC_ALL": "C"}).stdout
    except subprocess.SubprocessError:
        raise OSError("局域网证书处理失败。") from None


def _check(cert, key, ip):
    """核对算法、地址、用途、剩余期限及密钥匹配，不让叶证书承担 CA 职能。"""
    description = _openssl("x509", "-in", cert, "-noout", "-text", "-dates")
    fields = {line.strip() for line in description.splitlines()}
    required = {"CA:FALSE", "TLS Web Server Authentication", f"IP Address:{ip}",
                "Signature Algorithm: sha256WithRSAEncryption", "Public Key Algorithm: rsaEncryption"}
    # OpenSSL 3 和 macOS 自带的 LibreSSL 使用不同的位长标签。
    size = {"RSA Public-Key: (2048 bit)", "Public-Key: (2048 bit)"}
    start, end = (ssl.cert_time_to_seconds(line.split("=", 1)[1]) for line in
                  description.splitlines() if line.startswith(("notBefore=", "notAfter=")))
    now = time.time()
    if (not required <= fields or not fields & size
            or not start <= now < end - RENEW or end - start > 365 * DAY):
        raise ValueError("局域网证书需要更新。")
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=b"")
    der = ssl.PEM_cert_to_DER_cert(cert.read_text("ascii"))
    return sha256(der).digest().hex(":").upper()


def ensure_certificate(directory: Path, ip: str) -> tuple[Path, Path, str]:
    """复用有效证书。地址变化或证书临近过期时，在临时目录验证新文件后替换。"""
    if not isinstance(ip, str) or not any(IPv4Address(ip) in net for net in NETWORKS):
        raise ValueError("证书只支持私有 IPv4 地址。")
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(directory, directory=True)
    cert, key = directory / "server.crt", directory / "server.key"
    # 两个路径都要核验，避免证书缺失时跳过对密钥链接的检查。
    has_cert, has_key = _private(cert), _private(key)
    if has_cert and has_key:
        try:
            return cert, key, _check(cert, key, ip)
        except (OSError, ValueError):
            # 还可修复意外中断留下的证书和密钥不配对。
            pass
    with TemporaryDirectory(dir=directory) as temp:
        crt, pem = Path(temp) / cert.name, Path(temp) / key.name
        _openssl("req", "-newkey", "rsa:2048", "-x509", "-nodes", "-sha256", "-batch",
                 "-days", "365", "-subj", f"/CN={ip}", "-addext", f"subjectAltName=IP:{ip}",
                 "-addext", "basicConstraints=critical,CA:FALSE",
                 "-addext", "keyUsage=critical,digitalSignature,keyEncipherment",
                 "-addext", "extendedKeyUsage=serverAuth", "-keyout", pem, "-out", crt)
        crt.chmod(0o600)
        pem.chmod(0o600)
        try:
            fingerprint = _check(crt, pem, ip)
        except ValueError:
            raise OSError("新生成的局域网证书未通过校验。") from None
        pem.replace(key)
        crt.replace(cert)
        return cert, key, fingerprint
