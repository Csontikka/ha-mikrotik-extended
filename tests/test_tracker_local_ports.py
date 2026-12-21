"""Hosts behind a tunnel bridge port are not taken for hosts of this site."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util.dt import utcnow

from custom_components.mikrotik_extended.coordinator import is_tunnel_port_type
from tests.test_coordinator import _make_coordinator, _make_tracker

LOCAL, REMOTE, AGED, ROUTED = "AA:00:00:00:00:01", "AA:00:00:00:00:02", "AA:00:00:00:00:03", "AA:00:00:00:00:04"

INTERFACES = {
    "ether2": {"name": "ether2", "type": "ether"},
    "ether3": {"name": "lan-uplink", "type": "ether"},
    "bridge": {"name": "bridge", "type": "bridge"},
    "eoip-tunnel1": {"name": "to-site-b", "type": "eoip"},
}
BRIDGE_ROWS = [
    {"mac-address": LOCAL, "interface": "ether2", "bridge": "bridge", "local": False},
    {"mac-address": REMOTE, "interface": "to-site-b", "bridge": "bridge", "local": False},
    {"mac-address": "AA:00:00:00:00:FF", "interface": "bridge", "bridge": "bridge", "local": True},
]


ADDRESS = {LOCAL: "192.0.2.11", REMOTE: "192.0.2.12", AGED: "192.0.2.13", ROUTED: "198.51.100.14"}


def _host(mac, interface="bridge"):
    return {"source": "arp", "address": ADDRESS[mac], "mac-address": mac, "interface": interface, "host-name": mac, "available": False, "last-seen": False}


def _main(hass, local_ports=True):
    main = _make_coordinator(hass, options={"track_network_hosts": True, "track_network_hosts_local_ports": local_ports})
    main.ds["access"] = ["test"]
    main.ds["interface"] = {key: dict(vals) for key, vals in INTERFACES.items()}
    main.api.query = MagicMock(return_value=[dict(row) for row in BRIDGE_ROWS])
    main.get_bridge()
    main.ds["arp"] = {
        LOCAL: {"mac-address": LOCAL, "address": "192.0.2.11", "interface": "ether2", "bridge": "bridge", "status": "reachable"},
        REMOTE: {"mac-address": REMOTE, "address": "192.0.2.12", "interface": "to-site-b", "bridge": "bridge", "status": "reachable"},
        AGED: {"mac-address": AGED, "address": "192.0.2.13", "interface": "bridge", "bridge": "", "status": "reachable"},
        ROUTED: {"mac-address": ROUTED, "address": "198.51.100.14", "interface": "lan-uplink", "bridge": "", "status": "reachable"},
    }
    main.ds["host"] = {LOCAL: _host(LOCAL, "ether2"), REMOTE: _host(REMOTE, "to-site-b"), AGED: _host(AGED), ROUTED: _host(ROUTED, "lan-uplink")}
    main.ds["routerboard"] = {}
    main.host_tracking_initialized = True
    return main


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("eoip", True),
        ("eoipv6-", True),
        ("vxlan", True),
        ("vpls", True),
        ("l2tp-out", True),
        ("ovpn-in", True),
        ("ether", False),
        ("bridge", False),
        ("vlan", False),
        ("wifi", False),
        ("wlan", False),
        ("veth", False),
        ("wg", False),
        ("gre-tunnel", False),
        ("unknown", False),
        ("", False),
    ],
)
def test_tunnel_port_types(kind, expected):
    assert is_tunnel_port_type(kind) is expected


class TestWhereAHostIs:
    def test_option_off_holds_nothing_back(self, hass):
        main = _main(hass, local_ports=False)
        assert [main.host_off_local_ports(uid) for uid in (LOCAL, REMOTE, AGED, ROUTED)] == [False] * 4

    def test_by_the_port_that_learned_the_address(self, hass):
        main = _main(hass)
        assert main.host_off_local_ports(LOCAL) is False
        assert main.host_off_local_ports(REMOTE) is True, "learned on the tunnel port, found by its name"
        assert main.host_off_local_ports(AGED) is True, "on the bridge, and no port holds it"
        assert main.host_off_local_ports(ROUTED) is False, "not on a bridge at all"

    def test_nothing_is_held_back_before_a_table_was_read(self, hass):
        main = _main(hass)
        main.bridge_host_now = None
        assert [main.host_off_local_ports(uid) for uid in (LOCAL, REMOTE, AGED, ROUTED)] == [False] * 4

    def test_a_failed_read_keeps_the_last_table(self, hass):
        main = _main(hass)
        main.api.query = MagicMock(return_value=None)
        main.get_bridge()
        assert main.bridge_host_now == {LOCAL: {"ether2"}, REMOTE: {"to-site-b"}}

    def test_the_table_follows_the_router(self, hass):
        """The live table drops what the router dropped; the kept store does not."""
        main = _main(hass)
        main.api.query = MagicMock(return_value=[{"mac-address": REMOTE, "interface": "ether2", "bridge": "bridge", "local": False}])
        main.get_bridge()
        assert main.bridge_host_now == {REMOTE: {"ether2"}}
        assert LOCAL in main.ds["bridge_host"]
        assert main.host_off_local_ports(REMOTE) is False, "it came over to a local port"
        assert main.host_off_local_ports(LOCAL) is True, "aged out of the table"

    def test_host_without_arp_goes_by_its_interface(self, hass):
        main = _main(hass)
        main.ds["arp"] = {}
        assert main.host_off_local_ports(AGED) is True
        assert main.host_off_local_ports(ROUTED) is False

    def test_server_side_ppp_port_is_a_tunnel(self, hass):
        """The interface store leaves the -in kinds out; the port is still told by its type."""
        main = _main(hass)
        rows = [
            {"name": "ether2", "default-name": "ether2", "type": "ether"},
            {"name": "bridge", "type": "bridge"},
            {"name": "<l2tp-site-b>", "type": "l2tp-in"},
        ]
        main.ds["interface"] = {}
        main.api.query = MagicMock(side_effect=lambda path, *a, **k: [dict(r) for r in rows] if path == "/interface" else None)
        main.get_interface()
        assert "<l2tp-site-b>" not in {v.get("name") for v in main.ds["interface"].values()}
        main.bridge_host_now = {REMOTE: {"<l2tp-site-b>"}, LOCAL: {"ether2"}}
        assert main.host_off_local_ports(REMOTE) is True
        assert main.host_off_local_ports(LOCAL) is False

    def test_aged_host_behind_a_vlan_of_the_bridge(self, hass):
        """Its ARP entry names the VLAN interface, which says nothing of a bridge."""
        main = _main(hass)
        main.ds["interface"]["vlan10"] = {"name": "vlan10", "type": "vlan"}
        for uid in (REMOTE, AGED):
            main.ds["arp"][uid].update(interface="vlan10", bridge="")
            main.ds["host"][uid]["interface"] = "vlan10"
        main.bridge_host_now = {LOCAL: {"ether2"}}
        assert main.host_off_local_ports(REMOTE) is True, "the table held it before"
        assert main.host_off_local_ports(AGED) is False, "never seen on the bridge, so nothing says it is on one"

    def test_address_listed_on_two_ports_is_here_if_one_is_local(self, hass):
        """With VLAN filtering the table lists an address once per VLAN."""
        main = _main(hass)
        rows = [dict(row) for row in BRIDGE_ROWS] + [{"mac-address": REMOTE, "interface": "ether2", "bridge": "bridge", "local": False, "vid": 20}]
        main.api.query = MagicMock(return_value=rows)
        main.get_bridge()
        assert main.bridge_host_now[REMOTE] == {"to-site-b", "ether2"}
        assert main.host_off_local_ports(REMOTE) is False

    def test_unreadable_table_is_said_once(self, hass, caplog):
        main = _make_coordinator(hass, options={"track_network_hosts": True, "track_network_hosts_local_ports": True})
        main.api.query = MagicMock(return_value=None)
        main.get_bridge()
        main.get_bridge()
        assert caplog.text.count("bridge host table could not be read") == 1
        assert main.host_off_local_ports(LOCAL) is False

    def test_port_of_unknown_type_counts_as_local(self, hass):
        main = _main(hass)
        del main.ds["interface"]["eoip-tunnel1"]
        assert main.host_off_local_ports(REMOTE) is False


class TestTrackerCycle:
    async def test_only_hosts_on_local_ports_are_pinged(self, hass):
        main = _main(hass)
        main.async_process_host = AsyncMock()
        for uid in main.ds["host"]:
            main.ds["host"][uid]["available"] = True
        tracker = _make_tracker(hass, main)
        tracker.api.arp_ping = MagicMock(return_value=True)

        await tracker._async_update_data()

        assert sorted(call.args[0] for call in tracker.api.arp_ping.call_args_list) == [ADDRESS[LOCAL], ADDRESS[ROUTED]]
        hosts = main.ds["host"]
        assert hosts[LOCAL]["available"] is True and hosts[ROUTED]["available"] is True
        assert hosts[LOCAL]["last-seen"] and hosts[ROUTED]["last-seen"]
        for uid in (REMOTE, AGED):
            assert hosts[uid]["available"] is False
            assert hosts[uid]["last-seen"] is False, "a host that was not pinged is not seen"

    async def test_option_off_pings_them_all(self, hass):
        main = _main(hass, local_ports=False)
        main.async_process_host = AsyncMock()
        tracker = _make_tracker(hass, main)
        tracker.api.arp_ping = MagicMock(return_value=True)

        await tracker._async_update_data()

        assert tracker.api.arp_ping.call_count == 4
        assert all(host["available"] for host in main.ds["host"].values())


class TestArpPresence:
    """A reachable ARP entry refreshes a host, except for one behind the tunnel."""

    def _prepare(self, hass, local_ports):
        main = _main(hass, local_ports=local_ports)
        main.support_capsman = False
        main.support_wireless = False
        main.ds["dhcp"] = {}
        main.ds["dns"] = {}
        main.async_mac_lookup = MagicMock()
        main.async_mac_lookup.lookup = AsyncMock(return_value="")
        return main

    async def test_remote_host_decays_through_the_timeout(self, hass):
        main = self._prepare(hass, True)
        recent, old = utcnow() - timedelta(seconds=60), utcnow() - timedelta(seconds=600)
        main.ds["host"][REMOTE]["last-seen"] = recent
        main.ds["host"][AGED]["last-seen"] = old

        await main.async_process_host()

        hosts = main.ds["host"]
        assert hosts[LOCAL]["available"] is True and hosts[LOCAL]["last-seen"] > recent
        assert hosts[ROUTED]["available"] is True
        assert hosts[REMOTE]["available"] is True and hosts[REMOTE]["last-seen"] == recent, "inside the timeout, and not refreshed"
        assert hosts[AGED]["available"] is False and hosts[AGED]["last-seen"] == old

    async def test_option_off_counts_every_reachable_entry(self, hass):
        main = self._prepare(hass, False)
        old = utcnow() - timedelta(seconds=600)
        main.ds["host"][REMOTE]["last-seen"] = old

        await main.async_process_host()

        assert all(main.ds["host"][uid]["available"] for uid in (LOCAL, REMOTE, AGED, ROUTED))
        assert main.ds["host"][REMOTE]["last-seen"] > old
