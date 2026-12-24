#!/usr/bin/env python3
"""Luoshui Console: a small self-hosted control panel for the OneBot adapter.

Only the Python standard library is used so the panel adds no runtime
dependencies and stays well below 30 MB RSS.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = "/etc/onebot-console/console.json"
ADAPTER_CONFIG_PATH = "/etc/onebot-adapter/adapter.json"
ADAPTER_PACKAGE_PATH = "/opt/onebot-adapter"
LOG = logging.getLogger("console")

PBKDF2_ITERATIONS = 600_000

# Only these leaves can be edited from the panel; everything else stays as-is.
EDITABLE_PATHS = frozenset(
    {
        "upstream.url",
        "upstream.token",
        "upstream.self_id",
        "upstream.reconnect_min",
        "upstream.reconnect_max",
        "upstream.ping_interval",
        "downstream.host",
        "downstream.port",
        "downstream.token",
        "downstream.heartbeat_timeout",
        "buffer.max_events",
        "buffer.max_age_sec",
        "dedupe.window_sec",
        "supervisor.enabled",
        "supervisor.interval",
        "supervisor.rss_limit_mb",
        "supervisor.restart_on_memory",
        "supervisor.restart_on_offline",
        "supervisor.auto_recover",
        "supervisor.auto_recover_after_sec",
        "supervisor.auto_recover_max_per_day",
        "supervisor.periodic_relogin_days",
        "supervisor.periodic_relogin_hour",
        "log.level",
    }
)


def run(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
    """Run a command and capture its output.

    Args:
        cmd: Argument vector to execute.
        timeout: Seconds before the child is killed.

    Returns:
        Tuple of (returncode, stdout, stderr); returncode is -1 on failure.
    """
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, "", str(exc)


def hash_password(password: str) -> str:
    """Derive a PBKDF2-SHA256 hash string for storage."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), PBKDF2_ITERATIONS
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time verification of a password against a stored hash."""
    try:
        algo, iterations, salt, expected = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), salt.encode(), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), expected)
    except (ValueError, TypeError):
        return False


def make_session(secret: str, ttl: int) -> str:
    """Create a signed, expiring session cookie value."""
    payload = json.dumps(
        {"exp": int(time.time()) + ttl, "r": secrets.token_hex(8)},
        separators=(",", ":"),
    ).encode()
    body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{sig}"


def check_session(secret: str, value: str) -> bool:
    """Validate a signed session cookie value."""
    try:
        body, sig = value.rsplit(".", 1)
        expected = hmac.new(
            secret.encode(), body.encode(), hashlib.sha256
        ).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return False
        padded = body + "=" * (-len(body) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded))
        return int(data.get("exp", 0)) > time.time()
    except (ValueError, TypeError, json.JSONDecodeError):
        return False


class Config:
    """Panel configuration loaded from JSON."""

    def __init__(self, path: str) -> None:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        self.title: str = raw.get("title", "OneBot 控制台")
        self.subtitle: str = raw.get("subtitle", "OneBot V11 Adapter")
        self.host: str = raw.get("host", "0.0.0.0")
        self.port: int = int(raw.get("port", 18080))
        self.password_hash: str = raw.get("password_hash", "")
        self.secret: str = raw.get("session_secret", "") or secrets.token_hex(32)
        self.ttl: int = int(raw.get("session_ttl", 7 * 86400))
        self.status_file: str = raw.get("status_file", "/run/onebot-adapter/status.json")
        self.adapter_unit: str = raw.get("adapter_unit", "onebot-adapter")
        self.container: str = raw.get("container", "napcat")
        self.napcat_webui: dict[str, Any] = raw.get("napcat_webui", {}) or {}
        self.max_attempts: int = int(raw.get("max_attempts", 8))
        self.lock_seconds: int = int(raw.get("lock_seconds", 600))
        # Only honour X-Forwarded-For behind an explicitly trusted reverse proxy.
        self.trust_forwarded_for: bool = bool(raw.get("trust_forwarded_for", False))
        self.account_config_template: str = raw.get(
            "account_config_template",
            "/home/server/napcat/config/napcat_{uin}.json",
        )


class AttemptLimiter:
    """Per-IP failed-login limiter with a bounded table.

    The table is keyed by client IP, but it still needs a hard capacity cap and
    periodic pruning so that a spoofed-source flood cannot grow memory without
    bound (the process runs with a small systemd MemoryMax).
    """

    def __init__(self, max_attempts: int, lock_seconds: int, max_entries: int = 4096) -> None:
        """Create a limiter.

        Args:
            max_attempts: Failures allowed per IP within the lock window.
            lock_seconds: Length of the sliding failure window.
            max_entries: Hard cap on tracked IPs.
        """
        self.max_attempts = max_attempts
        self.lock_seconds = lock_seconds
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def _prune(self, now: float) -> None:
        """Drop expired IPs and enforce the capacity cap (lock held by caller)."""
        stale = [
            ip
            for ip, hits in self._failures.items()
            if not hits or now - hits[-1] > self.lock_seconds
        ]
        for ip in stale:
            self._failures.pop(ip, None)
        while len(self._failures) > self.max_entries:
            self._failures.pop(next(iter(self._failures)), None)

    def blocked(self, ip: str) -> bool:
        """Return True while the IP is still locked out."""
        now = time.time()
        with self._lock:
            self._prune(now)
            hits = [t for t in self._failures.get(ip, []) if now - t < self.lock_seconds]
            if hits:
                self._failures[ip] = hits
            return len(hits) >= self.max_attempts

    def fail(self, ip: str) -> None:
        """Record one failed attempt."""
        now = time.time()
        with self._lock:
            self._prune(now)
            self._failures.setdefault(ip, []).append(now)

    def reset(self, ip: str) -> None:
        """Clear failures after a successful login."""
        with self._lock:
            self._failures.pop(ip, None)


_STATUS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_STATUS_TTL = 4.0


def collect_status(cfg: Config, ttl: float = _STATUS_TTL) -> dict[str, Any]:
    """Gather adapter, service, container and memory state.

    Results are cached briefly: the page polls every 5 s and every call would
    otherwise spawn systemctl + docker subprocesses (expensive on 2 vCPU).

    Args:
        cfg: Panel configuration.
        ttl: Seconds a cached snapshot stays valid.

    Returns:
        Status payload.
    """
    now = time.time()
    if _STATUS_CACHE["data"] is not None and now - _STATUS_CACHE["ts"] < ttl:
        return _STATUS_CACHE["data"]
    payload: dict[str, Any] = {"ts": time.time()}
    try:
        payload["adapter"] = json.loads(
            Path(cfg.status_file).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError) as exc:
        payload["adapter"] = {"error": f"状态文件不可用: {exc}"}

    _, active, _ = run(["systemctl", "is-active", cfg.adapter_unit])
    service: dict[str, str] = {"active": active or "unknown"}
    _, shown, _ = run(
        [
            "systemctl",
            "show",
            cfg.adapter_unit,
            "-p",
            "MemoryCurrent",
            "-p",
            "NRestarts",
            "--no-pager",
        ]
    )
    for line in shown.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            service[key] = value
    payload["service"] = service

    _, status_text, _ = run(
        ["docker", "ps", "--filter", f"name={cfg.container}", "--format", "{{.Status}}"]
    )
    _, stats_text, _ = run(
        [
            "docker",
            "stats",
            "--no-stream",
            "--format",
            "{{.MemUsage}}|{{.CPUPerc}}",
            cfg.container,
        ],
        timeout=20,
    )
    payload["container"] = {"status": status_text, "stats": stats_text}

    meminfo: dict[str, str] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, value = line.split(":", 1)
            meminfo[key] = value.strip()
    except OSError:
        pass
    payload["meminfo"] = meminfo
    _STATUS_CACHE["ts"] = time.time()
    _STATUS_CACHE["data"] = payload
    return payload


def collect_logs(cfg: Config, lines: int) -> list[str]:
    """Return the most recent adapter log lines."""
    _, out, err = run(
        [
            "journalctl",
            "-u",
            cfg.adapter_unit,
            "-n",
            str(max(10, min(lines, 400))),
            "--no-pager",
            "-o",
            "cat",
        ],
        timeout=12,
    )
    if out:
        return out.splitlines()
    return [err] if err else []


def collect_messages(cfg: Config, limit: int) -> list[dict[str, Any]]:
    """Return the most recent QQ messages recorded by the adapter.

    Args:
        cfg: Panel configuration.
        limit: Maximum number of messages to return.

    Returns:
        List of compact message records, newest last.
    """
    try:
        data = json.loads(Path(cfg.status_file).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    messages = data.get("recent_messages") or []
    if not isinstance(messages, list):
        return []
    return messages[-max(1, min(limit, 120)):]


def _mask_secrets(data: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy with token leaves replaced by a placeholder."""
    masked = json.loads(json.dumps(data))
    for section in ("upstream", "downstream"):
        block = masked.get(section)
        if isinstance(block, dict) and block.get("token"):
            block["token"] = "***"
    return masked


def collect_adapter_config() -> dict[str, Any]:
    """Return the adapter config for display, with tokens masked."""
    try:
        data = json.loads(Path(ADAPTER_CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"error": f"无法读取适配器配置: {exc}"}
    if not isinstance(data, dict):
        return {"error": "适配器配置格式异常"}
    return _mask_secrets(data)


def _validate_adapter(data: dict[str, Any]) -> list[str]:
    """Validate a candidate adapter config with the adapter's own schema."""
    try:
        if ADAPTER_PACKAGE_PATH not in sys.path:
            sys.path.insert(0, ADAPTER_PACKAGE_PATH)
        from onebot_adapter.config import AdapterConfig  # noqa: PLC0415
    except ImportError:
        return []
    try:
        return AdapterConfig.from_dict(data).validate()
    except (ValueError, TypeError) as exc:
        return [str(exc)]


def _set_path(data: dict[str, Any], dotted: str, value: Any) -> None:
    """Assign ``value`` at a dotted path, creating intermediate objects."""
    parts = dotted.split(".")
    cursor = data
    for part in parts[:-1]:
        node = cursor.get(part)
        if not isinstance(node, dict):
            node = {}
            cursor[part] = node
        cursor = node
    cursor[parts[-1]] = value


def update_adapter_config(patch: dict[str, Any]) -> tuple[bool, str]:
    """Merge whitelisted leaves into adapter.json with validation and backup.

    Args:
        patch: Nested mapping of section -> key -> value from the panel form.

    Returns:
        (ok, message).
    """
    try:
        data = json.loads(Path(ADAPTER_CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"无法读取适配器配置: {exc}"
    if not isinstance(data, dict):
        return False, "适配器配置格式异常"

    for section, values in patch.items():
        if not isinstance(values, dict):
            continue
        for key, value in values.items():
            dotted = f"{section}.{key}"
            if dotted not in EDITABLE_PATHS:
                continue
            if value in (None, ""):
                continue
            if dotted.endswith(".token") and value == "***":
                continue
            _set_path(data, dotted, value)

    problems = _validate_adapter(data)
    if problems:
        return False, "配置校验失败: " + "; ".join(problems)

    try:
        shutil.copy2(ADAPTER_CONFIG_PATH, ADAPTER_CONFIG_PATH + ".bak")
        tmp = Path(ADAPTER_CONFIG_PATH + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, ADAPTER_CONFIG_PATH)
    except OSError as exc:
        return False, f"写入配置失败: {exc}"
    LOG.info("adapter config updated from panel")
    return True, "已保存（重启网关后生效）"


def restart_adapter_with_health(cfg: Config) -> tuple[bool, str]:
    """Restart the gateway, wait for health, roll back if it does not come up.

    Args:
        cfg: Panel configuration (provides status_file).

    Returns:
        (ok, message).
    """
    backup = Path(ADAPTER_CONFIG_PATH + ".bak")
    run(["systemctl", "restart", "onebot-adapter"], timeout=40)
    healthy = False
    deadline = time.time() + 25
    while time.time() < deadline:
        time.sleep(1.5)
        _, active, _ = run(["systemctl", "is-active", "onebot-adapter"])
        if active != "active":
            continue
        try:
            snapshot = json.loads(Path(cfg.status_file).read_text(encoding="utf-8"))
            # A process that stays up but cannot reach AstrBot is a failed
            # configuration (e.g. wrong token), so require the upstream link.
            if snapshot.get("upstream", {}).get("connected"):
                healthy = True
                break
        except (OSError, json.JSONDecodeError, ValueError):
            continue
    if healthy:
        return True, "网关已按新配置重启"
    if backup.exists():
        try:
            shutil.copy2(backup, ADAPTER_CONFIG_PATH)
        except OSError:
            pass
        run(["systemctl", "restart", "onebot-adapter"], timeout=40)
        return False, "新配置启动失败，已回滚到上一版并重启"
    return False, "新配置启动失败"


_SECURITY_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_SECURITY_TTL = 30.0


def collect_security(cfg: Config) -> dict[str, Any]:
    """Probe anti-detection state: bypass flags, container traces, headed mode.

    Args:
        cfg: Panel configuration.

    Returns:
        Cached dict with a ``checks`` list of {name, ok, detail}.
    """
    now = time.time()
    if _SECURITY_CACHE["data"] is not None and now - _SECURITY_CACHE["ts"] < _SECURITY_TTL:
        return _SECURITY_CACHE["data"]

    checks: list[dict[str, Any]] = []
    webui = cfg.napcat_webui
    account_config = webui.get("account_config", "")
    if not account_config:
        uin = webui.get("uin", "")
        if not uin:
            try:
                uin = json.loads(
                    Path(webui.get("config_path", "")).read_text(encoding="utf-8")
                ).get("autoLoginAccount", "")
            except (OSError, json.JSONDecodeError):
                uin = ""
        if uin:
            account_config = cfg.account_config_template.format(uin=uin)

    bypass: dict[str, Any] = {}
    try:
        bypass = json.loads(Path(account_config).read_text(encoding="utf-8")).get(
            "bypass"
        ) or {}
    except (OSError, json.JSONDecodeError):
        pass
    expected = ("hook", "window", "module", "process", "container", "js")
    missing = [key for key in expected if not bypass.get(key)]
    checks.append(
        {
            "name": "NapCat bypass（六项）",
            "ok": not missing,
            "detail": (
                "配置层已开启（运行时 hook 状态需另行验证）"
                if not missing
                else "未开启: " + ", ".join(missing)
            ),
        }
    )

    def in_container(shell: str, timeout: float = 6.0) -> str:
        _, out, _ = run(["docker", "exec", cfg.container, "sh", "-lc", shell], timeout=timeout)
        return out.strip()

    dockerenv = in_container(
        "if [ -e /.dockerenv ] || [ -e /.containerenv ] || [ -e /run/.containerenv ] "
        "|| grep -q '/docker/' /proc/self/mountinfo 2>/dev/null; then echo present; "
        "else echo absent; fi"
    )
    checks.append(
        {
            "name": "容器痕迹 /.dockerenv",
            "ok": dockerenv == "absent",
            "detail": dockerenv or "unknown",
        }
    )

    hostname = in_container("hostname")
    lowered = hostname.lower()
    container_like = (
        "docker" in lowered
        or "container" in lowered
        or "lxc" in lowered
        or (len(hostname) >= 12 and all(ch in "0123456789abcdef" for ch in lowered))
    )
    checks.append(
        {
            "name": "主机名伪装",
            "ok": not container_like,
            "detail": (hostname or "unknown") + ("（容器特征）" if container_like else "（无容器特征）"),
        }
    )

    cmdline = in_container("tr '\\0' ' ' < /proc/1/cmdline")
    checks.append(
        {
            "name": "/proc/1/cmdline",
            "ok": ("systemd" in cmdline) or ("init" in cmdline),
            "detail": cmdline[:80] or "unknown",
        }
    )

    xvfb = in_container("ps -eo args | grep -c '[X]vfb'")
    renderer = in_container("ps -eo args | grep -c '[q]q --type=renderer' || true")
    checks.append(
        {
            "name": "有头显示（Xvfb）",
            "ok": xvfb not in ("", "0"),
            "detail": (
                f"Xvfb {xvfb or 0} 个 / QQ renderer {renderer or 0} 个"
                "（登录后窗口关闭时 renderer 为 0 属正常）"
            ),
        }
    )

    qq_line = in_container("ps -eo args | grep '[/]opt/QQ/qq --no-sandbox' | head -1")
    checks.append(
        {
            "name": "QQ 完整客户端",
            "ok": bool(qq_line),
            "detail": qq_line[:110] or "未运行",
        }
    )
    checks.append(
        {
            "name": "快速登录参数",
            "ok": " -q " in qq_line,
            "detail": "已启用 -q（重启免扫码）" if " -q " in qq_line else "未启用（重启需扫码）",
        }
    )

    _, mode, _ = run(
        ["docker", "inspect", cfg.container, "--format", "{{.HostConfig.NetworkMode}}"]
    )
    mode_value = mode.strip()
    checks.append(
        {
            "name": "容器网络模式",
            # Fail closed: an empty value means docker inspect failed, which is
            # not evidence that the container uses host networking.
            "ok": mode_value == "host",
            "detail": mode_value or "unknown（docker inspect 失败）",
        }
    )

    data = {
        "ts": now,
        "checks": checks,
        "ok_count": sum(1 for c in checks if c["ok"]),
        "total": len(checks),
    }
    _SECURITY_CACHE["ts"] = now
    _SECURITY_CACHE["data"] = data
    return data


def napcat_credential(cfg: Config) -> tuple[str, str] | None:
    """Log into NapCat's own WebUI and return (base_url, credential)."""
    webui = cfg.napcat_webui
    token = webui.get("token", "")
    config_path = webui.get("config_path", "")
    if not token and config_path:
        try:
            token = json.loads(Path(config_path).read_text(encoding="utf-8")).get(
                "token", ""
            )
        except (OSError, json.JSONDecodeError):
            return None
    if not token:
        return None
    base = webui.get("base", "http://127.0.0.1:6099").rstrip("/")
    digest = hashlib.sha256((token + ".napcat").encode()).hexdigest()
    req = urllib.request.Request(
        base + "/api/auth/login",
        data=json.dumps({"hash": digest}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        credential = data.get("data", {}).get("Credential")
        if credential:
            return base, credential
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None
    return None


def fetch_qrcode(cfg: Config) -> dict[str, Any]:
    """Ask NapCat for the current login QR code."""
    auth = napcat_credential(cfg)
    if auth is None:
        return {"ok": False, "message": "无法连接 NapCat WebUI 或读取 token"}
    base, credential = auth

    def post(path: str) -> dict[str, Any]:
        req = urllib.request.Request(
            base + path,
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + credential,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    try:
        info = post("/api/QQLogin/GetQQLoginInfo")
        data = info.get("data") or {}
        if data.get("online"):
            return {
                "ok": True,
                "online": True,
                "uin": data.get("uin"),
                "nick": data.get("nick"),
            }
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        pass

    try:
        result = post("/api/QQLogin/GetQQLoginQrcode")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "message": f"获取二维码失败: {exc}"}
    if result.get("code") != 0:
        return {"ok": False, "message": str(result.get("message", "未知错误"))}
    data = result.get("data") or {}
    image = data.get("qrcode") or data.get("base64") or data.get("image")
    if isinstance(image, str) and image.startswith("data:image"):
        image = image.split(",", 1)[1]
    if not image:
        return {"ok": False, "message": "二维码数据为空"}
    if isinstance(image, str) and image.startswith(("http://", "https://")):
        # NapCat >= 4.18 returns the QR *link*; render it locally so the browser
        # gets an actual image.
        png = _render_qr_png(image)
        if png is None:
            return {
                "ok": False,
                "message": "二维码是链接但服务器缺少 qrcode/pillow 库",
                "url": image,
            }
        return {"ok": True, "online": False, "image": base64.b64encode(png).decode()}
    return {"ok": True, "online": False, "image": image}


def _render_qr_png(text: str) -> bytes | None:
    """Render a QR code PNG from a URL.

    Args:
        text: Content to encode.

    Returns:
        PNG bytes, or None when the optional dependencies are missing.
    """
    try:
        import io  # noqa: PLC0415

        import qrcode  # noqa: PLC0415
    except ImportError:
        return None
    try:
        image = qrcode.make(text)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception:  # noqa: BLE001 - rendering failure must not crash the API
        return None


class Handler(BaseHTTPRequestHandler):
    """HTTP request handler for the panel."""

    server_version = "LuoshuiConsole/1.0"
    timeout = 15  # drop idle/slow clients instead of pinning a worker thread
    cfg: Config
    limiter: AttemptLimiter

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.debug("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------------ helpers

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "default-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'"
            ),
        }
        headers.update(extra or {})
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict[str, Any], extra: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _cookie(self, name: str) -> str:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            if "=" in part:
                key, value = part.split("=", 1)
                if key.strip() == name:
                    return value.strip()
        return ""

    def _authed(self) -> bool:
        return check_session(self.cfg.secret, self._cookie("luoshui_session"))

    def _client_ip(self) -> str:
        # A direct-to-internet listener must not trust a client-supplied header,
        # otherwise the per-IP rate limit is trivially bypassed.
        if self.cfg.trust_forwarded_for:
            forwarded = self.headers.get("X-Forwarded-For", "")
            if forwarded:
                return forwarded.split(",")[0].strip()
        return self.client_address[0]

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return {}

    # -------------------------------------------------------------------- routes

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            return self._serve_file(ROOT / "static" / "index.html", "text/html; charset=utf-8")
        if path.startswith("/static/"):
            name = unquote(path[len("/static/"):])
            if (
                not name
                or "/" in name
                or "\\" in name
                or ":" in name
                or "\x00" in name
                or ".." in name
            ):
                return self._json(404, {"ok": False})
            base = (ROOT / "static").resolve()
            target = (base / name).resolve()
            if not target.is_relative_to(base):
                return self._json(404, {"ok": False})
            return self._serve_file(
                target,
                mimetypes.guess_type(name)[0] or "application/octet-stream",
                cache=True,
            )

        if path == "/api/session":
            return self._json(200, {"ok": True, "authed": self._authed(), "title": self.cfg.title})
        if path == "/api/status":
            if not self._authed():
                return self._json(401, {"ok": False, "message": "未登录"})
            return self._json(200, {"ok": True, "data": collect_status(self.cfg)})
        if path == "/api/logs":
            if not self._authed():
                return self._json(401, {"ok": False, "message": "未登录"})
            query = parse_qs(parsed.query)
            try:
                lines = int(query.get("lines", ["120"])[0])
            except (TypeError, ValueError):
                return self._json(400, {"ok": False, "message": "lines 必须为整数"})
            return self._json(200, {"ok": True, "lines": collect_logs(self.cfg, lines)})
        if path == "/api/messages":
            if not self._authed():
                return self._json(401, {"ok": False, "message": "未登录"})
            query = parse_qs(parsed.query)
            try:
                limit = int(query.get("limit", ["60"])[0])
            except (TypeError, ValueError):
                return self._json(400, {"ok": False, "message": "limit 必须为整数"})
            return self._json(200, {"ok": True, "messages": collect_messages(self.cfg, limit)})
        if path == "/api/security":
            if not self._authed():
                return self._json(401, {"ok": False, "message": "未登录"})
            return self._json(200, {"ok": True, "data": collect_security(self.cfg)})
        if path == "/api/config":
            if not self._authed():
                return self._json(401, {"ok": False, "message": "未登录"})
            return self._json(200, {"ok": True, "config": collect_adapter_config()})
        return self._json(404, {"ok": False, "message": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        path = urlparse(self.path).path

        if path == "/api/login":
            ip = self._client_ip()
            if self.limiter.blocked(ip):
                return self._json(429, {"ok": False, "message": "尝试次数过多，请稍后再试"})
            body = self._read_json()
            password = str(body.get("password", ""))
            if not verify_password(password, self.cfg.password_hash):
                self.limiter.fail(ip)
                return self._json(401, {"ok": False, "message": "密码错误"})
            self.limiter.reset(ip)
            cookie = make_session(self.cfg.secret, self.cfg.ttl)
            return self._json(
                200,
                {"ok": True},
                {"Set-Cookie": f"luoshui_session={cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age={self.cfg.ttl}"},
            )

        if path == "/api/logout":
            return self._json(200, {"ok": True}, {"Set-Cookie": "luoshui_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})

        if not self._authed():
            return self._json(401, {"ok": False, "message": "未登录"})

        if path == "/api/restart":
            code, out, err = run(["systemctl", "restart", self.cfg.adapter_unit], timeout=30)
            ok = code == 0
            return self._json(200, {"ok": ok, "message": out if ok else (err or "重启失败")})

        if path == "/api/qrcode":
            return self._json(200, fetch_qrcode(self.cfg))

        if path == "/api/config":
            ok, message = update_adapter_config(self._read_json())
            return self._json(200 if ok else 400, {"ok": ok, "message": message})

        if path == "/api/config/apply":
            ok, message = update_adapter_config(self._read_json())
            if not ok:
                return self._json(400, {"ok": False, "message": message})
            ok, message = restart_adapter_with_health(self.cfg)
            return self._json(200 if ok else 500, {"ok": ok, "message": message})

        return self._json(404, {"ok": False, "message": "not found"})

    def _serve_file(self, target: Path, content_type: str, cache: bool = False) -> None:
        try:
            body = target.read_bytes()
        except OSError:
            return self._json(404, {"ok": False, "message": "not found"})
        extra = {"Cache-Control": "public, max-age=604800"} if cache else None
        self._send(200, body, content_type, extra)


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Threading server with a bounded worker count and a larger accept backlog."""

    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address: tuple[str, int], handler_class: type, max_workers: int = 32) -> None:
        """Create the server.

        Args:
            server_address: (host, port) to bind.
            handler_class: Request handler class.
            max_workers: Hard cap on concurrently handled connections.
        """
        super().__init__(server_address, handler_class)
        self._slots = threading.BoundedSemaphore(max_workers)

    def process_request(self, request: Any, client_address: Any) -> None:
        """Start a worker only while capacity remains, else drop the connection."""
        if not self._slots.acquire(timeout=1.0):
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def shutdown_request(self, request: Any) -> None:
        """Close the socket and return the worker slot."""
        try:
            super().shutdown_request(request)
        finally:
            try:
                self._slots.release()
            except ValueError:
                pass


def make_config_file(path: str, password: str, title: str) -> None:
    """Create a new panel config with a hashed password."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "title": title,
        "subtitle": "Aurorae · OneBot V11",
        "host": "0.0.0.0",
        "port": 18080,
        "password_hash": hash_password(password),
        "session_secret": secrets.token_hex(32),
        "session_ttl": 604800,
        "status_file": "/run/onebot-adapter/status.json",
        "adapter_unit": "onebot-adapter",
        "container": "napcat",
        "napcat_webui": {
            "base": "http://127.0.0.1:6099",
            "config_path": "/home/server/napcat/config/webui.json",
            "uin": "10001",
        },
        "max_attempts": 8,
        "lock_seconds": 600,
        "trust_forwarded_for": False,
        "account_config_template": "/home/server/napcat/config/napcat_{uin}.json",
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    target.chmod(0o600)


def main() -> None:
    """Entry point."""
    import argparse

    parser = argparse.ArgumentParser(prog="luoshui-console")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--init", metavar="PASSWORD", help="create config with this password and exit")
    parser.add_argument("--set-password", metavar="PASSWORD", help="update the panel password and exit")
    parser.add_argument("--title", default="Desiderium")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if args.init:
        make_config_file(args.config, args.init, args.title)
        print(f"配置已写入 {args.config}")
        return

    if args.set_password:
        target = Path(args.config)
        data = json.loads(target.read_text(encoding="utf-8"))
        data["password_hash"] = hash_password(args.set_password)
        # Rotate the signing secret so every existing session cookie dies with
        # the old password (otherwise a leaked cookie survives a password reset).
        data["session_secret"] = secrets.token_hex(32)
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"密码已更新（旧会话已全部失效）: {args.config}")
        return

    cfg = Config(args.config)
    if not cfg.password_hash:
        raise SystemExit("配置缺少 password_hash，先用 --init <密码> 初始化")

    Handler.cfg = cfg
    Handler.limiter = AttemptLimiter(cfg.max_attempts, cfg.lock_seconds)
    httpd = BoundedThreadingHTTPServer((cfg.host, cfg.port), Handler)
    LOG.info("control panel listening on http://%s:%d (title=%s)", cfg.host, cfg.port, cfg.title)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
