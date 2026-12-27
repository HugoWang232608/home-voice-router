"""手机通过独立的局域网 HTTPS 入口配对。授权在本机保存，配对码和页面令牌仅在当前进程有效。"""
import asyncio
import hmac
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys
import time

import uvicorn

from admin_sessions import SESSION_TTL, SessionStore
from admin_tls import NETWORKS, ensure_certificate
from configuration import DATA_DIR, Invalid

try:
    import qrcode
    from qrcode.image.svg import SvgPathImage
except ImportError:
    qrcode = None  # 扫码是可选功能，配对网址始终可手动输入。


def parse_address(value):
    """只接收具体的私网主机地址及其真实前缀。缺省或配置错误时不监听。"""
    if not re.fullmatch(r"[0-9.]+/[0-9]{1,2}", value):
        return None
    try:
        address = IPv4Interface(value)
    except ValueError:
        return None
    net = address.network
    if (net.prefixlen > 30 or address.ip in (net.network_address, net.broadcast_address)
            or not any(net.subnet_of(private) for private in NETWORKS)):
        return None
    return address


ADDRESS = parse_address(os.getenv("HOME_VOICE_ROUTER_LAN_CIDR", ""))
HOST = str(ADDRESS.ip) if ADDRESS else None
PORT = 8772
NETWORK = ADDRESS.network if ADDRESS else None
ORIGIN = f"https://{HOST}:{PORT}" if ADDRESS else ""
DIRECTORY = DATA_DIR / "mobile"
COOKIE = "__Host-xiaoai-phone"
CODE_TTL = 300


def qr_image():
    if not ADDRESS or not qrcode:
        return None
    return qrcode.make(ORIGIN + "/", image_factory=SvgPathImage).to_string()


def permitted(peer):
    if not NETWORK:
        return False
    try:
        ip = IPv4Address(peer)
    except ValueError:
        return False
    return ip in NETWORK and ip not in (NETWORK.network_address, NETWORK.broadcast_address)


def on_home_network():
    """地址或网段变化时停止服务，避免让别的接口接管。"""
    if not ADDRESS:
        return False
    try:
        if sys.platform.startswith("linux"):
            binary = "/usr/sbin/ip" if Path("/usr/sbin/ip").exists() else "/usr/bin/ip"
            command = [binary, "-o", "-4", "address", "show", "up"]
        elif sys.platform == "darwin":
            command = ["/sbin/ifconfig", "-a"]
        else:
            return False
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=3)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return False
    if sys.platform.startswith("linux"):
        return any(line.split()[2:4] == ["inet", str(ADDRESS)] for line in result.stdout.splitlines())
    mask = hex(int(NETWORK.netmask))
    for interface in re.split(r"(?m)^(?=\S)", result.stdout):
        if "status: active" in interface and any(
                line.split()[:4] == ["inet", HOST, "netmask", mask] for line in interface.splitlines()):
            return True
    return False


class Listener(uvicorn.Server):
    def install_signal_handlers(self):
        # Uvicorn 0.29 使用旧版信号注册入口。
        pass

    def capture_signals(self):
        # 主监听器负责进程信号。HTTPS 服务和本机服务共享锁与同一个事件循环。
        return nullcontext()


@dataclass(frozen=True)
class Login:
    csrf: str
    id: str


class Mobile:
    def __init__(self, directory=DIRECTORY):
        self.directory = Path(directory)
        self.marker = self.directory / "enabled"
        self.store = SessionStore(self.directory)
        self._page_key = secrets.token_bytes(32)
        self.fingerprint = ""
        self.server = self.runner = self.app = None
        self.next_check = 0
        self.lifecycle = asyncio.Lock()
        self._drop_code()

    def _marker(self):
        """读写前验证目录、文件和所有者。意外内容留给用户核对。"""
        try:
            folder = self.directory.lstat()
            if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid() or folder.st_mode & 0o077:
                raise Invalid("手机证书目录的权限不正确。")
            meta = self.marker.lstat()
        except FileNotFoundError:
            return None
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_nlink != 1
                or meta.st_mode & 0o077 or meta.st_size >= 96):
            raise Invalid("请核对手机访问开关文件的权限。")
        value = self.marker.read_text("ascii").strip()
        if not re.fullmatch(r"https://[0-9.]+:8772/[0-9]{1,2}", value):
            raise Invalid("手机访问开关文件内容无法识别。")
        return value

    @property
    def enabled(self):
        if not ADDRESS:
            return False
        try:
            return self._marker() == f"{ORIGIN}/{NETWORK.prefixlen}"
        except (OSError, UnicodeError, Invalid):
            return False

    @property
    def online(self):
        return bool(self.runner and not self.runner.done() and self.server.started
                    and not self.server.should_exit and self.enabled)

    def _drop_code(self):
        self.code = None
        self.deadline = self.tries = 0

    def revoke(self):
        self._drop_code()
        self.store.clear()

    def _expire(self):
        if time.monotonic() >= self.deadline:
            self._drop_code()

    def status(self):
        self._expire()
        sessions = self.store.list_active(int(time.time()))
        return dict(configured=bool(ADDRESS), enabled=self.enabled, online=self.online,
                    url=ORIGIN + "/" if ADDRESS else "",
                    fingerprint=self.fingerprint, count=len(sessions), sessions=sessions,
                    qr=bool(qrcode and ADDRESS), code_active=self.code is not None)

    def issue(self):
        if not self.online:
            raise Invalid("手机访问未就绪，请先检查局域网监听状态。")
        self.code = f"{secrets.randbelow(100_000_000):08d}"
        self.tries = 5
        self.deadline = time.monotonic() + CODE_TTL
        return {"code": self.code, "ttl": CODE_TTL}

    def pair(self, value, old=None, user_agent=""):
        self._expire()
        if not self.online or not self.code:
            raise Invalid("配对码已失效，请在后台主机上重新生成。")
        if (not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value)
                or not secrets.compare_digest(value, self.code)):
            self.tries -= 1
            if self.tries <= 0:
                self._drop_code()
                raise Invalid("尝试次数已用完，请在后台主机上重新生成配对码。")
            raise Invalid("配对码不正确，请重新输入。")
        self._drop_code()
        return self.store.add(old, user_agent, int(time.time()))

    def login(self, cookie):
        if not self.online:
            return None
        # 每次按数据库复核授权，包括等待管理锁后的写请求。页面令牌不会写入磁盘。
        sid = self.store.lookup(cookie, int(time.time()))
        if sid:
            return Login(hmac.digest(self._page_key, sid.encode("ascii"), "sha256").hex(), sid)
        return None

    def edit(self, sid, **changes):
        self.store.edit(sid, int(time.time()), **changes)
        return self.status()

    async def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise Invalid("手机访问开关只接受开或关。")
        if enabled and not ADDRESS:
            raise Invalid("请先指定 HOME_VOICE_ROUTER_LAN_CIDR 并重启管理后台。")
        async with self.lifecycle:
            if not enabled:
                if self._marker():
                    self.marker.unlink()
                # 先关闭入口，存储出错也不能继续接受请求。再次开启前还会清空旧授权。
                await self._stop()
                self.revoke()
                return self.status()
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            prior = self._marker()
            if prior != f"{ORIGIN}/{NETWORK.prefixlen}":
                # 上次启用的地址或网段与当前设置不同，必须由本机用户再次主动启用。
                if prior:
                    self.marker.unlink()
                self.revoke()
                fd = os.open(self.marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as out:
                    out.write(f"{ORIGIN}/{NETWORK.prefixlen}\n")
            await self._refresh()
            return self.status()

    async def _stop(self):
        # 重启和网络短暂中断都只结束页面会话，保留已配对浏览器的固定到期时间。
        self._drop_code()
        self._page_key = secrets.token_bytes(32)
        self.fingerprint = ""
        if self.runner:
            self.server.should_exit = True
            with suppress(Exception):
                await self.runner
        self.runner = self.server = None

    async def _refresh(self):
        if not self.enabled or not await asyncio.to_thread(on_home_network):
            if self.runner:
                await self._stop()
            return
        if self.online and time.monotonic() < self.next_check:
            return
        try:
            self.store.prepare()
            cert, key, fingerprint = await asyncio.to_thread(ensure_certificate, self.directory, HOST)
            self.next_check = time.monotonic()+86400
            if self.online and fingerprint == self.fingerprint:
                return
            await self._stop()
            config = uvicorn.Config(self.app, host=HOST, port=PORT, lifespan="off",
                                    ssl_certfile=str(cert), ssl_keyfile=str(key),
                                    access_log=False, proxy_headers=False, ws="none", log_config=None,
                                    server_header=False, limit_concurrency=24, timeout_keep_alive=5,
                                    timeout_graceful_shutdown=4)
            config.load()
            self.server = Listener(config)
            # 预绑定精确的 IPv4 地址。端口被占用时只停用手机入口。
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((HOST, PORT))
                sock.setblocking(False)
                self.runner = asyncio.create_task(self.server.serve(sockets=[sock]))
            except BaseException:
                sock.close()
                raise
            for _ in range(100):
                if self.online:
                    self.fingerprint = fingerprint
                    return
                if self.runner.done():
                    break
                await asyncio.sleep(0.02)
            await self._stop()
        except (OSError, ValueError, RuntimeError) as exc:
            print("MOBILE_DISABLED", type(exc).__name__, flush=True)
            await self._stop()

    async def watch(self):
        try:
            while True:
                async with self.lifecycle:
                    await self._refresh()
                    self._expire()
                await asyncio.sleep(20)
        finally:
            await self._stop()
