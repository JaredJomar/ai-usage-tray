import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
import requests
from pathlib import Path
from typing import Optional
from config import get_ca_bundle_path, get_codex_auth_path
from logger import Logger

STATUS_FRESH = "fresh"
STATUS_STALE = "stale"
STATUS_AUTH_REQUIRED = "auth_required"
STATUS_API_ERROR = "api_error"
STATUS_UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class FetchResult:
    """Outcome of one quota fetch attempt for display-safe UI status.

    ``status`` classifies the attempt; ``usage`` carries current data on
    success and any retained prior quota data after a failed refresh;
    ``last_success`` is the epoch time of the last successful quota fetch.
    """

    status: str
    usage: Optional[dict] = None
    last_success: Optional[float] = None
    detail: str = ""


@dataclass(frozen=True)
class ResetConsumeResult:
    status: str
    detail: str


class CodexProvider:
    API_URL = "https://chatgpt.com/backend-api/wham/usage"
    RESET_CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
    RESET_CREDITS_CONSUME_URL = RESET_CREDITS_URL + "/consume"
    USER_AGENT = "codex_cli_rs"
    USABLE_USAGE_KEYS = ("five_hour", "five_hour_reset", "seven_day", "seven_day_reset")
    WINDOW_SECONDS = {18_000: "five_hour", 604_800: "seven_day"}

    def __init__(self, cache):
        self._cache = cache

    def fetch(self) -> Optional[dict]:
        """Backward-compatible fetch returning usage data or None."""
        return self.fetch_result().usage

    def fetch_result(self) -> FetchResult:
        """Fetch quota data and classify the outcome for UI consumers."""
        entry = self._cache.get_entry("codex")
        if entry is not None and entry.fresh and "reset_credit_expiries" in entry.data:
            return FetchResult(STATUS_FRESH, entry.data, entry.saved_at, "Served from cache")

        auth_path = get_codex_auth_path()
        if not auth_path.exists():
            Logger.warn("codex", "Auth file not found: {}".format(auth_path))
            return self._fallback(STATUS_AUTH_REQUIRED, "Not logged in")

        try:
            with open(auth_path, "r") as f:
                auth = json.load(f)
        except Exception as e:
            Logger.error("codex", "Failed to read auth file: {}".format(e))
            return self._fallback(STATUS_AUTH_REQUIRED, "Login details unreadable")

        tokens = auth.get("tokens") if isinstance(auth, dict) else None
        if not isinstance(tokens, dict):
            Logger.warn("codex", "Auth file tokens malformed")
            return self._fallback(STATUS_AUTH_REQUIRED, "Login details unreadable")
        access_token = tokens.get("access_token")
        if not access_token:
            Logger.warn("codex", "No access token found")
            return self._fallback(STATUS_AUTH_REQUIRED, "No access token")

        headers = {
            "Authorization": "Bearer {}".format(access_token),
            "User-Agent": self.USER_AGENT,
        }
        try:
            resp = requests.get(
                self.API_URL,
                headers=headers,
                timeout=15,
                verify=get_ca_bundle_path() or True,
            )
        except Exception as e:
            Logger.error("codex", "Failed to fetch: {}".format(e))
            return self._fallback(STATUS_API_ERROR, "Network error")

        if resp.status_code == 401:
            Logger.warn("codex", "Token expired, attempting refresh")
            if self._refresh_token(auth, auth_path):
                return self.fetch_result()
            return self._fallback(STATUS_AUTH_REQUIRED, "Session expired")

        if resp.status_code != 200:
            Logger.error("codex", "API returned HTTP {}".format(resp.status_code))
            return self._fallback(STATUS_API_ERROR, "API returned HTTP {}".format(resp.status_code))

        try:
            data = resp.json()
        except Exception as e:
            Logger.error("codex", "Failed to parse response: {}".format(e))
            return self._fallback(STATUS_UNAVAILABLE, "Unexpected API response")

        usage = self._parse_usage(data)
        if not usage:
            return self._fallback(STATUS_UNAVAILABLE, "Unexpected API response")

        expiries = self._fetch_reset_credit_expiries(headers)
        usage["reset_credit_expiries"] = expiries
        usage["reset_credits_expires_at"] = expiries[0]["expires_at"] if expiries else None
        # Cache persistence is best-effort: a failed save must not erase
        # valid fetched data or escape as an exception.
        try:
            self._cache.save("codex", usage)
        except Exception as e:
            Logger.error("codex", "Failed to persist cache: {}".format(e))
        return FetchResult(STATUS_FRESH, usage, time.time(), "Updated from API")

    def consume_reset_credit(self, redeem_request_id: str, credit_id: Optional[str] = None) -> ResetConsumeResult:
        auth_path = get_codex_auth_path()
        try:
            with open(auth_path, "r") as f:
                auth = json.load(f)
        except Exception as error:
            Logger.error("codex", "Failed to read auth file for reset: {}".format(error))
            return ResetConsumeResult("auth_required", "Login details unreadable")

        tokens = auth.get("tokens") if isinstance(auth, dict) else None
        access_token = tokens.get("access_token") if isinstance(tokens, dict) else None
        if not access_token:
            return ResetConsumeResult("auth_required", "No access token")

        headers = {
            "Authorization": "Bearer {}".format(access_token),
            "User-Agent": self.USER_AGENT,
            "Content-Type": "application/json",
        }
        account_id = auth.get("account_id") or (tokens.get("account_id") if isinstance(tokens, dict) else None)
        if account_id:
            headers["ChatGPT-Account-Id"] = str(account_id)
        payload = {"redeem_request_id": redeem_request_id}
        if credit_id:
            payload["credit_id"] = credit_id
        try:
            response = requests.post(
                self.RESET_CREDITS_CONSUME_URL,
                headers=headers,
                json=payload,
                timeout=15,
                verify=get_ca_bundle_path() or True,
            )
        except Exception as error:
            Logger.error("codex", "Failed to consume reset credit: {}".format(error))
            return ResetConsumeResult("network_error", "Network error")
        if response.status_code == 401:
            return ResetConsumeResult("auth_required", "Session expired")
        if response.status_code != 200:
            Logger.warn("codex", "Reset-credit consume failed (HTTP {})".format(response.status_code))
            return ResetConsumeResult("api_error", "API returned HTTP {}".format(response.status_code))
        try:
            response_data = response.json()
        except ValueError:
            # The consume endpoint can complete the operation without a JSON
            # body. HTTP 200 is the service's success response in that case.
            response_data = None
        if not isinstance(response_data, dict):
            outcome = "reset"
        else:
            outcome = response_data.get("outcome")
            if outcome not in ("reset", "alreadyRedeemed"):
                # A successful HTTP response means the reset request was
                # accepted; refresh usage to show the resulting limits.
                outcome = "reset"
        try:
            self._cache.clear_provider("codex")
        except OSError as error:
            Logger.warn("codex", "Failed to invalidate usage cache after reset: {}".format(error))
        return ResetConsumeResult(outcome, "Reset request completed")

    def _fallback(self, status: str, detail: str) -> FetchResult:
        """Attach prior cached quota data to a failed refresh when usable."""
        entry = self._cache.get_entry("codex")
        if entry is not None and self._is_usable(entry.data):
            # API/network failures surface as stale data; a confirmed
            # authentication failure keeps its own status for the UI.
            if status in (STATUS_API_ERROR, STATUS_UNAVAILABLE):
                status = STATUS_STALE
            return FetchResult(status, entry.data, entry.saved_at, detail)
        return FetchResult(status, None, None, detail)

    @classmethod
    def _is_usable(cls, data: dict) -> bool:
        """Whether cached quota data has every field the UI renders directly."""
        return all(key in data for key in cls.USABLE_USAGE_KEYS)

    def _fetch_reset_credit_expiries(self, headers: dict) -> list[dict[str, str]]:
        try:
            response = requests.get(
                self.RESET_CREDITS_URL,
                headers=headers,
                timeout=15,
                verify=get_ca_bundle_path() or True,
            )
            if response.status_code != 200:
                Logger.warn("codex", "Reset-credit details unavailable (HTTP {})".format(response.status_code))
                return []
            return self._parse_reset_credit_expiries(response.json())
        except Exception:
            Logger.warn("codex", "Reset-credit details unavailable")
            return []

    def _refresh_token(self, auth: dict, auth_path: Path) -> bool:
        refresh_token = auth.get("tokens", {}).get("refresh_token")
        if not refresh_token:
            return False

        try:
            resp = requests.post(
                "https://auth.openai.com/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                },
                timeout=15,
                verify=get_ca_bundle_path() or True,
            )

            if resp.status_code != 200:
                Logger.error("codex", "Token refresh failed: HTTP {}".format(resp.status_code))
                return False

            token_data = resp.json()
            auth["tokens"]["access_token"] = token_data["access_token"]
            if "refresh_token" in token_data:
                auth["tokens"]["refresh_token"] = token_data["refresh_token"]
            auth["tokens"]["expires_at"] = time.time() + token_data.get("expires_in", 3600)

            auth_path.parent.mkdir(parents=True, exist_ok=True)
            with open(auth_path, "w") as f:
                json.dump(auth, f, indent=2)

            Logger.info("codex", "Token refreshed successfully")
            return True

        except Exception as e:
            Logger.error("codex", "Token refresh error: {}".format(e))
            return False

    def _parse_usage(self, data: dict) -> Optional[dict]:
        try:
            rl = data.get("rate_limit", {})
            if not isinstance(rl, dict):
                return None
            windows = {"five_hour": None, "seven_day": None}
            fallback_windows = []
            for role, fallback_key in (("primary_window", "five_hour"), ("secondary_window", "seven_day")):
                window = rl.get(role)
                if not isinstance(window, dict):
                    continue
                duration = window.get("limit_window_seconds")
                key = self.WINDOW_SECONDS.get(duration)
                if key is not None and windows[key] is None:
                    windows[key] = window
                elif duration is None:
                    fallback_windows.append((fallback_key, window))
            for fallback_key, window in fallback_windows:
                if windows[fallback_key] is None:
                    windows[fallback_key] = window
            credits = data.get("rate_limit_reset_credits")
            if not isinstance(credits, dict):
                credits = {}
            plan = data.get("plan_type", "unknown")

            def value_for(window_name: str, field: str):
                window = windows[window_name]
                value = window.get(field) if window is not None else None
                if field == "used_percent" and value is not None:
                    return float(value)
                return value if value is not None else ("" if field == "reset_at" else None)

            return {
                "five_hour": value_for("five_hour", "used_percent"),
                "five_hour_reset": value_for("five_hour", "reset_at"),
                "seven_day": value_for("seven_day", "used_percent"),
                "seven_day_reset": value_for("seven_day", "reset_at"),
                "reset_credits": credits.get("available_count", 0),
                "plan_type": plan,
            }
        except Exception as e:
            Logger.error("codex", "Failed to parse usage: {}".format(e))
            return None

    @staticmethod
    def _parse_reset_credit_expiries(
        data: object, now: Optional[datetime] = None,
    ) -> list[dict[str, str]]:
        if not isinstance(data, dict):
            return []
        credits = data.get("credits")
        if not isinstance(credits, list):
            return []
        current_time = now or datetime.now(timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)
        else:
            current_time = current_time.astimezone(timezone.utc)
        expiries = []
        for credit in credits:
            if not isinstance(credit, dict) or str(credit.get("status", "")).lower() != "available":
                continue
            expiry = CodexProvider._normalize_expiry(credit.get("expires_at"))
            if expiry is None or expiry <= current_time:
                continue
            expiry_text = expiry.isoformat().replace("+00:00", "Z")
            credit_id = str(credit.get("id") or expiry_text)
            expiries.append({"id": credit_id, "expires_at": expiry_text})
        return sorted(expiries, key=lambda credit: (credit["expires_at"], credit["id"]))

    @staticmethod
    def _normalize_expiry(value: object) -> Optional[datetime]:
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
                if not isfinite(value):
                    return None
                if abs(value) >= 100_000_000_000:
                    value /= 1000
                return datetime.fromtimestamp(value, tz=timezone.utc)
        except (TypeError, ValueError, OSError, OverflowError):
            return None
        return None
