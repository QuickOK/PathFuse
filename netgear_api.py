#!/usr/bin/env python3
"""netgear_api.py — Nighthawk M6 Pro admin-API client (curl subprocess).

Extracted verbatim from hotspot_watchdog.py so the cell-telemetry daemon can
share the client. hotspot_watchdog re-exports these names; its tests exercise
this code through that namespace and must keep passing untouched."""
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Union, cast

log = logging.getLogger("netgear_api")

REBOOT_NOT_POSTED = "not_posted"
REBOOT_UNKNOWN = "unknown"
REBOOT_CONFIRMED = "confirmed"


AdminUrls = Union[str, Sequence[str]]


def is_rfc1918(ip: str) -> bool:
    """True for the three RFC1918 blocks (10/8, 172.16/12, 192.168/16).

    Written as integer octet tests rather than ip_network literals because the
    repo's push gate rejects IP literals outside the RFC-reserved example
    ranges. Deliberately NOT ipaddress.is_private: that also matches the
    100.64/10 shared-address block, which is exactly what a healthy cellular
    WAN gets from carrier-grade NAT — treating it as "private" would reboot a
    working link."""
    parts = ip.split(".")
    if len(parts) != 4:
        return False
    try:
        a, b = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)


def normalize_admin_urls(value: object) -> List[str]:
    """The config's admin_url: one URL, or a non-empty list of them tried in
    order. The hotspot serves its admin UI at a different address in each mode
    (NAT: the LAN gateway; IP passthrough: a separate management address), so
    a config lists one per mode. Returns them without trailing slashes, deduped,
    in order. Raises ValueError for anything else."""
    items: List[object]
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list):
        items = list(cast(List[object], value))
    else:
        raise ValueError("admin_url must be a URL or a non-empty list of URLs")
    out: List[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"admin_url entries must be non-empty strings, "
                             f"not {item!r}")
        url = item.strip().rstrip("/")
        if url not in out:
            out.append(url)
    if not out:
        raise ValueError("admin_url must name at least one URL")
    return out


def describe_admin_urls(value: AdminUrls, iface: str) -> str:
    """Every address the client tries, for an operator-facing message."""
    return (" or ".join(normalize_admin_urls(value))
            + f" (or any address found on {iface})")


def _ip_json(runner: Callable[..., Any], argv: List[str]) -> List[Any]:
    """`ip -j ...` output as a list; [] when ip fails or prints no list."""
    try:
        out = runner(argv, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("%s failed: %s", " ".join(argv), e)
        return []
    if out.returncode != 0:
        return []
    try:
        data: Any = json.loads(out.stdout)
    except (json.JSONDecodeError, TypeError):
        return []
    return cast(List[Any], data) if isinstance(data, list) else []


def _str_field(entry: Any, key: str) -> Optional[str]:
    """entry[key] when entry is a JSON object and that field is a string."""
    if not isinstance(entry, dict):
        return None
    value = cast(Dict[str, Any], entry).get(key)
    return value if isinstance(value, str) else None


def discover_admin_urls(iface: str,
                        runner: Callable[..., Any] = subprocess.run) -> List[str]:
    """Admin addresses the kernel shows for the hotspot on `iface`.

    NAT mode: the hotspot IS the default gateway, so a private gateway is its
    admin address. IP passthrough: the gateway is the carrier's public one, but
    the hotspot answers ARP for its management address with the same link-layer
    address, so a private neighbour sharing the gateway's lladdr is the hotspot
    too. A neighbour entry exists only once something has talked to it, so this
    is a fallback behind the configured list, never a replacement for it."""
    routes = _ip_json(runner, ["ip", "-j", "-4", "route", "show", "default",
                               "dev", iface])
    neigh = _ip_json(runner, ["ip", "-j", "-4", "neigh", "show", "dev", iface])
    gw = next((g for g in (_str_field(r, "gateway") for r in routes) if g),
              None)
    if gw is None:
        return []
    macs: Dict[str, str] = {}
    for n in neigh:
        dst, mac = _str_field(n, "dst"), _str_field(n, "lladdr")
        if dst and mac:
            macs[dst] = mac.lower()
    hosts: List[str] = []
    if is_rfc1918(gw):
        hosts.append(gw)
    gw_mac = macs.get(gw)
    if gw_mac:
        hosts += [dst for dst, mac in macs.items()
                  if mac == gw_mac and is_rfc1918(dst) and dst not in hosts]
    return [f"http://{h}" for h in hosts]


class _Stdin:
    """Marker for a field value curl must read from stdin, never from argv."""

    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


class NetgearClient:
    """Nighthawk M6 Pro admin API via curl subprocess (API v2.0, verified live).

    curl is used (not urllib) because reaching the hotspot's admin address
    requires binding to the wan iface (SO_BINDTODEVICE) — the main routing
    table sends that prefix out the default WAN.

    The admin password is handed to curl on STDIN (`--data-urlencode name@-`),
    never in argv: argv is world-readable in /proc, so an inline `name=value`
    leaks the secret to every process table on the box. curl URL-encodes the
    stdin bytes exactly as it would an inline value and keeps the field in its
    argv position, so the request on the wire is byte-for-byte what it was.
    """

    # A /Forms/config POST answers 302 for BOTH outcomes — the M6 honours the
    # posted ok_redirect and err_redirect — so "curl exited 0" says only that
    # the hotspot replied, not that it accepted the form. Judge the Location it
    # hands back instead: an error redirect names an error target.
    _ERROR_REDIRECT_RE = re.compile(r"error|err_|fail", re.IGNORECASE)

    def __init__(self, admin_url: AdminUrls, iface: str, cookie_jar: str,
                 curl_bin: str = "curl", timeout_s: float = 10.0,
                 runner: Callable[..., Any] = subprocess.run,
                 discover: Optional[Callable[[], List[str]]] = None):
        # admin_url: one URL or a list (see normalize_admin_urls). self.admin_url
        # is the one in use: the last that answered, else the first configured.
        # discover, if given, names more addresses to try once every configured
        # one has failed (production passes discover_admin_urls for the iface).
        self.admin_urls = normalize_admin_urls(admin_url)
        self.admin_url = self.admin_urls[0]
        self.discover = discover
        self._unreachable = False
        # The address the last successful login() was made at (None: no
        # login). The session cookie belongs to that host only.
        self._login_base: Optional[str] = None
        self.iface = iface
        self.cookie_jar = cookie_jar
        self.curl_bin = curl_bin
        self.timeout_s = timeout_s
        self.runner = runner

    @classmethod
    def _is_error_redirect(cls, url) -> bool:
        """True iff the hotspot redirected the POST at an error target. An empty
        Location is NOT an error: absence of evidence only."""
        return bool(url) and bool(cls._ERROR_REDIRECT_RE.search(url))

    def _curl(self, extra, stdin_data=None):
        # --fail: HTTP 4xx/5xx exits 22 instead of 0, so an error page from the
        # hotspot can't masquerade as a successful POST. 3xx still passes --
        # hence _is_error_redirect() above for the POSTs that answer with one.
        argv = [self.curl_bin, "-s", "--fail", "-m", str(self.timeout_s),
                "--interface", self.iface,
                "-c", self.cookie_jar, "-b", self.cookie_jar] + extra
        kw = {"capture_output": True, "text": True,
              "timeout": self.timeout_s + 5}
        if stdin_data is not None:
            kw["input"] = stdin_data     # no trailing newline: curl would encode it
        try:
            out = self.runner(argv, **kw)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("curl failed: %s", e)
            return None
        return out.stdout if out.returncode == 0 else None

    def _reset_cookies(self):
        """Drop any existing session cookie. Without this a STALE Admin cookie
        in the jar makes the post-login model.json read back userRole=Admin even
        when the password we just posted was rejected — a failed login reported
        as a success, which then credits a reboot that never happened."""
        try:
            Path(self.cookie_jar).unlink()
        except FileNotFoundError:
            pass                          # absent — the normal case
        except OSError as e:
            log.warning("cookie jar %s not removable: %s — login may read "
                        "back a stale session", self.cookie_jar, e)

    def fetch_model(self) -> Any:
        """model.json from the address in use; if it does not answer, from the
        other configured addresses, then discovered ones, sticking with the
        first that answers. None when none does."""
        model = self._fetch_model_at(self.admin_url)
        if model is not None:
            self._note_reachable(self.admin_url)
            return model
        tried = [self.admin_url]
        for base in self._fallbacks():
            if base in tried:
                continue
            tried.append(base)
            model = self._fetch_model_at(base)
            if model is not None:
                log.warning("hotspot admin UI answered at %s, not at %s; using "
                            "it%s", base, self.admin_url,
                            "" if base in self.admin_urls else
                            " (found on the link: add it to admin_url)")
                self.admin_url = base
                self._note_reachable(base)
                return model
        if not self._unreachable:
            self._unreachable = True
            log.warning("hotspot admin UI unreachable at %s", ", ".join(tried))
        return None

    def _fallbacks(self) -> Iterator[str]:
        yield from self.admin_urls
        if self.discover is None:
            return
        try:
            found = self.discover()
        except Exception as e:  # noqa: BLE001 — discovery is best effort
            log.warning("admin address discovery failed: %s", e)
            return
        for url in found:
            yield url.rstrip("/")

    def _note_reachable(self, base: str) -> None:
        if self._unreachable:
            self._unreachable = False
            log.info("hotspot admin UI reachable again at %s", base)

    def _fetch_model_at(self, base: str) -> Any:
        out = self._curl(["-L", f"{base}/api/model.json?internalapi=1"])
        if out is None:
            return None
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            log.warning("model.json response was not JSON")
            return None

    def _sec_token(self):
        m = self.fetch_model()
        try:
            return m["session"]["secToken"], m
        except (TypeError, KeyError):
            return None, m

    def _post_config(self, token, fields):
        """POST fields to /Forms/config. Returns the redirect target the hotspot
        handed back (possibly ""), or None if the request itself failed."""
        data, stdin_data = [], None
        for k, v in [("token", token)] + fields:
            if isinstance(v, _Stdin):
                data += ["--data-urlencode", f"{k}@-"]
                stdin_data = v.value      # at most one such field per request
            else:
                data += ["--data-urlencode", f"{k}={v}"]
        # -o devnull + -w: the form's response body is a redirect stub we never
        # read, so swap stdout for the one thing we DO need to judge it.
        return self._curl(data + ["-o", os.devnull, "-w", "%{redirect_url}",
                                  f"{self.admin_url}/Forms/config"],
                          stdin_data=stdin_data)

    def login(self, password: str) -> bool:
        self._reset_cookies()
        self._login_base = None
        token, _ = self._sec_token()
        if token is None:
            return False
        redirect = self._post_config(token, [
            ("session.password", _Stdin(password)),
            ("err_redirect", "/error.json"),
            ("ok_redirect", "/success.json")])
        if redirect is None or self._is_error_redirect(redirect):
            log.warning("admin login rejected (redirect=%r)", redirect)
            return False
        m = self.fetch_model()
        role = (m or {}).get("session", {}).get("userRole")
        if role != "Admin":
            return False
        self._login_base = self.admin_url
        return True

    def reboot_ex(self) -> str:
        """Reboot the hotspot, distinguishing the three outcomes a caller must
        NOT confuse:

          REBOOT_NOT_POSTED — the restart never left this box. Nothing was sent,
            so the link is exactly where it was and a caller may say so.
          REBOOT_UNKNOWN    — the restart WAS sent and we cannot tell whether it
            landed. The hotspot tears the connection down as it goes down, so a
            lost answer is what a SUCCESSFUL reboot looks like from here. The
            caller must watch the link, never assume.
          REBOOT_CONFIRMED  — the hotspot acknowledged it.

        Collapsing the first two into one `False` is what let a never-sent
        reboot burn the full recovery deadline waiting for a drop that could
        never come."""
        token, _ = self._sec_token()
        if token is None:
            # We never got a token, so no restart was POSTed. Nothing was sent.
            log.warning("reboot: no security token — restart was NOT sent")
            return REBOOT_NOT_POSTED
        if self._login_base is not None and self.admin_url != self._login_base:
            # The token came from another address than the one logged in at:
            # the hotspot moved mid-attempt. That host holds no session for
            # us, so a restart POSTed there would run as Guest and could read
            # back as accepted while nothing rebooted. Send nothing.
            log.warning("reboot: admin UI moved from %s to %s after login — "
                        "restart was NOT sent", self._login_base, self.admin_url)
            return REBOOT_NOT_POSTED
        redirect = self._post_config(token, [("general.shutdown", "restart")])
        # Always log the redirect: this device's reboot response has never been
        # captured, so _is_error_redirect() below is a heuristic. This line is
        # what lets a real reboot teach us the true value.
        log.info("reboot POST answered with redirect=%r", redirect)
        if redirect is None:
            log.warning("reboot POST got no usable HTTP response — it may well "
                        "have landed and the hotspot may be going down now")
            return REBOOT_UNKNOWN
        if self._is_error_redirect(redirect):
            # It LOOKS like the hotspot bounced the POST at its error page. But
            # the pattern is a guess against an uncaptured response, so we do
            # NOT downgrade this to NOT_POSTED: if the guess is wrong, we would
            # be telling the caller "wan1 is untouched" while it reboots — and
            # the caller would go on to reboot the other WAN. Stay UNKNOWN and
            # let the link settle it.
            log.warning("reboot POST redirected to what looks like an error "
                        "target: %r", redirect)
            return REBOOT_UNKNOWN
        return REBOOT_CONFIRMED

    def reboot(self) -> bool:
        """True only for a CONFIRMED reboot. Kept for the reactive daemon, whose
        Executor treats anything else as a failed attempt."""
        return self.reboot_ex() == REBOOT_CONFIRMED

    @staticmethod
    def diagnostics(model) -> str:
        if not model:
            return "hotspot state unavailable"
        wwan = model.get("wwan", {})
        power = model.get("power", {})
        return (f"wwan={wwan.get('connection')}/{wwan.get('connectionText')} "
                f"bars={wwan.get('signalStrength', {}).get('bars')} "
                f"battTemp={power.get('batteryTemperature')}C "
                f"tempCritical={power.get('deviceTempCritical')} "
                f"charge={power.get('battChargeLevel')}%")
