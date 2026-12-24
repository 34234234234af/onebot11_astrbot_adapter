"""Configuration schema and loader for the OneBot V11 adapter gateway."""

from __future__ import annotations

import dataclasses
import json
import typing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class UpstreamConfig:
    """AstrBot side: the gateway connects to AstrBot's aiocqhttp WS server."""

    url: str = "ws://127.0.0.1:6199/ws"
    token: str = ""
    # Self QQ id advertised to AstrBot via the X-Self-ID header.
    self_id: str = ""
    reconnect_min: float = 1.0
    reconnect_max: float = 60.0
    reconnect_factor: float = 1.8
    ping_interval: float = 20.0
    ping_timeout: float = 20.0
    open_timeout: float = 10.0
    max_message_bytes: int = 8 * 1024 * 1024
    queue_size: int = 2000


@dataclass
class DownstreamConfig:
    """Protocol backend side: NapCat connects to this gateway as a WS client."""

    host: str = "127.0.0.1"
    port: int = 6700
    path: str = "/ws"
    token: str = ""
    heartbeat_timeout: float = 150.0
    max_message_bytes: int = 8 * 1024 * 1024


@dataclass
class BufferConfig:
    """Events kept while AstrBot is unreachable."""

    max_events: int = 256
    max_age_sec: float = 60.0


@dataclass
class DedupeConfig:
    """Short-window de-duplication for events replayed after a reconnect."""

    window_sec: float = 8.0
    max_entries: int = 4096


@dataclass
class SupervisorConfig:
    """Health checks and guarded restarts of the protocol backend."""

    enabled: bool = True
    interval: float = 30.0
    container: str = ""
    rss_limit_mb: int = 900
    rss_strikes: int = 3
    offline_restart_sec: float = 300.0
    restart_cooldown_sec: float = 900.0
    max_restarts_per_hour: int = 3
    probe_timeout: float = 8.0
    restart_enabled: bool = True
    # Restarting the protocol backend may force a manual QQ re-login, so both
    # heuristics are opt-in and disabled by default.
    restart_on_memory: bool = False
    restart_on_offline: bool = False
    maintenance_file: str = "/run/onebot-adapter/maintenance"
    # When QQ drops to login_lost, restart the backend once so `-q` quick login
    # can recover before the server-side session expires.
    auto_recover: bool = True
    auto_recover_after_sec: float = 300.0
    auto_recover_cooldown_sec: float = 3600.0
    auto_recover_max_per_day: int = 2
    # Optional preventive re-login: restart every N days at a quiet hour.
    periodic_relogin_days: float = 0.0
    periodic_relogin_hour: int = 4
    state_file: str = "/var/lib/onebot-adapter/state.json"


@dataclass
class LogConfig:
    level: str = "INFO"
    file: str = ""
    max_bytes: int = 5 * 1024 * 1024
    backups: int = 3
    console: bool = True


@dataclass
class AdapterConfig:
    upstream: UpstreamConfig = field(default_factory=UpstreamConfig)
    downstream: DownstreamConfig = field(default_factory=DownstreamConfig)
    buffer: BufferConfig = field(default_factory=BufferConfig)
    dedupe: DedupeConfig = field(default_factory=DedupeConfig)
    supervisor: SupervisorConfig = field(default_factory=SupervisorConfig)
    log: LogConfig = field(default_factory=LogConfig)
    status_file: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AdapterConfig:
        """Build a config tree, rejecting unknown keys.

        Args:
            data: Parsed JSON object.

        Returns:
            A fully populated config.

        Raises:
            ValueError: If the object has an unknown key or a wrong shape.
        """
        return _build_dataclass(cls, data, "<root>")

    @classmethod
    def load(cls, path: str | Path) -> AdapterConfig:
        """Load config from a JSON file.

        Args:
            path: Path to a UTF-8 JSON file.

        Returns:
            A fully populated config.
        """
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: top level must be a JSON object")
        return cls.from_dict(raw)

    def validate(self) -> list[str]:
        """Check value ranges that dataclass typing cannot express.

        Returns:
            Human readable problems; empty when the config is usable.
        """
        problems: list[str] = []
        if not str(self.upstream.url).startswith(("ws://", "wss://")):
            problems.append(f"upstream.url must start with ws:// or wss://: {self.upstream.url!r}")
        for name, port in (
            ("downstream.port", self.downstream.port),
            ("upstream.queue_size", self.upstream.queue_size),
        ):
            if not (0 < int(port) < 1_000_000):
                problems.append(f"{name} out of range: {port}")
        if not (0 < int(self.downstream.port) < 65536):
            problems.append(f"downstream.port out of range: {self.downstream.port}")
        for name, value in (
            ("upstream.reconnect_min", self.upstream.reconnect_min),
            ("upstream.reconnect_max", self.upstream.reconnect_max),
            ("downstream.heartbeat_timeout", self.downstream.heartbeat_timeout),
        ):
            if float(value) <= 0:
                problems.append(f"{name} must be > 0: {value}")
        if self.buffer.max_events <= 0:
            problems.append("buffer.max_events must be > 0")
        if self.supervisor.enabled and self.supervisor.interval <= 0:
            problems.append("supervisor.interval must be > 0")
        if self.supervisor.auto_recover and self.supervisor.auto_recover_after_sec <= 0:
            problems.append("supervisor.auto_recover_after_sec must be > 0")
        if self.supervisor.auto_recover_max_per_day < 0:
            problems.append("supervisor.auto_recover_max_per_day must be >= 0")
        if self.supervisor.periodic_relogin_days < 0:
            problems.append("supervisor.periodic_relogin_days must be >= 0")
        if not (0 <= int(self.supervisor.periodic_relogin_hour) <= 23):
            problems.append("supervisor.periodic_relogin_hour must be 0-23")
        return problems


def _build_dataclass(cls: type, data: Any, path: str) -> Any:
    """Recursively instantiate a dataclass tree from plain JSON data."""
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be an object, got {type(data).__name__}")
    hints = typing.get_type_hints(cls)
    known = {f.name for f in dataclasses.fields(cls)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ValueError(f"{path}: unknown config keys: {', '.join(unknown)}")
    kwargs: dict[str, Any] = {}
    for name, value in data.items():
        hint = hints.get(name)
        if isinstance(hint, type) and dataclasses.is_dataclass(hint):
            kwargs[name] = _build_dataclass(hint, value, f"{path}.{name}")
        else:
            kwargs[name] = _coerce(hint, value, f"{path}.{name}")
    return cls(**kwargs)


def _coerce(hint: Any, value: Any, path: str) -> Any:
    """Convert a JSON scalar to the annotated type, rejecting bad values.

    Args:
        hint: Resolved type annotation (may be ``None`` for complex types).
        value: Raw JSON value.
        path: Dotted path used in error messages.

    Returns:
        The converted value.

    Raises:
        ValueError: If the value cannot be represented as the annotated type.
    """
    # ``null`` is meaningful for several websockets options (e.g. ping_interval
    # disables keepalive); let validate() reject it where it is not allowed.
    if value is None:
        return None
    if hint is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("1", "true", "yes", "on"):
                return True
            if lowered in ("0", "false", "no", "off"):
                return False
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        raise ValueError(f"{path} must be a boolean, got {value!r}")
    if hint is int:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(f"{path} must be an integer, got {value!r}")
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{path} must be an integer, got {value!r}") from None
    if hint is float:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(f"{path} must be a number, got {value!r}")
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{path} must be a number, got {value!r}") from None
    if hint is str:
        if not isinstance(value, str):
            raise ValueError(f"{path} must be a string, got {type(value).__name__}")
        return value
    return value
