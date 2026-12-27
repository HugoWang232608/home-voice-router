"""Mac 登录时启动小爱本机管理后台。只管理自己的用户级 LaunchAgent。"""
import argparse
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import time


HOME = Path.home()
PYTHON = Path(sys.executable).absolute()  # 保留虚拟环境中的 Python 符号链接。
SCRIPT = Path(__file__).resolve().with_name("admin.py")
LABEL = "local.home-voice-router.admin"
PLIST = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"
DOMAIN = f"gui/{os.getuid()}"
TARGET = f"{DOMAIN}/{LABEL}"
ADDRESS = "127.0.0.1:8771"
ENV_KEYS = ("HA_CONFIG_PATH", "HOME_VOICE_ROUTER_BIND", "HOME_VOICE_ROUTER_LAN_CIDR",
            "HOME_VOICE_ROUTER_LOG_DIR", "HOME_VOICE_ROUTER_CTL")


class Problem(Exception):
    pass


def definition(env=None):
    # 只持久化部署参数，禁止复制终端环境中的密钥。
    source = os.environ if env is None else env
    variables = {"HOME": str(HOME), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    variables.update({key: source[key] for key in ENV_KEYS if source.get(key)})
    return dict(Label=LABEL, ProgramArguments=[str(PYTHON), "-B", "-u", str(SCRIPT)],
                RunAtLoad=True, KeepAlive=True, ThrottleInterval=20, ExitTimeOut=10,
                EnvironmentVariables=variables)


def run(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=15)


def registered():
    """区分未加载、等待启动和运行中，同时核对 launchd 实际加载的任务。"""
    result = run("/bin/launchctl", "print", TARGET)
    if result.returncode:
        if result.returncode == 113 or "Could not find service" in result.stderr:
            return None
        raise Problem("无法检查用户服务，请从已登录的 Mac 桌面终端执行。")
    path = re.search(r"^\s*path = (.+)$", result.stdout, re.M)
    args = re.search(r"^\s*arguments = \{\n(.*?)^\s*\}", result.stdout, re.M | re.S)
    if (not path or path[1] != str(PLIST) or not args or
            [s.strip() for s in args[1].splitlines()] != definition()["ProgramArguments"]):
        raise Problem("已存在其他同名服务，未操作。")
    pid = re.search(r"^\s*pid = ([0-9]+)$", result.stdout, re.M)
    return pid[1] if pid else ""


def listening(pid):
    result = run("/usr/sbin/lsof", "-nP", "-iTCP:8771", "-sTCP:LISTEN", "-Fpn")
    if result.returncode not in (0, 1) or result.stderr.strip():
        raise Problem("无法核实 8771 端口。")
    if not result.stdout.strip() and result.returncode == 1:
        return False
    if (not pid or re.findall(r"^p(.+)$", result.stdout, re.M) != [pid]
            or re.findall(r"^n(.+)$", result.stdout, re.M) != [ADDRESS]):
        raise Problem("8771 端口被占用，或监听地址不符合本机访问要求。")
    return True


def control(action):
    args = {"bootstrap": [DOMAIN, str(PLIST)], "kickstart": ["-k", TARGET], "bootout": [TARGET]}
    if run("/bin/launchctl", action, *args[action]).returncode:
        raise Problem(f"管理后台 {action} 失败。")


def verify():
    if PLIST.parent.is_symlink():
        raise Problem("LaunchAgents 目录为链接，未操作。")
    try:
        info = PLIST.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_mode & 0o022 or info.st_size > 32768):
        raise Problem("已有管理后台 plist 与预期不符，未覆盖或删除。")
    raw = PLIST.read_bytes()
    try:
        env = plistlib.loads(raw)["EnvironmentVariables"]
        if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
            raise ValueError
        if raw != plistlib.dumps(definition(env)):
            raise ValueError
    except (ValueError, TypeError, KeyError, plistlib.InvalidFileException):
        raise Problem("已有管理后台 plist 与预期不符，未覆盖或删除。") from None
    return True


def manage(action):
    exists = verify()
    pid = registered()
    if pid is not None and not exists:
        raise Problem("同名服务缺少受管的 plist，未操作。")
    if action == "uninstall":
        if pid is not None:
            control("bootout")
        if exists and verify():
            PLIST.unlink()
        print("管理后台已卸载，保留项目和数据。")
        return 0
    ready = listening(pid)
    if action == "status" or (action == "install" and ready):
        if ready:
            print(f"管理后台 http://{ADDRESS}  已监听，PID {pid}")
            return 0
        print("管理后台未加载。" if pid is None else "管理后台正在等待启动或重试。")
        return 1
    if not exists and action != "install":
        raise Problem("请先执行 install。")
    if not os.access(PYTHON, os.X_OK) or not SCRIPT.is_file():
        raise Problem("请检查虚拟环境、项目目录和 admin.py。")
    created = started = False
    try:
        if not exists:
            PLIST.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with PLIST.open("xb") as file:
                created = True
                os.fchmod(file.fileno(), 0o600)
                file.write(plistlib.dumps(definition()))
        if pid is None:
            control("bootstrap")
            started = True
        elif action == "restart":
            control("kickstart")
        deadline = time.monotonic() + 25
        while True:
            current = registered()
            if current and (action != "restart" or current != pid) and listening(current):
                print(f"管理后台 http://{ADDRESS}  已监听，PID {current}")
                return 0
            if time.monotonic() >= deadline:
                raise Problem("管理后台未能按时启动，请检查项目目录和虚拟环境。")
            time.sleep(0.4)
    except BaseException:
        if started and registered() is not None:
            control("bootout")
        if created and verify():
            PLIST.unlink()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "status", "restart", "uninstall"))
    args = parser.parse_args()
    if sys.platform != "darwin" or os.getuid() == 0:
        parser.error("请以当前 Mac 桌面登录用户运行，无需 sudo。")
    os.umask(0o077)
    return manage(args.action)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Problem, OSError, subprocess.TimeoutExpired) as exc:
        sys.exit(str(exc))
