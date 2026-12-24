"""Guarded supervision of the protocol backend container."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from .config import AdapterConfig

LOG = logging.getLogger("onebot_adapter.supervisor")

_ONE_MIB = 1024 * 1024.0
_UNIT_TO_MIB = {
    "B": 1.0 / _ONE_MIB,
    "KiB": 1.0 / 1024.0,
    "MiB": 1.0,
    "GiB": 1024.0,
    "TiB": 1024.0 * 1024.0,
    "kB": 1000.0 / _ONE_MIB,
    "MB": 1_000_000.0 / _ONE_MIB,
    "GB": 1_000_000_000.0 / _ONE_MIB,
}


def parse_mem_usage(usage: str) -> float | None:
    """Parse a ``docker stats`` memory value into MiB.

    Units are matched longest-first so ``512.3MiB`` never matches the ``B``
    suffix (which produced ``float('512.3Mi')`` and silently returned None).

    Args:
        usage: Value such as ``512.3MiB``, ``1.924GiB`` or ``123B``.

    Returns:
        Size in MiB, or ``None`` when the string is not a size.
    """
    text = usage.strip()
    for unit in sorted(_UNIT_TO_MIB, key=len, reverse=True):
        if text.endswith(unit):
            number = text[: -len(unit)].strip()
            try:
                return float(number) * _UNIT_TO_MIB[unit]
            except ValueError:
                return None
    try:
        return float(text) / _ONE_MIB
    except ValueError:
        return None


class Supervisor:
    """Periodic health probes plus cooldown-protected container restarts."""

    def __init__(self, cfg: AdapterConfig, gateway: Any) -> None:
        """Create a supervisor bound to a gateway.

        Args:
            cfg: Parsed adapter configuration.
            gateway: Running gateway instance.
        """
        self.cfg = cfg.supervisor
        self.gateway = gateway
        self._restarts: list[float] = []
        self._rss_strikes = 0
        self._offline_since: float | None = None
        self._last_restart = 0.0
        self._state = "starting"
        self._login_lost_since: float | None = None
        self._persisted: dict[str, Any] = self._load_state()

    async def run(self) -> None:
        """Probe on an interval until the gateway stops."""
        if not self.cfg.enabled:
            LOG.info("supervisor disabled by configuration")
            return
        LOG.info(
            "supervisor started (container=%r rss_limit=%dMB interval=%.0fs)",
            self.cfg.container or "-",
            self.cfg.rss_limit_mb,
            self.cfg.interval,
        )
        while not self.gateway.stopping:
            await self.gateway.sleep(self.cfg.interval)
            if self.gateway.stopping:
                return
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - supervision must never crash the gateway
                LOG.exception("supervisor tick failed")

    async def _tick(self) -> None:
        started = time.time()
        now = time.time()
        health: dict[str, Any] = {"tick_at": round(now, 1)}

        if self.gateway.downstream_online:
            self._offline_since = None
            try:
                reply = await self.gateway.call_backend(
                    "get_status",
                    {},
                    timeout=self.cfg.probe_timeout,
                )
                data = reply.get("data") if isinstance(reply, dict) else None
                data = data if isinstance(data, dict) else {}
                online = bool(data.get("online", True))
                good = bool(data.get("good", True))
                self._state = "online" if online else "login_lost"
                health["backend_online"] = online
                health["backend_good"] = good
            except Exception as exc:  # noqa: BLE001 - any probe failure is data
                self._state = "probe_failed"
                health["probe_error"] = f"{type(exc).__name__}: {exc}"
        else:
            self._state = "backend_offline"
            self._offline_since = self._offline_since or now

        if self.cfg.container:
            running = await self._container_running()
            health["container_running"] = running
            if running:
                rss_mb = await self._container_rss_mb()
                health["backend_rss_mb"] = rss_mb
                if rss_mb is not None:
                    if rss_mb > self.cfg.rss_limit_mb:
                        self._rss_strikes += 1
                    else:
                        self._rss_strikes = 0
                    if self._rss_strikes >= self.cfg.rss_strikes:
                        self._rss_strikes = 0
                        reason = (
                            f"memory ceiling reached ({rss_mb:.0f}MB > "
                            f"{self.cfg.rss_limit_mb}MB)"
                        )
                        if not self.cfg.restart_on_memory:
                            LOG.warning(
                                "%s - restart_on_memory is disabled, only reporting",
                                reason,
                            )
                        else:
                            await self._restart(reason)
            else:
                await self._ensure_container_started()

        if (
            not self.gateway.downstream_online
            and self._offline_since is not None
            and now - self._offline_since > self.cfg.offline_restart_sec
        ):
            reason = f"backend WS offline for {now - self._offline_since:.0f}s"
            if not self.cfg.restart_on_offline:
                LOG.error("%s - restart_on_offline is disabled, only reporting", reason)
            else:
                await self._restart(reason)
            self._offline_since = now

        if self._state == "login_lost":
            await self._maybe_auto_recover(now, health)
        else:
            self._login_lost_since = None
        await self._maybe_periodic_relogin(now, health)

        health["state"] = self._state
        health["restarts_total"] = len(self._restarts)
        health["tick_duration_sec"] = round(time.time() - started, 2)
        self.gateway.update_health(**health)

    async def _restart(self, reason: str) -> None:
        if self._in_maintenance():
            LOG.info("maintenance marker present, skipping restart: %s", reason)
            return
        if not self.cfg.restart_enabled:
            LOG.warning("would restart backend (%s) but restarts are disabled", reason)
            return
        if not self.cfg.container:
            LOG.warning("would restart backend (%s) but no container is configured", reason)
            return
        now = time.time()
        self._restarts = [ts for ts in self._restarts if now - ts < 3600]
        if len(self._restarts) >= self.cfg.max_restarts_per_hour:
            LOG.error(
                "restart budget exhausted (%d/h), keeping backend as-is: %s",
                self.cfg.max_restarts_per_hour,
                reason,
            )
            return
        if now - self._last_restart < self.cfg.restart_cooldown_sec:
            LOG.warning("restart skipped (cooldown): %s", reason)
            return
        self._last_restart = now
        self._restarts.append(now)
        LOG.warning("restarting backend container %s: %s", self.cfg.container, reason)
        await self._docker("restart", self.cfg.container, timeout=120)
        self.gateway.note_backend_restart(len(self._restarts))

    async def _ensure_container_started(self) -> None:
        if self._in_maintenance():
            LOG.info("maintenance marker present, not starting backend")
            return
        if not self.cfg.restart_enabled:
            LOG.error(
                "backend container %s is stopped; auto-start disabled by configuration",
                self.cfg.container,
            )
            return
        now = time.time()
        self._restarts = [ts for ts in self._restarts if now - ts < 3600]
        if len(self._restarts) >= self.cfg.max_restarts_per_hour:
            LOG.error("start budget exhausted (%d/h), not starting backend", self.cfg.max_restarts_per_hour)
            return
        if now - self._last_restart < self.cfg.restart_cooldown_sec:
            LOG.warning("start skipped (cooldown): container %s stopped", self.cfg.container)
            return
        self._last_restart = now
        self._restarts.append(now)
        LOG.error("backend container %s is not running, starting it", self.cfg.container)
        await self._docker("start", self.cfg.container, timeout=60)

    def _in_maintenance(self) -> bool:
        """Return True while a deployment/maintenance marker file exists."""
        marker = getattr(self.cfg, "maintenance_file", "") or ""
        if not marker:
            return False
        return Path(marker).exists()

    def _load_state(self) -> dict[str, Any]:
        """Load persisted counters (auto-recover budget, last periodic relogin)."""
        path = getattr(self.cfg, "state_file", "") or ""
        if not path:
            return {}
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self) -> None:
        """Persist counters so restarts do not reset the daily budget."""
        path = getattr(self.cfg, "state_file", "") or ""
        if not path:
            return
        try:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._persisted, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, target)
        except OSError as exc:
            LOG.debug("cannot save state file %s: %s", path, exc)

    async def _maybe_auto_recover(self, now: float, health: dict[str, Any]) -> None:
        """Restart the backend while quick-login credentials may still be valid.

        Args:
            now: Current timestamp.
            health: Health dict that will be published to the status file.
        """
        if not self.cfg.auto_recover:
            return
        if self._login_lost_since is None:
            self._login_lost_since = now
        elapsed = now - self._login_lost_since
        health["login_lost_sec"] = round(elapsed, 1)
        if elapsed < self.cfg.auto_recover_after_sec:
            return
        if self._in_maintenance() or not self.cfg.restart_enabled:
            return

        today = time.strftime("%Y-%m-%d")
        if self._persisted.get("auto_recover_day") != today:
            self._persisted["auto_recover_day"] = today
            self._persisted["auto_recover_count"] = 0
        if int(self._persisted.get("auto_recover_count", 0)) >= self.cfg.auto_recover_max_per_day:
            health["auto_recover"] = "daily_budget_exhausted"
            return
        last = float(self._persisted.get("last_auto_recover", 0) or 0)
        if last and now - last < self.cfg.auto_recover_cooldown_sec:
            health["auto_recover"] = "cooldown"
            return

        self._persisted["last_auto_recover"] = now
        self._persisted["auto_recover_count"] = (
            int(self._persisted.get("auto_recover_count", 0)) + 1
        )
        self._save_state()
        self._login_lost_since = now
        LOG.warning(
            "login lost for %.0fs: restarting backend to attempt quick re-login (%d/%d today)",
            elapsed,
            self._persisted["auto_recover_count"],
            self.cfg.auto_recover_max_per_day,
        )
        await self._docker("restart", self.cfg.container, timeout=120)
        await self.gateway.sleep(90)
        health["auto_recover"] = "attempted"
        health["last_auto_recover_at"] = now

    async def _maybe_periodic_relogin(self, now: float, health: dict[str, Any]) -> None:
        """Optional preventive re-login at a quiet hour every N days.

        The first run is scheduled for the next occurrence of the quiet hour,
        then repeats every N days.

        Args:
            now: Current timestamp.
            health: Health dict that will be published to the status file.
        """
        days = float(self.cfg.periodic_relogin_days or 0)
        if days <= 0 or self._state != "online":
            return
        if self._in_maintenance() or not self.cfg.restart_enabled:
            return
        hour = int(self.cfg.periodic_relogin_hour)
        due = float(self._persisted.get("periodic_due", 0) or 0)
        if not due:
            local = time.localtime(now)
            next_run = time.mktime(
                (local.tm_year, local.tm_mon, local.tm_mday, hour, 0, 0, 0, 0, -1)
            )
            if next_run <= now:
                next_run += 86400
            due = next_run
            self._persisted["periodic_due"] = due
            self._save_state()
        health["next_periodic_relogin_in_h"] = round(max(0.0, due - now) / 3600, 1)
        if now < due:
            return
        if time.localtime(now).tm_hour != hour:
            return
        self._persisted["periodic_due"] = now + days * 86400
        # Keep the auto-recover path from firing right after a scheduled restart.
        self._persisted["last_auto_recover"] = now
        self._save_state()
        LOG.info("periodic quick re-login: restarting backend")
        await self._docker("restart", self.cfg.container, timeout=120)
        await self.gateway.sleep(90)
        health["periodic_relogin"] = "attempted"

    async def _container_running(self) -> bool:
        out = await self._docker(
            "inspect",
            "-f",
            "{{.State.Running}}",
            self.cfg.container,
            timeout=10,
        )
        return (out or "").strip().lower() == "true"

    async def _container_rss_mb(self) -> float | None:
        out = await self._docker(
            "stats",
            "--no-stream",
            "--format",
            "{{.MemUsage}}",
            self.cfg.container,
            timeout=12,
        )
        if not out:
            return None
        usage = out.strip().split("/")[0].strip()
        value = parse_mem_usage(usage)
        if value is None:
            LOG.warning("cannot parse docker stats memory value: %r", usage)
        return value

    async def _docker(self, *args: str, timeout: float = 30.0) -> str | None:
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker",
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            LOG.warning("docker binary not found")
            return None
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            LOG.warning("docker %s timed out after %.0fs", " ".join(args), timeout)
            return None
        if proc.returncode != 0:
            LOG.warning(
                "docker %s failed (%d): %s",
                " ".join(args),
                proc.returncode,
                (err or b"").decode("utf-8", "replace").strip()[:300],
            )
            return None
        return (out or b"").decode("utf-8", "replace")
