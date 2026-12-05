"""
System tray manager with Omarchy-style UI
"""
import ctypes
import os
import sys
import subprocess
import threading
import time
import webbrowser
import winreg
from datetime import datetime, timezone, timedelta
from math import isfinite
from pathlib import Path
from typing import Optional
from PIL import Image, ImageDraw
import pystray

from config import AppConfig, load_config, save_config
from cache import CacheManager
from analytics_cache import save_cached_token_usage_records
from local_codex import read_opencode_token_usage_records, read_token_usage_records
from providers.codex import (
    CodexProvider,
    FetchResult,
    STATUS_API_ERROR,
    STATUS_AUTH_REQUIRED,
    STATUS_FRESH,
    STATUS_STALE,
)
from logger import Logger
from auth import AuthManager

REGISTRY_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "AIUsageTray"


class TrayManager:
    TOOLTIP_MAX_LENGTH = 127
    STATUS_TICK_SECONDS = 30
    ANALYTICS_REFRESH_MIN_SECONDS = 300

    _codex_data: Optional[dict] = None
    _refreshing: bool = False
    _last_fetch: Optional[FetchResult] = None
    _last_notify_time: datetime = datetime.min
    _last_notified_level: Optional[str] = None

    def __init__(self, config: AppConfig):
        self._config = config
        self._cache = CacheManager(config.cache_ttl_seconds)
        self._codex = CodexProvider(self._cache)
        self._auth = AuthManager()
        
        self._codex_data: Optional[dict] = None
        self._refreshing = False
        self._last_fetch: Optional[FetchResult] = None
        self._last_notify_time = datetime.min
        self._last_notified_level: Optional[str] = None  # resend only on level change
        self._credit_alerts_sent: set[tuple[str, str, int]] = set()
        self._credit_alert_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._analytics_refresh_lock = threading.Lock()
        self._window_launch_lock = threading.Lock()
        self._last_dashboard_launch = 0.0
        
        self._tray_icon: Optional[pystray.Icon] = None
        self._running = False

    @staticmethod
    def _is_auto_start_enabled() -> bool:
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_RUN_KEY, 0, winreg.KEY_READ)
            winreg.QueryValueEx(key, APP_NAME)
            winreg.CloseKey(key)
            return True
        except FileNotFoundError:
            return False
        except Exception:
            return False

    @staticmethod
    def _set_auto_start(enable: bool):
        try:
            exe_path = sys.executable
            if getattr(sys, 'frozen', False):
                exe_path = '"{}"'.format(sys.executable)
            else:
                exe_path = '"{}" "{}"'.format(sys.executable, str(Path(__file__).parent / "main.py"))

            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_RUN_KEY, 0, winreg.KEY_SET_VALUE)
            if enable:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, exe_path)
                Logger.info("tray", "Auto-start enabled: {}".format(exe_path))
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                    Logger.info("tray", "Auto-start disabled")
                except FileNotFoundError:
                    pass
            winreg.CloseKey(key)
        except Exception as e:
            Logger.error("tray", "Failed to set auto-start: {}".format(e))

    def run(self):
        self._running = True

        if self._config.launch_on_startup and not self._is_auto_start_enabled():
            self._set_auto_start(True)

        icon = self._create_icon()
        auto_start_checked = self._is_auto_start_enabled()
        menu = pystray.Menu(
            pystray.MenuItem("Show Dashboard", self._on_show_dashboard, default=True),
            pystray.MenuItem("Refresh Now", self._on_refresh),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Login to Codex", self._on_login_codex),
            pystray.MenuItem("Settings", self._on_show_settings),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Launch on Startup",
                self._on_toggle_auto_start,
                checked=lambda item: self._is_auto_start_enabled()
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open Log Folder", self._on_open_log_folder),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self._on_quit)
        )
        
        self._tray_icon = pystray.Icon(
            "ai-usage",
            icon=icon,
            title="Codex Usage Tray - Loading...",
            menu=menu
        )
        
        self._refresh_analytics_cache_async()
        threading.Thread(target=self._refresh_loop, daemon=True).start()
        threading.Thread(target=self._refresh_usage, daemon=True).start()
        
        self._tray_icon.run()
    
    def _refresh_loop(self):
        next_refresh = time.monotonic() + self._config.refresh_interval_seconds
        analytics_interval = max(
            self.ANALYTICS_REFRESH_MIN_SECONDS,
            self._config.refresh_interval_seconds,
        )
        next_analytics_refresh = time.monotonic() + analytics_interval
        while self._running:
            time.sleep(self.STATUS_TICK_SECONDS)
            if not self._running:
                break
            try:
                if time.monotonic() >= next_refresh:
                    self._refresh_usage()
                    next_refresh = time.monotonic() + self._config.refresh_interval_seconds
                else:
                    self._update_status_display()
                if time.monotonic() >= next_analytics_refresh:
                    self._refresh_analytics_cache_async()
                    next_analytics_refresh = time.monotonic() + analytics_interval
            except Exception as error:
                Logger.error("tray", "Refresh loop tick failed: {}".format(error))

    def _refresh_analytics_cache_async(self) -> None:
        lock = getattr(self, "_analytics_refresh_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._analytics_refresh_lock = lock
        if not lock.acquire(blocking=False):
            return
        threading.Thread(
            target=self._refresh_analytics_cache,
            args=(lock,),
            daemon=True,
        ).start()

    @staticmethod
    def _refresh_analytics_cache(lock: threading.Lock) -> None:
        try:
            records = tuple(sorted(
                read_token_usage_records() + read_opencode_token_usage_records(),
                key=lambda item: item.timestamp,
            ))
            save_cached_token_usage_records(records)
            Logger.info("analytics", "Background cache updated with {} token records".format(len(records)))
        except Exception as error:
            Logger.error("analytics", "Background cache refresh failed: {}".format(error))
        finally:
            lock.release()

    def _ensure_refresh_lock(self) -> threading.Lock:
        lock = getattr(self, "_refresh_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._refresh_lock = lock
        return lock

    def _refresh_usage(self):
        lock = self._ensure_refresh_lock()
        if not lock.acquire(blocking=False):
            Logger.info("tray", "Usage refresh already in flight; skipping")
            return
        try:
            self._run_refresh()
        finally:
            lock.release()

    def _run_refresh(self):
        succeeded = False
        result: Optional[FetchResult] = None
        self._refreshing = True
        try:
            Logger.info("main", "Refreshing usage data...")
            self._update_tooltip()

            if self._config.codex_enabled:
                result = self._normalize_failed_result(self._codex.fetch_result())
                self._last_fetch = result
                succeeded = result.status == STATUS_FRESH
                if result.usage is not None:
                    self._codex_data = result.usage

            if succeeded:
                Logger.info("main", "Usage data refreshed successfully")
            else:
                Logger.info("main", "Usage refresh finished without new data")
        except Exception as e:
            Logger.error("main", "Failed to refresh: {}".format(e))
            self._last_fetch = self._failure_result("Unexpected error: {}".format(e))
            succeeded = False
        finally:
            self._refreshing = False
            self._update_icon()
            self._update_tooltip()
            if succeeded and self._config.notifications_enabled:
                self._check_notifications()

    def _failure_result(self, detail: str) -> FetchResult:
        """Build a fetch result for an unexpected refresh exception."""
        if self._codex_data:
            last_success = self._last_fetch.last_success if self._last_fetch else None
            return FetchResult(STATUS_STALE, self._codex_data, last_success, detail)
        return FetchResult(STATUS_API_ERROR, None, None, detail)

    def _normalize_failed_result(self, result: FetchResult) -> FetchResult:
        """Attach prior in-memory quota to a failed result that carries none."""
        if result.usage is not None or not self._codex_data:
            return result
        last_success = self._last_fetch.last_success if self._last_fetch else None
        if result.status == STATUS_AUTH_REQUIRED:
            return FetchResult(STATUS_AUTH_REQUIRED, self._codex_data, last_success, result.detail)
        return FetchResult(STATUS_STALE, self._codex_data, last_success, result.detail)

    def _update_status_display(self):
        """Advance the tooltip's status age without performing a network fetch."""
        if self._config.notifications_enabled:
            self._check_reset_credit_notifications(datetime.now(timezone.utc))
        if self._last_fetch is None and not self._codex_data:
            return
        if getattr(self, "_tray_icon", None) is None:
            return
        try:
            self._update_tooltip()
        except Exception as error:
            Logger.error("tray", "Status update failed: {}".format(error))
    
    def _update_icon(self):
        icon = self._create_icon()
        self._tray_icon.icon = icon
    
    def _update_tooltip(self):
        tooltip = self._build_tooltip()
        self._tray_icon.title = tooltip[:self.TOOLTIP_MAX_LENGTH]
    
    def _build_tooltip(self) -> str:
        if not self._codex_data:
            if self._is_auth_required():
                hint = "Right-click > Login"
            else:
                hint = "Right-click > Refresh Now"
            return "Codex Usage\n{}\nNo data\n{}".format(self._status_line(), hint)

        raw_h5 = self._codex_data.get("five_hour")
        raw_h7 = self._codex_data.get("seven_day")
        h5 = int(raw_h5) if isinstance(raw_h5, (int, float)) else None
        h7 = int(raw_h7) if isinstance(raw_h7, (int, float)) else None
        r5 = self._format_countdown(self._codex_data["five_hour_reset"])
        r7 = self._format_countdown(self._codex_data["seven_day_reset"])
        header = "CODEX USAGE"
        color_5h = self._usage_meter_profile(h5, "five_hour")[1] if h5 is not None else "unavailable"
        color_7d = self._usage_meter_profile(h7, "seven_day")[1] if h7 is not None else "unavailable"
        colors_line = "COLORS 5h {}/7d {}".format(color_5h, color_7d)
        row_5h = self._format_usage_row("5h", h5, r5) if h5 is not None else "5h | Not available"
        row_7d = self._format_usage_row("7d", h7, r7) if h7 is not None else "7d | Not available"
        compact_row_5h = (
            "5h [{}] {}% · {}".format(self._get_compact_progress_bar(h5), h5, r5.split()[0])
            if h5 is not None else "5h Not available"
        )
        compact_row_7d = (
            "7d [{}] {}% · {}".format(self._get_compact_progress_bar(h7), h7, r7.split()[0])
            if h7 is not None else "7d Not available"
        )

        credits = self._codex_data.get("reset_credits")
        if isinstance(credits, bool) or not isinstance(credits, (int, float)):
            credits = len(self._credit_expiries())
        credits = max(0, int(credits))
        credits_label = (
            "1 reset available" if credits == 1
            else "{} resets available".format(credits)
        )
        credits_line = credits_label
        nearest_expiry = self._nearest_credit_expiry()
        if nearest_expiry:
            credits_line += " · expires {}".format(self._format_countdown(nearest_expiry))

        variants = self._status_variants()
        for status in variants:
            for reset_line in (credits_line, credits_label):
                for first_row, second_row in (
                    (row_5h, row_7d), (compact_row_5h, compact_row_7d),
                ):
                    candidate = "\n".join([
                        status, header, first_row, second_row, reset_line, colors_line,
                    ])
                    if len(candidate) <= self.TOOLTIP_MAX_LENGTH:
                        return candidate

        # The status leads the tooltip, so Windows truncation preserves it.
        return "\n".join([
            variants[-1], header, compact_row_5h, compact_row_7d,
            credits_label, colors_line,
        ])[:self.TOOLTIP_MAX_LENGTH]

    def _status_variants(self) -> list[str]:
        """Status strings richest-first so trimming never loses the most useful form."""
        variants = [self._status_line()]
        compact = self._status_line(compact=True)
        if compact != variants[0]:
            variants.append(compact)
        return variants

    def _status_line(self, compact: bool = False) -> str:
        """Concise refresh status plus last-success age for the tooltip."""
        if self._refreshing:
            return "Refreshing…"
        result = self._last_fetch
        if result is None:
            return "Loading…"
        age = self._format_age(result.last_success)
        if result.status == STATUS_FRESH:
            return "Updated {}".format(age) if age else "Updated"
        if result.status == STATUS_STALE:
            return "Stale · {}".format(age) if age else "Stale"
        if result.status == STATUS_AUTH_REQUIRED:
            if age and not compact:
                return "Login required · {}".format(age)
            if age:
                return "Login · {}".format(age)
            return "Login required"
        if result.status == STATUS_API_ERROR:
            return "Refresh failed"
        return "Unavailable"

    def _is_auth_required(self) -> bool:
        if self._refreshing:
            return False
        result = self._last_fetch
        return result is not None and result.status == STATUS_AUTH_REQUIRED

    @staticmethod
    def _format_age(timestamp: Optional[float]) -> Optional[str]:
        if timestamp is None:
            return None
        try:
            age = time.time() - timestamp
        except (TypeError, ValueError):
            return None
        if not isfinite(age):
            return None
        seconds = max(0, int(age))
        if seconds < 60:
            return "now"
        minutes = seconds // 60
        if minutes < 60:
            return "{}m ago".format(minutes)
        hours = minutes // 60
        if hours < 24:
            return "{}h ago".format(hours)
        return "{}d ago".format(hours // 24)

    def _format_usage_row(self, period: str, percentage: int, reset: str) -> str:
        return "{:<2} | [{}] | {:>3}% | reset {}".format(
            period,
            self._get_progress_bar(percentage),
            percentage,
            reset,
        )

    def _get_progress_bar(self, percentage: float) -> str:
        filled = int(percentage / 100.0 * 6)
        filled = max(0, min(6, filled))
        return "#" * filled + "-" * (6 - filled)

    @staticmethod
    def _get_compact_progress_bar(percentage: float) -> str:
        filled = max(0, min(4, int(percentage / 100.0 * 4)))
        return "#" * filled + "-" * (4 - filled)
    
    def _format_countdown(self, timestamp) -> str:
        reset_time = self._parse_timestamp(timestamp)
        if reset_time is None:
            return "-"
        diff = reset_time - datetime.now(timezone.utc)

        if diff.total_seconds() <= 0:
            return "expired"

        days = diff.days
        hours = diff.seconds // 3600
        minutes = (diff.seconds % 3600) // 60

        if days > 0:
            return "{}d {}h".format(days, hours)
        if hours > 0:
            return "{}h {}m".format(hours, minutes)
        if minutes > 0:
            return "{}m".format(minutes)
        return "< 1m"

    @staticmethod
    def _parse_timestamp(value: object) -> Optional[datetime]:
        try:
            if isinstance(value, bool) or value is None:
                return None
            if isinstance(value, str):
                value = value.strip()
                if not value:
                    return None
                try:
                    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    value = float(value)
                else:
                    if timestamp.tzinfo is None:
                        return timestamp.replace(tzinfo=timezone.utc)
                    return timestamp.astimezone(timezone.utc)
            if isinstance(value, (int, float)):
                if abs(value) >= 100_000_000_000:
                    value /= 1000
                return datetime.fromtimestamp(value, tz=timezone.utc)
        except (TypeError, ValueError, OSError, OverflowError):
            return None
        return None

    def _credit_expiries(self) -> list[tuple[str, str, datetime]]:
        if not self._codex_data:
            return []
        entries = self._codex_data.get("reset_credit_expiries", [])
        if not isinstance(entries, list):
            entries = []
        if not entries and self._codex_data.get("reset_credits_expires_at"):
            entries = [{"expires_at": self._codex_data["reset_credits_expires_at"]}]
        valid_expiries = []
        for entry in entries:
            if isinstance(entry, dict):
                expiry_text = entry.get("expires_at")
                credit_id = str(entry.get("id") or expiry_text)
            else:
                expiry_text = entry
                credit_id = str(expiry_text)
            expiry = self._parse_timestamp(expiry_text)
            if expiry is None or expiry <= datetime.now(timezone.utc):
                continue
            valid_expiries.append((credit_id, str(expiry_text), expiry))
        return sorted(valid_expiries, key=lambda entry: (entry[2], entry[0]))

    def _nearest_credit_expiry(self) -> Optional[str]:
        expiries = self._credit_expiries()
        return expiries[0][1] if expiries else None
    
    def _check_notifications(self):
        if not self._codex_data:
            return

        self._check_reset_credit_notifications(datetime.now(timezone.utc))
        now = datetime.now()
        cooldown = timedelta(minutes=self._config.notify_cooldown_minutes)
        if now - self._last_notify_time < cooldown:
            return

        usage = self._codex_data.get("five_hour")
        if not isinstance(usage, (int, float)) or not isfinite(usage):
            return
        if usage >= self._config.notify_critical_threshold:
            current_level = "critical"
        elif usage >= self._config.notify_warn_threshold:
            current_level = "normal"
        else:
            # Usage dropped below both thresholds: reset so next spike triggers again
            self._last_notified_level = None
            return

        if current_level == getattr(self, '_last_notified_level', None):
            # Already notified for this level; stay quiet until it changes
            return

        self._send_notification("codex", usage, current_level)
        self._last_notified_level = current_level
        self._last_notify_time = datetime.now()

    def _check_reset_credit_notifications(self, now: datetime) -> None:
        if not self._config.notifications_enabled:
            return
        cache = getattr(self, "_cache", None)
        if cache is not None:
            entry = cache.get_entry("codex")
            if entry is None:
                return
            self._codex_data = entry.data
        credits = (self._codex_data or {}).get("reset_credits")
        if not isinstance(credits, (int, float)) or isinstance(credits, bool) or credits <= 0:
            return
        with self._credit_alert_lock:
            thresholds = sorted((
                self._config.reset_credit_notify_60_minutes,
                self._config.reset_credit_notify_30_minutes,
                self._config.reset_credit_notify_15_minutes,
                self._config.reset_credit_notify_5_minutes,
            ))
            expiries = self._credit_expiries()
            for credit_id, expiry_text, expiry in expiries:
                minutes_remaining = (expiry - now).total_seconds() / 60
                if minutes_remaining <= 0:
                    continue
                threshold = next(
                    (value for value in thresholds if minutes_remaining <= value),
                    None,
                )
                if threshold is None:
                    continue
                alert_key = (credit_id, expiry_text, threshold)
                if alert_key in self._credit_alerts_sent:
                    continue
                self._send_credit_notification(threshold, minutes_remaining)
                self._credit_alerts_sent.add(alert_key)

    def _send_notification(self, provider: str, usage: float, urgency: str):
        Logger.info("main", "ALERT: {} usage at {}% ({})".format(provider.upper(), int(usage), urgency))
        self._send_native_notification(
            "{} usage is at {}% ({})".format(provider.upper(), int(usage), urgency),
            "AI Usage Tray",
        )

    def _send_credit_notification(self, threshold: int, minutes_remaining: float) -> None:
        Logger.info("main", "ALERT: Codex reset credit expires within {} minutes".format(threshold))
        self._send_native_notification(
            "Reset expires in {} minutes".format(
                max(1, int(minutes_remaining)), threshold,
            ),
            "Codex reset credit expiry",
        )

    def _send_native_notification(self, message: str, title: str) -> None:
        supports_notifications = self._tray_icon is not None and (
            getattr(self._tray_icon, "HAS_NOTIFICATION", False)
            or getattr(pystray.Icon, "HAS_NOTIFICATION", False)
        )
        if not supports_notifications:
            Logger.info("main", "Native notifications are unavailable; alert logged")
            return
        try:
            self._tray_icon.notify(message, title)
        except Exception as error:
            Logger.warn("main", "Native notification failed: {}".format(error))
    
    def _create_icon(self) -> Image.Image:
        # pystray serializes this 256px source as a multi-resolution ICO so
        # Windows can select a crisp frame for each taskbar scale.
        size = 256
        image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        usage = self._codex_data or {}
        meters = ((12, "five_hour"), (132, "seven_day"))
        for x, key in meters:
            raw = usage.get(key)
            value = float(raw) if isinstance(raw, (int, float)) and isfinite(raw) else None
            if value is None:
                color = (128, 139, 150)
            else:
                color, _ = self._usage_meter_profile(value, key)
            # Broad gauges remain legible when Windows selects the 16px frame.
            draw.rounded_rectangle(
                [x, 8, x + 112, 248], radius=22,
                fill=(18, 28, 34, 255), outline=(229, 239, 240, 255), width=8,
            )
            draw.line([x + 32, 28, x + 80, 28], fill=(229, 239, 240, 255), width=8)
            if value is not None:
                fill_height = round(194 * max(0.0, min(100.0, value)) / 100)
                if fill_height:
                    draw.rounded_rectangle(
                        [x + 16, 232 - fill_height, x + 96, 232], radius=14,
                        fill=color + (255,),
                    )

        return image

    @staticmethod
    def _usage_meter_profile(
        value: float, window: str,
    ) -> tuple[tuple[int, int, int], str]:
        """Return a window-specific progressive color and its tooltip name."""
        percentage = max(0.0, min(100.0, value))
        ramps = {
            "five_hour": (
                (0, (32, 200, 236), "teal"),
                (35, (62, 139, 255), "blue"),
                (65, (153, 105, 255), "violet"),
                (85, (238, 82, 139), "rose"),
                (100, (245, 74, 92), "red"),
            ),
            "seven_day": (
                (0, (48, 214, 163), "green"),
                (35, (145, 211, 77), "lime"),
                (65, (218, 201, 65), "yellow"),
                (85, (255, 160, 57), "orange"),
                (100, (231, 91, 58), "copper"),
            ),
        }
        ramp = ramps[window]
        start_index = max(
            index for index, stop in enumerate(ramp) if percentage >= stop[0]
        )
        start_stop = ramp[start_index]
        end_stop = ramp[min(start_index + 1, len(ramp) - 1)]
        span = end_stop[0] - start_stop[0]
        progress = (percentage - start_stop[0]) / span if span else 0.0
        color = tuple(
            round(start_stop[1][channel] + (end_stop[1][channel] - start_stop[1][channel]) * progress)
            for channel in range(3)
        )
        return color, start_stop[2]
    
    def _on_refresh(self, icon, item):
        self._refresh_analytics_cache_async()
        threading.Thread(target=self._refresh_usage, daemon=True).start()

    def _launch_window(self, argument: str):
        with self._window_launch_lock:
            now = time.monotonic()
            if argument == "--dashboard" and now - self._last_dashboard_launch < 5:
                Logger.info("tray", "Dashboard launch debounced")
                return
            if argument == "--dashboard":
                self._last_dashboard_launch = now
            extra_arguments = []
            if argument == "--dashboard":
                cursor_position = self._get_cursor_position()
                if cursor_position:
                    extra_arguments = [
                        "--dashboard-x={}".format(cursor_position[0]),
                        "--dashboard-y={}".format(cursor_position[1]),
                    ]
            if getattr(sys, "frozen", False):
                command = [sys.executable, argument, *extra_arguments]
            else:
                command = [sys.executable, str(Path(__file__).parent / "main.py"), argument, *extra_arguments]
            try:
                child_log = self._open_child_log() if argument == "--dashboard" else None
                process = subprocess.Popen(
                    command,
                    stderr=child_log,
                    stdout=subprocess.DEVNULL if child_log is not None else None,
                    env=self._child_environment(),
                )
                if argument == "--dashboard":
                    threading.Thread(
                        target=self._retry_window_launch,
                        args=(process, command),
                        daemon=True,
                    ).start()
            except OSError as error:
                Logger.error("tray", "Failed to open window: {}".format(error))

    @staticmethod
    def _child_environment() -> dict[str, str]:
        environment = os.environ.copy()
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        return environment

    @staticmethod
    def _open_child_log():
        try:
            log_dir = Path.home() / "AppData" / "Local" / "AI-Usage-Tray" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            return open(log_dir / "dashboard-child.log", "ab")
        except OSError:
            return None

    @staticmethod
    def _retry_window_launch(process, command: list[str]) -> None:
        for delay in (2, 5, 10):
            time.sleep(delay)
            if process.poll() is None:
                return
            if process.poll() == 0:
                return
            Logger.warn("tray", "Dashboard exited during startup; retrying")
            try:
                child_log = TrayManager._open_child_log()
                process = subprocess.Popen(
                    command,
                    stderr=child_log,
                    stdout=subprocess.DEVNULL if child_log is not None else None,
                    env=TrayManager._child_environment(),
                )
            except OSError as error:
                Logger.error("tray", "Dashboard retry failed: {}".format(error))
                return
        if process.poll() not in (None, 0):
            Logger.error("tray", "Dashboard failed to start after retries; see dashboard-child.log")

    @staticmethod
    def _get_cursor_position() -> Optional[tuple[int, int]]:
        class Point(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        point = Point()
        try:
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
                return point.x, point.y
        except (AttributeError, OSError) as error:
            Logger.warn("tray", "Could not read cursor position: {}".format(error))
        return None

    def _on_show_dashboard(self, icon, item):
        self._launch_window("--dashboard")

    def _on_show_settings(self, icon, item):
        self._launch_window("--settings")
    
    def _on_login_codex(self, icon, item):
        def on_result(success, message):
            Logger.info("tray", "Codex login result: {}".format(message))
        threading.Thread(
            target=lambda: self._auth.login_codex(on_result),
            daemon=True
        ).start()
    
    def _on_toggle_auto_start(self, icon, item):
        current = self._is_auto_start_enabled()
        enabled = not current
        self._set_auto_start(enabled)
        self._config.launch_on_startup = enabled
        save_config(self._config)

    def _on_open_log_folder(self, icon, item):
        log_dir = Path.home() / "AppData" / "Local" / "AI-Usage-Tray" / "logs"
        if log_dir.exists():
            subprocess.Popen(["explorer", str(log_dir)])
        else:
            Logger.warn("tray", "Log folder not found: {}".format(log_dir))

    def _on_quit(self, icon, item):
        self._running = False
        icon.stop()
