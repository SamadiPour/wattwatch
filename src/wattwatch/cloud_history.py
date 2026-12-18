"""Import history from the vendor cloud (the WattSeek / MAXHUB Solar web app) into wattwatch's database.

The cloud keeps every periodic upload of the stick (one reading about every 5 minutes) from the day the
inverter was added. Its *History data* page reads them a day at a time from

    GET <host>/apis/common/proxy/sysApiCommon/analysis/device/<inverter id>/history/day/<YYYY-MM-DD>

which answers ``{"code": "000200", "data": [{"name", "unit", "timeValues": [{"<local time>": "<value>"}]}]}``.
The series names come in the session's language (Chinese or English, whatever the ``x-locale`` header asks), so
both are mapped. This module maps those series onto
wattwatch's keys and stores them as readings with ``source = "cloud"``, skipping any time wattwatch already
has a reading for, so it can fill the time before wattwatch was set up or a gap later.

The cloud sits behind a load balancer that pins a client to one backend with a cookie (`acw_tc`); a login
session only exists on the backend that made it. So the client keeps cookies like a browser, and sends its
session token as the `x-auth-token` cookie, as the web app does.

Reading the cloud needs the account's login (the same as the web app's; the password is sent as its MD5,
as the web app does, and never stored) or a session token copied from a logged-in browser (the
``x-auth-token`` cookie). wattwatch only reads: it never sends anything but these GET requests and the login.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import http.cookiejar
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator
from typing import Any
from zoneinfo import ZoneInfo

from .protocol import registers

DEFAULT_HOST = "https://solar-eur.maxhub.com"
API = "/apis/common/proxy/sysApiCommon"

# The cloud's series -> wattwatch keys. Its "output" values are the inverter's load registers here, and it
# shows grid power with the opposite sign (negative while importing).
SERIES: dict[str, str] = {
    "电网电压": "grid_voltage", "电网电流": "grid_current", "电网频率": "grid_frequency", "电网功率": "grid_power",
    "输出电压": "load_voltage", "输出电流": "load_current", "输出频率": "load_frequency",
    "输出有功功率": "load_power", "输出视在功率": "load_apparent_power", "输出百分比": "load_percentage",
    "电池电压": "battery_voltage", "电池电流": "battery_current", "电池容量百分比": "battery_soc",
    "电池功率": "battery_power",
    "PV1电压": "pv1_voltage", "PV1电流": "pv1_current", "PV1功率": "pv1_power",
    "PV2电压": "pv2_voltage", "PV2电流": "pv2_current", "PV2功率": "pv2_power",
    "BMS-单芯最高温度": "bms_cell_temperature_max", "BMS-实时SOC": "bms_soc_realtime", "BMS-平均SOH": "bms_soh",
    "BMS-最大充电电流": "bms_charge_current_limit", "BMS-最大放电电流": "bms_discharge_current_limit",
    "当日市电馈网电量": "grid_feed_in_today", "当月市电馈网电量": "grid_feed_in_month",
    "当年市电馈网电量": "grid_feed_in_year", "总市电馈网电量": "grid_feed_in_total",
    "当日市电用电量": "grid_import_today", "当月市电用电量": "grid_import_month",
    "当年市电用电量": "grid_import_year", "总市电用电量": "grid_import_total",
    "当日输出电量": "output_energy_today", "当月输出电量": "output_energy_month",
    "当年输出电量": "output_energy_year", "总输出电量": "output_energy_total",
    "当日光伏发电量": "pv_generation_today", "当月光伏发电量": "pv_generation_month",
    "当年光伏发电量": "pv_generation_year", "总光伏发电量": "pv_generation_total",
}
# The same series as the web app names them in English.
SERIES_EN: dict[str, str] = {
    "Grid voltage": "grid_voltage", "Grid current": "grid_current", "Grid frequency": "grid_frequency",
    "Grid power": "grid_power",
    "Output voltage": "load_voltage", "Output current": "load_current", "Output frequency": "load_frequency",
    "Output active power": "load_power", "Output apparent power": "load_apparent_power",
    "Output percentage": "load_percentage",
    "Battery voltage": "battery_voltage", "Battery current": "battery_current",
    "Battery capacity(Percentage)": "battery_soc", "Battery power": "battery_power",
    "PV1 voltage": "pv1_voltage", "PV1 current": "pv1_current", "PV1 power": "pv1_power",
    "PV2 voltage": "pv2_voltage", "PV2 current": "pv2_current", "PV2 power": "pv2_power",
    "BMS-Single core maximum temperature": "bms_cell_temperature_max", "BMS-Real time SOC": "bms_soc_realtime",
    "BMS-Average SOH": "bms_soh", "BMS-Maximum charging current": "bms_charge_current_limit",
    "BMS-Maximum discharge current": "bms_discharge_current_limit",
    "Electricity fed into grid of the day": "grid_feed_in_today",
    "Electricity fed into grid of the month": "grid_feed_in_month",
    "Electricity fed into grid of the year": "grid_feed_in_year",
    "Total electricity fed into grid": "grid_feed_in_total",
    "Electricity purchased of the day": "grid_import_today", "Electricity purchased of the month": "grid_import_month",
    "Electricity purchased of the year": "grid_import_year", "Total electricity purchased": "grid_import_total",
    "Electricity outputed of the day": "output_energy_today",
    "Electricity outputed of the month": "output_energy_month",
    "Electricity outputed of the year": "output_energy_year", "Total electricity outputed": "output_energy_total",
    "PV power generation of the day": "pv_generation_today", "PV power generation of the month": "pv_generation_month",
    "PV power generation of the year": "pv_generation_year", "Total PV power generation": "pv_generation_total",
}


def _norm(name: str) -> str:
    return "".join(str(name).split()).lower()


KEYS: dict[str, str] = {_norm(k): v for k, v in {**SERIES, **SERIES_EN}.items()}
NEGATE = frozenset({"grid_power"})
INTEGERS = frozenset({"grid_power", "load_power", "load_apparent_power", "battery_power", "pv1_power",
                      "pv2_power", "battery_soc", "bms_soc_realtime", "bms_soh"})
SKIP_NEAR = 150.0  # a cloud reading within this many seconds of a stored one is already covered
PAUSE = 0.5  # seconds between day requests, to be gentle with the vendor's servers


class CloudError(Exception):
    pass


def _number(text: Any) -> float | None:
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if v == v else None  # NaN -> None


def parse_day(series: list[dict[str, Any]], tz: dt.tzinfo) -> list[dict[str, Any]]:
    """One day's history answer (its ``data`` list) as readings, oldest first."""
    rows: dict[str, dict[str, Any]] = {}
    for s in series:
        key = KEYS.get(_norm(s.get("name", "")))
        if key is None:
            continue
        for item in s.get("timeValues") or []:
            for stamp, raw in item.items():
                v = _number(raw)
                if v is None:
                    continue
                if key in NEGATE:
                    v = -v
                v = round(v) if key in INTEGERS else round(v, 3) + 0.0
                rows.setdefault(stamp, {})[key] = v
    out: list[dict[str, Any]] = []
    for stamp in sorted(rows):
        try:
            local = dt.datetime.strptime(stamp.strip()[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
        except ValueError:
            continue
        if registers.powered_down(rows[stamp]):
            continue  # the inverter switching off: grid, battery and PV all at 0 V
        out.append({"ts": local.timestamp(), "source": "cloud", **rows[stamp]})
    return out


def unknown_names(series: list[dict[str, Any]]) -> list[str]:
    return [str(s.get("name")) for s in series if _norm(s.get("name", "")) not in KEYS]


def not_covered(readings: Iterable[dict[str, Any]], stored: list[float],
                near: float = SKIP_NEAR) -> Iterator[dict[str, Any]]:
    """The readings with no stored reading within ``near`` seconds (``stored`` sorted ascending)."""
    import bisect
    for r in readings:
        i = bisect.bisect_left(stored, r["ts"] - near)
        if i < len(stored) and stored[i] <= r["ts"] + near:
            continue
        yield r


class CloudClient:
    """The few read-only calls the import needs, with the web app's own login."""

    def __init__(self, host: str = DEFAULT_HOST, token: str = "", timeout: float = 25.0,
                 pause: float | None = None) -> None:
        self.host = host.rstrip("/")
        if not self.host.startswith(("http://", "https://")):
            self.host = "https://" + self.host
        self.timeout = timeout
        self.pause = PAUSE if pause is None else pause
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.token = ""
        if token:
            self.set_token(token)

    def set_token(self, token: str) -> None:
        """Use a session token: as the x-auth-token cookie (what the cloud reads) and header."""
        self.token = token
        domain = urllib.parse.urlsplit(self.host).hostname or ""
        self.jar.set_cookie(http.cookiejar.Cookie(
            0, "x-auth-token", token, None, False, domain, False, False, "/", True, False, None, False, None, None,
            {}))

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        headers = {"Content-Type": "application/json", "x-locale": "en", "Accept": "application/json",
                   "User-Agent": "wattwatch import-cloud"}
        if self.token:
            headers["x-auth-token"] = self.token
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.host + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                payload = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise CloudError("the cloud refused the session (log in again or use a fresh token)") from e
            raise CloudError(f"HTTP {e.code} from {path.split('?')[0]}") from e
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            raise CloudError(f"cannot reach {self.host}: {e}") from e
        code = payload.get("code")
        if payload.get("status") in (401, "010000") or code == "010000":
            raise CloudError("the cloud refused the session (log in again or use a fresh token)")
        if code not in (None, "000200") or payload.get("status") not in (None, 0):
            raise CloudError(str(payload.get("msg") or payload.get("message") or payload)[:200])
        return payload.get("data", payload)

    def login(self, username: str, password: str) -> None:
        md5 = hashlib.md5(password.encode()).hexdigest()
        hint = "wrong account or password, or the site wants a captcha: then use --token"
        try:
            data = self._call("POST", "/apis/account/login/by/password",
                              {"username": username.strip(), "password": md5})
        except CloudError as e:
            raise CloudError(f"login failed: {e} ({hint})") from e
        token = data.get("token") if isinstance(data, dict) else None
        if not token:
            raise CloudError(f"login failed ({hint})")
        self.set_token(token)
        self._call("GET", "/apis/account/user?url=%2Fpages%2Fweb%2Fhome%2Findex")  # what the web app does next

    @staticmethod
    def _items(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for k in ("data", "records", "list", "rows"):
                if isinstance(data.get(k), list):
                    return data[k]
        return []

    def inverters(self) -> list[dict[str, Any]]:
        """Every inverter of the account: deviceId, deviceSn, plantId, plantName, createTime."""
        out = []
        for plant in self._items(self._call("GET", f"{API}/plant/page?current=1&pageSize=99")):
            pid = plant.get("plantId")
            q = urllib.parse.urlencode({"current": 1, "pageSize": 99, "plantId": pid})
            for dev in self._items(self._call("GET", f"{API}/device/page?{q}")):
                if str(dev.get("deviceType", "")).upper() == "INVERTER":
                    out.append({**dev, "plantId": pid, "plantName": plant.get("plantName"),
                                "plantCreateTime": plant.get("createTime")})
        return out

    def day(self, device_id: str, day: dt.date) -> list[dict[str, Any]]:
        data = self._call("GET", f"{API}/analysis/device/{device_id}/history/day/{day.isoformat()}")
        if self.pause:
            time.sleep(self.pause)
        return data if isinstance(data, list) else []


def first_day(created: str | None, fallback: dt.date) -> dt.date:
    """The date in a cloud timestamp like '2026-12-14 12:24:39(UTC+03:30)'."""
    try:
        return dt.date.fromisoformat(str(created)[:10])
    except ValueError:
        return fallback


def days(start: dt.date, end: dt.date) -> Iterator[dt.date]:
    d = start
    while d <= end:
        yield d
        d += dt.timedelta(days=1)


def local_tz(name: str | None) -> dt.tzinfo:
    if name:
        return ZoneInfo(name)
    return dt.datetime.now().astimezone().tzinfo or dt.UTC
