#!/usr/bin/env python3
from datetime import datetime, timezone
import argparse
import fcntl
import base64
import math
import json
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional


CommandRunner = Callable[[List[str], int], subprocess.CompletedProcess]

# Persisted writer/reader vocabulary. backoff also accepts schema-3 states written
# by older releases after a skipped action; unknown phases still fail closed.
RECOVERY_PHASES = frozenset(("monitoring", "migrated", "action_in_progress", "blocked",
    "settling", "cooldown", "budget_exhausted", "observe", "auth_required", "backoff"))


@dataclass(frozen=True)
class RecoveryActionOutcome:
    result: str
    reason: str
    detail: str


@dataclass
class WatchdogConfig:
    state_path: str = "/var/lib/huawei-exporter/dtu-watchdog-state.json"
    event_log_path: str = "/var/lib/huawei-exporter/dtu-watchdog-events.jsonl"
    mode: str = "observe"
    networkmanager_connection: Optional[str] = None
    gateway_ip: str = "192.168.0.1"
    exporter_health_url: str = "http://127.0.0.1:8080/health"
    tailscale_control_host: str = "controlplane.tailscale.com"
    reconnect_cooldown_seconds: int = 900
    max_reconnects_per_hour: int = 3
    tailscale_restart_cooldown_seconds: int = 900
    tailscale_failure_threshold: int = 3
    network_failure_threshold: int = 3
    cloud_probe_url: Optional[str] = None
    usb_device: Optional[str] = None
    usb_vendor: Optional[str] = None
    usb_product: Optional[str] = None
    modem_interface: str = "eth1"
    usb_sysfs_root: str = "/sys/bus/usb/devices"
    net_sysfs_root: str = "/sys/class/net"
    usb_reset_threshold: int = 6
    usb_reset_cooldown_seconds: int = 3600
    max_usb_resets_per_day: int = 6
    vbus_hub: Optional[str] = None
    vbus_hub_vendor: Optional[str] = None
    vbus_hub_product: Optional[str] = None
    vbus_cycle_threshold: int = 12
    vbus_cycle_cooldown_seconds: int = 3600
    max_vbus_cycles_per_day: int = 4


class DtuWatchdog:
    def __init__(self, config: WatchdogConfig, runner: CommandRunner = None, now: Callable[[], float] = time.time):
        self.config = config
        self.runner = runner or self.default_runner
        self.now = now
        lock_path = Path(self.config.state_path + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.state = self.load_state()
            self._state_signature = self.state_signature()
        self.monotonic = time.monotonic if now is time.time else now
        try:
            self.boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            self.boot_id = None
        self._clock_domain = self.boot_id or "process:" + uuid.uuid4().hex

    def evaluate(self) -> Dict[str, object]:
        path = Path(self.config.state_path + ".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.state_signature() != self._state_signature:
                self.state = self.load_state()
                self._state_signature = self.state_signature()
            return self._evaluate()

    def _evaluate(self) -> Dict[str, object]:
        # A new boot has no comparable monotonic clock. Conservatively retain
        # every recorded budget entry for a full window rather than trust RTC.
        budget_clock = self.state.get("budget_clock", {})
        if budget_clock.get("domain") != self._clock_domain:
            for history in ("modem_reconnects", "usb_resets", "vbus_cycles"):
                self.state[history] = [self.now() for _ in self.state.get(history, [])]
            for key in ("last_modem_reconnect", "last_usb_reset", "last_vbus_cycle", "last_tailscale_restart"):
                clock = self.state.get("action_clocks", {}).get(key, {})
                comparable = clock.get("domain") == self._clock_domain or bool(self.boot_id and clock.get("boot_id") == self.boot_id)
                if self.state.get(key) and not comparable:
                    self.record_action(key)
            self.state["budget_boot_id"] = self.boot_id
            self.state["budget_clock_initialized"] = True
            self.state["budget_clock"] = {"wall": self.now(), "monotonic": self.monotonic(), "domain": self._clock_domain}
        anchor = self.state.get("evaluation_clock")
        if isinstance(anchor, dict):
            if self.boot_id and anchor.get("boot_id") == self.boot_id:
                drift = (self.now() - anchor["wall"]) - (self.monotonic() - anchor["monotonic"])
                if abs(drift) > 120:
                    self.state["recovery_blocked"] = "wall_clock_discontinuity_requires_review"
            elif self.now() < anchor["wall"]:
                self.state["recovery_blocked"] = "wall_clock_regression_requires_review"
        # Retain a same-domain anchor so gradual drift cannot evade detection
        # by remaining just below the per-tick tolerance.
        if not anchor or anchor.get("domain") != self._clock_domain:
            self.state["evaluation_clock"] = {"wall": self.now(), "monotonic": self.monotonic(), "boot_id": self.boot_id, "domain": self._clock_domain}
        gateway = self.check_command(["ping", "-c", "1", "-W", "5", self.config.gateway_ip])
        internet_result = self.run_command(["ping", "-c", "1", "-W", "5", "1.1.1.1"], 10)
        internet_ping = internet_result.returncode == 0
        network_evidence_valid = internet_result.returncode in (0, 1)
        cloud_reachable = None
        if self.config.cloud_probe_url:
            cloud_reachable = self.check_command([
                "curl", "--silent", "--show-error", "--output", "/dev/null",
                "--max-time", "5", self.config.cloud_probe_url,
            ])
        general = internet_ping or cloud_reachable is True
        exporter_body = self.json_evidence(["curl", "-fsS", "--max-filesize", "65536", "--max-time", "5", self.config.exporter_health_url])
        try:
            source_text = exporter_body.get("timestamp")
            if not isinstance(source_text, str):
                raise ValueError("health timestamp must be a string")
            source_time = datetime.fromisoformat(source_text.replace("Z", "+00:00"))
            if source_time.utcoffset() is None:
                raise ValueError("health timestamp lacks timezone")
            evidence_age = self.now() - source_time.timestamp()
        except (ValueError, TypeError):
            evidence_age = None
        exporter = exporter_body.get("status") == "healthy" and evidence_age is not None and 0 <= evidence_age <= 180
        tailscaled = self.check_command(["systemctl", "is-active", "--quiet", "tailscaled"])
        tunnel = self.json_evidence(["tailscale", "status", "--json"])
        tailscale_status = tunnel.get("BackendState") == "Running" and isinstance(tunnel.get("Self"), dict) and tunnel["Self"].get("Online") is True
        cached = self.state.get("netcheck_evidence", {})
        if not isinstance(cached, dict):
            cached = {}
        observed_at = cached.get("observed_at", 0)
        age = self.now() - observed_at if isinstance(observed_at, (int, float)) else float("inf")
        if tailscale_status and 0 <= age < 300 and cached.get("healthy"):
            tailscale_netcheck_result = subprocess.CompletedProcess([], 0, stdout=cached["body"])
        else:
            tailscale_netcheck_result = self.run_command(["tailscale", "netcheck", "--format=json"], 10)
        try:
            netcheck = json.loads(tailscale_netcheck_result.stdout)
            if not isinstance(netcheck, dict):
                netcheck = {}
        except (ValueError, TypeError):
            netcheck = {}
        tailscale_netcheck = tailscale_netcheck_result.returncode == 0 and any(netcheck.get(k) is True for k in ("UDP", "IPv4", "IPv6"))
        if not (tailscale_status and 0 <= age < 300 and cached.get("healthy")):
            self.state["netcheck_evidence"] = {"observed_at": self.now(), "body": (tailscale_netcheck_result.stdout or "")[:65536], "healthy": tailscale_netcheck}
        tailscale_control_dns = self.check_command(["getent", "hosts", self.config.tailscale_control_host])
        throttled = self.run_text(["vcgencmd", "get_throttled"], 5)
        route_to_internet = self.run_text(["ip", "route", "get", "1.1.1.1"], 5)
        nmcli_devices = self.run_text(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"], 10)

        tailscale_degraded = not (tailscaled and tailscale_status and tailscale_netcheck and tailscale_control_dns)
        network_degraded = not general
        throttled_changed = self.update_throttled_state(throttled)

        actions: List[str] = []
        warnings: List[str] = []
        if self.throttled_nonzero(throttled):
            warnings.append("pi_throttled_nonzero")
        if throttled_changed:
            warnings.append("pi_throttled_changed")

        recovery_keys = ("last_modem_reconnect", "last_usb_reset", "last_vbus_cycle", "last_tailscale_restart")
        settling = any(self.state.get(key) and not self.cooldown_elapsed(key, 180) for key in recovery_keys)
        for key, failed in (("network_failures", network_degraded and network_evidence_valid),
                            ("tailscale_failures", tailscale_degraded),
                            ("tailscaled_failures", not tailscaled)):
            if not settling or not failed:
                self.update_counter(key, failed)
        self.update_last_healthy(
            gateway=gateway,
            general=general,
            exporter=exporter,
            tailscale=not tailscale_degraded,
        )

        if (
            self.config.mode == "auto" and not self.state.get("recovery_blocked")
            and not settling
            and not tailscaled
            and general
            and self.state["tailscaled_failures"] >= self.config.tailscale_failure_threshold
        ):
            if self.cooldown_elapsed("last_tailscale_restart", self.config.tailscale_restart_cooldown_seconds):
                actions.append(self.perform_action("restart_tailscale"))

        if self.config.mode == "auto" and not self.state.get("recovery_blocked") and not settling and network_evidence_valid and not general and self.state["network_failures"] >= self.config.network_failure_threshold:
            if self.can_reconnect_modem():
                actions.append(self.perform_action("reconnect_modem"))
            if self.config.usb_device and self.can_reset_modem_usb():
                actions.append(self.perform_action("reset_modem_usb"))
            if self.config.vbus_hub and not actions and self.can_cycle_modem_vbus():
                actions.append(self.perform_action("cycle_modem_vbus"))

        remaining = max(self.cooldown_remaining(key, 180) for key in recovery_keys)
        settling_until = self.now() + remaining if remaining else None
        result = {
            "settling_until": settling_until or None,
            "budget_reason": self.recovery_reasons() if (network_degraded or tailscale_degraded) and not actions else [],
            "mode": self.config.mode,
            "phase": "settling" if any(self.state.get(key) and not self.cooldown_elapsed(key, 180) for key in recovery_keys) else ("auth_required" if tunnel.get("BackendState") == "NeedsLogin" else ("monitoring" if general else "backoff")),
            "observed_at": self.now(),
            "tailscale_reason": tunnel.get("BackendState", "unknown"),
            "exporter_evidence": exporter_body,
            "gateway": "healthy" if gateway else "degraded",
            "general_connectivity": "healthy" if general else "degraded",
            "internet_ping": "healthy" if internet_ping else "degraded",
            "cloud_reachability": "not_configured" if cloud_reachable is None else ("healthy" if cloud_reachable else "degraded"),
            "exporter_health": "healthy" if exporter else "degraded",
            "tailscaled": "healthy" if tailscaled else "degraded",
            "tailscale_status": "healthy" if tailscale_status else "degraded",
            "tailscale_netcheck": "healthy" if tailscale_netcheck else "degraded",
            "tailscale_control_dns": "healthy" if tailscale_control_dns else "degraded",
            "tailscale_connectivity": "healthy" if not tailscale_degraded else "degraded",
            "network_failures": self.state["network_failures"],
            "tailscale_failures": self.state["tailscale_failures"],
            "tailscaled_failures": self.state["tailscaled_failures"],
            "throttled": throttled,
            "warnings": warnings,
            "actions": actions,
        }
        if network_degraded and not network_evidence_valid:
            result["general_connectivity"] = "unknown"
            result["internet_ping"] = "unknown"
            result["budget_reason"].append("network_probe_evidence_invalid")
        result["physical_cause"] = "unknown"
        result["recovery_blocked"] = self.state.get("recovery_blocked")
        result["recovery"] = self.state["recovery"]
        if self.state.get("recovery_blocked") and result["phase"] != "settling":
            result["phase"] = "blocked"
        elif not actions and result["phase"] not in ("settling", "auth_required"):
            result["phase"] = "observe" if self.config.mode != "auto" else ("monitoring" if general and not tailscale_degraded else "cooldown")
        if result["phase"] == "cooldown" and any(r.endswith("budget_exhausted") for r in result["budget_reason"]):
            result["phase"] = "budget_exhausted"
        if actions and self.state["recovery"].get("result") == "skipped" and result["phase"] == "backoff":
            # A guard skipped execution; do not replace its completed outcome's
            # valid cooldown phase with the broad network observation phase.
            result["phase"] = "cooldown"
        preserve_uncertainty = bool(self.state.get("recovery_blocked")) and self.state["recovery"].get("result") in ("interrupted_unknown", "unknown")
        if not actions and result["phase"] != "settling" and not preserve_uncertainty:
            if self.state["recovery"].get("action") is not None:
                self.state.setdefault("last_action", {**self.state["recovery"], "historical": True, "started_at": None, "completed_at": None})
            self.state["recovery"] = {"phase": result["phase"], "action": None, "result": "not_attempted", "reasons": result["budget_reason"]}
        self.state["recovery"]["phase"] = result["phase"]
        if preserve_uncertainty:
            self.state["recovery"]["reasons"] = list(dict.fromkeys([
                *self.state["recovery"].get("reasons", []), self.state["recovery_blocked"]]))
        else:
            self.state["recovery"]["reasons"] = result["budget_reason"]
        result["recovery"] = dict(self.state["recovery"])
        result["last_action"] = self.state.get("last_action")
        evidence = {
            "route_to_internet": route_to_internet,
            "nmcli_devices": nmcli_devices,
            "tailscale_netcheck": self.compact_tailscale_netcheck(tailscale_netcheck_result.stdout),
            "last_healthy": self.state.get("last_healthy", {}),
        }
        result["evidence"] = evidence
        if actions or warnings or network_degraded or tailscale_degraded:
            self.append_event(result)
        self.save_state()
        return result

    def json_evidence(self, command):
        result = self.run_command(command, 6)
        if result.returncode != 0 or len(result.stdout or "") > 65536:
            return {"reason": "probe_failed_or_oversized"}
        try:
            value = json.loads(result.stdout)
            return value if isinstance(value, dict) else {"reason": "malformed"}
        except (ValueError, TypeError):
            return {"reason": "malformed"}

    def update_counter(self, key: str, degraded: bool) -> None:
        if degraded:
            self.state[key] = self.state.get(key, 0) + 1
        else:
            self.state[key] = 0

    def update_last_healthy(self, **checks: bool) -> None:
        now = self.now()
        last_healthy = dict(self.state.get("last_healthy", {}))
        for name, healthy in checks.items():
            if healthy:
                last_healthy[name] = now
        self.state["last_healthy"] = last_healthy

    def update_throttled_state(self, throttled: Optional[str]) -> bool:
        if not throttled:
            return False
        previous = self.state.get("last_throttled")
        self.state["last_throttled"] = throttled
        return previous is not None and previous != throttled

    @staticmethod
    def throttled_nonzero(throttled: Optional[str]) -> bool:
        if not throttled or "=" not in throttled:
            return False
        _, value = throttled.split("=", 1)
        try:
            return int(value, 16) != 0
        except ValueError:
            return False

    def can_reconnect_modem(self) -> bool:
        if not self.config.networkmanager_connection:
            return False
        if not self.cooldown_elapsed("last_modem_reconnect", self.config.reconnect_cooldown_seconds):
            return False
        if not self.cooldown_elapsed("last_usb_reset", 300):
            return False
        cutoff = self.budget_time() - 3600
        recent = [ts for ts in self.state.get("modem_reconnects", []) if ts >= cutoff]
        self.state["modem_reconnects"] = recent
        return len(recent) < self.config.max_reconnects_per_hour

    def reconnect_modem(self) -> RecoveryActionOutcome:
        connection = self.config.networkmanager_connection
        assert connection is not None
        now = self.now()
        self.record_action("last_modem_reconnect")
        self.state.setdefault("modem_reconnects", []).append(self.budget_time())
        self.save_state()  # consume budget before an uncertain side effect
        down = self.run_command(["nmcli", "connection", "down", connection], 20)
        up = self.run_command(["nmcli", "connection", "up", connection], 30)
        if up.returncode != 0:
            return RecoveryActionOutcome("failed", "networkmanager_activation_failed", f"failed to reconnect NetworkManager connection {connection}: {self.compact_output(up.stderr) or up.returncode}")
        if down.returncode != 0:
            return RecoveryActionOutcome("command_succeeded", "activation_succeeded_after_deactivation_failure", f"activated NetworkManager connection {connection} after down failed: {self.compact_output(down.stderr) or down.returncode}")
        return RecoveryActionOutcome("command_succeeded", "networkmanager_activation_succeeded", f"reconnected NetworkManager connection {connection}")

    def can_reset_modem_usb(self) -> bool:
        if not self.config.cloud_probe_url:
            return False
        if self.state["network_failures"] < self.config.usb_reset_threshold:
            return False
        last_reconnect = self.state.get("last_modem_reconnect")
        if not last_reconnect or not self.cooldown_elapsed("last_modem_reconnect", 180):
            return False
        if not self.cooldown_elapsed("last_usb_reset", self.config.usb_reset_cooldown_seconds):
            return False
        cutoff = self.budget_time() - 86400
        recent = [ts for ts in self.state.get("usb_resets", []) if ts >= cutoff]
        self.state["usb_resets"] = recent
        return len(recent) < self.config.max_usb_resets_per_day

    def reset_modem_usb(self) -> RecoveryActionOutcome:
        device = Path(self.config.usb_sysfs_root) / str(self.config.usb_device)
        network_device = Path(self.config.net_sysfs_root) / self.config.modem_interface / "device"
        try:
            if not self.config.usb_vendor or not self.config.usb_product:
                raise ValueError("expected USB vendor/product not configured")
            if network_device.resolve().parent != device.resolve():
                raise ValueError(f"{self.config.modem_interface} is not attached to {self.config.usb_device}")
            vendor = (device / "idVendor").read_text().strip().lower()
            product = (device / "idProduct").read_text().strip().lower()
            if (vendor, product) != (self.config.usb_vendor.lower(), self.config.usb_product.lower()):
                raise ValueError("USB vendor/product mismatch")
            bus = int((device / "busnum").read_text().strip())
            number = int((device / "devnum").read_text().strip())
        except (OSError, ValueError) as exc:
            return RecoveryActionOutcome("skipped", "usb_topology_or_identity_unverified", f"skipped USB modem reset: {exc}")

        now = self.now()
        self.record_action("last_usb_reset")
        self.state.setdefault("usb_resets", []).append(self.budget_time())
        self.save_state()
        result = self.run_command(["usbreset", f"{bus:03d}/{number:03d}"], 30)
        if result.returncode != 0:
            return RecoveryActionOutcome("failed", "usb_reset_failed", f"failed USB modem reset {self.config.usb_device}: {self.compact_output(result.stderr) or result.returncode}")
        return RecoveryActionOutcome("command_succeeded", "usb_reset_command_succeeded", f"reset USB modem {self.config.usb_device} ({bus:03d}/{number:03d})")

    def can_cycle_modem_vbus(self) -> bool:
        if not self.config.cloud_probe_url or self.state["network_failures"] < self.config.vbus_cycle_threshold:
            return False
        last_reset = self.state.get("last_usb_reset")
        if not last_reset or not self.cooldown_elapsed("last_usb_reset", 180):
            return False
        last_general_healthy = self.state.get("last_healthy", {}).get("general")
        if last_general_healthy and float(last_reset) < float(last_general_healthy):
            return False  # USB reset must belong to the current outage.
        if not self.cooldown_elapsed("last_vbus_cycle", self.config.vbus_cycle_cooldown_seconds):
            return False
        throttled = self.state.get("last_throttled", "")
        try:
            if int(str(throttled).split("=", 1)[1], 16) & 1:
                return False  # Current undervoltage: avoid modem inrush.
        except (IndexError, ValueError):
            pass
        cutoff = self.budget_time() - 86400
        recent = [ts for ts in self.state.get("vbus_cycles", []) if ts >= cutoff]
        self.state["vbus_cycles"] = recent
        return len(recent) < self.config.max_vbus_cycles_per_day

    def cycle_modem_vbus(self) -> RecoveryActionOutcome:
        root = Path(self.config.usb_sysfs_root)
        hub_name = self.config.vbus_hub
        modem_name = self.config.usb_device
        try:
            if hub_name != "1-1" or modem_name != "1-1.1":
                raise ValueError("unverified Pi 4B hub/modem topology")
            hub = root / hub_name
            modem = root / modem_name
            if (hub / "idVendor").read_text().strip().lower() != str(self.config.vbus_hub_vendor).lower() or \
               (hub / "idProduct").read_text().strip().lower() != str(self.config.vbus_hub_product).lower():
                raise ValueError("USB hub identity mismatch")
            if (modem / "idVendor").read_text().strip().lower() != str(self.config.usb_vendor).lower() or \
               (modem / "idProduct").read_text().strip().lower() != str(self.config.usb_product).lower():
                raise ValueError("USB modem identity mismatch")
            network_device = Path(self.config.net_sysfs_root) / self.config.modem_interface / "device"
            if network_device.resolve().parent != modem.resolve():
                raise ValueError("modem interface is not attached to expected USB device")
            other_devices = [path.name for path in root.iterdir()
                             if (re.fullmatch(r"1-1\.\d+(?:\.\d+)*", path.name) and path.name != modem_name)
                             or re.fullmatch(r"2-[1-9]\d*(?:\.\d+)*", path.name)]
            if other_devices:
                raise ValueError(f"other USB devices share power switch: {','.join(other_devices)}")
        except (OSError, ValueError) as exc:
            return RecoveryActionOutcome("skipped", "vbus_topology_or_identity_unverified", f"skipped modem VBUS cycle: {exc}")

        unit_base = f"dtu-modem-vbus-on-{int(self.now())}"
        on_command = ["/usr/sbin/uhubctl", "-l", hub_name, "-a", "on"]
        for suffix, delay in (("a", "45s"), ("b", "110s")):
            result = self.run_command(["systemd-run", f"--unit={unit_base}-{suffix}",
                                       f"--on-active={delay}", *on_command], 10)
            if result.returncode != 0:
                return RecoveryActionOutcome("skipped", "vbus_power_on_timer_not_armed", f"skipped modem VBUS cycle: failed to arm power-on timer {suffix}")
        now = self.now()
        self.record_action("last_vbus_cycle")
        self.state.setdefault("vbus_cycles", []).append(self.budget_time())
        self.save_state()
        result = self.run_command(["/usr/sbin/uhubctl", "-l", hub_name, "-a", "off"], 20)
        if result.returncode != 0:
            return RecoveryActionOutcome("failed", "vbus_off_failed_power_on_armed", f"failed modem VBUS off; power-on timers armed: {self.compact_output(result.stderr) or result.returncode}")
        return RecoveryActionOutcome("command_succeeded", "vbus_off_succeeded_power_on_armed", f"cycled modem VBUS on hub {hub_name}; power-on timers armed")

    def restart_tailscale(self) -> RecoveryActionOutcome:
        self.record_action("last_tailscale_restart")
        self.save_state()
        result = self.run_command(["systemctl", "restart", "tailscaled"], 20)
        if result.returncode != 0:
            return RecoveryActionOutcome("failed", "tailscaled_restart_failed", f"failed to restart tailscaled: {self.compact_output(result.stderr) or result.returncode}")
        return RecoveryActionOutcome("command_succeeded", "tailscaled_restart_command_succeeded", "restarted tailscaled")

    def recovery_reasons(self):
        reasons = []
        if self.state.get("recovery_blocked"):
            return [self.state["recovery_blocked"]]
        if self.config.mode != "auto":
            reasons.append("observe_mode")
        for key, limit in (("network_failures", self.config.network_failure_threshold),):
            if self.state.get(key, 0) < limit:
                reasons.append(key + "_below_threshold")
        for key, seconds in (("last_modem_reconnect", self.config.reconnect_cooldown_seconds),
                             ("last_usb_reset", self.config.usb_reset_cooldown_seconds),
                             ("last_vbus_cycle", self.config.vbus_cycle_cooldown_seconds),
                             ("last_tailscale_restart", self.config.tailscale_restart_cooldown_seconds)):
            if not self.cooldown_elapsed(key, seconds):
                reasons.append(key + "_cooldown")
        for key, window, limit in (("modem_reconnects", 3600, self.config.max_reconnects_per_hour),
                                   ("usb_resets", 86400, self.config.max_usb_resets_per_day),
                                   ("vbus_cycles", 86400, self.config.max_vbus_cycles_per_day)):
            if len([ts for ts in self.state.get(key, []) if ts >= self.budget_time()-window]) >= limit:
                reasons.append(key + "_budget_exhausted")
        if not self.config.networkmanager_connection:
            reasons.append("networkmanager_connection_not_configured")
        if not self.config.cloud_probe_url:
            reasons.append("cloud_probe_not_configured")
        if not self.config.usb_device:
            reasons.append("usb_device_not_configured")
        if not self.config.vbus_hub:
            reasons.append("vbus_hub_not_configured")
        if not self.state.get("last_modem_reconnect"):
            reasons.append("usb_requires_prior_reconnect")
        if not self.state.get("last_usb_reset"):
            reasons.append("vbus_requires_prior_usb_reset")
        for key, threshold in (("usb", self.config.usb_reset_threshold), ("vbus", self.config.vbus_cycle_threshold)):
            if self.state.get("network_failures", 0) < threshold:
                reasons.append(key + "_failure_threshold_not_reached")
        for key in ("last_modem_reconnect", "last_usb_reset"):
            if not self.cooldown_elapsed(key, 180):
                reasons.append(key + "_settling")
        last_reset = self.state.get("last_usb_reset")
        if last_reset and self.state.get("last_healthy", {}).get("general", 0) > last_reset:
            reasons.append("usb_reset_belongs_to_previous_outage")
        try:
            if int(str(self.state.get("last_throttled", "")).split("=", 1)[1], 16) & 1:
                reasons.append("current_undervoltage_blocks_vbus")
        except (ValueError, IndexError):
            reasons.append("undervoltage_evidence_unknown")
        return reasons

    def perform_action(self, name):
        self.state["recovery"] = {"phase": "action_in_progress", "action": name,
                                  "result": "unknown", "reasons": [], "started_at": self.now(), "completed_at": None}
        self.state["last_action"] = {**self.state["recovery"], "historical": True}
        self.save_state()
        self._action_commands = []
        action = getattr(self, name)()
        if not isinstance(action, RecoveryActionOutcome) or action.result not in ("skipped", "failed", "command_succeeded", "unknown"):
            action = RecoveryActionOutcome("unknown", "invalid_action_result", "Recovery action returned invalid evidence")
        outcome = action.result
        if any(item["returncode"] == 125 for item in self._action_commands):
            outcome = "unknown"
            self.state["recovery_blocked"] = "uncertain_command_requires_manual_review"
        if outcome == "unknown":
            self.state.setdefault("recovery_blocked", "uncertain_action_requires_manual_review")
        self.state["recovery"]["commands"] = self._action_commands
        self.state["recovery"].update(phase="settling" if outcome != "skipped" else "cooldown",
                                      result=outcome, reason=action.reason, detail=action.detail, completed_at=self.now())
        self.state["last_action"] = {**self.state["recovery"], "historical": True}
        self.save_state()
        return action.detail

    def budget_time(self):
        """Elapsed-time budget axis, anchored for display but never a UTC claim."""
        anchor = self.state.get("budget_clock", {})
        if anchor.get("domain") == self._clock_domain:
            return anchor["wall"] + max(0, self.monotonic() - anchor["monotonic"])
        # Legacy direct eligibility checks precede evaluate's conservative
        # migration. Automatic actions always evaluate under the lock first.
        return self.now()

    def record_action(self, key):
        self.state[key] = self.now()
        self.state.setdefault("action_clocks", {})[key] = {
            "boot_id": self.boot_id, "domain": self._clock_domain, "monotonic": self.monotonic()}

    def cooldown_elapsed(self, key: str, seconds: int) -> bool:
        return self.cooldown_remaining(key, seconds) <= 0

    def cooldown_remaining(self, key: str, seconds: int) -> float:
        last = self.state.get(key)
        if not last:
            return 0
        clock = self.state.get("action_clocks", {}).get(key, {})
        if clock.get("domain") == self._clock_domain or self.boot_id and clock.get("boot_id") == self.boot_id:
            elapsed = self.monotonic() - clock["monotonic"]
        else:
            elapsed = self.now() - float(last)
        return max(0, seconds - elapsed)

    def check_command(self, command: List[str]) -> bool:
        return self.run_command(command, 10).returncode == 0

    def run_text(self, command: List[str], timeout: int) -> Optional[str]:
        result = self.run_command(command, timeout)
        if result.returncode != 0:
            return None
        return (result.stdout or "").strip() or None

    def run_command(self, command: List[str], timeout: int) -> subprocess.CompletedProcess:
        try:
            result = self.runner(command, timeout)
        except Exception as exc:
            result = subprocess.CompletedProcess(command, 125, stdout="", stderr=str(exc))
        if self.state.get("recovery", {}).get("phase") == "action_in_progress" and hasattr(self, "_action_commands"):
            self._action_commands.append({"command": command, "returncode": result.returncode,
                                          "detail": self.compact_output(result.stderr)})
        return result

    def load_state(self) -> Dict[str, object]:
        path = Path(self.config.state_path)
        if not path.exists():
            return {"schema_version": 3, "recovery": {"phase": "monitoring", "action": None, "result": "not_attempted", "reasons": []}, "network_failures": 0, "tailscale_failures": 0, "tailscaled_failures": 0, "modem_reconnects": []}
        try:
            state = json.loads(path.read_text())
        except Exception:
            return self.blocked_state("persisted_state_corrupt")
        if not isinstance(state, dict):
            return self.blocked_state("persisted_state_invalid")
        if type(state.get("schema_version", 1)) is not int or state.get("schema_version", 1) not in (1, 2, 3):
            return self.blocked_state("unsupported_state_schema")
        if state.get("schema_version", 1) >= 2 and (not isinstance(state.get("recovery"), dict) or any(k not in state for k in ("network_failures", "modem_reconnects"))):
            return self.blocked_state("persisted_state_incomplete")
        if not isinstance(state.get("last_healthy", {}), dict):
            return self.blocked_state("persisted_health_invalid")
        for key in ("modem_reconnects", "usb_resets", "vbus_cycles"):
            values = state.get(key, [])
            if not isinstance(values, list) or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values):
                return self.blocked_state("persisted_budget_invalid")
        for key in ("network_failures", "tailscale_failures", "tailscaled_failures", "general_failures"):
            if type(state.get(key, 0)) is not int or state.get(key, 0) < 0:
                return self.blocked_state("persisted_counter_invalid")
        for key in ("last_modem_reconnect", "last_usb_reset", "last_vbus_cycle", "last_tailscale_restart"):
            value = state.get(key, 0)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                return self.blocked_state("persisted_action_time_invalid")
        clocks = state.get("action_clocks", {})
        if not isinstance(clocks, dict) or any(not isinstance(c, dict) or type(c.get("monotonic")) not in (int, float) or not math.isfinite(c["monotonic"]) or c["monotonic"] < 0 or not isinstance(c.get("boot_id"), (str, type(None))) for c in clocks.values()):
            return self.blocked_state("persisted_action_clock_invalid")
        anchor = state.get("evaluation_clock")
        if anchor is not None and (not isinstance(anchor, dict) or any(type(anchor.get(k)) not in (int, float) or not math.isfinite(anchor[k]) or anchor[k] < 0 for k in ("wall", "monotonic"))):
            return self.blocked_state("persisted_evaluation_clock_invalid")
        budget_clock = state.get("budget_clock")
        if budget_clock is not None and (not isinstance(budget_clock, dict)
                or not isinstance(budget_clock.get("domain"), str)
                or any(type(budget_clock.get(k)) not in (int, float) or not math.isfinite(budget_clock[k]) or budget_clock[k] < 0 for k in ("wall", "monotonic"))):
            return self.blocked_state("persisted_budget_clock_invalid")
        state.setdefault("recovery", {"phase": "migrated", "action": None, "result": "legacy_unknown", "reasons": []})
        if not isinstance(state["recovery"], dict):
            return self.blocked_state("persisted_recovery_invalid")
        recovery = state["recovery"]
        if (recovery.get("phase") not in RECOVERY_PHASES
                or recovery.get("action") not in (None, "restart_tailscale", "reconnect_modem", "reset_modem_usb", "cycle_modem_vbus")
                or recovery.get("result") not in ("not_attempted", "legacy_unknown", "unknown", "interrupted_unknown", "skipped", "failed", "command_succeeded")
                or not isinstance(recovery.get("reasons"), list)
                or any(not isinstance(r, str) for r in recovery["reasons"])):
            return self.blocked_state("persisted_recovery_invalid")
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in state.get("last_healthy", {}).values()):
            return self.blocked_state("persisted_health_time_invalid")
        if state["recovery"].get("phase") == "action_in_progress":
            state["recovery"].update(phase="blocked", result="interrupted_unknown")
            state["last_action"] = {**state["recovery"], "historical": True}
            state["recovery_blocked"] = "interrupted_action_requires_manual_review"
        if state.get("schema_version", 1) < 3:
            state.setdefault("migration", {"source_schema": state.get("schema_version", 1),
                                           "previous_result": state["recovery"]["result"],
                                           "reason": "elapsed_budget_clock_migration"})
        state["schema_version"] = 3
        state.setdefault("network_failures", state.pop("general_failures", 0))
        state.setdefault("tailscale_failures", 0)
        state.setdefault("tailscaled_failures", 0)
        state.setdefault("modem_reconnects", [])
        state.setdefault("last_healthy", {})
        return state

    def blocked_state(self, reason):
        # Retain exact rejected bytes, including malformed JSON, inside the
        # replacement block record so evaluation cannot erase forensic evidence.
        try:
            rejected = base64.b64encode(Path(self.config.state_path).read_bytes()).decode("ascii")
        except OSError:
            rejected = None
        return {"rejected_state_bytes_base64": rejected,"schema_version": 3, "recovery_blocked": reason,
                "recovery": {"phase": "blocked", "action": None, "result": "unknown", "reasons": [reason]},
                "network_failures": 0, "tailscale_failures": 0, "tailscaled_failures": 0, "modem_reconnects": []}

    def state_signature(self):
        try:
            stat = Path(self.config.state_path).stat()
            return stat.st_ino, stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return None

    def save_state(self):
        path = Path(self.config.state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        with temporary.open("w") as handle:
            json.dump(self.state, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        self._state_signature = self.state_signature()
        descriptor = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def append_event(self, result: Dict[str, object]) -> None:
        path = Path(self.config.event_log_path)
        event = {
            "recovery": result["recovery"],
            "phase": result["phase"],
            "budget_reason": result["budget_reason"],
            "ts": self.now(),
            "mode": result["mode"],
            "gateway": result["gateway"],
            "general_connectivity": result["general_connectivity"],
            "internet_ping": result["internet_ping"],
            "cloud_reachability": result["cloud_reachability"],
            "exporter_health": result["exporter_health"],
            "tailscale_connectivity": result["tailscale_connectivity"],
            "tailscale_failures": result["tailscale_failures"],
            "tailscaled_failures": result["tailscaled_failures"],
            "network_failures": result["network_failures"],
            "throttled": result["throttled"],
            "warnings": result["warnings"],
            "actions": result["actions"],
            "evidence": result["evidence"],
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as handle:
                handle.write(json.dumps(event, sort_keys=True) + "\n")
        except Exception:
            self.state["last_event_log_error"] = f"failed to write {path}"

    @staticmethod
    def compact_output(output: str, max_length: int = 4000) -> Optional[str]:
        cleaned = (output or "").strip()
        if not cleaned:
            return None
        if len(cleaned) <= max_length:
            return cleaned
        return cleaned[:max_length] + "...[truncated]"

    @staticmethod
    def compact_tailscale_netcheck(output: str) -> Optional[object]:
        cleaned = (output or "").strip()
        if not cleaned:
            return None
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            return DtuWatchdog.compact_output(cleaned)
        if not isinstance(data, dict):
            return {"reason": "malformed"}
        keys = [
            "UDP",
            "IPv4",
            "IPv6",
            "ICMPv4",
            "MappingVariesByDestIP",
            "PreferredDERP",
            "CaptivePortal",
            "GlobalV4",
            "GlobalV6",
        ]
        return {key: data.get(key) for key in keys if key in data}

    @staticmethod
    def default_runner(command: List[str], timeout: int):
        return subprocess.run(command, timeout=timeout, capture_output=True, text=True)


def parse_args():
    parser = argparse.ArgumentParser(description="Observe or cautiously recover DTU connectivity")
    parser.add_argument("--state-path", default="/var/lib/huawei-exporter/dtu-watchdog-state.json")
    parser.add_argument("--event-log-path", default="/var/lib/huawei-exporter/dtu-watchdog-events.jsonl")
    parser.add_argument("--mode", choices=["observe", "auto"], default="observe")
    parser.add_argument("--networkmanager-connection")
    parser.add_argument("--gateway-ip", default="192.168.0.1")
    parser.add_argument("--exporter-health-url", default="http://127.0.0.1:8080/health")
    parser.add_argument("--tailscale-control-host", default="controlplane.tailscale.com")
    parser.add_argument("--usb-device")
    parser.add_argument("--usb-vendor")
    parser.add_argument("--usb-product")
    parser.add_argument("--modem-interface", default="eth1")
    parser.add_argument("--vbus-hub")
    parser.add_argument("--vbus-hub-vendor")
    parser.add_argument("--vbus-hub-product")
    return parser.parse_args()


def main():
    args = parse_args()
    result = DtuWatchdog(
        WatchdogConfig(
            state_path=args.state_path,
            event_log_path=args.event_log_path,
            mode=args.mode,
            networkmanager_connection=args.networkmanager_connection,
            gateway_ip=args.gateway_ip,
            exporter_health_url=args.exporter_health_url,
            tailscale_control_host=args.tailscale_control_host,
            cloud_probe_url=os.environ.get("INFLUXDB_URL"),
            usb_device=args.usb_device,
            usb_vendor=args.usb_vendor,
            usb_product=args.usb_product,
            modem_interface=args.modem_interface,
            vbus_hub=args.vbus_hub,
            vbus_hub_vendor=args.vbus_hub_vendor,
            vbus_hub_product=args.vbus_hub_product,
        )
    ).evaluate()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
