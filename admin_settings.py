"""本机管理后台的对话参数。只改指定标量，应用失败时尝试恢复。"""
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
from tempfile import NamedTemporaryFile
from threading import Lock

import yaml

from agent import scheduler
from admin_metrics import CTL
from configuration import (DATA_DIR, DEVICES, DIALOGUE, DIALOGUE_DEFAULTS, INTENTS, PERMISSIONS,
                           ROOT, Invalid, UniqueLoader, validate)

FILE = ROOT / "config/dialogue.yaml"
BACKUPS = DATA_DIR / "backups/admin"
KEYS = ("web_search", "web_fast", "local_memory", "web_cache_seconds",
        "web_timeout_seconds", "max_tokens", "history_chars")
LOCK = Lock()
CHANGED = "配置已被其他操作修改，请刷新页面后再试。"


def _read():
    try:
        if FILE.parent.is_symlink():
            raise Invalid("配置目录不能是符号链接。")
        fd = os.open(FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_nlink != 1:
                raise Invalid("配置必须是当前用户拥有的普通文件。")
            data = f.read(131073)
            if len(data) > 131072:
                raise Invalid("对话配置文件过大。")
            return data, stat.S_IMODE(meta.st_mode) & 0o777
    except OSError:
        raise Invalid("无法读取对话配置，请检查文件和权限。") from None


def _parse(data):
    try:
        cfg = yaml.load(data.decode("utf-8"), Loader=UniqueLoader)
        if isinstance(cfg, dict):
            cfg = {**DIALOGUE_DEFAULTS, **cfg}
        if type(cfg) is not dict or cfg.keys() != DIALOGUE.keys():
            raise Invalid("对话配置字段不完整或有额外字段。")
        validate(DEVICES, PERMISSIONS, INTENTS, cfg)
        return cfg
    except (ValueError, TypeError, KeyError, yaml.YAMLError, RecursionError):
        raise Invalid("对话配置校验失败，请检查 dialogue.yaml。") from None


def _summary(data, cfg):
    return {"values": {k: cfg[k] for k in KEYS}, "model": cfg["model"], "can_restart": bool(CTL),
            "revision": hashlib.sha256(data).hexdigest()}


def snapshot():
    data, _ = _read()
    return _summary(data, _parse(data))


def _render(data, cfg, values):
    if type(values) is not dict or set(values) != set(KEYS):
        raise Invalid("请完整提交七个可编辑的对话设置。")
    candidate = {**cfg, **values}
    try:
        validate(DEVICES, PERMISSIONS, INTENTS, candidate)
    except ValueError as exc:
        raise Invalid(str(exc)) from None
    text = data.decode("utf-8")
    original_keys = yaml.load(text, Loader=UniqueLoader).keys()
    newline = "\r\n" if "\r\n" in text else "\n"
    for key in KEYS:
        if values[key] == cfg[key]:
            continue
        if key in DIALOGUE_DEFAULTS and key not in original_keys:
            if not text.endswith("\n"):
                text += newline
            text += key + ": " + str(values[key]).lower() + newline
            continue
        # 只替换顶层简单值，保留原注释、空格和换行。复杂 YAML 写法拒绝自动改写。
        pattern = rf"^({key}[ \t]*:[ \t]+)[A-Za-z0-9]+(?=[ \t]*(?:#.*)?\r?$)"
        text, count = re.subn(pattern, lambda m: m[1] + str(values[key]).lower(), text, flags=re.M)
        if count != 1:
            raise Invalid("该参数的 YAML 格式不适合自动修改。")
    result = text.encode("utf-8")
    if _parse(result) != candidate:
        raise Invalid("更新后的配置与预期不一致，已停止保存。")
    return result


def _guard():
    try:
        tasks = scheduler.read_tasks(scheduler.DATABASE)
        now = scheduler.local_now()
        if any((t.when.at - now).total_seconds() <= 60 for t in tasks):
            raise Invalid("有任务待执行或将在 60 秒内触发，请稍后再试。")
    except Invalid:
        raise
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        raise Invalid("无法核对定时队列，未重启 Router。") from None


def _backup(data):
    try:
        BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
        meta = BACKUPS.lstat()
        if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise Invalid("备份目录必须是当前用户的私有目录。")
        prefix = scheduler.local_now().strftime("dialogue-%Y%m%d-%H%M%S-")
        with NamedTemporaryFile(dir=BACKUPS, prefix=prefix, suffix=".yaml", delete=False) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        raise Invalid("备份对话配置失败，未保存。") from None


def _replace(expected, data, mode):
    tmp = None
    try:
        with NamedTemporaryFile(dir=FILE.parent, prefix=".dialogue-", delete=False) as f:
            tmp = Path(f.name)
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        if _read() != (expected, mode):
            raise Invalid(CHANGED)
        os.replace(tmp, FILE)
    except OSError:
        raise Invalid("写入对话配置失败，请检查文件和权限。") from None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _restart():
    if not CTL:
        raise Invalid("请手动重启 Router，或配置 HOME_VOICE_ROUTER_CTL。")
    try:
        subprocess.run([str(CTL), "restart", "router"], timeout=75, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (subprocess.SubprocessError, OSError):
        raise Invalid("Router 重启失败，请检查服务状态。") from None


def _sync(data):
    if _read()[0] != data:
        raise Invalid(CHANGED)
    cfg = _parse(data)
    DIALOGUE.update(cfg)
    return _summary(data, cfg)


def restart():
    with LOCK:
        data, _ = _read()
        _parse(data)
        _guard()
        _restart()
        return _sync(data)


def apply(values, revision):
    with LOCK:
        original, mode = _read()
        if revision != hashlib.sha256(original).hexdigest():
            raise Invalid(CHANGED)
        cfg = _parse(original)
        updated = _render(original, cfg, values)
        if updated == original:
            return _summary(original, cfg)
        if CTL:
            _guard()
        _backup(original)
        _replace(original, updated, mode)
        if not CTL:
            return _sync(updated)
        try:
            _restart()
        except Invalid:
            try:
                _replace(updated, original, mode)
            except Invalid:
                raise Invalid("重启失败，文件已变化或无法回滚。请核对当前配置与备份。") from None
            try:
                _restart()
                _sync(original)
            except Invalid:
                raise Invalid("原配置已还原，服务恢复未确认，请检查 Router。") from None
            raise Invalid("新设置未生效，已恢复原配置并重启 Router。") from None
        return _sync(updated)
