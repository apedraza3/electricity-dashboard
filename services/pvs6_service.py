import logging
import re

import requests

logger = logging.getLogger(__name__)


class PVS6Service:
    """Client for SunPower PVS6 local API.

    Firmware 2025.10.x (build 61846) removed the legacy CGI DeviceList endpoint
    (it now returns 403 forever). Site totals and per-device data moved to the
    ``/vars?match=<path>&fmt=obj`` API, which returns a flat {full-path: value}
    dict of strings. This client reads ``/vars`` first and falls back to the old
    ``DeviceList`` path for pre-2025 firmware.

    Auth: GET ``/auth?login`` as HTTP Basic ``ssm_owner`` / last 5 of the PVS
    serial returns a JSON ``{"session": "<token>"}``. The unit also sets a
    ``Secure; HttpOnly`` cookie, which ``requests`` will NOT resend over plain
    http, so the token is kept and sent as an explicit ``Cookie`` header. The
    serial is learned unauthenticated from ``/sys/info`` (or from DeviceList on
    old firmware) and saved via ``on_serial``.
    """

    DEVICE_LIST_PATH = "/cgi-bin/dl_cgi?Command=DeviceList"

    def __init__(self, host="", port=80, use_https=False, serial="", on_serial=None):
        self.host = host
        self.port = port
        self.use_https = use_https
        self._timeout = 10
        self.serial = serial or ""
        self._on_serial = on_serial
        self._session = requests.Session()
        self._token = ""

    @property
    def base_url(self):
        scheme = "https" if self.use_https else "http"
        if (not self.use_https and self.port == 80) or (self.use_https and self.port == 443):
            return f"{scheme}://{self.host}"
        return f"{scheme}://{self.host}:{self.port}"

    @property
    def is_configured(self):
        return bool(self.host)

    def update_config(self, host, port, use_https):
        """Update connection settings."""
        self.host = host
        self.port = port
        self.use_https = use_https

    # ---- auth ----

    def _cookie_header(self):
        return {"Cookie": "session=" + self._token} if self._token else {}

    def _save_serial(self, serial):
        if serial and serial != self.serial:
            self.serial = serial
            if self._on_serial:
                try:
                    self._on_serial(serial)
                except Exception as e:
                    logger.warning("Could not save PVS6 serial: %s", e)

    def _learn_serial_from_info(self):
        """New firmware exposes the serial unauthenticated at /sys/info."""
        try:
            resp = self._session.get(self.base_url + "/vars?match=/sys/info&fmt=obj",
                                     timeout=self._timeout, verify=False)
            if not resp.ok:
                return
            body = resp.json()
        except (requests.RequestException, ValueError):
            return
        d = body.get("vars", body) if isinstance(body, dict) else {}
        if isinstance(d, dict):
            self._save_serial(self._val(d, "/serialnum"))

    def _login(self) -> bool:
        if len(self.serial) < 5:
            self._learn_serial_from_info()
        if len(self.serial) < 5:
            logger.error("PVS6 requires login but its serial is unknown")
            return False
        try:
            resp = self._session.get(self.base_url + "/auth?login", timeout=self._timeout,
                                     verify=False, auth=("ssm_owner", self.serial[-5:]))
        except requests.RequestException as e:
            logger.error("PVS6 login error: %s", e)
            return False
        if not resp.ok:
            logger.error("PVS6 login failed: HTTP %s", resp.status_code)
            return False
        try:
            self._token = (resp.json() or {}).get("session", "") or ""
        except ValueError:
            self._token = ""
        if not self._token:
            logger.error("PVS6 login returned no session token")
            return False
        logger.info("PVS6 login succeeded")
        return True

    @staticmethod
    def _vars_needs_auth(resp) -> bool:
        # Without the cookie /vars livedata returns 400 (errorcode 0x0040); an
        # expired token gives 401/403. /sys/info needs no auth and returns 200.
        if resp.status_code in (400, 401, 403):
            return True
        try:
            body = resp.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("status") in (400, 401, 403)

    # ---- /vars (2025+ firmware) ----

    @staticmethod
    def _val(d, suffix):
        """Value from a flat {full-path: value} dict whose key ends with suffix."""
        for k, v in d.items():
            if k.endswith(suffix):
                return v
        return ""

    @classmethod
    def _num(cls, d, suffix):
        """Numeric value by key suffix; NaN or non-numeric -> None."""
        raw = cls._val(d, suffix)
        try:
            f = float(raw)
        except (TypeError, ValueError):
            return None
        if f != f:  # NaN
            return None
        return f

    def _vars(self, match):
        """GET /vars?match=<match>&fmt=obj as a flat {path: value} dict.

        Sends the session token explicitly and logs in / retries once if the
        firmware demands auth. Returns the dict, or None on failure.
        """
        if not self.is_configured:
            return None
        url = self.base_url + "/vars?match=" + match + "&fmt=obj"
        try:
            resp = self._session.get(url, headers=self._cookie_header(),
                                     timeout=self._timeout, verify=False)
            if self._vars_needs_auth(resp) and self._login():
                resp = self._session.get(url, headers=self._cookie_header(),
                                         timeout=self._timeout, verify=False)
            if not resp.ok:
                logger.error("PVS6 /vars %s failed: HTTP %s", match, resp.status_code)
                return None
            body = resp.json()
        except (requests.RequestException, ValueError) as e:
            logger.error("PVS6 /vars %s error: %s", match, e)
            return None
        if isinstance(body, dict):
            inner = body.get("vars", body)
            if isinstance(inner, dict):
                return inner
        return None

    def _livedata(self):
        """Site totals from /vars /sys/livedata (2025+ firmware).

        Returns {"production_w","net_grid_w","consumption_w",
                 "production_kwh","net_grid_kwh","consumption_kwh"} or None.
        net_grid is positive when importing from the grid.
        """
        d = self._vars("/sys/livedata")
        if not d:
            return None
        pv = self._num(d, "/pv_p")
        net = self._num(d, "/net_p")
        load = self._num(d, "/site_load_p")
        if pv is None and net is None and load is None:
            return None
        pv = pv or 0.0
        net = net or 0.0
        if load is None:
            load = pv + net  # house load = solar + net grid import
        return {
            "production_w": pv * 1000,
            "net_grid_w": net * 1000,
            "consumption_w": load * 1000,
            "production_kwh": self._num(d, "/pv_en"),
            "net_grid_kwh": self._num(d, "/net_en"),
            "consumption_kwh": self._num(d, "/site_load_en"),
        }

    # ---- legacy DeviceList (pre-2025 firmware) fallback ----

    @staticmethod
    def _needs_auth(resp) -> bool:
        if resp.status_code in (401, 403):
            return True
        try:
            body = resp.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("status") in (401, 403)

    def _learn_serial(self, devices):
        supervisor = next((d for d in devices if d.get("DEVICE_TYPE") == "PVS"), {})
        self._save_serial(supervisor.get("SERIAL") or "")

    def _get_device_list(self):
        """GET DeviceList, logging in once and retrying if auth is demanded.
        Returns (response, logged_in)."""
        url = self.base_url + self.DEVICE_LIST_PATH
        resp = self._session.get(url, timeout=self._timeout, verify=False)
        if self._needs_auth(resp) and self._login():
            return self._session.get(url, timeout=self._timeout, verify=False), True
        return resp, False

    def _fetch_devices(self):
        if not self.is_configured:
            return None
        try:
            resp, _ = self._get_device_list()
            if resp.ok:
                data = resp.json()
                if data.get("result") == "succeed":
                    devices = data.get("devices", [])
                    self._learn_serial(devices)
                    return devices
            logger.debug("PVS6 DeviceList unavailable: HTTP %s", resp.status_code)
        except Exception as e:
            logger.debug("PVS6 DeviceList error: %s", e)
        return None

    def _find_meter(self, devices, meter_type):
        for dev in devices:
            if dev.get("TYPE") == meter_type:
                return dev
        return None

    def _meter_power_w(self, meter):
        if not meter:
            return 0
        try:
            return float(meter.get("p_3phsum_kw", 0)) * 1000
        except (ValueError, TypeError):
            return 0

    # ---- public API ----

    def is_available(self):
        """Check if the PVS6 is reachable and returning data."""
        return self.get_both() is not None

    def get_production(self):
        """Solar production. Returns {"power_w", "energy_today_wh"} or None."""
        live = self._livedata()
        if live is not None:
            return {"power_w": live["production_w"], "energy_today_wh": 0}
        devices = self._fetch_devices()
        if devices is None:
            return None
        meter = self._find_meter(devices, "PVS5-METER-P")
        if not meter:
            logger.warning("PVS6: no production meter found")
            return None
        return {"power_w": self._meter_power_w(meter), "energy_today_wh": 0}

    def get_consumption(self):
        """Net grid flow (the consumption meter reads net loadside, not total
        house). Positive = importing. Returns {"power_w", "energy_today_wh"} or None."""
        live = self._livedata()
        if live is not None:
            return {"power_w": live["net_grid_w"], "energy_today_wh": 0}
        devices = self._fetch_devices()
        if devices is None:
            return None
        meter = self._find_meter(devices, "PVS5-METER-C")
        if not meter:
            logger.warning("PVS6: no consumption meter found")
            return None
        return {"power_w": self._meter_power_w(meter), "energy_today_wh": 0}

    def get_both(self):
        """Production and TOTAL house consumption in one read.

        Returns {"production_w", "consumption_w", "production_today_wh",
                 "consumption_today_wh"}, or None if the PVS6 didn't answer.
        Callers must treat None as "no data", never as 0 W.
        """
        live = self._livedata()
        if live is not None:
            return {
                "production_w": live["production_w"],
                "consumption_w": live["consumption_w"],
                "production_today_wh": 0,
                "consumption_today_wh": 0,
                # The meter's own running totals (kWh since install). Saved by the
                # collector so the energy across a gap in the readings is still known.
                "counters": {k: live.get(k) for k in ("production_kwh", "net_grid_kwh",
                                                      "consumption_kwh")},
            }
        # Legacy firmware fallback: C meter is NET_CONSUMPTION_LOADSIDE (net grid);
        # total house = solar + net grid.
        devices = self._fetch_devices()
        if devices is None:
            return None
        prod_meter = self._find_meter(devices, "PVS5-METER-P")
        cons_meter = self._find_meter(devices, "PVS5-METER-C")
        if not prod_meter or not cons_meter:
            logger.warning("PVS6: production or consumption meter missing from DeviceList")
            return None
        production_w = self._meter_power_w(prod_meter)
        net_grid_w = self._meter_power_w(cons_meter)
        return {
            "production_w": production_w,
            "consumption_w": production_w + net_grid_w,
            "production_today_wh": 0,
            "consumption_today_wh": 0,
        }

    def get_inverters(self):
        """Per-inverter (per-panel) data. Returns a list of dicts."""
        d = self._vars("/sys/devices/inverter")
        if d:
            by_idx = {}
            for k, v in d.items():
                m = re.search(r"/inverter/(\d+)/(.+)$", k)
                if m:
                    by_idx.setdefault(m.group(1), {})[m.group(2)] = v
            out = []
            for i in sorted(by_idx, key=lambda x: int(x)):
                f = by_idx[i]

                def num(field, fields=f):
                    try:
                        val = float(fields.get(field, 0))
                    except (TypeError, ValueError):
                        return 0.0
                    return 0.0 if val != val else val

                out.append({
                    "serial": f.get("sn", ""),
                    "panel": f.get("sn", ""),
                    "power_w": num("p3phsumKw") * 1000,
                    "lifetime_kwh": num("ltea3phsumKwh"),
                    "voltage_v": num("vln3phavgV"),
                    "temp_c": num("tHtsnkDegc"),
                    "state": "working",
                })
            if out:
                return out
        # Legacy fallback
        devices = self._fetch_devices()
        if devices is None:
            return []
        inverters = []
        for dev in devices:
            if dev.get("TYPE") != "SOLARBRIDGE":
                continue
            try:
                inverters.append({
                    "serial": dev.get("SERIAL", ""),
                    "panel": dev.get("PANEL", ""),
                    "power_w": float(dev.get("p_3phsum_kw", 0)) * 1000,
                    "lifetime_kwh": float(dev.get("ltea_3phsum_kwh", 0)),
                    "voltage_v": float(dev.get("vln_3phavg_v", 0)),
                    "temp_c": float(dev.get("t_htsnk_degc", 0)),
                    "state": dev.get("STATE", "unknown"),
                })
            except (ValueError, TypeError):
                continue
        return inverters

    def get_system_info(self):
        """PVS6 supervisor info. Returns {"serial","model","firmware","uptime_min"} or None."""
        d = self._vars("/sys/info")
        if d:
            return {
                "serial": self._val(d, "/serialnum"),
                "model": self._val(d, "/model"),
                "firmware": self._val(d, "/sw_rev") or self._val(d, "/fwrev"),
                "uptime_min": 0,
            }
        devices = self._fetch_devices()
        if devices is None:
            return None
        for dev in devices:
            if dev.get("DEVICE_TYPE") == "PVS":
                return {
                    "serial": dev.get("SERIAL", ""),
                    "model": dev.get("MODEL", ""),
                    "firmware": dev.get("SWVER", ""),
                    "uptime_min": int(dev.get("dl_uptime", 0)),
                }
        return None

    def probe(self) -> dict:
        """One real request for the settings page's Test Connection button.

        Returns {"ok": bool, "message": str, "status_code": int|None}.
        """
        if not self.is_configured:
            return {"ok": False, "message": "No PVS6 IP address set", "status_code": None}
        # New firmware: /sys/info needs no auth; livedata needs a login.
        info = self._vars("/sys/info")
        if info:
            fw = self._val(info, "/sw_rev") or self._val(info, "/fwrev") or "unknown"
            if self._livedata() is not None:
                return {"ok": True, "status_code": 200,
                        "message": f"Connected: live data OK (firmware {fw})"}
            hint = ("serial unknown, so the dashboard can't log in" if len(self.serial) < 5
                    else "login with the serial was rejected")
            return {"ok": False, "status_code": 403,
                    "message": f"Reached PVS6 (firmware {fw}) but live data needs login and {hint}"}
        # Legacy DeviceList fallback
        try:
            resp, logged_in = self._get_device_list()
        except requests.RequestException as e:
            return {"ok": False, "message": f"Not reachable: {type(e).__name__}", "status_code": None}
        if self._needs_auth(resp):
            hint = ("serial unknown, so the dashboard can't log in" if len(self.serial) < 5
                    else "login with the serial was rejected")
            return {"ok": False, "status_code": 403,
                    "message": f"403: PVS6 firmware requires login and {hint}"}
        if not resp.ok:
            return {"ok": False, "message": f"HTTP {resp.status_code}", "status_code": resp.status_code}
        try:
            devices = resp.json().get("devices", [])
        except ValueError:
            return {"ok": False, "message": "Reply was not JSON", "status_code": resp.status_code}
        self._learn_serial(devices)
        meters = [d.get("TYPE") for d in devices if d.get("TYPE") in ("PVS5-METER-P", "PVS5-METER-C")]
        supervisor = next((d for d in devices if d.get("DEVICE_TYPE") == "PVS"), {})
        build = supervisor.get("SWVER") or "unknown"
        via = ", logged in" if logged_in else ""
        if len(meters) < 2:
            return {"ok": False, "status_code": resp.status_code,
                    "message": f"Connected{via}, but production/consumption meters missing (firmware {build})"}
        return {"ok": True, "status_code": resp.status_code,
                "message": f"Connected{via}: {len(devices)} devices, both meters (firmware {build})"}
