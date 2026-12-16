"""The hotspot's admin address moves with its mode: NAT mode serves the admin UI
at the LAN gateway, IP passthrough at a separate management address. The client
must follow it on its own: configured addresses first, then addresses the kernel
shows on the wan link, and it must stick with whichever answered."""
import json
import logging
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List

import pytest

import cell_telemetry as CT
import hotspot_watchdog as W
import netgear_api as N

FIXTURE = (Path(__file__).parent / "fixtures" / "m6_model.json").read_text()
ADMIN = FIXTURE.replace('"Guest"', '"Admin"')

A = "http://10.1.1.1"       # e.g. the NAT-mode LAN gateway
B = "http://10.3.3.1"       # e.g. the passthrough management address
D = "http://10.9.9.1"       # an address only discovery knows


class UrlRunner:
    """curl stand-in: answers per host; hosts not in `up` fail like a timeout."""

    def __init__(self, up: Iterable[str], body: str = FIXTURE) -> None:
        self.up: Dict[str, str] = dict.fromkeys(up, body)
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str], **kw: Any) -> "subprocess.CompletedProcess[str]":
        self.calls.append(argv)
        url = argv[-1]
        for host, body in self.up.items():
            if url.startswith(host + "/"):
                # a /Forms/config POST answers with its (empty) redirect target
                out = "" if "/Forms/" in url else body
                return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(argv, 28, stdout="", stderr="")

    def hosts(self) -> List[str]:
        return [a[-1].split("/api/")[0].split("/Forms/")[0] for a in self.calls]


def test_fetch_model_falls_back_to_next_configured_address_and_sticks() -> None:
    r = UrlRunner([B])
    c = N.NetgearClient([A, B], "wan1", "/tmp/jar", runner=r)
    assert c.fetch_model()["session"]["secToken"] == "FIXTURETOKEN123"
    assert c.admin_url == B
    assert c.fetch_model() is not None
    assert r.hosts() == [A, B, B]              # second fetch goes straight to B


def test_fetch_model_returns_to_first_address_when_mode_flips_back() -> None:
    r = UrlRunner([B])
    c = N.NetgearClient([A, B], "wan1", "/tmp/jar", runner=r)
    c.fetch_model()
    r.up = {A: FIXTURE}                        # modem left passthrough
    assert c.fetch_model() is not None
    assert c.admin_url == A


def test_discovery_runs_only_after_every_configured_address_fails() -> None:
    seen: List[int] = []

    def discover() -> List[str]:
        seen.append(1)
        return [A, D]                          # A is a duplicate: not retried

    r = UrlRunner([D])
    c = N.NetgearClient([A, B], "wan1", "/tmp/jar", runner=r, discover=discover)
    assert c.fetch_model() is not None
    assert seen == [1] and c.admin_url == D
    assert r.hosts() == [A, B, D]

    seen.clear()
    r2 = UrlRunner([A])
    c2 = N.NetgearClient([A, B], "wan1", "/tmp/jar", runner=r2, discover=discover)
    assert c2.fetch_model() is not None and seen == []


def test_all_addresses_down_returns_none_and_keeps_current() -> None:
    r = UrlRunner([])
    c = N.NetgearClient([A, B], "wan1", "/tmp/jar", runner=r, discover=lambda: [D])
    assert c.fetch_model() is None
    assert c.admin_url == A
    assert r.hosts() == [A, B, D]


def test_discover_that_raises_counts_as_finding_nothing() -> None:
    def boom() -> List[str]:
        raise OSError("no ip binary")

    c = N.NetgearClient([A], "wan1", "/tmp/jar", runner=UrlRunner([]), discover=boom)
    assert c.fetch_model() is None


def test_reboot_after_failover_posts_to_the_address_that_answered() -> None:
    r = UrlRunner([B])
    c = N.NetgearClient([A, B], "wan1", "/tmp/jar", runner=r)
    assert c.reboot_ex() == N.REBOOT_CONFIRMED
    post = r.calls[-1]
    assert post[-1] == f"{B}/Forms/config"


def test_login_after_failover_uses_one_host_throughout(tmp_path: Path) -> None:
    r = UrlRunner([B], ADMIN)
    c = N.NetgearClient([A, B], "wan1", str(tmp_path / "jar"), runner=r)
    assert c.login("pw") is True
    assert r.hosts() == [A, B, B, B]           # probe A, then model/POST/model on B


def test_unreachable_is_logged_once_per_outage(caplog: pytest.LogCaptureFixture) -> None:
    r = UrlRunner([])
    c = N.NetgearClient([A, B], "wan1", "/tmp/jar", runner=r)
    with caplog.at_level(logging.INFO, logger="netgear_api"):
        c.fetch_model()
        c.fetch_model()
        r.up = {B: FIXTURE}
        c.fetch_model()
        r.up = {}
        c.fetch_model()
    msgs = [rec.getMessage() for rec in caplog.records]
    down = [m for m in msgs if "unreachable" in m]
    assert len(down) == 2                      # once per outage, not per poll
    assert A in down[0] and B in down[0]
    assert any("answered at " + B in m for m in msgs)


def test_single_string_url_still_works_and_trailing_slash_is_dropped() -> None:
    c = N.NetgearClient(A + "/", "wan1", "/tmp/jar", runner=UrlRunner([A]))
    assert c.admin_url == A and c.admin_urls == [A]
    assert c.fetch_model() is not None


@pytest.mark.parametrize("bad", [[], [""], ["  "], [A, 5], 5, None, {"u": A}])
def test_normalize_admin_urls_rejects_bad_values(bad: object) -> None:
    with pytest.raises(ValueError):
        N.normalize_admin_urls(bad)


def test_normalize_admin_urls_dedupes_in_order() -> None:
    assert N.normalize_admin_urls([B + "/", A, B]) == [B, A]


# -- discovery from the kernel's view of the wan link --------------------------

MODEM = "34:98:b5:00:00:01"


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def ip_runner(route: List[Dict[str, Any]], neigh: List[Dict[str, Any]],
              rc: int = 0) -> Runner:
    def run(argv: List[str], **kw: Any) -> "subprocess.CompletedProcess[str]":
        out = route if "route" in argv else neigh
        return subprocess.CompletedProcess(argv, rc, stdout=json.dumps(out), stderr="")
    return run


def test_discover_nat_mode_uses_private_gateway() -> None:
    route = [{"dst": "default", "gateway": "10.1.1.1", "dev": "wan1"}]
    neigh = [{"dst": "10.1.1.1", "lladdr": MODEM, "state": ["REACHABLE"]}]
    assert N.discover_admin_urls("wan1", runner=ip_runner(route, neigh)) == [A]


def test_discover_passthrough_uses_private_neighbours_of_the_modem() -> None:
    route = [{"dst": "default", "gateway": "198.51.100.30", "dev": "wan1"}]
    neigh = [{"dst": "198.51.100.30", "lladdr": MODEM.upper(), "state": ["DELAY"]},
             {"dst": "10.3.3.1", "lladdr": MODEM, "state": ["STALE"]},
             {"dst": "10.4.4.4", "lladdr": "aa:bb:cc:dd:ee:ff", "state": ["STALE"]},
             {"dst": "10.5.5.5", "state": ["FAILED"]}]
    assert N.discover_admin_urls("wan1", runner=ip_runner(route, neigh)) == [B]


def test_discover_finds_nothing_on_bad_ip_output() -> None:
    assert N.discover_admin_urls("wan1", runner=ip_runner([], [], rc=1)) == []

    def garbage(argv: List[str], **kw: Any) -> "subprocess.CompletedProcess[str]":
        return subprocess.CompletedProcess(argv, 0, stdout="not json", stderr="")
    assert N.discover_admin_urls("wan1", runner=garbage) == []

    def broken(argv: List[str], **kw: Any) -> "subprocess.CompletedProcess[str]":
        raise OSError("no ip")
    assert N.discover_admin_urls("wan1", runner=broken) == []


def test_discover_public_gateway_without_known_mac_finds_nothing() -> None:
    route = [{"dst": "default", "gateway": "198.51.100.30", "dev": "wan1"}]
    neigh = [{"dst": "10.3.3.1", "lladdr": MODEM, "state": ["STALE"]}]
    assert N.discover_admin_urls("wan1", runner=ip_runner(route, neigh)) == []


# -- config: admin_url may be a list in both daemons ---------------------------

def _wd_cfg(tmp_path: Path, admin_url: Any) -> str:
    raw = {"admin_url": admin_url, "secret_path": str(tmp_path / "s")}
    p = tmp_path / "wd.json"
    p.write_text(json.dumps(raw))
    return str(p)


def test_watchdog_config_accepts_a_list_and_rejects_an_empty_one(tmp_path: Path) -> None:
    assert W.load_config(_wd_cfg(tmp_path, [A, B])).admin_url == [A, B]
    with pytest.raises(ValueError):
        W.load_config(_wd_cfg(tmp_path, []))


def test_cell_telemetry_config_accepts_a_list_and_rejects_an_empty_one(tmp_path: Path) -> None:
    p = tmp_path / "ct.json"
    p.write_text(json.dumps({"admin_url": [A, B]}))
    assert CT.load_config(str(p)).admin_url == [A, B]
    p.write_text(json.dumps({"admin_url": []}))
    with pytest.raises(ValueError):
        CT.load_config(str(p))


def test_watchdog_unreachable_message_names_every_address(tmp_path: Path) -> None:
    cfg = W.load_config(_wd_cfg(tmp_path, [A, B]))
    msg = N.describe_admin_urls(cfg.admin_url, cfg.iface)
    assert A in msg and B in msg and "wan1" in msg


def test_reboot_is_not_sent_to_an_address_that_was_never_logged_in(tmp_path: Path) -> None:
    # Login lands on A; A stops answering before the restart, so the token
    # fetch fails over to B, which holds no session. A restart POSTed there
    # would run as Guest and could read back as "issued" while nothing
    # rebooted: report it as never sent instead, and send nothing to B.
    r = UrlRunner([A], ADMIN)
    c = N.NetgearClient([A, B], "wan1", str(tmp_path / "jar"), runner=r)
    assert c.login("pw") is True
    r.up = {B: FIXTURE}
    assert c.reboot_ex() == N.REBOOT_NOT_POSTED
    assert not any(a[-1].endswith("/Forms/config") and a[-1].startswith(B)
                   for a in r.calls)


def test_reboot_after_login_on_the_same_address_is_sent(tmp_path: Path) -> None:
    r = UrlRunner([B], ADMIN)
    c = N.NetgearClient([A, B], "wan1", str(tmp_path / "jar"), runner=r)
    assert c.login("pw") is True
    assert c.reboot_ex() == N.REBOOT_CONFIRMED
    assert r.calls[-1][-1] == f"{B}/Forms/config"
