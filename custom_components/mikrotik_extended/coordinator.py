"""Mikrotik coordinator."""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Network
from itertools import count
from time import monotonic

from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    CONF_ZONE,
    STATE_HOME,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform as ep
from homeassistant.helpers import entity_registry
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import slugify
from homeassistant.util.dt import utcnow
from mac_vendor_lookup import AsyncMacLookup

from .apiparser import parse_api
from .const import (
    CONF_SCAN_INTERVAL,
    CONF_SENSOR_CLIENT_CAPTIVE,
    CONF_SENSOR_CLIENT_TRAFFIC,
    CONF_SENSOR_CONTAINERS,
    CONF_SENSOR_ENVIRONMENT,
    CONF_SENSOR_FILTER,
    CONF_SENSOR_INTERFACE_LISTS,
    CONF_SENSOR_INTERFACES,
    CONF_SENSOR_IPV6_FIREWALL,
    CONF_SENSOR_KIDCONTROL,
    CONF_SENSOR_LTE,
    CONF_SENSOR_MANGLE,
    CONF_SENSOR_NAT,
    CONF_SENSOR_NETWATCH_TRACKER,
    CONF_SENSOR_PORT_TRAFFIC,
    CONF_SENSOR_PPP,
    CONF_SENSOR_RAW,
    CONF_SENSOR_ROUTES,
    CONF_SENSOR_ROUTING_RULES,
    CONF_SENSOR_SCRIPTS,
    CONF_SENSOR_SIMPLE_QUEUES,
    CONF_SENSOR_WIREGUARD,
    CONF_TEXT_ENCODING,
    CONF_TRACK_HOSTS,
    CONF_TRACK_HOSTS_INTERVAL,
    CONF_TRACK_HOSTS_LOCAL_PORTS,
    CONF_TRACK_HOSTS_TIMEOUT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SENSOR_CLIENT_CAPTIVE,
    DEFAULT_SENSOR_CLIENT_TRAFFIC,
    DEFAULT_SENSOR_CONTAINERS,
    DEFAULT_SENSOR_ENVIRONMENT,
    DEFAULT_SENSOR_FILTER,
    DEFAULT_SENSOR_INTERFACE_LISTS,
    DEFAULT_SENSOR_INTERFACES,
    DEFAULT_SENSOR_IPV6_FIREWALL,
    DEFAULT_SENSOR_KIDCONTROL,
    DEFAULT_SENSOR_LTE,
    DEFAULT_SENSOR_MANGLE,
    DEFAULT_SENSOR_NAT,
    DEFAULT_SENSOR_NETWATCH_TRACKER,
    DEFAULT_SENSOR_PORT_TRAFFIC,
    DEFAULT_SENSOR_PPP,
    DEFAULT_SENSOR_RAW,
    DEFAULT_SENSOR_ROUTES,
    DEFAULT_SENSOR_ROUTING_RULES,
    DEFAULT_SENSOR_SCRIPTS,
    DEFAULT_SENSOR_SIMPLE_QUEUES,
    DEFAULT_SENSOR_WIREGUARD,
    DEFAULT_TEXT_ENCODING,
    DEFAULT_TRACK_HOST_TIMEOUT,
    DEFAULT_TRACK_HOSTS,
    DEFAULT_TRACK_HOSTS_INTERVAL,
    DEFAULT_TRACK_HOSTS_LOCAL_PORTS,
    DOMAIN,
    MAX_TRACK_HOSTS_INTERVAL,
    MIN_TRACK_HOSTS_INTERVAL,
)
from .cycle import cycle, start_stamps
from .encoding_repair import RAW_SUFFIX, collect_renames
from .mikrotikapi import SCRIPT_OUTPUT_VARIABLE, MikrotikAPI

_LOGGER = logging.getLogger(__name__)

DEFAULT_TIME_ZONE = None

PATH_INTERFACE_ETHERNET = "/interface/ethernet"
PATH_INTERFACE_ETHERNET_POE = "/interface/ethernet/poe"
PATH_IP_KID_CONTROL = "/ip/kid-control"
PPP_NOT_CONNECTED = "not connected"


def _parse_uptime_str(uptime_str: str) -> int:
    """Parse a RouterOS uptime string like ``1w2d3h4m5s`` into seconds."""
    multipliers = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
    total = 0
    current = ""
    for char in uptime_str:
        if char.isdigit():
            current += char
        elif char in multipliers and current:
            total += int(current) * multipliers[char]
            current = ""
    return total


def _should_update_uptime(current, uptime_tm) -> bool:
    """Decide whether to refresh the stored uptime timestamp."""
    if not current:
        return True
    uptime_old = datetime.timestamp(current)
    return uptime_tm > uptime_old + 10


def _percent_usage(total, free):
    """Return percent-used for a total/free pair, or 'unknown' when total<=0."""
    if total > 0:
        return round(((total - free) / total) * 100)
    return "unknown"


def _package_enabled(packages: dict, name: str) -> bool:
    """Return True when ``name`` is present and enabled in the packages dict."""
    return name in packages and packages[name]["enabled"]


# The state flags of a container row and the status text each stands for, in
# the order they are looked for. A container between two states carries the
# flag of the transition only, and one whose image is still being fetched
# carries "downloading/extracting" (all read live on RouterOS 7.25.3).
# The NAT rules that get a switch. The rules that every router has, such as
# masquerade, are left out.
_NAT_SWITCH_ACTIONS = ("dst-nat", "redirect", "socksify")

_CONTAINER_STATE_FLAGS = (
    ("stopped", "stopped"),
    ("downloading/extracting", "extracting"),
    ("starting", "starting"),
    ("stopping", "stopping"),
    ("running", "running"),
)


def _flag_set(value) -> bool:
    """Tell whether a RouterOS flag is set, sent as a bool or as text."""
    return value is True or str(value).lower() in ("true", "yes", "1")


# Newer RouterOS names a container with a generated UUID when the user does
# not pick one; such a name is useless as a label.
_GENERATED_CONTAINER_NAME = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def _prefer_comment_uniq_id(store: dict, stale_uids=()) -> None:
    """Use the comment as the entity reference when the rule has one.

    The generated reference is built from the rule contents, so editing the rule
    on the router (a port, an address) changes it and Home Assistant registers a
    new entity while the old one is left behind. The comment survives such
    edits. The previous reference is kept as legacy-uniq-id so entities created
    under the old scheme can be pointed at the new one.

    Rows in ``stale_uids`` are skipped entirely: they are no longer refreshed
    from the router, so rewriting legacy-uniq-id would degrade their stored
    content signature to the bare comment. That signature is what tells a
    re-created rule apart from a different rule that happens to share the
    comment when an entity looks for its successor.
    """
    for uid, vals in store.items():
        if uid in stale_uids:
            continue
        vals["legacy-uniq-id"] = str(vals.get("uniq-id", ""))
        comment = str(vals.get("comment", "")).strip()
        if comment:
            vals["uniq-id"] = comment


def _disambiguate_uniq_ids(store: dict, stale_uids=(), numbers: dict | None = None) -> list[str]:
    """Give colliding uniq-id values a stable suffix; return the collided bases.

    The comment is used when it tells the entries apart, otherwise a number.
    The RouterOS list id is deliberately not used: it changes whenever an
    entry is removed and re-added, which would register a new entity instead
    of updating the existing one.

    Nothing on the router tells identical rules apart, so the number says
    nothing about a rule beyond the order in which it was first seen. What
    can be done is to keep it from moving: ``numbers`` holds, per colliding
    reference, which row was given which number, and is passed in again on
    every read. A row keeps its number for as long as it lives, also when it
    is the only one left; a new identical rule gets the lowest number no rule
    on the router holds; a rule that leaves frees its number. The order of
    the rules on the router no longer decides anything, so removing one rule
    does not hand its entity to the next. Without ``numbers`` the rows are
    numbered in store order, which is what a first read does.

    Rows in ``stale_uids`` are no longer on the router and only survive on the
    pruning grace period. They must not take part in disambiguation: a rule
    re-created with the same comment briefly overlaps its own dead row, and
    suffixing both would mint throwaway entities and strand the original one
    (its stored uniq-id would never match a live row again). The number of
    such a row is free for a new identical rule, which is how the entity of a
    re-created rule finds its successor; when no rule takes it, the row has
    it back should a later read bring the row again.
    """
    if numbers is None:
        numbers = {}
    seen: dict[str, list[str]] = {}
    for uid, vals in store.items():
        if uid in stale_uids:
            continue
        seen.setdefault(str(vals.get("uniq-id", uid)), []).append(uid)

    # Forget rows that left the store, and rows that no longer share the
    # reference because they were given a comment of their own.
    for base in list(numbers):
        held = numbers[base]
        for uid in list(held):
            if uid not in store or (uid not in stale_uids and uid not in seen.get(base, ())):
                del held[uid]
        if not held:
            del numbers[base]

    collided = []
    for base, uids in seen.items():
        if len(uids) < 2 and base not in numbers:
            continue
        if len(uids) > 1:
            collided.append(base)
        comments = [str(store[uid].get("comment", "")).strip() for uid in uids]
        if len(uids) > 1 and all(comments) and len(set(comments)) == len(comments):
            for uid, comment in zip(uids, comments, strict=False):
                store[uid]["uniq-id"] = f"{base} ({comment})"
            continue
        held = numbers.setdefault(base, {})
        taken = {held[uid] for uid in uids if uid in held}
        for uid in uids:
            if uid not in held:
                number = next(index for index in count(1) if index not in taken)
                # Held until now by a row on the pruning grace, if by any.
                for other in [other for other, index in held.items() if index == number]:
                    del held[other]
                held[uid] = number
                taken.add(number)
            store[uid]["uniq-id"] = f"{base} #{held[uid]}"
    return collided


# The IPv6 firewall menus, each in a store of its own: the RouterOS list ids
# start again in every menu, so "*1" can exist in all four. Per store: the
# menu, and the action parameters shown as attributes next to the matchers.
_IPV6_FIREWALL_MENUS = {
    "ipv6_filter": ("/ipv6/firewall/filter", ("address-list",)),
    "ipv6_raw": ("/ipv6/firewall/raw", ("address-list",)),
    "ipv6_nat": ("/ipv6/firewall/nat", ("to-address", "to-ports")),
    "ipv6_mangle": (
        "/ipv6/firewall/mangle",
        ("address-list", "new-packet-mark", "new-connection-mark", "new-routing-mark"),
    ),
}

# The matchers kept on a rule and shown as attributes. One the rule does not
# set reads as "any".
_IPV6_RULE_MATCHERS = (
    "protocol",
    "src-address",
    "src-address-list",
    "src-port",
    "dst-address",
    "dst-address-list",
    "dst-port",
    "in-interface",
    "in-interface-list",
    "out-interface",
    "out-interface-list",
    "connection-state",
    "tcp-flags",
)

# Everything that defines an IPv6 rule, in a fixed order: what it matches on,
# then what its action is given. The signature of a rule is built from the
# ones it sets. It is the reference of a rule without a comment, so the
# list is not free to change: a field added later gives a new reference, and
# so a new entity, to every uncommented rule that sets it, and removing one
# does the same. Deliberately absent are the comment, the counters and flags
# the router maintains (bytes, packets, invalid, dynamic), and "log", so that
# turning logging on for a rule keeps its entity.
_IPV6_SIGNATURE_FIELDS = (
    "protocol",
    "src-address",
    "src-address-list",
    "src-address-type",
    "src-port",
    "src-mac-address",
    "dst-address",
    "dst-address-list",
    "dst-address-type",
    "dst-port",
    "port",
    "in-interface",
    "in-interface-list",
    "in-bridge-port",
    "in-bridge-port-list",
    "out-interface",
    "out-interface-list",
    "out-bridge-port",
    "out-bridge-port-list",
    "connection-state",
    "connection-nat-state",
    "connection-mark",
    "connection-type",
    "connection-bytes",
    "connection-limit",
    "connection-rate",
    "packet-mark",
    "routing-mark",
    "packet-size",
    "tcp-flags",
    "tcp-mss",
    "icmp-options",
    "hop-limit",
    "headers",
    "dscp",
    "priority",
    "ingress-priority",
    "ipsec-policy",
    "limit",
    "dst-limit",
    "nth",
    "random",
    "per-connection-classifier",
    "time",
    "tls-host",
    "content",
    "log-prefix",
    "reject-with",
    "address-list",
    "address-list-timeout",
    "to-address",
    "to-ports",
    "new-packet-mark",
    "new-connection-mark",
    "new-routing-mark",
    "new-dscp",
    "new-priority",
    "new-mss",
    "new-hop-limit",
    "passthrough",
    "route-dst",
    "sniff-target",
    "sniff-target-port",
    "sniff-id",
)


def _ipv6_rule_signature(row: dict) -> str:
    """The contents of one IPv6 firewall rule as a string.

    The reference of a rule without a comment, and what confirms that a
    re-created rule is the same one. Only the fields the rule sets take part,
    so two rules are told apart by any of them.

    RouterOS writes a negated match as "!" in front of the value. The entity
    id is a slug of this string, and a slug drops the "!": a rule and its
    negated twin would end up under one id, and one of them without a switch.
    So the negation is spelled out.
    """
    parts = [str(row.get("chain", "")), str(row.get("action", ""))]
    parts += [f"{name}={str(row[name]).replace('!', 'not-')}" for name in _IPV6_SIGNATURE_FIELDS if name in row]
    return ",".join(parts)


def _ipv6_rule_spec(extras: tuple) -> tuple[list, list]:
    """The parse_api field list and derived keys for one IPv6 firewall menu."""
    vals = [
        {"name": ".id"},
        {"name": "chain"},
        {"name": "action"},
        {"name": "comment"},
        *({"name": name, "default": "any"} for name in _IPV6_RULE_MATCHERS),
        *({"name": name} for name in extras),
        {"name": "passthrough", "type": "bool", "default": False},
        # RouterOS leaves "disabled" out of the reply for a rule that is
        # enabled, so a missing value means not disabled.
        {
            "name": "enabled",
            "source": "disabled",
            "type": "bool",
            "reverse": True,
            "default": False,
        },
    ]
    label = [
        {"name": "name"},
        {"action": "combine"},
        {"key": "action"},
        {"text": ","},
        {"key": "protocol"},
        {"text": ":"},
        {"key": "dst-port"},
    ]
    return vals, [label]


def _split_queue_fields(entry: dict, vals: dict) -> None:
    """Populate upload/download split fields on a queue entry in place."""
    entry["comment"] = str(entry["comment"])
    if "uniq-id" not in entry:
        entry["uniq-id"] = entry["name"]

    _bps_split_pair = [
        ("max-limit", "upload-max-limit", "download-max-limit"),
        ("rate", "upload-rate", "download-rate"),
        ("limit-at", "upload-limit-at", "download-limit-at"),
        ("burst-limit", "upload-burst-limit", "download-burst-limit"),
        ("burst-threshold", "upload-burst-threshold", "download-burst-threshold"),
    ]
    for source_key, up_key, down_key in _bps_split_pair:
        up_bps, down_bps = [int(x) for x in vals[source_key].split("/")]
        entry[up_key] = f"{up_bps} bps"
        entry[down_key] = f"{down_bps} bps"

    upload_burst_time, download_burst_time = vals["burst-time"].split("/")
    entry["upload-burst-time"] = upload_burst_time
    entry["download-burst-time"] = download_burst_time


def _parse_duration_seconds(s: str) -> int:
    """Parse a MikroTik duration string like '3m45s' into total seconds.

    Milliseconds are read as their own unit, so "500ms" is not taken for 500
    minutes, and rounded up to a whole second: a handshake 800 ms ago is a
    handshake, and 0 stays reserved for never.
    """
    if not s or s.lower() in ("never", ""):
        return 0
    multipliers = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
    total = 0
    millis = 0
    for number, unit in re.findall(r"(\d+)(ms|w|d|h|m|s)", s):
        if unit == "ms":
            millis += int(number)
        else:
            total += int(number) * multipliers[unit]
    return total + -(-millis // 1000)


def is_valid_ip(address):
    try:
        ipaddress.ip_address(address)
        return True
    except ValueError:
        return False


def utc_from_timestamp(timestamp: float) -> datetime:
    """Return a UTC time from a timestamp."""
    return datetime.fromtimestamp(timestamp, tz=UTC)


def as_local(dattim: datetime) -> datetime:
    """Convert a UTC datetime object to local time zone."""
    if dattim.tzinfo == DEFAULT_TIME_ZONE:
        return dattim
    if dattim.tzinfo is None:
        dattim = dattim.replace(tzinfo=UTC)

    return dattim.astimezone(DEFAULT_TIME_ZONE)


@dataclass
class MikrotikData:
    """Data for the mikrotik integration."""

    data_coordinator: MikrotikCoordinator
    tracker_coordinator: MikrotikTrackerCoordinator


class MikrotikTrackerCoordinator(DataUpdateCoordinator[None]):
    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        coordinator: MikrotikCoordinator,
    ):
        """Initialize MikrotikTrackerCoordinator."""
        self.hass = hass
        self.config_entry: ConfigEntry = config_entry
        self.coordinator = coordinator

        super().__init__(
            self.hass,
            _LOGGER,
            name=DOMAIN,
            # The first cycle after a start does not ping, so a host that is
            # quiet in ARP reads as away until the second one. That second
            # cycle therefore comes at the default pace whatever is
            # configured, and the configured interval takes over after it.
            update_interval=min(tracker_interval(config_entry), timedelta(seconds=DEFAULT_TRACK_HOSTS_INTERVAL)),
        )
        self.configured_interval = tracker_interval(config_entry)
        start_stamps(self)
        self.name = config_entry.data[CONF_NAME]
        self.host = config_entry.data[CONF_HOST]

        self.api = MikrotikAPI(
            config_entry.data[CONF_HOST],
            config_entry.data[CONF_USERNAME],
            config_entry.data[CONF_PASSWORD],
            config_entry.data[CONF_PORT],
            config_entry.data[CONF_SSL],
            config_entry.data[CONF_VERIFY_SSL],
        )

    # ---------------------------
    #   option_zone
    # ---------------------------
    @property
    def option_zone(self):
        """Config entry option zones."""
        return self.config_entry.options.get(CONF_ZONE, STATE_HOME)

    # ---------------------------
    #   _async_update_data
    # ---------------------------
    @staticmethod
    def _fill_host_defaults(host: dict) -> None:
        """Populate missing default fields on a host entry."""
        defaults = {
            "address": "unknown",
            "mac-address": "unknown",
            "interface": "unknown",
            "host-name": "unknown",
            "last-seen": False,
            "available": False,
        }
        for key, default in defaults.items():
            if key not in host:
                host[key] = default

    def _should_ping_host(self, host) -> bool:
        """Return True if the host should be arp-pinged this refresh.

        A container endpoint is skipped: it is not a client, it answers the
        ping anyway, and that answer refreshed its last-seen stamp, which is
        what kept its tracker reporting home.
        """
        if host.get("container-port"):
            return False
        return self.coordinator.host_tracking_initialized and host["source"] not in ["capsman", "wireless"] and host["address"] not in ["unknown", ""] and host["interface"] not in ["unknown", ""]

    async def _ping_host(self, uid: str) -> None:
        """Run an arp_ping for host ``uid`` and update its ``available`` flag."""
        host = self.coordinator.ds["host"][uid]
        tmp_interface = host["interface"]
        arp = self.coordinator.ds["arp"]
        if uid in arp and arp[uid]["bridge"] != "":
            tmp_interface = arp[uid]["bridge"]

        _LOGGER.debug("Ping host: %s", host["address"])

        host["available"] = await self.hass.async_add_executor_job(
            self.api.arp_ping,
            host["address"],
            tmp_interface,
        )

    async def _async_update_data(self):
        """Run one cycle and note when it began and ended, for the watchdog."""
        with cycle(self):
            return await self._async_run_cycle()

    async def _async_run_cycle(self):
        """Trigger update by timer"""
        if not self.coordinator.option_track_network_hosts:
            return

        if "test" not in self.coordinator.ds["access"]:
            return

        pinging = self.coordinator.host_tracking_initialized
        for uid in list(self.coordinator.ds["host"]):
            if not self.coordinator.host_tracking_initialized:
                self._fill_host_defaults(self.coordinator.ds["host"][uid])

            # Check host availability — skip on first refresh to avoid blocking
            # initial setup when there are many tracked hosts (each arp_ping takes
            # ~300 ms; sequentially over 100 hosts exceeds HA's 30-second limit).
            if self._should_ping_host(self.coordinator.ds["host"][uid]):
                if self.coordinator.host_off_local_ports(uid):
                    # Not pinged: the answer would come through the tunnel
                    # and only say that the host exists at some site.
                    self.coordinator.ds["host"][uid]["available"] = False
                else:
                    await self._ping_host(uid)

            # Update last seen
            if self.coordinator.ds["host"][uid]["available"]:
                self.coordinator.ds["host"][uid]["last-seen"] = utcnow()

        self.coordinator.host_tracking_initialized = True
        if pinging:
            self.update_interval = self.configured_interval

        await self.coordinator.async_process_host()
        return {
            "host": self.coordinator.ds["host"],
            "routerboard": self.coordinator.ds["routerboard"],
        }


def is_tunnel_port_type(kind: str) -> bool:
    """Whether a bridge port of this interface type leads to another site.

    The type names are the ones RouterOS 7.25 reports: eoip, eoipv6-, vxlan,
    vpls, and the PPP family, which ends in -in or -out and can carry a
    bridge with BCP.
    """
    return kind.startswith("eoip") or kind in ("vxlan", "vpls") or kind.endswith(("-in", "-out"))


def _list_id_order(entry: dict):
    """Sort key that puts RouterOS list ids ("*A", "*10") in numeric order."""
    raw = str(entry.get(".id", ""))
    try:
        return (0, int(raw.lstrip("*"), 16), raw)
    except ValueError:
        return (1, 0, raw)


# What is read from an LTE modem. Deliberately a list of what to take rather
# than of what to leave out: the monitor reply also carries the IMEI, the IMSI
# and the ICCID, and those must never reach the data store, the entities, the
# diagnostics or the log, whatever a later RouterOS release adds next to them.
_LTE_TEXT_FIELDS = ("status", "model", "revision", "current-operator", "data-class", "primary-band", "ca-band", "dl-modulation", "nr-dl-modulation", "session-uptime")
_LTE_ID_FIELDS = ("current-cellid", "enb-id", "sector-id", "phy-cellid")
# The 5G names are the ones a real modem reported on 5G NSA. It sent no 5G
# CQI, so there is no sensor for one; should a modem report it, it shows up
# in the nr-other attribute like any other name not listed here.
_LTE_NUMBER_FIELDS = ("rssi", "rsrp", "rsrq", "sinr", "cqi", "ri", "mcs", "nr-rsrp", "nr-rsrq", "nr-sinr")
_LTE_NEVER = ("imei", "imsi", "iccid", "uicc")
_LTE_NUMBER_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)")


def _lte_number(value):
    """A signal value as a number, None when the modem gave none.

    The API hands out plain numbers on some releases and the terminal form
    with its unit ("-67dBm", "18dB") on others; both are read.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    match = _LTE_NUMBER_RE.match(str(value))
    if match is None:
        return None
    number = float(match.group(1))
    return int(number) if number.is_integer() else number


# How far along a lease is. Anything else, busy and testing among them, says
# no more about the device holding the address than waiting does.
_LEASE_STATUS_ORDER = {"bound": 2, "offered": 1}


def _lease_rank(row: dict, bound_by_age: bool = False) -> tuple:
    """How sure a lease row is to be the address its device holds now.

    In order: an enabled lease, a bound one, one with an active address, one
    further along than waiting, and the one seen most recently. RouterOS
    gives last-seen as the time since, so a smaller value is more recent; a
    lease never seen ranks below every other. The disabled flag comes as a
    bool from the API library and as text elsewhere, both are read.

    Bound leases are told apart by last-seen only with bound_by_age, which
    _one_lease_per_mac uses across servers: there the more recent lease is
    the network the device is on now. On one server several bound leases
    under one MAC are different devices behind a repeater, and following
    their renewals would make the address jump.
    """
    enabled = str(row.get("disabled", "false")).lower() not in ("true", "yes")
    status = row.get("status")
    bound = status == "bound"
    last_seen = str(row.get("last-seen", "") or "")
    if bound and not bound_by_age:
        age = 0.0
    else:
        age = float("inf") if last_seen in ("", "never") else _parse_duration_seconds(last_seen)
    return (enabled, bound, bool(row.get("active-address")), _LEASE_STATUS_ORDER.get(status, 0), -age)


def _best_row(rows: list, bound_by_age: bool) -> dict:
    """The best ranked row; on a full tie the later one, as the router lists them."""
    best = rows[0]
    for row in rows[1:]:
        if _lease_rank(row, bound_by_age) >= _lease_rank(best, bound_by_age):
            best = row
    return best


def _one_lease_per_mac(rows: list | None) -> list | None:
    """Keep one lease row per MAC address, the one the device holds now.

    The DHCP store is keyed by MAC, so with leases for the same device on
    two servers the later row used to overwrite the earlier one, and an old
    lease waiting on another network could hide the one the device holds
    now. The best lease is picked on each server first, where bound leases
    keep the router's order, then across servers, where the more recently
    seen one wins. A failed query stays a failed query.

    The cost of the last step: a host that really holds a bound lease on two
    VLANs under one MAC shows the address it renewed last, so it alternates
    between its two addresses. Both are its own. Holding on to the previous
    choice instead would keep a device that moved back to a network on the
    other network's address until that lease expires, which is #40 again.
    """
    if rows is None:
        return None
    by_mac: dict = {}
    for row in rows:
        by_mac.setdefault(row.get("mac-address"), {}).setdefault(row.get("server"), []).append(row)
    kept = []
    for servers in by_mac.values():
        best, best_rank = None, None
        for leases in servers.values():
            row = _best_row(leases, bound_by_age=False)
            # A server is as fresh as its freshest lease of the same standing,
            # not only the row that won there by the router's order.
            rank = max(_lease_rank(lease, bound_by_age=True) for lease in leases if _lease_rank(lease)[:4] == _lease_rank(row)[:4])
            if best_rank is None or rank >= best_rank:
                best, best_rank = row, rank
        kept.append(best)
    return kept


POE_READINGS = ("poe-out-voltage", "poe-out-current", "poe-out-power")


def _poe_readings(port: dict, answered: bool = True) -> None:
    """Turn what the PoE monitor said about one port into numbers.

    `answered` is False when the router said nothing about this port in this
    poll: the query failed, or the port was missing from the reply. What the
    store holds is then last poll's, zero included, so it is neither a reading
    nor a value to keep showing.

    The router only sends the readings while it measures something, so a port
    that is off carries none. Power is then zero, which is true and keeps a
    graph continuous; voltage and current stay without a value. A port that is
    powered but sends no power reading has hardware that does not measure, and
    gets no number made up for it.

    `poe-metered` marks a port that has sent a reading at least once. It is
    what the sensors wait for, so hardware that never measures gets none.
    """
    if not answered:
        port.update(dict.fromkeys(POE_READINGS))
        return
    for field in POE_READINGS:
        # The same shapes as the modem values: a plain number from the API, or
        # the terminal form with its unit ("54.2V", "449mA", "24.3W").
        port[field] = _lte_number(port.get(field))
    if any(port[field] is not None for field in POE_READINGS):
        port["poe-metered"] = True
    if port["poe-out-power"] is None and port.get("poe-out-status") not in ("powered-on", "unknown", None):
        port["poe-out-power"] = 0


def _lte_text(value):
    """A text value on one line, None when empty.

    The carrier aggregation bands come as several lines, or as a list.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (list, tuple)):
        value = "; ".join(str(part) for part in value)
    text = "; ".join(" ".join(line.split()) for line in str(value).splitlines() if line.strip())
    # Home Assistant refuses a state longer than 255 characters, and a long
    # list of aggregated carriers can get there.
    if len(text) > 255:
        text = text[:252] + "..."
    return text or None


def lte_row(key: str, modem: dict, info: dict) -> dict:
    """One modem as the entities see it, built from the interface and its monitor reply."""
    row = {"name": str(modem.get("name") or key), "uid-ref": f"lte-{key}"}
    for field in _LTE_TEXT_FIELDS:
        row[field] = _lte_text(info.get(field))
    for field in _LTE_ID_FIELDS:
        row[field] = _lte_text(info.get(field))
    for field in _LTE_NUMBER_FIELDS:
        row[field] = _lte_number(info.get(field))
    # 5G values the modem reports under a name this code does not know yet
    # are kept together as one attribute, so they can be seen and reported.
    known = set(_LTE_TEXT_FIELDS) | set(_LTE_ID_FIELDS) | set(_LTE_NUMBER_FIELDS) | set(_LTE_NEVER)
    other = {key: _lte_text(value) for key, value in info.items() if str(key).startswith("nr-") and key not in known}
    row["nr-other"] = ", ".join(f"{key}={value}" for key, value in sorted(other.items()) if value) or None
    # Modem firmwares word the state differently: "running" and "connected"
    # were seen first, an R11e-LTE6 says "registered" while it carries
    # traffic. A data session has an uptime whatever the wording, so that is
    # the sign of a connection, with the two known words as a fallback for a
    # reply that leaves the uptime out.
    row["connected"] = bool(row["session-uptime"]) or row["status"] in ("running", "connected")
    # Whether the 5G sensors exist depends on what the modem is set up for,
    # not on what it reports this minute, so they do not come and go as the
    # modem moves between LTE and 5G.
    row["nr-capable"] = "5g" in str(modem.get("network-mode", "")).lower() or any(str(key).startswith("nr-") for key in info)
    return row


def _route_interface(row: dict) -> str:
    """The interface a route leaves through, "" when it is not known.

    RouterOS reports it in immediate-gw, either as the interface itself
    ("pppoe-out1") or after the gateway address ("192.0.2.1%ether1").
    """
    hop = str(row.get("immediate-gw") or "")
    if hop in ("", "unknown"):
        return ""
    return hop.rsplit("%", 1)[-1]


def _route_interfaces(row: dict) -> list[str]:
    """Every interface a route leaves through; an ECMP route lists several hops."""
    hops = str(row.get("immediate-gw") or "")
    if hops in ("", "unknown"):
        return []
    # Everything after the first "%" is the interface, so a name that
    # itself contains one stays whole.
    return [hop.strip().split("%", 1)[-1] for hop in hops.split(",") if hop.strip()]


def active_wan(routes: dict | None) -> dict:
    """Which interface carries the traffic that leaves the network right now.

    That is the active default route of the main table. ``routes`` is None
    when the routing table has not been read yet, which is not the same as
    having no way out: the first reads "unknown", the second "none".
    """
    empty = {"gateway": None, "immediate-gw": None, "distance": None, "dynamic": None, "active-routes": 0}
    if routes is None:
        return {"interface": "unknown", **empty}
    rows = [row for row in routes.values() if row.get("dst-address") == "0.0.0.0/0" and row.get("routing-table") == "main" and row.get("active") and row.get("present", True)]
    # A blackhole default route, the usual last line of a failover setup,
    # is active and leads nowhere: it has neither a gateway nor a hop. When
    # it is the one in charge there is no way out, and the sensor must say
    # so, since that is the moment an automation waits for.
    rows = [row for row in rows if _route_interfaces(row) or str(row.get("gateway") or "").strip()]
    if not rows:
        return {"interface": "none", **empty}
    # The lowest distance is the route RouterOS prefers; the rest of the key
    # only makes the order the same on every poll.
    rows.sort(key=lambda row: (_as_int(row.get("distance"), 255), str(row.get("immediate-gw")), str(row.get("gateway"))))
    interfaces: list[str] = []
    for row in rows:
        for name in _route_interfaces(row) or [str(row.get("gateway")).strip()]:
            if name not in interfaces:
                interfaces.append(name)
    first = rows[0]
    return {
        "interface": ", ".join(interfaces)[:255],
        "gateway": first.get("gateway"),
        "immediate-gw": first.get("immediate-gw"),
        "distance": first.get("distance"),
        "dynamic": bool(first.get("dynamic")),
        "active-routes": len(rows),
    }


def _as_int(value, default: int) -> int:
    """A stored option as a whole number, the default when it is not one."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def tracker_interval(config_entry: ConfigEntry) -> timedelta:
    """How often hosts are pinged and their trackers refreshed.

    The stored value is kept inside the supported range here as well as in
    the form, so an entry edited by other means cannot make the tracker spin
    or stall.

    It is also held to half the tracking timeout. A wired host that has gone
    quiet in ARP is only kept home by the ping, so pinging less often than the
    timeout would mark it away between two cycles and bring it back on the
    next one.
    """
    options = config_entry.options
    seconds = _as_int(options.get(CONF_TRACK_HOSTS_INTERVAL), DEFAULT_TRACK_HOSTS_INTERVAL)
    timeout = _as_int(options.get(CONF_TRACK_HOSTS_TIMEOUT), DEFAULT_TRACK_HOST_TIMEOUT)
    # The floor wins over the half when the timeout is under ten seconds:
    # pinging every host each second or two would load the router for the
    # sake of a timeout nobody should be running.
    ceiling = min(MAX_TRACK_HOSTS_INTERVAL, max(MIN_TRACK_HOSTS_INTERVAL, timeout // 2))
    return timedelta(seconds=min(max(seconds, MIN_TRACK_HOSTS_INTERVAL), ceiling))


# ---------------------------
#   MikrotikControllerData
# ---------------------------
def core_device_kwargs(entry_id: str, instance_name: str, host: str, data: dict) -> dict:
    """The router Core device, as one definition for two callers.

    The registry entry is created from this at setup, before any platform
    loads, and the System entities describe their device with the same
    values, so the two cannot drift apart.
    """
    ident = (DOMAIN, f"{entry_id}-{data['routerboard']['serial-number']}")
    return {
        "identifiers": {ident},
        "connections": {ident},
        "name": f"{instance_name} router Core",
        "model": f"{data['resource']['board-name']}",
        "manufacturer": f"{data['resource']['platform']}",
        "sw_version": f"{data['resource']['version']}",
        "configuration_url": f"http://{host}",  # NOSONAR
    }


class MikrotikCoordinator(DataUpdateCoordinator[None]):
    """MikrotikCoordinator Class"""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry):
        """Initialize MikrotikCoordinator."""
        self.hass = hass
        self.config_entry: ConfigEntry = config_entry
        super().__init__(
            self.hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=self.option_scan_interval,
        )
        self.name = config_entry.data[CONF_NAME]
        self.host = config_entry.data[CONF_HOST]
        start_stamps(self)
        # Registry id of the router Core device, set by register_core_device
        # at setup. Every other device of this entry points at it.
        self.core_device_id: str | None = None

        self.ds = {
            "access": {},
            "routerboard": {},
            "resource": {},
            "health": {},
            "health7": {},
            "interface": {},
            "bonding": {},
            "bonding_slaves": {},
            "bridge": {},
            "bridge_host": {},
            "arp": {},
            "nat": {},
            "kid-control": {},
            "mangle": {},
            "routing_rules": {},
            "filter": {},
            "raw": {},
            "ipv6_filter": {},
            "ipv6_raw": {},
            "ipv6_nat": {},
            "ipv6_mangle": {},
            "interface_list_member": {},
            "lte": {},
            "route": {},
            "active_wan": {},
            "ppp_secret": {},
            "ppp_active": {},
            "fw-update": {},
            "script": {},
            "queue": {},
            "dns": {},
            "dhcp-server": {},
            "dhcp-client": {},
            "dhcp-network": {},
            "dhcp": {},
            "capsman_hosts": {},
            "wireless": {},
            "wireless_hosts": {},
            "host": {},
            "host_hass": {},
            "hostspot_host": {},
            "client_traffic": {},
            "environment": {},
            "ups": {},
            "gps": {},
            "netwatch": {},
            "ip_address": {},
            "cloud": {},
            "wireguard_peers": {},
            "containers": {},
            "system_device_mode": {},
            "system_packages": {},
            "dhcp_leases": {},
        }
        # The sensor exists from the first moment the option is on, reading
        # unknown until the routing table has been read. An empty store would
        # leave it uncreated on a start that fails before the route query, and
        # the orphan cleanup would then remove it with its name and area.
        if config_entry.options.get(CONF_SENSOR_ROUTES, DEFAULT_SENSOR_ROUTES):
            self.ds["active_wan"] = active_wan(None)

        self.notified_flags = []

        self.api = MikrotikAPI(
            config_entry.data[CONF_HOST],
            config_entry.data[CONF_USERNAME],
            config_entry.data[CONF_PASSWORD],
            config_entry.data[CONF_PORT],
            config_entry.data[CONF_SSL],
            config_entry.data[CONF_VERIFY_SSL],
        )

        self.debug = False
        if _LOGGER.getEffectiveLevel() == 10:
            self.debug = True

        self._stale_counters: dict[str, dict] = {}
        # Leases of a MAC that already has one in the DHCP store, kept only for
        # the lease count: the store holds one lease per device.
        self._dhcp_other_leases: list[dict] = []

        self.nat_removed = {}
        self.mangle_removed = {}
        self.routing_rules_removed = {}
        self.filter_removed = {}
        self.raw_removed = {}
        self.ipv6_firewall_removed: set[tuple[str, str]] = set()
        self._routes_restored = False
        self._routes_read = False
        self._routes_replaced: set[str] = set()
        self.queue_removed = {}
        self.host_hass_recovered = False
        self.host_tracking_initialized = False
        # Where each address is learned right now, by the last bridge host
        # table that could be read; None until one was.
        self.bridge_host_now: dict[str, set[str]] | None = None
        self.bridge_host_unread_reported = False
        self.interface_types: dict[str, str] = {}

        self.support_capsman = False
        self.support_wireless = False
        self.support_ppp = False
        self.support_ups = False
        self.support_gps = False
        self.support_wireguard = False
        self.support_containers = False
        self.support_cloud = False
        # The wifi stacks whose menus the router really has; see _detect_v7_wifi.
        self._wifimodules: list[str] = ["wireless"]

        self.major_fw_version = 0
        self.minor_fw_version = 0

        self.async_mac_lookup = AsyncMacLookup()
        self.accessrights_reported = False
        self._kid_control_profile_reported = False
        self._legacy_issues_deleted = False

        self.last_hwinfo_update = datetime(1970, 1, 1)
        # When the traffic counters were last read, so the rate can be based on
        # the gap that really passed rather than on the configured interval.
        self._traffic_read_at = None
        self.rebootcheck = 0
        self._rule_uids_migrated = False
        # The numbers given to identical rules, per store; see
        # _disambiguate_uniq_ids.
        self._rule_numbers: dict[str, dict] = {}
        self._rule_numbers_saved: dict[str, dict] = {}
        self._rule_numbers_loaded = False
        self._rule_numbers_unwritten = False
        self._rule_numbers_closed = False
        self._rule_numbers_file = self.rule_numbers_store(hass, config_entry.entry_id)
        # The reference and the contents every rule was last seen with, per
        # store and row; see
        # _follow_rule_references.
        self._rule_references: dict[str, dict[str, tuple[str, str]]] = {}

    # Entity keys whose reference moved from the rule contents to the comment.
    _COMMENT_KEYED_RULES = ("nat", "mangle", "routing_rules", "filter", "raw", "queue", *_IPV6_FIREWALL_MENUS)

    def _migrate_rule_unique_ids(self) -> None:
        """Point entities created under the content based scheme at the new id.

        Rewrites the unique_id in place instead of dropping the registry entry,
        so renames, area, icon and enabled state survive. Runs once per start
        and is idempotent: once an entity carries the new id there is nothing
        left to look up.
        """
        if self._rule_uids_migrated:
            return
        self._rule_uids_migrated = True

        registry = er.async_get(self.hass)
        entry_id = self.config_entry.entry_id
        for key in self._COMMENT_KEYED_RULES:
            stale = self._get_stale_counters(key)
            live = [vals for uid, vals in self.ds.get(key, {}).items() if uid not in stale]
            # The content references that rules on the router hold right now,
            # which are the rules without a comment. An entity registered
            # under one of them belongs to that rule and is never handed to
            # another: a commented copy of an uncommented rule has the same
            # contents, and would otherwise take over its entity.
            in_use = {slugify(str(vals.get("uniq-id", "")).lower()) for vals in live if vals.get("uniq-id") == vals.get("legacy-uniq-id")}
            # Contents shared by rules with different comments: which of them
            # the entity registered under those contents belonged to cannot
            # be told, so it is moved to neither.
            comments_by_contents: dict[str, set[str]] = {}
            for vals in live:
                comments_by_contents.setdefault(str(vals.get("legacy-uniq-id", "")), set()).add(str(vals.get("comment", "")))
            ambiguous = {contents for contents, comments in comments_by_contents.items() if len(comments) > 1}
            for vals in self.ds.get(key, {}).values():
                current = str(vals.get("uniq-id", ""))
                if not current:
                    continue
                new_uid = f"{entry_id}-{key}-{slugify(current.lower())}"
                if registry.async_get_entity_id(SWITCH_DOMAIN, DOMAIN, new_uid):
                    continue
                # Two earlier schemes can be in place: the reference generated
                # from the rule contents, and the one built from the comment
                # before it was decoded.
                for legacy in (vals.get("legacy-uniq-id"), vals.get(f"comment{RAW_SUFFIX}")):
                    legacy = str(legacy or "")
                    if not legacy or legacy == current or slugify(legacy.lower()) in in_use:
                        continue
                    if legacy in ambiguous and legacy == str(vals.get("legacy-uniq-id", "")):
                        continue
                    old_uid = f"{entry_id}-{key}-{slugify(legacy.lower())}"
                    entity_id = registry.async_get_entity_id(SWITCH_DOMAIN, DOMAIN, old_uid)
                    if entity_id is None:
                        continue
                    registry.async_update_entity(entity_id, new_unique_id=new_uid)
                    _LOGGER.debug(
                        "Mikrotik %s moved %s to the comment based unique_id",
                        self.host,
                        entity_id,
                    )
                    break

    def _follow_rule_references(self) -> None:
        """Keep a rule's entity when the rule's reference changes while Home Assistant runs.

        The reference is the comment where there is one and the rule contents
        otherwise, so it changes when a comment is added, removed or edited,
        and when identical rules gain a number. The row is still the same
        row, and the entity object stays bound to it; only the unique id the
        registry holds would no longer match, and a second entity would be
        registered for the rule while the first stayed until the next start.
        So the registry entry is moved to the new unique id, and entity id,
        name and area stay as they are.

        Only the case that leaves no doubt is handled: the same RouterOS id,
        the same contents apart from the comment, an entry registered under
        the old unique id that is this row's, a new unique id that no entry
        holds and no other rule on the router maps to, and an old one that
        no other rule has taken. Everything else is left exactly as it was
        before this existed, a second entity until the next start: rules
        that trade or pass on their comments, a unique id that is taken,
        contents that changed as well. A switch that is not moved cannot end
        up on another rule; one that is moved on a guess could.
        """
        registry = er.async_get(self.hass)
        for key in self._COMMENT_KEYED_RULES:
            stale = self._get_stale_counters(key)
            known = self._rule_references.get(key, {})
            now: dict[str, tuple[str, str]] = {}
            changed: list[str] = []
            for uid, vals in self.ds.get(key, {}).items():
                seen = (str(vals.get("uniq-id", "")), self._rule_contents(key, vals))
                # A row on the pruning grace is not refreshed, so there is
                # nothing to follow; what is known of it is kept in case the
                # next read brings it back.
                if uid in stale:
                    now[uid] = known.get(uid, seen)
                    continue
                now[uid] = seen
                if uid in known and known[uid][1] == seen[1] and self._rule_unique_id(key, known[uid][0]) != self._rule_unique_id(key, seen[0]):
                    changed.append(uid)
            self._rule_references[key] = now
            if not changed:
                continue

            # How many rules map to each unique id in this read, and how
            # many went by each one before.
            wanted = Counter(self._rule_unique_id(key, reference) for uid, (reference, _contents) in now.items() if uid not in stale)
            held = Counter(self._rule_unique_id(key, reference) for reference, _contents in known.values())
            # Decided for all rows against the registry as it stands, then
            # carried out, so that no move depends on another.
            moves = []
            for uid in changed:
                old_uid, new_uid = self._rule_unique_id(key, known[uid][0]), self._rule_unique_id(key, now[uid][0])
                if wanted[new_uid] != 1 or wanted[old_uid] or held[old_uid] != 1:
                    continue
                entity_id = registry.async_get_entity_id(SWITCH_DOMAIN, DOMAIN, old_uid)
                if entity_id is None or registry.async_get_entity_id(SWITCH_DOMAIN, DOMAIN, new_uid) is not None:
                    continue
                if self._entity_row(entity_id) not in (None, uid):
                    continue
                moves.append((entity_id, new_uid))
            for entity_id, new_uid in moves:
                registry.async_update_entity(entity_id, new_unique_id=new_uid)
                _LOGGER.debug("Mikrotik %s moved %s along with its rule to %s", self.host, entity_id, new_uid)

    @staticmethod
    def _rule_contents(key: str, vals: dict) -> str:
        """What a rule does, without its comment.

        The reference a rule had before comments were used is that for every
        store but the routing rules, where it begins with the comment. That
        string stays as it is, unique ids were made of it.
        """
        if key == "routing_rules":
            return ",".join(str(vals.get(field, "")) for field in ("action", "src-address", "dst-address", "routing-mark", "interface"))
        return str(vals.get("legacy-uniq-id", ""))

    def _rule_unique_id(self, key: str, reference: str) -> str:
        """The unique id of the switch of a rule with this reference."""
        return f"{self.config_entry.entry_id}-{key}-{slugify(reference.lower())}"

    def _entity_row(self, entity_id: str) -> str | None:
        """The store key the entity behind ``entity_id`` is bound to, None when it is not loaded."""
        for platform in ep.async_get_platforms(self.hass, DOMAIN):
            entity = platform.entities.get(entity_id)
            if entity is not None:
                return getattr(entity, "_uid", None)
        return None

    @staticmethod
    def rule_numbers_store(hass, entry_id: str) -> Store:
        """Where the numbers of identical rules are kept across restarts, per config entry."""
        return Store(hass, 1, f"{DOMAIN}.rule_numbers.{entry_id}")

    async def _async_load_rule_numbers(self) -> None:
        """Bring back the numbers identical rules had before the restart.

        Kept by RouterOS id, which a rule keeps while Home Assistant is down.
        A number is only used again for a row that is on the router with the
        reference the number was given under; _disambiguate_uniq_ids drops
        the rest on the first read. Without the file, or with one that cannot
        be read, the rules are numbered in the order the router lists them,
        as they always were.
        """
        if self._rule_numbers_loaded:
            return
        try:
            saved = await self._rule_numbers_file.async_load()
        except Exception as error:  # a damaged file must not stop the integration
            _LOGGER.warning("Mikrotik %s could not read the numbers of identical rules, numbering them anew: %s", self.host, error)
            saved = None
        self._rule_numbers_loaded = True
        if not isinstance(saved, dict):
            return
        for key in self._RULE_MENUS:
            groups = saved.get(key)
            if not isinstance(groups, dict):
                continue
            numbers = {}
            for base, held in groups.items():
                if (
                    isinstance(held, dict)
                    and all(isinstance(uid, str) and isinstance(number, int) and not isinstance(number, bool) and number > 0 for uid, number in held.items())
                    and len(set(held.values())) == len(held)
                ):
                    numbers[str(base)] = dict(held)
            if numbers:
                self._rule_numbers[key] = numbers
        self._rule_numbers_saved = copy.deepcopy(self._rule_numbers)

    def _save_rule_numbers(self) -> None:
        """Write the numbers out when they changed."""
        if self._rule_numbers_closed:
            # A read that was under way when the entry was unloaded. Saving
            # now would bring back the file a removed entry just deleted, or
            # write over the one a reloaded entry has since written.
            return
        snapshot = copy.deepcopy({key: numbers for key, numbers in self._rule_numbers.items() if numbers})
        if snapshot == self._rule_numbers_saved:
            return
        self._rule_numbers_saved = snapshot
        self._rule_numbers_unwritten = True
        self._rule_numbers_file.async_delay_save(lambda: snapshot, 5)

    async def async_write_rule_numbers(self) -> None:
        """Write the numbers out now, for an entry that is being unloaded.

        A save that is still waiting would otherwise be written after the
        entry is gone, and bring back the file its removal had just deleted.
        """
        self._rule_numbers_closed = True
        if not self._rule_numbers_unwritten:
            return
        try:
            await self._rule_numbers_file.async_save(self._rule_numbers_saved)
        except Exception as error:  # a full disk must not keep the entry from unloading
            _LOGGER.warning("Mikrotik %s could not save the numbers of identical rules: %s", self.host, error)
            return
        self._rule_numbers_unwritten = False

    def _number_identical_rules(self, key: str) -> list[str]:
        """Number the rules of a store that share a reference; return those references."""
        return _disambiguate_uniq_ids(self.ds[key], self._get_stale_counters(key), self._rule_numbers.setdefault(key, {}))

    DUPLICATE_RULES_ISSUE_ID = "duplicate_rules"

    # The menu each rule store is read from, as the user finds it on the router.
    _RULE_MENUS = {
        "nat": "/ip/firewall/nat",
        "mangle": "/ip/firewall/mangle",
        "routing_rules": "/routing/rule",
        "filter": "/ip/firewall/filter",
        "raw": "/ip/firewall/raw",
        "queue": "/queue/simple",
        **{store: menu for store, (menu, _extras) in _IPV6_FIREWALL_MENUS.items()},
    }

    def _check_duplicate_rules(self) -> None:
        """Tell the user while rules exist that only a number keeps apart.

        The number is kept by the RouterOS id of the rule, which is all
        there is to go by: the rules are identical. A router that hands out
        new ids, after a reset for one, leaves nothing to tell them apart.
        Distinct comments do, and that is the user's to do.
        """
        menus = []
        for store, menu in self._RULE_MENUS.items():
            stale = self._get_stale_counters(store)
            rows = self.ds.get(store, {})
            if any(uid in rows and uid not in stale for held in self._rule_numbers.get(store, {}).values() for uid in held):
                menus.append(menu)
        issue_id = self._issue_id(self.DUPLICATE_RULES_ISSUE_ID)
        if not menus:
            async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=IssueSeverity.WARNING,
            translation_key="duplicate_rules",
            translation_placeholders={"host": self.host, "menus": ", ".join(menus)},
        )

    def _get_stale_counters(self, key: str) -> dict:
        """Get or create stale counter dict for a data path."""
        if key not in self._stale_counters:
            self._stale_counters[key] = {}
        return self._stale_counters[key]

    # ---------------------------
    #   option_track_iface_clients
    # ---------------------------
    @property
    def option_track_iface_clients(self):
        """Always show client MAC and IP on interface sensors."""
        return True

    # ---------------------------
    #   option_track_network_hosts
    # ---------------------------
    @property
    def option_track_network_hosts(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_TRACK_HOSTS, DEFAULT_TRACK_HOSTS)

    # ---------------------------
    #   option_track_hosts_local_ports
    # ---------------------------
    @property
    def option_track_hosts_local_ports(self):
        """Whether a host only counts while a local bridge port has learned it."""
        return self.config_entry.options.get(CONF_TRACK_HOSTS_LOCAL_PORTS, DEFAULT_TRACK_HOSTS_LOCAL_PORTS)

    # ---------------------------
    #   option_track_network_hosts_timeout
    # ---------------------------
    @property
    def option_track_network_hosts_timeout(self):
        """Seconds before an unseen wired host is considered offline."""
        return timedelta(seconds=self.config_entry.options.get(CONF_TRACK_HOSTS_TIMEOUT, DEFAULT_TRACK_HOST_TIMEOUT))

    # ---------------------------
    #   option_sensor_interfaces
    # ---------------------------
    @property
    def option_sensor_interfaces(self):
        """Config entry option to create entities for network interfaces."""
        return self.config_entry.options.get(CONF_SENSOR_INTERFACES, DEFAULT_SENSOR_INTERFACES)

    # ---------------------------
    #   option_sensor_port_traffic
    # ---------------------------
    @property
    def option_sensor_port_traffic(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_PORT_TRAFFIC, DEFAULT_SENSOR_PORT_TRAFFIC)

    # ---------------------------
    #   option_sensor_client_traffic
    # ---------------------------
    @property
    def option_sensor_client_traffic(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_CLIENT_TRAFFIC, DEFAULT_SENSOR_CLIENT_TRAFFIC)

    # ---------------------------
    #   option_sensor_client_captive
    # ---------------------------
    @property
    def option_sensor_client_captive(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_CLIENT_CAPTIVE, DEFAULT_SENSOR_CLIENT_CAPTIVE)

    # ---------------------------
    #   option_sensor_simple_queues
    # ---------------------------
    @property
    def option_sensor_simple_queues(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_SIMPLE_QUEUES, DEFAULT_SENSOR_SIMPLE_QUEUES)

    # ---------------------------
    #   option_sensor_nat
    # ---------------------------
    @property
    def option_sensor_nat(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_NAT, DEFAULT_SENSOR_NAT)

    # ---------------------------
    #   option_sensor_mangle
    # ---------------------------
    @property
    def option_sensor_mangle(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_MANGLE, DEFAULT_SENSOR_MANGLE)

    # ---------------------------
    #   option_sensor_routing_rules
    # ---------------------------
    @property
    def option_sensor_routing_rules(self):
        """Config entry option for routing rules."""
        return self.config_entry.options.get(CONF_SENSOR_ROUTING_RULES, DEFAULT_SENSOR_ROUTING_RULES)

    # ---------------------------
    #   option_sensor_wireguard
    # ---------------------------
    @property
    def option_sensor_wireguard(self):
        """Config entry option for wireguard peers."""
        return self.config_entry.options.get(CONF_SENSOR_WIREGUARD, DEFAULT_SENSOR_WIREGUARD)

    # ---------------------------
    #   option_sensor_containers
    # ---------------------------
    @property
    def option_sensor_containers(self):
        """Config entry option for container sensors."""
        return self.config_entry.options.get(CONF_SENSOR_CONTAINERS, DEFAULT_SENSOR_CONTAINERS)

    # ---------------------------
    #   option_sensor_filter
    # ---------------------------
    @property
    def option_sensor_filter(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_FILTER, DEFAULT_SENSOR_FILTER)

    # ---------------------------
    #   option_sensor_raw
    # ---------------------------
    @property
    def option_sensor_raw(self):
        """Config entry option to create firewall Raw rule switches."""
        return self.config_entry.options.get(CONF_SENSOR_RAW, DEFAULT_SENSOR_RAW)

    # ---------------------------
    #   option_sensor_interface_lists
    # ---------------------------
    @property
    def option_sensor_interface_lists(self):
        """Config entry option to create interface list member switches."""
        return self.config_entry.options.get(CONF_SENSOR_INTERFACE_LISTS, DEFAULT_SENSOR_INTERFACE_LISTS)

    # ---------------------------
    #   option_sensor_ipv6_firewall
    # ---------------------------
    @property
    def option_sensor_ipv6_firewall(self):
        """Config entry option to create IPv6 firewall rule switches."""
        return self.config_entry.options.get(CONF_SENSOR_IPV6_FIREWALL, DEFAULT_SENSOR_IPV6_FIREWALL)

    # ---------------------------
    #   option_sensor_routes
    # ---------------------------
    @property
    def option_sensor_routes(self):
        """Config entry option to create route sensors."""
        return self.config_entry.options.get(CONF_SENSOR_ROUTES, DEFAULT_SENSOR_ROUTES)

    # ---------------------------
    #   option_sensor_lte
    # ---------------------------
    @property
    def option_sensor_lte(self):
        """Config entry option to create LTE modem sensors."""
        return self.config_entry.options.get(CONF_SENSOR_LTE, DEFAULT_SENSOR_LTE)

    # ---------------------------
    #   option_sensor_kidcontrol
    # ---------------------------
    @property
    def option_sensor_kidcontrol(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_KIDCONTROL, DEFAULT_SENSOR_KIDCONTROL)

    # ---------------------------
    #   option_sensor_netwatch
    # ---------------------------
    @property
    def option_sensor_netwatch(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_NETWATCH_TRACKER, DEFAULT_SENSOR_NETWATCH_TRACKER)

    # ---------------------------
    #   option_sensor_ppp
    # ---------------------------
    @property
    def option_sensor_ppp(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_PPP, DEFAULT_SENSOR_PPP)

    # ---------------------------
    #   option_sensor_scripts
    # ---------------------------
    @property
    def option_sensor_scripts(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_SCRIPTS, DEFAULT_SENSOR_SCRIPTS)

    # ---------------------------
    #   option_sensor_environment
    # ---------------------------
    @property
    def option_sensor_environment(self):
        """Config entry option to not track ARP."""
        return self.config_entry.options.get(CONF_SENSOR_ENVIRONMENT, DEFAULT_SENSOR_ENVIRONMENT)

    # ---------------------------
    #   option_scan_interval
    # ---------------------------
    @property
    def option_scan_interval(self):
        """Config entry option scan interval."""
        scan_interval = self.config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        return timedelta(seconds=scan_interval)

    # ---------------------------
    #   connected
    # ---------------------------
    def connected(self):
        """Return connected state"""
        return self.api.connected()

    # ---------------------------
    #   set_value
    # ---------------------------
    def set_value(self, path, param, value, mod_param, mod_value):
        """Change value using Mikrotik API"""
        return self.api.set_value(path, param, value, mod_param, mod_value)

    # ---------------------------
    #   execute
    # ---------------------------
    def execute(self, path, command, param, value, attributes=None):
        """Change value using Mikrotik API"""
        return self.api.execute(path, command, param, value, attributes)

    # ---------------------------
    #   get_capabilities
    # ---------------------------
    def get_capabilities(self):
        """Update Mikrotik data"""
        packages = parse_api(
            data={},
            source=self.api.query("/system/package"),
            key="name",
            vals=[
                {"name": "name"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
        )

        if 0 < self.major_fw_version >= 7:
            self._detect_v7_wifi(packages)

        if _package_enabled(packages, "ups"):
            self.support_ups = True

        if _package_enabled(packages, "gps"):
            self.support_gps = True

        # WireGuard is built-in from RouterOS v7
        if self.major_fw_version >= 7 or _package_enabled(packages, "wireguard"):
            self.support_wireguard = True

        # Container support available from RouterOS v7
        if self.major_fw_version >= 7:
            self.support_containers = True

    def _detect_v7_wifi(self, packages) -> None:
        """Work out which wifi stacks the router runs, on RouterOS v7.

        A router can run more than one: an older radio keeps the legacy
        "wireless" package next to the new "wifi" one, and from 7.13 the new
        stack is built in even where only the legacy radio is used. Picking
        a single stack from the version left such routers asking a menu that
        did not exist, and their wireless clients were never seen. So every
        stack the packages point at is a candidate, and the router is asked
        which of the menus it really has.
        """
        self.support_ppp = True
        candidates = []
        if _package_enabled(packages, "wifiwave2"):
            candidates.append("wifiwave2")
        if self._has_v7_wifi_module(packages):
            candidates.append("wifi")
        if _package_enabled(packages, "wireless") or (self.minor_fw_version < 13 and not candidates):
            candidates.append("wireless")
        present = [module for module in candidates if self.api.query_where(f"/interface/{module}", {"disabled": "no"}) is not None]
        # The probe asks for enabled interfaces; a stack whose menu exists but
        # holds none right now answers with an empty list, and is kept.
        self._wifimodules = present or candidates[:1]
        self.support_wireless = bool(self._wifimodules)
        # The legacy CAPsMAN has its own menu, and its clients show up only
        # there. The new stacks list their controller's clients in their own
        # registration table, which is read with the stack. A router that
        # controls legacy CAPs from a release that also carries the new stack
        # has both, so the controller is probed on its own rather than
        # inferred from the stacks.
        self.support_capsman = "wireless" in self._wifimodules and self.api.query_where("/caps-man/interface", {"disabled": "no"}) is not None

        _LOGGER.debug(
            "Mikrotik %s wifi modules=%s (candidates %s)",
            self.host,
            self._wifimodules,
            candidates,
        )

    def _has_v7_wifi_module(self, packages) -> bool:
        """Return True when any v7 ``wifi``/``wifi-qcom*`` package is usable."""
        return (
            _package_enabled(packages, "wifi")
            or _package_enabled(packages, "wifi-qcom")
            or _package_enabled(packages, "wifi-qcom-ac")
            or (self.major_fw_version == 7 and self.minor_fw_version >= 13)
            or self.major_fw_version > 7
        )

    # ---------------------------
    #   async_get_host_hass
    # ---------------------------
    def _mac_from_host_entity(self, entity) -> str | None:
        """Extract the MAC from a device_tracker entity's unique_id."""
        parts = entity.unique_id.split("-")
        if len(parts) < 3 or parts[1] != "host":
            return None

        if parts[0] == self.config_entry.entry_id:
            mac = parts[2].replace("_", ":").upper()
        elif parts[0] == self.name.lower() and ":" in parts[2]:
            mac = parts[2].upper()
        else:
            return None

        return mac if len(mac) == 17 else None

    async def async_get_host_hass(self):
        """Get host data from HA entity registry"""
        registry = entity_registry.async_get(self.hass)
        for entity in registry.entities.values():
            if entity.config_entry_id != self.config_entry.entry_id:
                continue
            if not entity.entity_id.startswith("device_tracker."):
                continue
            mac = self._mac_from_host_entity(entity)
            if mac is None:
                continue
            self.ds["host_hass"][mac] = entity.original_name

    # ---------------------------
    #   _async_update_data
    # ---------------------------
    async def _async_update_data(self):
        """Run one cycle and note when it began and ended, for the watchdog."""
        with cycle(self):
            return await self._async_run_cycle()

    async def _async_run_cycle(self):
        """Update Mikrotik data"""
        _cycle_start = datetime.now()
        _LOGGER.debug("Mikrotik %s starting data update cycle", self.host)
        await self._async_load_rule_numbers()
        # Fetch resource once per cycle, up front, so it is fresh every cycle
        # and already populated before get_system_routerboard (which reads its
        # board-name) runs inside the hardware-info block below.
        await self.hass.async_add_executor_job(self.get_system_resource)
        delta = datetime.now().replace(microsecond=0) - self.last_hwinfo_update
        if self.api.has_reconnected() or delta.total_seconds() > 60 * 60 * 4:
            await self.hass.async_add_executor_job(self.get_access)

            if self.api.connected():
                await self.hass.async_add_executor_job(self.get_firmware_update)

            if self.api.connected():
                await self.hass.async_add_executor_job(self.get_capabilities)

            if self.api.connected():
                await self.hass.async_add_executor_job(self.get_system_routerboard)

            if self.api.connected() and self.option_sensor_scripts:
                await self.hass.async_add_executor_job(self.get_script)

            if self.api.connected():
                await self.hass.async_add_executor_job(self.get_dhcp_network)

            if self.api.connected():
                await self.hass.async_add_executor_job(self.get_dns)

            if not self.api.connected():
                if self.api.error == "wrong_login":
                    async_create_issue(
                        self.hass,
                        DOMAIN,
                        self._issue_id("wrong_credentials"),
                        is_fixable=False,
                        severity=IssueSeverity.ERROR,
                        translation_key="wrong_credentials",
                        translation_placeholders={"host": self.host},
                    )
                elif self.api.error in ("ssl_handshake_failure", "ssl_verify_failure"):
                    async_create_issue(
                        self.hass,
                        DOMAIN,
                        self._issue_id("ssl_error"),
                        is_fixable=False,
                        severity=IssueSeverity.ERROR,
                        translation_key="ssl_error",
                        translation_placeholders={"host": self.host},
                    )
                if self.api.error == "wrong_login":
                    raise ConfigEntryAuthFailed(f"Invalid credentials for {self.host}")
                raise UpdateFailed("Mikrotik Disconnected")

            if self.api.connected():
                self.last_hwinfo_update = datetime.now().replace(microsecond=0)
                async_delete_issue(self.hass, DOMAIN, self._issue_id("wrong_credentials"))
                async_delete_issue(self.hass, DOMAIN, self._issue_id("ssl_error"))
                self._delete_legacy_issues()
                missing = self.ds.get("access_missing", [])
                if missing:
                    async_create_issue(
                        self.hass,
                        DOMAIN,
                        self._issue_id("insufficient_permissions"),
                        is_fixable=False,
                        severity=IssueSeverity.WARNING,
                        translation_key="insufficient_permissions",
                        translation_placeholders={
                            "host": self.host,
                            "username": self.config_entry.data[CONF_USERNAME],
                            "missing": ", ".join(missing),
                        },
                    )
                else:
                    async_delete_issue(self.hass, DOMAIN, self._issue_id("insufficient_permissions"))

        if self.api.connected():
            await self.hass.async_add_executor_job(self.get_system_health)

        if self.api.connected():
            await self.hass.async_add_executor_job(self.get_dhcp_client)

        if self.api.connected():
            await self.hass.async_add_executor_job(self.get_interface)

        if self.api.connected() and self.option_sensor_interfaces:
            await self.hass.async_add_executor_job(self.get_ip_address)

        if self.api.connected():
            await self.hass.async_add_executor_job(self.get_cloud)

        if self.api.connected() and not self.ds["host_hass"]:
            await self.async_get_host_hass()

        if self.api.connected() and self.support_capsman:
            await self.hass.async_add_executor_job(self.get_capsman_hosts)

        if self.api.connected() and self.support_wireless:
            await self.hass.async_add_executor_job(self.get_wireless)

        if self.api.connected() and self.support_wireless:
            await self.hass.async_add_executor_job(self.get_wireless_hosts)

        if self.api.connected():
            await self.hass.async_add_executor_job(self.get_bridge)

        if self.api.connected():
            await self.hass.async_add_executor_job(self.get_arp)

        if self.api.connected():
            await self.hass.async_add_executor_job(self.get_dhcp)

        if self.api.connected():
            await self.async_process_host()

        # Its whole output is the client-ip/client-mac attributes on interface
        # entities, and it needs the bonding data that the reduced interface
        # pass does not fetch. With no interface entities there is nothing to
        # fill and nothing to read it, so the work is skipped rather than run
        # against data it cannot resolve.
        if self.api.connected() and self.option_sensor_interfaces:
            await self.hass.async_add_executor_job(self.process_interface_client)

        if self.api.connected() and self.option_sensor_nat:
            await self.hass.async_add_executor_job(self.get_nat)

        if self.api.connected() and self.option_sensor_kidcontrol:
            await self.hass.async_add_executor_job(self.get_kidcontrol)

        if self.api.connected() and self.option_sensor_mangle:
            await self.hass.async_add_executor_job(self.get_mangle)

        if self.api.connected() and self.option_sensor_routing_rules:
            await self.hass.async_add_executor_job(self.get_routing_rules)

        if self.api.connected() and self.support_wireguard and self.option_sensor_wireguard:
            await self.hass.async_add_executor_job(self.get_wireguard_peers)

        if self.api.connected() and self.support_containers and self.option_sensor_containers:
            await self.hass.async_add_executor_job(self.get_containers)

        if self.api.connected():
            await self.hass.async_add_executor_job(self.get_device_mode)
        if self.api.connected():
            await self.hass.async_add_executor_job(self.get_packages)

        if self.api.connected() and self.option_sensor_filter:
            await self.hass.async_add_executor_job(self.get_filter)

        if self.api.connected() and self.option_sensor_lte:
            await self.hass.async_add_executor_job(self.get_lte)

        if self.api.connected() and self.option_sensor_raw:
            await self.hass.async_add_executor_job(self.get_raw)

        if self.api.connected() and self.option_sensor_ipv6_firewall:
            await self.hass.async_add_executor_job(self.get_ipv6_firewall)

        if self.api.connected() and self.option_sensor_interface_lists:
            await self.hass.async_add_executor_job(self.get_interface_list_members)

        if self.api.connected() and self.option_sensor_routes:
            await self.hass.async_add_executor_job(self.get_route)
            if not self._routes_restored:
                self._restore_dynamic_routes(everything=not self._routes_read)
            if self._routes_replaced:
                self._remove_replaced_routes()

        if self.api.connected() and self.option_sensor_netwatch:
            await self.hass.async_add_executor_job(self.get_netwatch)

        if self.api.connected() and self.support_ppp and self.option_sensor_ppp:
            await self.hass.async_add_executor_job(self.get_ppp)

        if self.api.connected() and 0 < self.major_fw_version >= 7:
            await self.hass.async_add_executor_job(self.sync_kid_control_monitoring_profile)

        if self.api.connected() and self.option_sensor_client_traffic and 0 < self.major_fw_version >= 7:
            await self.hass.async_add_executor_job(self.process_kid_control_devices)

        if self.api.connected() and self.option_sensor_client_captive:
            await self.hass.async_add_executor_job(self.get_captive)

        if self.api.connected() and self.option_sensor_simple_queues:
            await self.hass.async_add_executor_job(self.get_queue)

        if self.api.connected() and self.option_sensor_environment:
            await self.hass.async_add_executor_job(self.get_environment)

        if self.api.connected() and self.support_ups:
            await self.hass.async_add_executor_job(self.get_ups)

        if self.api.connected() and self.support_gps:
            await self.hass.async_add_executor_job(self.get_gps)

        if not self.api.connected():
            if self.api.error == "wrong_login":
                raise ConfigEntryAuthFailed(f"Invalid credentials for {self.host}")
            raise UpdateFailed("Mikrotik Disconnected")

        _cycle_s = (datetime.now() - _cycle_start).total_seconds()
        if _cycle_s > 5:
            _LOGGER.warning(
                "Mikrotik %s update cycle took %.1fs (interfaces=%d, hosts=%d) — consider increasing scan interval",
                self.host,
                _cycle_s,
                len(self.ds.get("interface", {})),
                len(self.ds.get("host", {})),
            )
        _LOGGER.debug(
            "Mikrotik %s data update cycle complete (interfaces=%d, hosts=%d, routing_rules=%d)",
            self.host,
            len(self.ds.get("interface", {})),
            len(self.ds.get("host", {})),
            len(self.ds.get("routing_rules", {})),
        )
        self._decode_text_fields()
        self._check_encoding_entity_ids()
        self._migrate_rule_unique_ids()
        self._follow_rule_references()
        self._check_duplicate_rules()
        self._save_rule_numbers()
        self._refresh_core_device_sw_version()
        async_dispatcher_send(self.hass, f"update_sensors_{self.config_entry.entry_id}", self)
        return self.ds

    # ---------------------------
    #   text encoding
    # ---------------------------
    @property
    def option_text_encoding(self):
        """Fallback codepage for free-text fields that are not valid UTF-8."""
        return self.config_entry.options.get(CONF_TEXT_ENCODING, DEFAULT_TEXT_ENCODING)

    # Free-text fields that a user may fill with non-ASCII characters. The API
    # connection reads bytes as latin-1 (lossless), so these hold the raw bytes.
    _TEXT_FIELDS = {
        "dhcp": ("comment", "host-name"),
        "dns": ("comment",),
        "interface": ("comment",),
        "nat": ("comment",),
        "mangle": ("comment",),
        "filter": ("comment",),
        "raw": ("comment",),
        "ipv6_filter": ("comment",),
        "ipv6_raw": ("comment",),
        "ipv6_nat": ("comment",),
        "ipv6_mangle": ("comment",),
        "interface_list_member": ("comment", "list", "interface"),
        "route": ("comment",),
        "routing_rules": ("comment",),
        "host": ("host-name",),
        "client_traffic": ("host-name",),
        # These also surface the comment: netwatch and WireGuard peers use it as
        # the entity name, containers and queues derive their name or key from
        # it, and IP addresses expose it as an attribute.
        "netwatch": ("comment", "name"),
        "wireguard_peers": ("comment",),
        "containers": ("comment",),
        "queue": ("comment",),
        "ip_address": ("comment",),
    }

    def _decode_text(self, value):
        """Re-interpret a latin-1 passthrough string as UTF-8, else fallback codepage."""
        if not isinstance(value, str):
            return value
        try:
            raw = value.encode("latin-1")
        except UnicodeEncodeError:
            return value
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            fallback = self.option_text_encoding
            if fallback in ("ISO-8859-1", "latin-1", "latin1"):
                return value
            try:
                return raw.decode(fallback, errors="replace")
            except (LookupError, UnicodeDecodeError):
                return value

    def _decode_store(self, store: str) -> None:
        """Decode the free-text fields of one store in place.

        Call this right after the store is filled and before anything is
        derived from those fields, so keys and names are built from readable
        text. When decoding changes a value, the original is kept next to it so
        entity ids generated from the misdecoded text stay recognisable (see
        encoding_repair).
        """
        fields = self._TEXT_FIELDS.get(store)
        if not fields:
            return
        for entry in self.ds.get(store, {}).values():
            if not isinstance(entry, dict):
                continue
            for field in fields:
                if field not in entry:
                    continue
                raw = entry[field]
                # Already decoded in this cycle, by the reader of the store:
                # the text is what the kept original decodes to. Decoding it
                # again would treat readable text as bytes of the fallback
                # codepage and damage it.
                kept = entry.get(f"{field}{RAW_SUFFIX}")
                if kept is not None and raw == self._decode_text(kept):
                    continue
                decoded = self._decode_text(raw)
                entry[field] = decoded
                if isinstance(raw, str) and raw != decoded:
                    entry[f"{field}{RAW_SUFFIX}"] = raw
                else:
                    entry.pop(f"{field}{RAW_SUFFIX}", None)

    def _decode_text_fields(self) -> None:
        """Decode every known free-text field across the data stores."""
        for store in self._TEXT_FIELDS:
            self._decode_store(store)

    ENCODING_ISSUE_ID = "encoding_entity_ids"

    def _check_encoding_entity_ids(self) -> None:
        """Offer a repair when entity ids still hold misdecoded router text.

        Only entities the user never renamed are considered, and nothing is
        changed here: the rename itself needs an explicit confirmation in the
        repair dialog.
        """
        renames = collect_renames(self.hass, self.config_entry.entry_id, self.ds, self._TEXT_FIELDS)
        issue_id = f"{self.ENCODING_ISSUE_ID}_{self.config_entry.entry_id}"
        if not renames:
            async_delete_issue(self.hass, DOMAIN, issue_id)
            return

        async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=True,
            severity=IssueSeverity.WARNING,
            translation_key="encoding_entity_ids",
            translation_placeholders={
                "host": self.host,
                "count": str(len(renames)),
            },
            data={"entry_id": self.config_entry.entry_id},
        )

    # ---------------------------
    #   _refresh_core_device_sw_version
    # ---------------------------
    def _refresh_core_device_sw_version(self) -> None:
        """Keep the router Core device's firmware version in sync.

        DeviceInfo.sw_version is only read by HA when the device is created,
        so after a RouterOS upgrade the device page keeps showing the old
        version until a reload. Push the current version into the device
        registry whenever it changes.
        """
        serial = self.ds.get("routerboard", {}).get("serial-number", "unknown")
        version = self.ds.get("resource", {}).get("version", "unknown")
        if version in ("unknown", ""):
            return

        registry = dr.async_get(self.hass)
        device = registry.async_get(self.core_device_id) if self.core_device_id else None
        if device is None and serial in ("unknown", ""):
            return
        if device is None:
            # The Core device was not registered at setup (the serial was not
            # known yet), or it was deleted since, so look it up.
            # async_get_device is deprecated since
            # 2026.9 (identifiers are no longer unique across config entries)
            # and goes away in 2027.8; the per-entry lookup that replaces it
            # only exists from 2026.8, and this integration still runs on
            # older releases, so fall back there. Our identifier carries the
            # entry id, so the old call is unambiguous.
            identifier = (DOMAIN, f"{self.config_entry.entry_id}-{serial}")
            lookup = getattr(registry, "async_get_device_by_identifier", None)
            if lookup is not None:
                device = lookup(identifier, self.config_entry.entry_id)
            else:
                device = registry.async_get_device(identifiers={identifier})
            if device is not None:
                # The Core device came back under a new id (the System
                # entities recreated it); new entities link to this one.
                self.core_device_id = device.id
        if device is not None and device.sw_version != version:
            registry.async_update_device(device.id, sw_version=version)

    # ---------------------------
    #   register_core_device
    # ---------------------------
    def register_core_device(self) -> None:
        """Create or refresh the router Core device and remember its id.

        Runs at setup, before the platforms load, so that a host or interface
        device created a moment later can name the Core device by id. Home
        Assistant 2026.9 replaced the via_device tuple with via_device_id and
        removes the tuple in 2027.8; the id is only knowable once the device
        exists, which is why it is created here rather than left to whichever
        System entity happens to load first.
        """
        # A CHR has no routerboard and reports its serial as the literal
        # "N/A", and its Core device has always been keyed on that, because
        # the System entities take the serial as it comes. That is a stable
        # answer and registers. "unknown" is different: it is what an empty
        # routerboard reply leaves behind, and registering on it would create
        # a Core device the entities abandon once the real serial arrives.
        serial = self.ds.get("routerboard", {}).get("serial-number", "unknown")
        if serial in ("unknown", "") or not self.ds.get("resource"):
            return
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.config_entry.entry_id,
            **core_device_kwargs(self.config_entry.entry_id, self.name, self.host, self.ds),
        )
        self.core_device_id = device.id

    # ---------------------------
    #   force_hwinfo_refresh
    # ---------------------------
    def force_hwinfo_refresh(self) -> None:
        """Make the next update cycle re-fetch firmware and hardware info.

        Firmware and update-availability info is only refreshed every few
        hours (the "check for updates" call is slow). Resetting the marker
        lets the refresh_data action pull the current versions on demand.
        """
        self.last_hwinfo_update = datetime(1970, 1, 1)

    # ---------------------------
    #   _remote_login_group
    # ---------------------------
    def _remote_login_group(self) -> str:
        """Return the group RouterOS gives to remotely authenticated logins.

        Empty when the router cannot tell us, in which case the rights stay
        unresolved rather than being guessed at.
        """
        aaa = parse_api(
            data={},
            source=self.api.query("/user/aaa"),
            vals=[{"name": "default-group", "default": ""}],
        )
        return str(aaa.get("default-group", "") or "")

    # ---------------------------
    #   _active_session_group
    # ---------------------------
    def _active_session_group(self, username: str) -> str:
        """Return the group of our own API login as the router sees it.

        /user/active lists every live login with the group it actually got.
        For a RADIUS-validated account that is the group the server sent
        back, which neither /user (the account is not local) nor /user/aaa
        (default-group only applies when the server sends none) can tell.
        Empty when no API session of ours is listed, or when the API logins
        of this account disagree: a RADIUS server may hand out the group by
        source, and the listing does not say which login is this one.
        """
        rows = self.api.query("/user/active") or []
        groups = set()
        for row in rows:
            # An api-ssl login is listed as "api" too, checked on RouterOS 7.
            if row.get("name") != username or row.get("via") != "api":
                continue
            group = str(row.get("group", "") or "")
            if group:
                groups.add(group)
        if len(groups) != 1:
            if groups:
                _LOGGER.debug(
                    "Mikrotik %s lists user %s with more than one group (%s), rights not taken from the login",
                    self.host,
                    username,
                    ", ".join(sorted(groups)),
                )
            return ""
        return groups.pop()

    # Repair issues that used to share one id across every config entry. With
    # two routers, one entry's update deleted or overwrote the other's issue.
    _LEGACY_ISSUE_IDS = ("wrong_credentials", "ssl_error", "insufficient_permissions")

    def _issue_id(self, key: str) -> str:
        """Return the repair issue id of this config entry for ``key``."""
        return f"{key}_{self.config_entry.entry_id}"

    def _delete_legacy_issues(self) -> None:
        """Drop issues raised under the old id shared by all config entries."""
        if self._legacy_issues_deleted:
            return
        self._legacy_issues_deleted = True
        for issue_id in self._LEGACY_ISSUE_IDS:
            async_delete_issue(self.hass, DOMAIN, issue_id)

    def _has_access(self, *policies: str) -> bool:
        """Return True when the account holds every one of ``policies``."""
        return all(policy in self.ds["access"] for policy in policies)

    # ---------------------------
    #   get_access
    # ---------------------------
    def get_access(self) -> None:
        """Get access rights from Mikrotik"""
        tmp_user = parse_api(
            data={},
            source=self.api.query("/user"),
            key="name",
            vals=[
                {"name": "name"},
                {"name": "group"},
            ],
        )

        tmp_group = parse_api(
            data={},
            source=self.api.query("/user/group"),
            key="name",
            vals=[
                {"name": "name"},
                {"name": "policy"},
            ],
        )

        username = self.config_entry.data[CONF_USERNAME]
        group_name = tmp_user.get(username, {}).get("group")
        if not group_name:
            # Not a local user. RouterOS can validate router logins against a
            # RADIUS server (/user/aaa use-radius), and such an account exists
            # on the server rather than on the router, so it is absent from
            # /user. The server names the group in its reply, and the only
            # place the router shows that is the live login itself. Falling
            # back to default-group here used to report a "full" account as
            # read-only, because default-group is what a login gets when the
            # server sends no group, not what this login got.
            group_name = self._active_session_group(username) or self._remote_login_group()

        policy = tmp_group.get(group_name, {}).get("policy") if group_name else None
        if policy:
            self.ds["access"] = policy.split(",")
        elif not self.ds["access"]:
            _LOGGER.debug(
                "Mikrotik %s could not resolve the access rights of user %s, features that require explicit rights stay off",
                self.host,
                username,
            )

        # write: switches, selects and buttons; write + policy: the firmware
        # update check; reboot: reboot/shutdown and installing updates; test:
        # pinging tracked hosts, so only when host tracking is enabled.
        required = ["write", "policy", "reboot"]
        if self.option_track_network_hosts:
            required.append("test")
        missing = [p for p in required if p not in self.ds["access"]]
        self.ds["access_missing"] = missing

        if not self.accessrights_reported:
            self.accessrights_reported = True
            if missing:
                _LOGGER.warning(
                    "Mikrotik %s user %s is missing access rights: %s. Integration functionality will be limited.",
                    self.host,
                    self.config_entry.data[CONF_USERNAME],
                    ", ".join(missing),
                )

    # ---------------------------
    #   get_interface
    # ---------------------------
    def get_interface(self) -> None:
        """Get all interfaces data from Mikrotik"""
        rows = self.api.query("/interface")
        if rows is not None:
            # Every interface by name, also the kinds the store below leaves
            # out: the server side of a PPP link can be a bridge port.
            self.interface_types = {str(row["name"]): str(row.get("type", "")) for row in rows if "name" in row}
        self.ds["interface"] = parse_api(
            data=self.ds["interface"],
            source=rows,
            key="default-name",
            key_secondary="name",
            vals=[
                {"name": "default-name"},
                {"name": ".id"},
                {"name": "name", "default_val": "default-name"},
                {"name": "type", "default": "unknown"},
                {"name": "running", "type": "bool"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
                {"name": "port-mac-address", "source": "mac-address"},
                {"name": "comment"},
                {"name": "last-link-down-time"},
                {"name": "last-link-up-time"},
                {"name": "link-downs"},
                {"name": "tx-queue-drop"},
                # Counters the interface list carries anyway, so reading them
                # costs no extra query. They only become entities when the
                # port error counters option is on. No default: a counter the
                # interface does not report stays empty, so it gets no sensor
                # instead of one that reads a made-up zero.
                {"name": "rx-error"},
                {"name": "tx-error"},
                {"name": "rx-drop"},
                {"name": "tx-drop"},
                {"name": "actual-mtu"},
                {"name": "about", "source": ".about", "default": ""},
                {"name": "rx-current", "source": "rx-byte", "default": 0.0},
                {"name": "tx-current", "source": "tx-byte", "default": 0.0},
            ],
            ensure_vals=[
                {"name": "client-ip-address"},
                {"name": "client-mac-address"},
                {"name": "rx-previous", "default": 0.0},
                {"name": "tx-previous", "default": 0.0},
                {"name": "rx", "default": 0.0},
                {"name": "tx", "default": 0.0},
                {"name": "rx-total", "default": 0.0},
                {"name": "tx-total", "default": 0.0},
            ],
            skip=[
                {"name": "type", "value": "loopback"},
                {"name": "type", "value": "ppp-in"},
                {"name": "type", "value": "pptp-in"},
                {"name": "type", "value": "sstp-in"},
                {"name": "type", "value": "l2tp-in"},
                {"name": "type", "value": "pppoe-in"},
                {"name": "type", "value": "ovpn-in"},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("interface"),
        )

        # The plain /interface list above is what host processing needs: it
        # keeps container veth ports out of the client count and tells a
        # wifi-type bridge port from a wired one. Host processing always runs,
        # so this part may never be skipped. Everything below only feeds
        # interface entities, and skipping it saves one API call per ethernet
        # port on every cycle, which is where the load on a large switch is.
        if not self.option_sensor_interfaces:
            return

        if self.option_sensor_port_traffic:
            self._compute_interface_traffic_deltas()

        self.ds["interface"] = parse_api(
            data=self.ds["interface"],
            source=self.api.query(PATH_INTERFACE_ETHERNET),
            key="default-name",
            key_secondary="name",
            vals=[
                {"name": "default-name"},
                {"name": "name", "default_val": "default-name"},
                {"name": "poe-out", "default": "N/A"},
                {"name": "sfp-shutdown-temperature", "default": 0},
            ],
            skip=[
                {"name": "type", "value": "bridge"},
                {"name": "type", "value": "ppp-in"},
                {"name": "type", "value": "pptp-in"},
                {"name": "type", "value": "sstp-in"},
                {"name": "type", "value": "l2tp-in"},
                {"name": "type", "value": "pppoe-in"},
                {"name": "type", "value": "ovpn-in"},
            ],
        )

        bonding = self._post_process_interfaces()
        if bonding:
            self._load_bonding_slaves()

        self._fetch_poe_status()

    def _fetch_poe_status(self) -> None:
        """Read whether power is actually flowing on the PoE capable ports.

        The port listing only carries the configured mode, so the live status
        comes from a monitor call. That call takes a list of ports, which keeps
        this to a single query however many PoE ports the device has, unlike
        the per port ethernet monitor above.
        """
        names = [vals["name"] for vals in self.ds["interface"].values() if vals.get("poe-out") not in (None, "", "N/A")]
        # A port that stopped being PoE capable, a module that was pulled for
        # example, must not keep its last readings or its sensors.
        for vals in self.ds["interface"].values():
            if vals.get("name") not in names and vals.pop("poe-metered", False):
                vals.update(dict.fromkeys(POE_READINGS))
        if not names:
            return

        rows = self.api.query(
            PATH_INTERFACE_ETHERNET_POE,
            command="monitor",
            args={"numbers": ",".join(names), "once": True},
        )
        answered = {row.get("name") for row in rows or ()}
        self.ds["interface"] = parse_api(
            data=self.ds["interface"],
            source=rows,
            key_search="name",
            vals=[
                {"name": "poe-out-status", "default": "unknown"},
                *({"name": field, "default": None} for field in POE_READINGS),
            ],
        )
        for vals in self.ds["interface"].values():
            if vals.get("name") in names:
                _poe_readings(vals, answered=vals["name"] in answered)

    def _compute_interface_traffic_deltas(self) -> None:
        """Convert rx/tx byte counters into per-second rates."""
        # Measure the gap instead of assuming it. A cycle that runs late, or is
        # missed entirely, still accumulates bytes on the router, so dividing
        # by the configured interval reports a rate as many times too high as
        # the cycle was long, which shows up as traffic that never happened.
        # monotonic, because a clock change must not turn into a traffic spike.
        now = monotonic()
        previous_at, self._traffic_read_at = self._traffic_read_at, now
        interval_seconds = now - previous_at if previous_at is not None else 0.0
        if interval_seconds <= 0:
            # First read of this entry. The per interface priming below already
            # reports zero here, so this only has to be a sane divisor.
            # total_seconds, not seconds: the latter is the within-a-day part,
            # so a day long interval would divide by zero and a longer one by
            # the wrong number.
            interval_seconds = self.option_scan_interval.total_seconds()
        # Two updates can land almost on top of each other, for example a manual
        # refresh right after a poll. Byte counters cannot describe a window
        # that short, and dividing a handful of bytes by a few microseconds
        # reports a rate of billions, so the window has a floor.
        interval_seconds = max(interval_seconds, 1.0)
        for uid, vals in self.ds["interface"].items():
            entry = self.ds["interface"][uid]

            current_tx = vals["tx-current"]
            previous_tx = vals["tx-previous"] or current_tx
            entry["tx"] = round(max(0, current_tx - previous_tx) / interval_seconds)
            entry["tx-previous"] = current_tx

            current_rx = vals["rx-current"]
            previous_rx = vals["rx-previous"] or current_rx
            entry["rx"] = round(max(0, current_rx - previous_rx) / interval_seconds)
            entry["rx-previous"] = current_rx

            entry["tx-total"] = current_tx
            entry["rx-total"] = current_rx

    def _post_process_interfaces(self) -> bool:
        """Stringify comments, fix virtual iface names, and fetch ether monitor data."""
        bonding = False
        for uid, vals in self.ds["interface"].items():
            entry = self.ds["interface"][uid]
            if entry["type"] == "bond":
                bonding = True

            entry["comment"] = str(entry["comment"])

            if vals["default-name"] == "":
                entry["default-name"] = vals["name"]
                entry["port-mac-address"] = f"{vals['port-mac-address']}-{vals['name']}"

            if entry["type"] == "ether":
                self._fetch_ether_monitor(vals)
        return bonding

    def _fetch_ether_monitor(self, vals) -> None:
        """Run /interface/ethernet monitor once for the given ether iface."""
        if "sfp-shutdown-temperature" in vals and vals["sfp-shutdown-temperature"] != "":
            monitor_vals = [
                {"name": "status", "default": "unknown"},
                {"name": "rate", "default": "unknown"},
                {"name": "full-duplex", "default": "unknown"},
                {"name": "auto-negotiation", "default": "unknown"},
                {"name": "advertising", "default": "unknown"},
                {"name": "link-partner-advertising", "default": "unknown"},
                {"name": "sfp-temperature", "default": 0},
                {"name": "sfp-supply-voltage", "default": "unknown"},
                {"name": "sfp-module-present", "default": "unknown"},
                {"name": "sfp-tx-bias-current", "default": "unknown"},
                {"name": "sfp-tx-power", "default": "unknown"},
                {"name": "sfp-rx-power", "default": "unknown"},
                {"name": "sfp-rx-loss", "default": "unknown"},
                {"name": "sfp-tx-fault", "default": "unknown"},
                {"name": "sfp-type", "default": "unknown"},
                {"name": "sfp-connector-type", "default": "unknown"},
                {"name": "sfp-vendor-name", "default": "unknown"},
                {"name": "sfp-vendor-part-number", "default": "unknown"},
                {"name": "sfp-vendor-revision", "default": "unknown"},
                {"name": "sfp-vendor-serial", "default": "unknown"},
                {"name": "sfp-manufacturing-date", "default": "unknown"},
                {"name": "eeprom-checksum", "default": "unknown"},
            ]
        else:
            monitor_vals = [
                {"name": "status", "default": "unknown"},
                {"name": "rate", "default": "unknown"},
                {"name": "full-duplex", "default": "unknown"},
                {"name": "auto-negotiation", "default": "unknown"},
            ]
        self.ds["interface"] = parse_api(
            data=self.ds["interface"],
            source=self.api.query(
                PATH_INTERFACE_ETHERNET,
                command="monitor",
                args={".id": vals[".id"], "once": True},
            ),
            key_search="name",
            vals=monitor_vals,
        )

    def _load_bonding_slaves(self) -> None:
        """Populate ds['bonding'] / ds['bonding_slaves'] when a bond iface exists."""
        self.ds["bonding"] = parse_api(
            data={},
            source=self.api.query("/interface/bonding"),
            key="name",
            vals=[
                {"name": "name"},
                {"name": "mac-address"},
                {"name": "slaves"},
                {"name": "mode"},
            ],
        )

        self.ds["bonding_slaves"] = {}
        for uid, vals in self.ds["bonding"].items():
            for tmp in vals["slaves"].split(","):
                self.ds["bonding_slaves"][tmp] = vals
                self.ds["bonding_slaves"][tmp]["master"] = uid

    # ---------------------------
    #   get_bridge
    # ---------------------------
    def get_bridge(self) -> None:
        """Get system resources data from Mikrotik"""
        rows = self.api.query("/interface/bridge/host")
        if rows is not None:
            # The store below keeps an address after the router has dropped
            # it, which the wireless port check relies on. Where a host is
            # learned right now is kept apart, and a read that failed leaves
            # the last answer standing.
            # An address can be listed once per VLAN, on different ports.
            now: dict[str, set[str]] = {}
            for row in rows:
                if "mac-address" in row and not row.get("local") and row.get("interface"):
                    now.setdefault(str(row["mac-address"]), set()).add(str(row["interface"]))
            self.bridge_host_now = now
        elif self.option_track_hosts_local_ports and self.bridge_host_now is None and not self.bridge_host_unread_reported:
            self.bridge_host_unread_reported = True
            _LOGGER.warning(
                "Mikrotik %s: the bridge host table could not be read, so the option to count a device only on local bridge ports holds nothing back until it can",
                self.host,
            )
        self.ds["bridge_host"] = parse_api(
            data=self.ds["bridge_host"],
            source=rows,
            key="mac-address",
            vals=[
                {"name": "mac-address"},
                {"name": "interface", "default": "unknown"},
                {"name": "bridge", "default": "unknown"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            only=[{"key": "local", "value": False}],
        )

        for _uid, vals in self.ds["bridge_host"].items():
            self.ds["bridge"][vals["bridge"]] = True

    # ---------------------------
    #   process_interface_client
    # ---------------------------
    def process_interface_client(self) -> None:
        # Remove data if disabled
        if not self.option_track_iface_clients:
            for uid in self.ds["interface"]:
                self.ds["interface"][uid]["client-ip-address"] = "disabled"
                self.ds["interface"][uid]["client-mac-address"] = "disabled"
            return

        for uid, vals in self.ds["interface"].items():
            self._resolve_interface_client(uid, vals)

    def _arp_belongs_to_iface(self, iface_name: str, arp_vals) -> bool:
        """Return True if the arp entry matches iface or its bonding master."""
        if arp_vals["interface"] == iface_name:
            return True
        bonding_slaves = self.ds["bonding_slaves"]
        return iface_name in bonding_slaves and bonding_slaves[iface_name]["master"] == arp_vals["interface"]

    def _resolve_interface_client(self, uid, vals) -> None:
        """Populate client-ip/client-mac for interface ``uid`` based on arp + dhcp-client."""
        entry = self.ds["interface"][uid]
        entry["client-ip-address"] = ""
        entry["client-mac-address"] = ""
        for _arp_uid, arp_vals in self.ds["arp"].items():
            if not self._arp_belongs_to_iface(vals["name"], arp_vals):
                continue

            entry["client-ip-address"] = "multiple" if entry["client-ip-address"] else arp_vals["address"]
            entry["client-mac-address"] = "multiple" if entry["client-mac-address"] else arp_vals["mac-address"]

        if entry["client-ip-address"] == "":
            dhcp_client = self.ds["dhcp-client"]
            if entry["name"] in dhcp_client:
                entry["client-ip-address"] = dhcp_client[entry["name"]]["address"]
            else:
                entry["client-ip-address"] = "none"

        if entry["client-mac-address"] == "":
            entry["client-mac-address"] = "none"

    # ---------------------------
    #   get_nat
    # ---------------------------
    def get_nat(self) -> None:
        """Get NAT data from Mikrotik"""
        rows = self.api.query("/ip/firewall/nat")
        if rows is None:
            # A failed read leaves the rules as they are; see _get_ipv6_rules.
            return
        self.ds["nat"] = parse_api(
            data=self.ds["nat"],
            source=rows,
            key=".id",
            vals=[
                {"name": ".id"},
                {"name": "chain", "default": "unknown"},
                {"name": "action", "default": "unknown"},
                {"name": "protocol", "default": "any"},
                {"name": "dst-port", "default": "any"},
                {"name": "in-interface", "default": "any"},
                {"name": "out-interface", "default": "any"},
                {"name": "to-addresses"},
                {"name": "to-ports", "default": "any"},
                {"name": "comment"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            val_proc=[
                [
                    {"name": "uniq-id"},
                    {"action": "combine"},
                    {"key": "chain"},
                    {"text": ","},
                    {"key": "action"},
                    {"text": ","},
                    {"key": "protocol"},
                    {"text": ","},
                    {"key": "in-interface"},
                    {"text": ":"},
                    {"key": "dst-port"},
                    {"text": "-"},
                    {"key": "out-interface"},
                    {"text": ":"},
                    {"key": "to-addresses"},
                    {"text": ":"},
                    {"key": "to-ports"},
                ],
                [
                    {"name": "name"},
                    {"action": "combine"},
                    {"key": "protocol"},
                    {"text": ":"},
                    {"key": "dst-port"},
                ],
            ],
            only=[{"key": "action", "value": _NAT_SWITCH_ACTIONS}],
            prune_stale=True,
            stale_counters=self._get_stale_counters("nat"),
        )

        # A dst-nat rule keeps the name it always had. The other actions carry
        # theirs in the name, so a redirect of a port reads apart from a
        # dst-nat of the same port.
        for vals in self.ds["nat"].values():
            action = vals.get("action", "dst-nat")
            name = str(vals.get("name", ""))
            if action != "dst-nat" and not name.startswith(f"{action},"):
                vals["name"] = f"{action},{name}"

        # Handle duplicate NAT entries - suffix uniq-id with RouterOS ID to keep all rules
        for uid in self.ds["nat"]:
            self.ds["nat"][uid]["comment"] = str(self.ds["nat"][uid]["comment"])
        self._decode_store("nat")
        _prefer_comment_uniq_id(self.ds["nat"], self._get_stale_counters("nat"))
        # The comment alone is the reference of a dst-nat rule, and switches
        # are registered under it. A rule of another action that shares the
        # comment must not collide with it, so its reference names the action.
        for uid, vals in self.ds["nat"].items():
            action = vals.get("action", "dst-nat")
            comment = str(vals.get("comment", "")).strip()
            if action != "dst-nat" and comment and uid not in self._get_stale_counters("nat"):
                vals["uniq-id"] = f"{action},{comment}"

        for tmp_name in self._number_identical_rules("nat"):
            if tmp_name not in self.nat_removed:
                self.nat_removed[tmp_name] = 1
                _LOGGER.info(
                    "Mikrotik %s duplicate NAT rule '%s', a suffix was added to keep both entities. Add unique comments to the rules to remove this warning.",
                    self.host,
                    tmp_name,
                )

    # ---------------------------
    #   get_mangle
    # ---------------------------
    def get_mangle(self) -> None:
        """Get Mangle data from Mikrotik"""
        rows = self.api.query("/ip/firewall/mangle")
        if rows is None:
            # A failed read leaves the rules as they are; see _get_ipv6_rules.
            return
        self.ds["mangle"] = parse_api(
            data=self.ds["mangle"],
            source=rows,
            key=".id",
            vals=[
                {"name": ".id"},
                {"name": "chain"},
                {"name": "action"},
                {"name": "comment"},
                {"name": "address-list"},
                {"name": "passthrough", "type": "bool", "default": False},
                {"name": "protocol", "default": "any"},
                {"name": "src-address", "default": "any"},
                {"name": "src-port", "default": "any"},
                {"name": "dst-address", "default": "any"},
                {"name": "dst-port", "default": "any"},
                {"name": "src-address-list", "default": "any"},
                {"name": "dst-address-list", "default": "any"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            val_proc=[
                [
                    {"name": "uniq-id"},
                    {"action": "combine"},
                    {"key": "chain"},
                    {"text": ","},
                    {"key": "action"},
                    {"text": ","},
                    {"key": "protocol"},
                    {"text": ","},
                    {"key": "src-address"},
                    {"text": ":"},
                    {"key": "src-port"},
                    {"text": "-"},
                    {"key": "dst-address"},
                    {"text": ":"},
                    {"key": "dst-port"},
                    {"text": ","},
                    {"key": "src-address-list"},
                    {"text": "-"},
                    {"key": "dst-address-list"},
                ],
                [
                    {"name": "name"},
                    {"action": "combine"},
                    {"key": "action"},
                    {"text": ","},
                    {"key": "protocol"},
                    {"text": ":"},
                    {"key": "dst-port"},
                ],
            ],
            skip=[
                {"name": "dynamic", "value": True},
                {"name": "action", "value": "jump"},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("mangle"),
        )

        # Handle duplicate Mangle entries - suffix uniq-id with RouterOS ID to keep all rules
        for uid in self.ds["mangle"]:
            self.ds["mangle"][uid]["comment"] = str(self.ds["mangle"][uid]["comment"])
        self._decode_store("mangle")
        _prefer_comment_uniq_id(self.ds["mangle"], self._get_stale_counters("mangle"))

        for tmp_name in self._number_identical_rules("mangle"):
            if tmp_name not in self.mangle_removed:
                self.mangle_removed[tmp_name] = 1
                _LOGGER.info(
                    "Mikrotik %s duplicate Mangle rule '%s', a suffix was added to keep both entities. Add unique comments to the rules to remove this warning.",
                    self.host,
                    tmp_name,
                )

    # ---------------------------
    #   get_routing_rules
    # ---------------------------
    def get_routing_rules(self) -> None:
        """Get Routing Rules data from Mikrotik"""
        _LOGGER.debug("Mikrotik %s fetching routing rules", self.host)
        rows = self.api.query("/routing/rule")
        if rows is None:
            # A failed read leaves the rules as they are; see _get_ipv6_rules.
            return
        self.ds["routing_rules"] = parse_api(
            data=self.ds["routing_rules"],
            source=rows,
            key=".id",
            vals=[
                {"name": ".id"},
                {"name": "comment", "default_val": "src-address"},
                {"name": "action"},
                {"name": "src-address", "default": "any"},
                {"name": "dst-address", "default": "any"},
                {"name": "routing-mark", "default": "any"},
                {"name": "interface", "default": "any"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            val_proc=[
                [
                    {"name": "uniq-id"},
                    {"action": "combine"},
                    {"key": "comment"},
                    {"text": ","},
                    {"key": "action"},
                    {"text": ","},
                    {"key": "src-address"},
                    {"text": ","},
                    {"key": "dst-address"},
                    {"text": ","},
                    {"key": "routing-mark"},
                    {"text": ","},
                    {"key": "interface"},
                ],
                [
                    {"name": "name"},
                    {"action": "combine"},
                    {"key": "comment"},
                    {"text": ","},
                    {"key": "action"},
                    {"text": ","},
                    {"key": "src-address"},
                    {"text": ","},
                    {"key": "dst-address"},
                ],
            ],
            skip=[
                {"name": "dynamic", "value": True},
                {"name": "action", "value": "jump"},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("routing_rules"),
        )

        # Handle duplicate Routing Rules entries - suffix uniq-id with RouterOS ID to keep all rules
        for uid in self.ds["routing_rules"]:
            self.ds["routing_rules"][uid]["comment"] = str(self.ds["routing_rules"][uid]["comment"])
        self._decode_store("routing_rules")
        _prefer_comment_uniq_id(self.ds["routing_rules"], self._get_stale_counters("routing_rules"))

        for tmp_name in self._number_identical_rules("routing_rules"):
            if tmp_name not in self.routing_rules_removed:
                self.routing_rules_removed[tmp_name] = 1
                _LOGGER.info(
                    "Mikrotik %s duplicate Routing Rule '%s', a suffix was added to keep both entities. Add unique comments to the rules to remove this warning.",
                    self.host,
                    tmp_name,
                )

    # ---------------------------
    #   get_wireguard_peers
    # ---------------------------
    def get_wireguard_peers(self) -> None:
        """Get WireGuard peers data from Mikrotik"""
        _LOGGER.debug("Mikrotik %s fetching wireguard peers", self.host)
        self.ds["wireguard_peers"] = parse_api(
            data=self.ds["wireguard_peers"],
            source=self.api.query("/interface/wireguard/peers"),
            key=".id",
            vals=[
                {"name": ".id"},
                {"name": "public-key"},
                {"name": "interface"},
                {"name": "peer-name", "source": "name", "default": ""},
                {"name": "comment", "default": ""},
                {"name": "allowed-address", "default": ""},
                {"name": "rx", "default": "0"},
                {"name": "tx", "default": "0"},
                {"name": "last-handshake", "default": ""},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("wireguard_peers"),
        )

        for uid in self.ds["wireguard_peers"]:
            peer = self.ds["wireguard_peers"][uid]

            # Parse last-handshake string to seconds
            peer["last-handshake-seconds"] = _parse_duration_seconds(str(peer.get("last-handshake", "")))

            # Connected if handshake within last 3 minutes
            peer["connected"] = 0 < peer["last-handshake-seconds"] < 180

            peer["uniq-id"] = peer.get("public-key", uid)

            # name = peer-name > comment > first 8 chars of public-key
            peer_name = str(peer.get("peer-name", "")).strip()
            comment = str(peer.get("comment", "")).strip()
            peer["name"] = peer_name or comment or peer.get("public-key", "")[:8]

    # ---------------------------
    #   get_device_mode
    # ---------------------------
    def get_device_mode(self) -> None:
        """Get Device Mode data from Mikrotik"""
        _LOGGER.debug("Mikrotik %s fetching device mode", self.host)
        self.ds["system_device_mode"] = parse_api(
            data=self.ds["system_device_mode"],
            source=self.api.query("/system/device-mode"),
            vals=[
                {"name": "mode", "default": ""},
                {"name": "container", "type": "bool", "default": False},
                {"name": "zerotier", "type": "bool", "default": False},
                {"name": "ipsec", "type": "bool", "default": False},
                {"name": "hotspot", "type": "bool", "default": False},
                {"name": "bandwidth-test", "type": "bool", "default": False},
                {"name": "traffic-gen", "type": "bool", "default": False},
                {"name": "sniffer", "type": "bool", "default": False},
                {"name": "proxy", "type": "bool", "default": False},
                {"name": "scheduler", "type": "bool", "default": False},
                {"name": "socks", "type": "bool", "default": False},
                {"name": "fetch", "type": "bool", "default": False},
                {"name": "pptp", "type": "bool", "default": False},
                {"name": "l2tp", "type": "bool", "default": False},
                {"name": "romon", "type": "bool", "default": False},
                {"name": "smb", "type": "bool", "default": False},
                {"name": "email", "type": "bool", "default": False},
            ],
        )

    # ---------------------------
    #   get_packages
    # ---------------------------
    def get_packages(self) -> None:
        """Get installed packages data from Mikrotik"""
        _LOGGER.debug("Mikrotik %s fetching packages", self.host)
        raw = self.api.query("/system/package") or []

        active = {p["name"]: p.get("version", "") for p in raw if not p.get("disabled", True) and p.get("name") != "routeros"}

        known = [
            "container",
            "gps",
            "ups",
            "zerotier",
            "dude",
            "iot",
            "wireless",
            "wifi-qcom",
            "wifi-qcom-be",
            "calea",
            "rose-storage",
            "user-manager",
            "tr069-client",
        ]

        result = {"count": len(active)}
        for pkg in known:
            result[pkg] = active.get(pkg, False)

        self.ds["system_packages"] = result

    # ---------------------------
    #   get_containers
    # ---------------------------
    def get_containers(self) -> None:
        """Get Container data from Mikrotik"""
        _LOGGER.debug("Mikrotik %s fetching containers", self.host)
        # None is a failed read and must stay None for parse_api, which
        # prunes on an empty answer but never on a failed one.
        source = self.api.query("/container")
        # The RouterOS list id changes when a container is re-created, which
        # is the standard container upgrade workflow and would spawn duplicate
        # entities (same pattern as issue #20). Key entries by the veth
        # interface instead: every container has one and it survives
        # re-creation. Entries without an interface keep the list id.
        seen_per_iface: dict = {}
        for entry in sorted(source or [], key=lambda e: (str(e.get("interface", "")), str(e.get("root-dir", "")))):
            ref = str(entry.get("interface", "")) or str(entry.get(".id", "")) or "unknown"
            count = seen_per_iface.get(ref, 0) + 1
            seen_per_iface[ref] = count
            entry["uid-ref"] = ref if count == 1 else f"{ref}-{count}"
            # RouterOS 7.23 dropped the "status" text in favour of flags, and
            # like other RouterOS flags each is only present while set. 7.23.3
            # sends stopped=true for a stopped container and nothing for a
            # running one; 7.25 names every state: running, stopped, and
            # and the steps in between (all read live on 7.25.3). Map
            # the flags onto the old text so everything downstream keeps
            # working on every generation. No flag at all is the running
            # container of 7.23.
            if not entry.get("status"):
                entry["status"] = next((text for flag, text in _CONTAINER_STATE_FLAGS if _flag_set(entry.get(flag))), "running")
            if not entry.get("repo") and entry.get("remote-image"):
                entry["repo"] = entry["remote-image"]
            # RouterOS 7.25 lists the mounts under "mount".
            if not entry.get("mounts") and entry.get("mount"):
                entry["mounts"] = entry["mount"]

        self.ds["containers"] = parse_api(
            data=self.ds["containers"],
            source=source,
            key="uid-ref",
            vals=[
                {"name": "uid-ref"},
                {"name": ".id"},
                {"name": "name", "default": ""},
                {"name": "tag", "default": ""},
                {"name": "repo", "default": ""},
                {"name": "os", "default": ""},
                {"name": "arch", "default": ""},
                {"name": "interface", "default": ""},
                {"name": "root-dir", "default": ""},
                {"name": "mounts", "default": ""},
                {"name": "comment", "default": ""},
                {"name": "start-on-boot", "default": "false"},
                {"name": "status", "default": "stopped"},
                {"name": "memory-current", "default": ""},
                {"name": "cpu-usage", "default": ""},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("containers"),
        )

        self._decode_store("containers")

        for uid in self.ds["containers"]:
            container = self.ds["containers"][uid]
            container["uniq-id"] = uid
            comment = str(container.get("comment", "")).strip()
            # RouterOS 7.18 reports the image in "repo", older builds in "tag".
            image = str(container.get("repo", "")).strip() or str(container.get("tag", "")).strip()
            # A name the user chose is the best label, but newer RouterOS
            # generates a UUID name on creation and that means nothing to a
            # human, so only a real name may win (issue 24).
            cname = str(container.get("name", "")).strip()
            if _GENERATED_CONTAINER_NAME.fullmatch(cname):
                cname = ""
            container["display-name"] = cname or comment or image or uid
            # The router reports the state in "status" as text; there is no
            # boolean "running" field, so derive it here.
            container["running"] = str(container.get("status", "")).lower() == "running"

    # ---------------------------
    #   get_filter
    # ---------------------------
    def get_filter(self) -> None:
        """Get Filter data from Mikrotik"""
        rows = self.api.query("/ip/firewall/filter")
        if rows is None:
            # A failed read leaves the rules as they are; see _get_ipv6_rules.
            return
        self.ds["filter"] = parse_api(
            data=self.ds["filter"],
            source=rows,
            key=".id",
            vals=[
                {"name": ".id"},
                {"name": "chain"},
                {"name": "action"},
                {"name": "comment"},
                {"name": "address-list"},
                {"name": "protocol", "default": "any"},
                {"name": "in-interface", "default": "any"},
                {"name": "in-interface-list", "default": "any"},
                {"name": "out-interface", "default": "any"},
                {"name": "out-interface-list", "default": "any"},
                {"name": "src-address", "default": "any"},
                {"name": "src-address-list", "default": "any"},
                {"name": "src-port", "default": "any"},
                {"name": "dst-address", "default": "any"},
                {"name": "dst-address-list", "default": "any"},
                {"name": "dst-port", "default": "any"},
                {"name": "layer7-protocol", "default": "any"},
                {"name": "connection-state", "default": "any"},
                {"name": "tcp-flags", "default": "any"},
                # RouterOS may leave "disabled" out of the reply for a rule
                # that is enabled, so a missing value means not disabled.
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                    "default": False,
                },
            ],
            val_proc=[
                [
                    {"name": "uniq-id"},
                    {"action": "combine"},
                    {"key": "chain"},
                    {"text": ","},
                    {"key": "action"},
                    {"text": ","},
                    {"key": "protocol"},
                    {"text": ","},
                    {"key": "layer7-protocol"},
                    {"text": ","},
                    {"key": "in-interface"},
                    {"text": ","},
                    {"key": "in-interface-list"},
                    {"text": ":"},
                    {"key": "src-address"},
                    {"text": ","},
                    {"key": "src-address-list"},
                    {"text": ":"},
                    {"key": "src-port"},
                    {"text": "-"},
                    {"key": "out-interface"},
                    {"text": ","},
                    {"key": "out-interface-list"},
                    {"text": ":"},
                    {"key": "dst-address"},
                    {"text": ","},
                    {"key": "dst-address-list"},
                    {"text": ":"},
                    {"key": "dst-port"},
                ],
                [
                    {"name": "name"},
                    {"action": "combine"},
                    {"key": "action"},
                    {"text": ","},
                    {"key": "protocol"},
                    {"text": ":"},
                    {"key": "dst-port"},
                ],
            ],
            skip=[
                {"name": "dynamic", "value": True},
                {"name": "action", "value": "jump"},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("filter"),
        )

        # Handle duplicate filter entries - suffix uniq-id with RouterOS ID to keep all rules
        for uid in self.ds["filter"]:
            self.ds["filter"][uid]["comment"] = str(self.ds["filter"][uid]["comment"])
        self._decode_store("filter")
        _prefer_comment_uniq_id(self.ds["filter"], self._get_stale_counters("filter"))

        for tmp_name in self._number_identical_rules("filter"):
            if tmp_name not in self.filter_removed:
                self.filter_removed[tmp_name] = 1
                _LOGGER.info(
                    "Mikrotik %s duplicate Filter rule '%s', a suffix was added to keep both entities. Add unique comments to the rules to remove this warning.",
                    self.host,
                    tmp_name,
                )

    # ---------------------------
    #   get_raw
    # ---------------------------
    def get_raw(self) -> None:
        """Get firewall Raw data from Mikrotik"""
        rows = self.api.query("/ip/firewall/raw")
        if rows is None:
            # A failed read leaves the rules as they are; see _get_ipv6_rules.
            return
        self.ds["raw"] = parse_api(
            data=self.ds["raw"],
            source=rows,
            key=".id",
            vals=[
                {"name": ".id"},
                {"name": "chain"},
                {"name": "action"},
                {"name": "comment"},
                {"name": "address-list"},
                {"name": "protocol", "default": "any"},
                {"name": "in-interface", "default": "any"},
                {"name": "in-interface-list", "default": "any"},
                {"name": "out-interface", "default": "any"},
                {"name": "out-interface-list", "default": "any"},
                {"name": "src-address", "default": "any"},
                {"name": "src-address-list", "default": "any"},
                {"name": "src-port", "default": "any"},
                {"name": "dst-address", "default": "any"},
                {"name": "dst-address-list", "default": "any"},
                {"name": "dst-port", "default": "any"},
                {"name": "tcp-flags", "default": "any"},
                # The raw menu leaves "disabled" out of the reply for a rule
                # that is enabled. A missing value therefore means not disabled.
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                    "default": False,
                },
            ],
            val_proc=[
                [
                    {"name": "uniq-id"},
                    {"action": "combine"},
                    {"key": "chain"},
                    {"text": ","},
                    {"key": "action"},
                    {"text": ","},
                    {"key": "protocol"},
                    {"text": ","},
                    {"key": "in-interface"},
                    {"text": ","},
                    {"key": "in-interface-list"},
                    {"text": ":"},
                    {"key": "src-address"},
                    {"text": ","},
                    {"key": "src-address-list"},
                    {"text": ":"},
                    {"key": "src-port"},
                    {"text": "-"},
                    {"key": "out-interface"},
                    {"text": ","},
                    {"key": "out-interface-list"},
                    {"text": ":"},
                    {"key": "dst-address"},
                    {"text": ","},
                    {"key": "dst-address-list"},
                    {"text": ":"},
                    {"key": "dst-port"},
                    # Typical raw rules differ only in these two: a set of
                    # rules feeding different address lists, or drops on
                    # different TCP flag combinations.
                    {"text": ","},
                    {"key": "address-list"},
                    {"text": ","},
                    {"key": "tcp-flags"},
                ],
                [
                    {"name": "name"},
                    {"action": "combine"},
                    {"key": "chain"},
                    {"text": ","},
                    {"key": "action"},
                    {"text": ","},
                    {"key": "protocol"},
                    {"text": ":"},
                    {"key": "dst-port"},
                ],
            ],
            skip=[
                {"name": "dynamic", "value": True},
                {"name": "action", "value": "jump"},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("raw"),
        )

        # A rule without a comment is identified by its contents, and two
        # rules can share those. Both stay, told apart by a suffix.
        for uid in self.ds["raw"]:
            self.ds["raw"][uid]["comment"] = str(self.ds["raw"][uid]["comment"])
        self._decode_store("raw")
        _prefer_comment_uniq_id(self.ds["raw"], self._get_stale_counters("raw"))

        for tmp_name in self._number_identical_rules("raw"):
            if tmp_name not in self.raw_removed:
                self.raw_removed[tmp_name] = 1
                _LOGGER.info(
                    "Mikrotik %s duplicate Raw rule '%s', a suffix was added to keep both entities. Add unique comments to the rules to remove this warning.",
                    self.host,
                    tmp_name,
                )

    # ---------------------------
    #   get_ipv6_firewall
    # ---------------------------
    def get_ipv6_firewall(self) -> None:
        """Get the IPv6 firewall rules of every menu from Mikrotik"""
        for store, (path, extras) in _IPV6_FIREWALL_MENUS.items():
            self._get_ipv6_rules(store, path, extras)

    def _get_ipv6_rules(self, store: str, path: str, extras: tuple) -> None:
        """Read one IPv6 firewall menu into its store.

        A router without IPv6 support has no such menu: the read then comes
        back as failed, and the store stays as it is, empty.
        """
        rows = self.api.query(path)
        if rows is None:
            # Nothing was read, so nothing is derived again either: the
            # reference of a rule is rebuilt from fields only a read refreshes.
            return
        vals, val_proc = _ipv6_rule_spec(extras)
        stale = self._get_stale_counters(store)
        self.ds[store] = parse_api(
            data=self.ds[store],
            source=rows,
            key=".id",
            vals=vals,
            val_proc=val_proc,
            skip=[
                {"name": "dynamic", "value": True},
                {"name": "action", "value": "jump"},
            ],
            prune_stale=True,
            stale_counters=stale,
        )

        # The reference starts out as the rule contents on every read, as it
        # does for the IPv4 rules; the comment then takes over where there is
        # one. Rows the read did not bring are left alone.
        for row in rows:
            rule = self.ds[store].get(row.get(".id"))
            if rule is not None and row.get(".id") not in stale:
                rule["uniq-id"] = _ipv6_rule_signature(row)
        for rule in self.ds[store].values():
            rule["comment"] = str(rule["comment"])
        self._decode_store(store)
        _prefer_comment_uniq_id(self.ds[store], stale)

        for base in self._number_identical_rules(store):
            if (store, base) not in self.ipv6_firewall_removed:
                self.ipv6_firewall_removed.add((store, base))
                _LOGGER.info(
                    "Mikrotik %s duplicate rule '%s' in %s, a suffix was added to keep both entities. Add unique comments to the rules to remove this warning.",
                    self.host,
                    base,
                    path,
                )

    # ---------------------------
    #   get_interface_list_members
    # ---------------------------
    def get_interface_list_members(self) -> None:
        """Get the members of the interface lists from Mikrotik.

        A member is one interface in one list, and the router holds each pair
        at most once, so the pair is what a member is: the store is keyed by
        it. The RouterOS id of a member changes when it is removed and added
        again, and stays when the member is moved to another list; the key
        follows the pair in both cases, so an entity never ends up on a
        member it was not created for.

        The key ends in a short hash of the exact pair. The entity id is a
        slug of the key, and a slug alone cannot keep pairs apart: "LAN guest"
        with "wifi" reads like "LAN" with "guest wifi", "WAN" like "wan". With
        the hash every pair has an id of its own, the same whichever other
        members exist. It is taken from the names as the router sends them,
        so the text encoding option does not change it either.
        """
        store = "interface_list_member"
        rows = self.api.query("/interface/list/member")
        if rows is None:
            return
        members = []
        for row in rows:
            # A name that looks like a number or a flag arrives as one.
            list_name, interface = str(row.get("list", "")), str(row.get("interface", ""))
            if not list_name or not interface:
                continue
            pair = hashlib.sha1(f"{list_name}\x00{interface}".encode("utf-8", "surrogateescape"), usedforsecurity=False).hexdigest()[:8]
            members.append({**row, "list": list_name, "interface": interface, "member": f"{list_name} {interface} {pair}"})

        stale = self._get_stale_counters(store)
        self.ds[store] = parse_api(
            data=self.ds[store],
            source=members,
            key="member",
            vals=[
                {"name": "member"},
                {"name": ".id"},
                {"name": "list"},
                {"name": "interface"},
                {"name": "comment"},
                {"name": "enabled", "source": "disabled", "type": "bool", "reverse": True, "default": False},
            ],
            # Members the router adds by itself cannot be switched.
            skip=[{"name": "dynamic", "value": True}],
            prune_stale=True,
            stale_counters=stale,
        )

        # A member that is gone stays for a few reads, in case the read was
        # incomplete. When its RouterOS id has moved on to a live member, it
        # was moved to another list, and the old pair is gone for certain.
        live_ids = {member[".id"] for key, member in self.ds[store].items() if key not in stale}
        for key in [key for key in stale if key in self.ds[store] and self.ds[store][key][".id"] in live_ids]:
            del self.ds[store][key]
            del stale[key]

        for key, member in self.ds[store].items():
            member["comment"] = str(member["comment"])
            member["uniq-id"] = key
        self._decode_store(store)
        for member in self.ds[store].values():
            member["name"] = f"{member['list']} {member['interface']}"

    # ---------------------------
    #   get_route
    # ---------------------------
    @callback
    def _restore_dynamic_routes(self, everything: bool = False) -> None:
        """Bring back the dynamic routes Home Assistant knew before the restart.

        A default route handed out by PPPoE or DHCP leaves the routing table
        while the link is down. If Home Assistant starts during such an
        outage the route is not there to be read, its entity would count as
        an orphan and be removed, and the automation watching it would lose
        its sensor at the very moment it matters. So every dynamic route in
        the entity registry gets a placeholder that reads as not active until
        the router reports the route again.

        With ``everything`` the static routes are brought back too. That is
        for a start where the routing table could not be read at all, a
        refused query for one: nothing is known then, and removing every
        route sensor over one failed read would throw away their names and
        areas. Once the table is read again, a static route that is really
        gone leaves after the usual three cycles.
        """
        self._routes_restored = True
        prefix = f"{self.config_entry.entry_id}-route-{'' if everything else 'dynamic_'}"
        cut = len(f"{self.config_entry.entry_id}-route-")
        registry = er.async_get(self.hass)
        for entity in er.async_entries_for_config_entry(registry, self.config_entry.entry_id):
            if entity.domain != "binary_sensor" or not entity.unique_id.startswith(prefix):
                continue
            key = entity.unique_id[cut:]
            if key in self.ds["route"]:
                continue
            self.ds["route"][key] = {
                "uid-key": key,
                "name": entity.original_name or key,
                "dst-address": "unknown",
                "gateway": "unknown",
                "immediate-gw": "unknown",
                "distance": "unknown",
                "routing-table": "unknown",
                "comment": "",
                "active": False,
                "enabled": True,
                "dynamic": key.startswith("dynamic_"),
                "present": False,
                # A dynamic route that is not in the table is down, and says
                # so. A static one restored after a failed read is simply not
                # known yet, and reporting it as down would raise a false
                # alarm; its sensor is unavailable until the table is read.
                "unverified": not key.startswith("dynamic_"),
            }

    def _dynamic_route_replaced(self, key: str) -> bool:
        """True when another dynamic route took this one's place.

        A DHCP lease with a new gateway replaces the default route rather
        than taking it down: same destination, same table, same interface,
        another gateway. The old route is then not a link that is down but a
        route that no longer exists. The interface is what keeps a second
        WAN apart: its default route shares destination and table with the
        first, and losing it is an outage, not a replacement. A restored
        placeholder knows no interface and is therefore never judged.
        """
        gone = self.ds["route"][key]
        interface = _route_interface(gone)
        if not interface:
            return False
        for other_key, row in self.ds["route"].items():
            if other_key == key or not row.get("dynamic") or not row.get("present"):
                continue
            if row.get("dst-address") == gone.get("dst-address") and row.get("routing-table") == gone.get("routing-table") and _route_interface(row) == interface:
                return True
        return False

    @callback
    def _remove_replaced_routes(self) -> None:
        """Take the sensors of replaced dynamic routes out of the registry.

        Dropping the row alone would leave the sensor frozen until the next
        start, and that start would bring it back as a placeholder.
        """
        registry = er.async_get(self.hass)
        while self._routes_replaced:
            key = self._routes_replaced.pop()
            entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{self.config_entry.entry_id}-route-{key}")
            if entity_id is not None:
                registry.async_remove(entity_id)

    def get_route(self) -> None:
        """Get the static routes and the default routes from Mikrotik"""
        source = self.api.query_where("/ip/route", {"static": True, "dst-address": "0.0.0.0/0"})
        if source is None:
            # Not read is not the same as no way out: keep the last answer,
            # and say unknown if there never was one.
            if not self.ds["active_wan"]:
                self.ds["active_wan"] = active_wan(None)
            return
        self._routes_read = True

        # A route has no name of its own and its list id changes when it is
        # re-added, so it is identified by where it leads and how. Two routes
        # that agree in all of that get a counter, in list order.
        # A route that was here last time keeps the key it had. Otherwise the
        # second of two identical routes would slide into the first one's key
        # when the first is removed, and its sensor would start describing a
        # different route.
        previous = {str(row.get(".id")): (key, row.get("uid-base")) for key, row in self.ds["route"].items() if row.get("present") and row.get(".id")}
        seen_key: dict = {}
        taken: set = set()
        ordered = sorted(source, key=_list_id_order)
        for entry in ordered:
            entry["uid-key"] = None
        for entry in ordered:
            table = str(entry.get("routing-table") or entry.get("routing-mark") or "main")
            dst = str(entry.get("dst-address", ""))
            gateway = str(entry.get("gateway", "")) or "none"
            ref = f"{dst} via {gateway} ({table})"
            if entry.get("dynamic") is True:
                ref = f"dynamic {ref}"
            # Counted on the key, not on the text: "wg-a" and "wg_a" are two
            # gateways and one slug, and the second route would silently
            # overwrite the first.
            base = slugify(ref.lower())
            entry["routing-table"] = table
            entry["name"] = f"{dst} via {gateway}"
            entry["uid-base"] = base
            # RouterOS can hand a list id to another route, after a reboot
            # for one. The key is only kept when the route behind the id
            # still leads to the same place.
            kept, kept_base = previous.get(str(entry.get(".id")), (None, None))
            if kept is not None and kept_base == base and kept not in taken:
                entry["uid-key"] = kept
                taken.add(kept)
        for entry in ordered:
            base = entry["uid-base"]
            if entry["uid-key"] is not None:
                continue
            key = base
            while key in taken:
                seen_key[base] = seen_key.get(base, 1) + 1
                key = f"{base}_{seen_key[base]}"
            taken.add(key)
            entry["uid-key"] = key

        self.ds["route"] = parse_api(
            data=self.ds["route"],
            source=source,
            key="uid-key",
            vals=[
                {"name": "uid-key"},
                {"name": "uid-base"},
                {"name": ".id"},
                {"name": "name"},
                {"name": "dst-address"},
                {"name": "gateway"},
                {"name": "immediate-gw"},
                {"name": "distance"},
                {"name": "routing-table"},
                {"name": "comment"},
                {"name": "active", "type": "bool", "default": False},
                {"name": "dynamic", "type": "bool", "default": False},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                    "default": False,
                },
            ],
        )
        self._decode_store("route")

        # A route that left the table is not active. A static one was removed
        # by somebody and goes after the usual three cycles. A dynamic one is
        # a link that went down: it stays, as not active, because that state
        # is the reason to have the sensor. Unless another dynamic route to
        # the same place took over, in which case it is simply gone.
        seen = {entry["uid-key"] for entry in source}
        strikes = self._get_stale_counters("route")
        for row in self.ds["route"].values():
            row["unverified"] = False
        for key in seen:
            self.ds["route"][key]["present"] = True
            strikes.pop(key, None)
        for key in list(self.ds["route"]):
            if key in seen:
                continue
            row = self.ds["route"][key]
            row["present"] = False
            row["active"] = False
            replaced = bool(row.get("dynamic")) and self._dynamic_route_replaced(key)
            if row.get("dynamic") and not replaced:
                strikes.pop(key, None)
                continue
            strikes[key] = strikes.get(key, 0) + 1
            if strikes[key] >= 3:
                del self.ds["route"][key]
                del strikes[key]
                if replaced:
                    self._routes_replaced.add(key)

        self.ds["active_wan"] = active_wan(self.ds["route"])

    # ---------------------------
    #   get_lte
    # ---------------------------
    def get_lte(self) -> None:
        """Get LTE / 5G modem data from Mikrotik"""
        # The interface list is read anyway and tells whether there is a modem
        # at all, so a router without one is never asked.
        if not any(vals.get("type") == "lte" for vals in self.ds["interface"].values()):
            self.ds["lte"] = {}
            return

        modems = self.api.query("/interface/lte")
        if not modems:
            # There is a modem, so an empty answer is a failed read: keep
            # what is known rather than dropping the sensors.
            return

        seen = set()
        misses = self._get_stale_counters("lte")
        for modem in modems:
            # Keyed by the name the router gave the modem, the way interfaces
            # are: renaming it on the router must not turn every sensor into
            # a new entity. The name the user chose is what is shown.
            key = str(modem.get("default-name") or modem.get("name") or "")
            modem_id = modem.get(".id")
            if not key or not modem_id:
                continue
            seen.add(key)
            reply = self.api.query("/interface/lte", command="monitor", args={".id": modem_id, "once": True})
            if not reply or not isinstance(reply[0], dict):
                # No answer, a refusal during a cell change for one, is not
                # a link that went down. The last reading stays for a few
                # cycles, so one failed query cannot trip a failover
                # automation; only then does the modem read as unknown.
                misses[key] = misses.get(key, 0) + 1
                if key in self.ds["lte"] and misses[key] < 3:
                    continue
                reply = [{}]
            else:
                misses.pop(key, None)
            self.ds["lte"][key] = lte_row(key, modem, reply[0])
        for key in list(self.ds["lte"]):
            if key not in seen:
                del self.ds["lte"][key]
                misses.pop(key, None)

    # ---------------------------
    #   get_kidcontrol
    # ---------------------------
    def get_kidcontrol(self) -> None:
        """Get Kid-control data from Mikrotik"""
        self.ds["kid-control"] = parse_api(
            data=self.ds["kid-control"],
            source=self.api.query(PATH_IP_KID_CONTROL),
            key="name",
            vals=[
                {"name": "name"},
                {"name": "rate-limit"},
                {"name": "mon", "default": "None"},
                {"name": "tue", "default": "None"},
                {"name": "wed", "default": "None"},
                {"name": "thu", "default": "None"},
                {"name": "fri", "default": "None"},
                {"name": "sat", "default": "None"},
                {"name": "sun", "default": "None"},
                {"name": "comment"},
                {"name": "blocked", "type": "bool", "default": False},
                {"name": "paused", "type": "bool", "reverse": True},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("kid-control"),
        )

        for uid in self.ds["kid-control"]:
            self.ds["kid-control"][uid]["comment"] = str(self.ds["kid-control"][uid]["comment"])

    # ---------------------------
    #   get_ppp
    # ---------------------------
    def get_ppp(self) -> None:
        """Get PPP data from Mikrotik"""
        self.ds["ppp_secret"] = parse_api(
            data=self.ds["ppp_secret"],
            source=self.api.query("/ppp/secret"),
            key="name",
            vals=[
                {"name": "name"},
                {"name": "service"},
                {"name": "profile"},
                {"name": "comment"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            ensure_vals=[
                {"name": "caller-id", "default": ""},
                {"name": "address", "default": ""},
                {"name": "encoding", "default": ""},
                {"name": "connected", "default": False},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("ppp_secret"),
        )

        self.ds["ppp_active"] = parse_api(
            data={},
            source=self.api.query("/ppp/active"),
            key="name",
            vals=[
                {"name": "name"},
                {"name": "service"},
                {"name": "caller-id"},
                {"name": "address"},
                {"name": "encoding"},
            ],
        )

        for uid in self.ds["ppp_secret"]:
            self.ds["ppp_secret"][uid]["comment"] = str(self.ds["ppp_secret"][uid]["comment"])

            if self.ds["ppp_secret"][uid]["name"] in self.ds["ppp_active"]:
                self.ds["ppp_secret"][uid]["connected"] = True
                self.ds["ppp_secret"][uid]["caller-id"] = self.ds["ppp_active"][uid]["caller-id"]
                self.ds["ppp_secret"][uid]["address"] = self.ds["ppp_active"][uid]["address"]
                self.ds["ppp_secret"][uid]["encoding"] = self.ds["ppp_active"][uid]["encoding"]
            else:
                self.ds["ppp_secret"][uid]["connected"] = False
                self.ds["ppp_secret"][uid]["caller-id"] = PPP_NOT_CONNECTED
                self.ds["ppp_secret"][uid]["address"] = PPP_NOT_CONNECTED
                self.ds["ppp_secret"][uid]["encoding"] = PPP_NOT_CONNECTED

    # ---------------------------
    #   get_netwatch
    # ---------------------------
    def get_netwatch(self) -> None:
        """Get netwatch data from Mikrotik"""
        # None is a failed read and must stay None for parse_api, which
        # prunes on an empty answer but never on a failed one.
        source = self.api.query("/tool/netwatch")
        # Keying on the host alone collapses several probes watching the same
        # address (for example an icmp and a tcp check) into one entity, so one
        # of them disappears. Build the reference from host, type and port, and
        # fall back to a deterministic suffix when even that is not unique.
        seen_ref: dict = {}
        for entry in sorted(source or [], key=lambda e: (str(e.get("comment", "")), str(e.get(".id", "")))):
            parts = [str(entry.get("host", "")) or "unknown", str(entry.get("type", "")) or "simple"]
            if str(entry.get("port", "")):
                parts.append(str(entry["port"]))
            ref = "-".join(parts)
            count = seen_ref.get(ref, 0) + 1
            seen_ref[ref] = count
            entry["uid-ref"] = ref if count == 1 else f"{ref}-{count}"

        self.ds["netwatch"] = parse_api(
            data=self.ds["netwatch"],
            source=source,
            key="uid-ref",
            vals=[
                {"name": "uid-ref"},
                {"name": "name"},
                {"name": "host"},
                {"name": "type"},
                {"name": "interval"},
                {"name": "port"},
                {"name": "http-codes"},
                # A probe that has not run yet, for the first five minutes
                # after a reboot by default, reports "unknown". That is neither
                # up nor down, and a text default would read as up.
                {"name": "status", "type": "bool", "default": None},
                {"name": "comment"},
                {"name": "since"},
                {"name": "loss-percent", "convert": "int"},
                {"name": "sent-count", "convert": "int"},
                {"name": "response-count", "convert": "int"},
                {"name": "rtt-avg", "convert": "ms_from_duration"},
                {"name": "rtt-min", "convert": "ms_from_duration"},
                {"name": "rtt-max", "convert": "ms_from_duration"},
                {"name": "rtt-jitter", "convert": "ms_from_duration"},
                {"name": "rtt-stdev", "convert": "ms_from_duration"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("netwatch"),
        )

    # ---------------------------
    #   get_system_routerboard
    # ---------------------------
    def get_system_routerboard(self) -> None:
        """Get routerboard data from Mikrotik"""
        if self.ds["resource"]["board-name"].startswith("x86") or self.ds["resource"]["board-name"].startswith("CHR"):
            self.ds["routerboard"]["routerboard"] = False
            self.ds["routerboard"]["model"] = self.ds["resource"]["board-name"]
            self.ds["routerboard"]["serial-number"] = "N/A"
        else:
            self.ds["routerboard"] = parse_api(
                data=self.ds["routerboard"],
                source=self.api.query("/system/routerboard"),
                vals=[
                    {"name": "routerboard", "type": "bool"},
                    {"name": "model", "default": "unknown"},
                    {"name": "serial-number", "default": "unknown"},
                    {"name": "current-firmware", "default": "unknown"},
                    {"name": "upgrade-firmware", "default": "unknown"},
                ],
            )

    # ---------------------------
    #   get_system_health
    # ---------------------------
    def get_system_health(self) -> None:
        """Get system health data from Mikrotik

        /system/health is a plain read, the read policy is enough for it.
        """
        if 0 < self.major_fw_version >= 7:
            self.ds["health7"] = parse_api(
                data=self.ds["health7"],
                source=self.api.query("/system/health"),
                key="name",
                vals=[
                    {"name": "value", "default": "unknown"},
                ],
            )
            if self.ds["health7"]:
                for uid, vals in self.ds["health7"].items():
                    self.ds["health"][uid] = vals["value"]

    # ---------------------------
    #   get_system_resource
    # ---------------------------
    def get_system_resource(self) -> None:
        """Get system resources data from Mikrotik"""
        self.ds["resource"] = parse_api(
            data=self.ds["resource"],
            source=self.api.query("/system/resource"),
            vals=[
                {"name": "platform", "default": "unknown"},
                {"name": "board-name", "default": "unknown"},
                {"name": "version", "default": "unknown"},
                {"name": "uptime_str", "source": "uptime", "default": "unknown"},
                {"name": "cpu-load", "default": "unknown"},
                {"name": "free-memory", "default": 0},
                {"name": "total-memory", "default": 0},
                {"name": "free-hdd-space", "default": 0},
                {"name": "total-hdd-space", "default": 0},
            ],
            ensure_vals=[
                {"name": "uptime", "default": 0},
                {"name": "uptime_epoch", "default": 0},
                {"name": "clients_wired", "default": 0},
                {"name": "clients_wireless", "default": 0},
                {"name": "captive_authorized", "default": 0},
            ],
        )

        tmp_uptime = _parse_uptime_str(self.ds["resource"]["uptime_str"])
        self.ds["resource"]["uptime_epoch"] = tmp_uptime
        now = datetime.now().replace(microsecond=0)
        uptime_tm = datetime.timestamp(now - timedelta(seconds=tmp_uptime))
        if _should_update_uptime(self.ds["resource"]["uptime"], uptime_tm):
            self.ds["resource"]["uptime"] = utc_from_timestamp(uptime_tm)

        self.ds["resource"]["memory-usage"] = _percent_usage(self.ds["resource"]["total-memory"], self.ds["resource"]["free-memory"])
        self.ds["resource"]["hdd-usage"] = _percent_usage(self.ds["resource"]["total-hdd-space"], self.ds["resource"]["free-hdd-space"])

        if "uptime_epoch" in self.ds["resource"] and self.rebootcheck > self.ds["resource"]["uptime_epoch"]:
            self.get_firmware_update()

        if "uptime_epoch" in self.ds["resource"]:
            self.rebootcheck = self.ds["resource"]["uptime_epoch"]

    # ---------------------------
    #   get_firmware_update
    # ---------------------------
    def get_firmware_update(self) -> None:
        """Check for firmware update on Mikrotik

        Reading /system/package/update needs only the read policy, and it is
        also where the RouterOS version comes from, which decides what else
        the router is asked (v7 wifi, WireGuard, containers, health). Only the
        check-for-updates command needs more: RouterOS refuses it unless the
        account has both write and policy. Without them the last result the
        router holds is shown instead of a fresh one.
        """
        if self._has_access("write", "policy"):
            self.execute("/system/package/update", "check-for-updates", None, None, {"duration": 10})
        self.ds["fw-update"] = parse_api(
            data=self.ds["fw-update"],
            source=self.api.query("/system/package/update"),
            vals=[
                {"name": "status"},
                {"name": "channel", "default": "unknown"},
                {"name": "installed-version", "default": "unknown"},
                {"name": "latest-version", "default": "unknown"},
            ],
        )

        if "status" in self.ds["fw-update"]:
            self.ds["fw-update"]["available"] = self.ds["fw-update"]["status"] == "New version is available" and self.ds["fw-update"].get("latest-version", "unknown") != "unknown"

        else:
            self.ds["fw-update"]["available"] = False

        if self.ds["fw-update"]["installed-version"] != "unknown":
            try:
                full_version = self.ds["fw-update"].get("installed-version")
                split_end = min(len(full_version), 4)
                version = re.sub("[^0-9\\.]", "", full_version[0:split_end])
                self.major_fw_version = int(version.split(".")[0])
                self.minor_fw_version = int(version.split(".")[1])
                _LOGGER.debug(
                    "Mikrotik %s FW version major=%s minor=%s (%s)",
                    self.host,
                    self.major_fw_version,
                    self.minor_fw_version,
                    full_version,
                )
            except Exception:
                _LOGGER.error(
                    "Mikrotik %s unable to determine major FW version (%s).",
                    self.host,
                    full_version,
                )

    # ---------------------------
    #   get_ups
    # ---------------------------
    def get_ups(self) -> None:
        """Get UPS info from Mikrotik"""
        ups_data = self.api.query("/system/ups")
        if not ups_data:
            # The UPS package is installed but no UPS unit is configured or
            # attached. Bail out so we never issue "/system/ups monitor" for a
            # non-existent unit, which fails repeatedly and breaks the update
            # cycle on setup. With an empty dict the singleton guard in
            # entity.py skips creating the UPS entity. See issue #1.
            self.ds["ups"] = {}
            return
        self.ds["ups"] = parse_api(
            data=self.ds["ups"],
            source=ups_data,
            vals=[
                {"name": "name", "default": "unknown"},
                {"name": "offline-time", "default": "unknown"},
                {"name": "min-runtime", "default": "unknown"},
                {"name": "alarm-setting", "default": "unknown"},
                {"name": "model", "default": "unknown"},
                {"name": "serial", "default": "unknown"},
                {"name": "manufacture-date", "default": "unknown"},
                {"name": "nominal-battery-voltage", "default": "unknown"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            ensure_vals=[
                {"name": "on-line", "type": "bool"},
                {"name": "runtime-left", "default": "unknown"},
                {"name": "battery-charge", "default": 0},
                {"name": "battery-voltage", "default": 0.0},
                {"name": "line-voltage", "default": 0},
                {"name": "load", "default": 0},
                {"name": "hid-self-test", "default": "unknown"},
            ],
        )
        if self.ds["ups"]["enabled"]:
            self.ds["ups"] = parse_api(
                data=self.ds["ups"],
                source=self.api.query(
                    "/system/ups",
                    command="monitor",
                    args={".id": 0, "once": True},
                ),
                vals=[
                    {"name": "on-line", "type": "bool"},
                    {"name": "runtime-left", "default": 0},
                    {"name": "battery-charge", "default": 0},
                    {"name": "battery-voltage", "default": 0.0},
                    {"name": "line-voltage", "default": 0},
                    {"name": "load", "default": 0},
                    {"name": "hid-self-test", "default": "unknown"},
                ],
            )

    # ---------------------------
    #   get_gps
    # ---------------------------
    def get_gps(self) -> None:
        """Get GPS data from Mikrotik"""
        self.ds["gps"] = parse_api(
            data=self.ds["gps"],
            source=self.api.query(
                "/system/gps",
                command="monitor",
                args={"once": True},
            ),
            vals=[
                {"name": "valid", "type": "bool"},
                {"name": "latitude", "default": "unknown"},
                {"name": "longitude", "default": "unknown"},
                {"name": "altitude", "default": "unknown"},
                {"name": "speed", "default": "unknown"},
                {"name": "destination-bearing", "default": "unknown"},
                {"name": "true-bearing", "default": "unknown"},
                {"name": "magnetic-bearing", "default": "unknown"},
                {"name": "satellites", "default": 0},
                {"name": "fix-quality", "default": 0},
                {"name": "horizontal-dilution", "default": "unknown"},
            ],
        )

    # ---------------------------
    #   get_script
    # ---------------------------
    def get_script(self) -> None:
        """Get list of all scripts from Mikrotik"""
        self.ds["script"] = parse_api(
            data=self.ds["script"],
            source=self.api.query("/system/script"),
            key="name",
            vals=[
                {"name": "name"},
                {"name": "last-started", "default": "unknown"},
                {"name": "run-count", "default": "unknown"},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("script"),
        )

    # ---------------------------
    #   get_environment
    # ---------------------------
    def get_environment(self) -> None:
        """Get list of all environment variables from Mikrotik"""
        rows = self.api.query("/system/script/environment")
        if rows:
            # The output of a script run passes through a variable for a
            # moment; it is not one of the user's and gets no sensor.
            # Filtered in place: the rows remember their menu, which is what
            # keeps the values out of the debug log.
            rows[:] = [row for row in rows if not str(row.get("name", "")).startswith(SCRIPT_OUTPUT_VARIABLE)]
        self.ds["environment"] = parse_api(
            data=self.ds["environment"],
            source=rows,
            key="name",
            vals=[
                {"name": "name"},
                {"name": "value"},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("environment"),
        )

    # ---------------------------
    #   get_captive
    # ---------------------------
    def get_captive(self) -> None:
        """Get list of all environment variables from Mikrotik"""
        self.ds["hostspot_host"] = parse_api(
            data={},
            source=self.api.query("/ip/hotspot/host"),
            key="mac-address",
            vals=[
                {"name": "mac-address"},
                {"name": "authorized", "type": "bool"},
                {"name": "bypassed", "type": "bool"},
            ],
        )

        auth_hosts = sum(1 for uid in self.ds["hostspot_host"] if self.ds["hostspot_host"][uid]["authorized"])
        self.ds["resource"]["captive_authorized"] = auth_hosts

    # ---------------------------
    #   get_queue
    # ---------------------------
    def get_queue(self) -> None:
        """Get Queue data from Mikrotik"""
        self.ds["queue"] = parse_api(
            data=self.ds["queue"],
            source=self.api.query("/queue/simple"),
            key=".id",
            vals=[
                {"name": ".id"},
                {"name": "name", "default": "unknown"},
                {"name": "target", "default": "unknown"},
                {"name": "rate", "default": "0/0"},
                {"name": "max-limit", "default": "0/0"},
                {"name": "limit-at", "default": "0/0"},
                {"name": "burst-limit", "default": "0/0"},
                {"name": "burst-threshold", "default": "0/0"},
                {"name": "burst-time", "default": "0s/0s"},
                {"name": "packet-marks", "default": "none"},
                {"name": "parent", "default": "none"},
                {"name": "comment"},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("queue"),
        )

        stale = self._get_stale_counters("queue")
        for uid, vals in self.ds["queue"].items():
            _split_queue_fields(self.ds["queue"][uid], vals)
            # The reference starts out as the queue name on every read, as it
            # does from the contents for a firewall rule, and the comment then
            # takes over where there is one. Kept from the first read, it
            # would still be the old comment after the comment was removed,
            # until a restart changed it and the entity with it. A row the
            # read did not bring keeps what it had.
            if uid not in stale:
                vals["uniq-id"] = vals["name"]

        self._dedupe_queue_uniq_ids()

    def _dedupe_queue_uniq_ids(self) -> None:
        """Add a stable suffix to uniq-id when multiple queues share a name."""
        self._decode_store("queue")
        _prefer_comment_uniq_id(self.ds["queue"], self._get_stale_counters("queue"))
        for tmp_name in self._number_identical_rules("queue"):
            if tmp_name not in self.queue_removed:
                self.queue_removed[tmp_name] = 1
                _LOGGER.info(
                    "Mikrotik %s duplicate Queue rule '%s', a suffix was added to keep both entities. Add unique names to the rules to remove this warning.",
                    self.host,
                    tmp_name,
                )

    # ---------------------------
    #   get_arp
    # ---------------------------
    def get_arp(self) -> None:
        """Get ARP data from Mikrotik"""
        self.ds["arp"] = parse_api(
            data=self.ds["arp"],
            source=self.api.query("/ip/arp"),
            key="mac-address",
            vals=[
                {"name": "mac-address"},
                {"name": "address"},
                {"name": "interface"},
                {"name": "status", "default": "unknown"},
            ],
            ensure_vals=[{"name": "bridge", "default": ""}],
            prune_stale=True,
            stale_counters=self._get_stale_counters("arp"),
        )

        for uid, vals in self.ds["arp"].items():
            if vals["interface"] in self.ds["bridge"] and uid in self.ds["bridge_host"]:
                self.ds["arp"][uid]["bridge"] = vals["interface"]
                self.ds["arp"][uid]["interface"] = self.ds["bridge_host"][uid]["interface"]

        if self.ds["dhcp-client"]:
            to_remove = [uid for uid, vals in self.ds["arp"].items() if vals["interface"] in self.ds["dhcp-client"]]

            for uid in to_remove:
                self.ds["arp"].pop(uid)

    # ---------------------------
    #   get_dns
    # ---------------------------
    def get_dns(self) -> None:
        """Get static DNS data from Mikrotik"""
        self.ds["dns"] = parse_api(
            data=self.ds["dns"],
            source=self.api.query("/ip/dns/static"),
            key="name",
            vals=[{"name": "name"}, {"name": "address"}, {"name": "comment"}],
        )

        for uid, _vals in self.ds["dns"].items():
            self.ds["dns"][uid]["comment"] = str(self.ds["dns"][uid]["comment"])

    # ---------------------------
    #   get_dhcp
    # ---------------------------
    def get_dhcp(self) -> None:
        """Get DHCP data from Mikrotik"""
        rows = self.api.query("/ip/dhcp-server/lease")
        kept = _one_lease_per_mac(rows)
        if rows is not None:
            kept_ids = {id(row) for row in kept}
            self._dhcp_other_leases = [row for row in rows if id(row) not in kept_ids and row.get("mac-address")]
        self.ds["dhcp"] = parse_api(
            data=self.ds["dhcp"],
            source=kept,
            key="mac-address",
            vals=[
                {"name": "mac-address"},
                {"name": "active-mac-address", "default": "unknown"},
                {"name": "address", "default": "unknown"},
                {"name": "active-address", "default": "unknown"},
                {"name": "host-name", "default": "unknown"},
                {"name": "status", "default": "unknown"},
                {"name": "last-seen", "default": "unknown"},
                {"name": "server", "default": "unknown"},
                {"name": "comment", "default": ""},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
            ensure_vals=[{"name": "interface", "default": "unknown"}],
            # A lease deleted on the router has to leave the lease count too.
            prune_stale=True,
            stale_counters=self._get_stale_counters("dhcp"),
        )

        dhcpserver_query = False
        for uid in self.ds["dhcp"]:
            dhcpserver_query = self._process_dhcp_entry(uid, dhcpserver_query)

        # The other leases of a device name their own server, which may not
        # have been read yet, and may carry the comment the user gave it.
        # A lease for all servers names none, so it does not ask for a read.
        if not dhcpserver_query and any(row.get("server") and row["server"] not in self.ds["dhcp-server"] for row in self._dhcp_other_leases):
            self.get_dhcp_server()
        for row in self._dhcp_other_leases:
            entry = self.ds["dhcp"].get(row["mac-address"])
            comment = str(row.get("comment", "") or "")
            # Only a lease on another server is the same device on another
            # network. Leases on the same server under one MAC are different
            # devices behind a repeater, and one of their names would be wrong.
            if entry is not None and not entry["comment"] and comment and _lease_rank(row)[0] and row.get("server") and entry["server"] != "unknown" and row["server"] != entry["server"]:
                entry["comment"] = comment

        self._build_dhcp_lease_summary()

    def _reconcile_dhcp_addresses(self, entry) -> None:
        """Validate address / active-address / mac-address pairs on a DHCP entry."""
        if entry["address"] == "unknown":
            return
        if not is_valid_ip(entry["address"]):
            entry["address"] = "unknown"

        if entry["active-address"] not in [entry["address"], "unknown"]:
            entry["address"] = entry["active-address"]

        if entry["mac-address"] != entry["active-mac-address"] != "unknown":
            entry["mac-address"] = entry["active-mac-address"]

    def _resolve_dhcp_interface(self, uid, entry) -> None:
        """Resolve DHCP entry interface from dhcp-server or arp data."""
        dhcp_server = self.ds["dhcp-server"]
        if entry["server"] in dhcp_server:
            entry["interface"] = dhcp_server[entry["server"]]["interface"]
            return
        arp = self.ds["arp"]
        if uid in arp:
            entry["interface"] = arp[uid]["bridge"] if arp[uid]["bridge"] != "unknown" else arp[uid]["interface"]

    def _process_dhcp_entry(self, uid, dhcpserver_query) -> bool:
        """Normalize a single DHCP entry. Returns updated ``dhcpserver_query`` flag."""
        entry = self.ds["dhcp"][uid]
        entry["comment"] = str(entry["comment"])

        self._reconcile_dhcp_addresses(entry)

        if not dhcpserver_query and entry["server"] not in self.ds["dhcp-server"]:
            self.get_dhcp_server()
            dhcpserver_query = True

        self._resolve_dhcp_interface(uid, entry)
        return dhcpserver_query

    def _build_dhcp_lease_summary(self) -> None:
        """Summarize current DHCP leases into the ``dhcp_leases`` sensor shape."""
        total = len(self.ds["dhcp"])
        bound = 0
        leases = []
        for uid, entry in self.ds["dhcp"].items():
            if entry.get("status") == "bound":
                bound += 1
            leases.append(
                {
                    "mac": uid,
                    "address": entry.get("address", "unknown"),
                    "host_name": entry.get("host-name", "unknown"),
                    "status": entry.get("status", "unknown"),
                    "server": entry.get("server", "unknown"),
                    "interface": entry.get("interface", "unknown"),
                }
            )
        # A device with leases on more than one server is one entry in the
        # store, but every lease counts and is listed.
        for row in self._dhcp_other_leases:
            total += 1
            status = str(row.get("status", "unknown") or "unknown")
            if status == "bound":
                bound += 1
            address = row.get("active-address") or row.get("address") or "unknown"
            server = str(row.get("server", "unknown") or "unknown")
            leases.append(
                {
                    "mac": row["mac-address"],
                    "address": address if is_valid_ip(address) else "unknown",
                    "host_name": str(row.get("host-name", "unknown") or "unknown"),
                    "status": status,
                    "server": server,
                    "interface": self.ds["dhcp-server"].get(server, {}).get("interface", "unknown"),
                }
            )
        self.ds["dhcp_leases"] = {
            "total": total,
            "bound": bound,
            "leases": leases,
        }

    # ---------------------------
    #   get_dhcp_server
    # ---------------------------
    def get_dhcp_server(self) -> None:
        """Get DHCP server data from Mikrotik"""
        self.ds["dhcp-server"] = parse_api(
            data=self.ds["dhcp-server"],
            source=self.api.query("/ip/dhcp-server"),
            key="name",
            vals=[
                {"name": "name"},
                {"name": "interface", "default": "unknown"},
            ],
        )

    # ---------------------------
    #   get_ip_address
    # ---------------------------
    def get_ip_address(self) -> None:
        """Get IP address data from Mikrotik"""
        # None is a failed read and must stay None for parse_api, which
        # prunes on an empty answer but never on a failed one.
        source = self.api.query("/ip/address")
        # The RouterOS list id is not stable: dynamic addresses (PPPoE, DHCP)
        # are re-created with a new id on every reconnect, which would spawn a
        # new entity each time (issue #20). Key entries by interface instead,
        # with a deterministic suffix when an interface holds more addresses.
        seen_per_iface: dict = {}
        for entry in sorted(source or [], key=lambda e: (str(e.get("interface", "")), str(e.get("address", "")))):
            iface = str(entry.get("interface", "")) or "unknown"
            count = seen_per_iface.get(iface, 0) + 1
            seen_per_iface[iface] = count
            entry["uid-ref"] = iface if count == 1 else f"{iface}-{count}"

        self.ds["ip_address"] = parse_api(
            data=self.ds["ip_address"],
            source=source,
            key="uid-ref",
            vals=[
                {"name": "uid-ref"},
                {"name": ".id"},
                {"name": "address", "default": ""},
                {"name": "network", "default": ""},
                {"name": "interface", "default": ""},
                {"name": "comment", "default": ""},
                {"name": "dynamic", "type": "bool", "default": False},
                {"name": "disabled", "type": "bool", "default": False},
            ],
            ensure_vals=[
                {"name": "port-mac-address", "default": ""},
                {"name": "ip", "default": ""},
            ],
            prune_stale=True,
            stale_counters=self._get_stale_counters("ip_address"),
        )
        for uid in self.ds["ip_address"]:
            iface_name = self.ds["ip_address"][uid]["interface"]
            for iface_uid, iface_data in self.ds["interface"].items():
                if iface_data.get("name") == iface_name or iface_uid == iface_name:
                    self.ds["ip_address"][uid]["port-mac-address"] = iface_data.get("port-mac-address", "")
                    break
            addr = self.ds["ip_address"][uid].get("address", "")
            self.ds["ip_address"][uid]["ip"] = addr.split("/")[0] if addr else ""

        # Remove IP entries for bridge/virtual interfaces with no port-mac-address
        uids_to_remove = [uid for uid in self.ds["ip_address"] if not self.ds["ip_address"][uid].get("port-mac-address")]
        for uid in uids_to_remove:
            del self.ds["ip_address"][uid]

    # ---------------------------
    #   get_cloud
    # ---------------------------
    def get_cloud(self) -> None:
        """Get IP cloud data from Mikrotik"""
        try:
            self.ds["cloud"] = parse_api(
                data=self.ds["cloud"],
                source=self.api.query("/ip/cloud"),
                vals=[
                    {"name": "public-address", "default": ""},
                    {"name": "ddns-enabled", "default": ""},
                    {"name": "dns-name", "default": ""},
                    {"name": "status", "default": ""},
                    {"name": "back-to-home-vpn", "default": ""},
                ],
            )
            self.ds["cloud"]["ddns-hostname"] = self.ds["cloud"].pop("dns-name", "")
            self.ds["cloud"]["ddns-status"] = self.ds["cloud"].pop("status", "")
        except Exception as e:
            _LOGGER.warning("Mikrotik get_cloud failed: %s", e)

    # ---------------------------
    #   get_dhcp_client
    # ---------------------------
    def get_dhcp_client(self) -> None:
        """Get DHCP client data from Mikrotik"""
        self.ds["dhcp-client"] = parse_api(
            data=self.ds["dhcp-client"],
            source=self.api.query("/ip/dhcp-client"),
            key="interface",
            vals=[
                {"name": "interface", "default": "unknown"},
                {"name": "status", "default": "unknown"},
                {"name": "address", "default": "unknown"},
            ],
        )

    # ---------------------------
    #   get_dhcp_network
    # ---------------------------
    def get_dhcp_network(self) -> None:
        """Get DHCP network data from Mikrotik"""
        self.ds["dhcp-network"] = parse_api(
            data=self.ds["dhcp-network"],
            source=self.api.query("/ip/dhcp-server/network"),
            key="address",
            vals=[
                {"name": "address"},
                {"name": "gateway", "default": ""},
                {"name": "netmask", "default": ""},
                {"name": "dns-server", "default": ""},
                {"name": "domain", "default": ""},
            ],
            ensure_vals=[{"name": "address"}, {"name": "IPv4Network", "default": ""}],
        )

        for uid, vals in self.ds["dhcp-network"].items():
            if vals["IPv4Network"] == "":
                self.ds["dhcp-network"][uid]["IPv4Network"] = IPv4Network(vals["address"])

    # ---------------------------
    #   get_capsman_hosts
    # ---------------------------
    def get_capsman_hosts(self) -> None:
        """Get CAPS-MAN hosts data from Mikrotik"""

        # Only the legacy controller is read here; the new stacks' controller
        # clients come with the stack's own registration table.
        self.ds["capsman_hosts"] = parse_api(
            data={},
            source=self.api.query("/caps-man/registration-table"),
            key="mac-address",
            vals=[
                {"name": "mac-address"},
                {"name": "interface", "default": "unknown"},
                {"name": "ssid", "default": "unknown"},
            ],
        )

    # ---------------------------
    #   get_wireless
    # ---------------------------
    def get_wireless(self) -> None:
        """Get wireless data from Mikrotik"""

        for module in self._wifimodules:
            self._get_wireless_module(module)

        for uid in self.ds["wireless"]:
            if self.ds["wireless"][uid]["master-interface"]:
                for tmp in self.ds["wireless"][uid]:
                    if self.ds["wireless"][uid][tmp] == "unknown":
                        self.ds["wireless"][uid][tmp] = self.ds["wireless"][self.ds["wireless"][uid]["master-interface"]][tmp]

            if uid in self.ds["interface"]:
                for tmp in self.ds["wireless"][uid]:
                    self.ds["interface"][uid][tmp] = self.ds["wireless"][uid][tmp]

    def _get_wireless_module(self, module: str) -> None:
        """Read the interfaces of one wifi stack into the shared wireless store."""
        self.ds["wireless"] = parse_api(
            data=self.ds["wireless"],
            source=self.api.query(f"/interface/{module}"),
            key="name",
            vals=[
                {"name": "master-interface", "default": ""},
                {"name": "mac-address", "default": "unknown"},
                {"name": "ssid", "default": "unknown"},
                {"name": "mode", "default": "unknown"},
                {"name": "radio-name", "default": "unknown"},
                {"name": "interface-type", "default": "unknown"},
                {"name": "country", "default": "unknown"},
                {"name": "installation", "default": "unknown"},
                {"name": "antenna-gain", "default": "unknown"},
                {"name": "frequency", "default": "unknown"},
                {"name": "band", "default": "unknown"},
                {"name": "channel-width", "default": "unknown"},
                {"name": "secondary-frequency", "default": "unknown"},
                {"name": "wireless-protocol", "default": "unknown"},
                {"name": "rate-set", "default": "unknown"},
                {"name": "distance", "default": "unknown"},
                {"name": "tx-power-mode", "default": "unknown"},
                {"name": "vlan-id", "default": "unknown"},
                {"name": "wds-mode", "default": "unknown"},
                {"name": "wds-default-bridge", "default": "unknown"},
                {"name": "bridge-mode", "default": "unknown"},
                {"name": "hide-ssid", "type": "bool"},
                {"name": "running", "type": "bool"},
                {"name": "disabled", "type": "bool"},
            ],
        )

    # ---------------------------
    #   get_wireless_hosts
    # ---------------------------
    def get_wireless_hosts(self) -> None:
        """Get wireless hosts data from Mikrotik"""
        # Every stack's registration table, merged: a client is on exactly
        # one radio, so the tables do not overlap.
        hosts: dict = {}
        for module in self._wifimodules:
            hosts = parse_api(
                data=hosts,
                source=self.api.query(f"/interface/{module}/registration-table"),
                key="mac-address",
                vals=[
                    {"name": "mac-address"},
                    {"name": "interface", "default": "unknown"},
                    {"name": "ap", "type": "bool"},
                    {"name": "uptime"},
                    {"name": "signal-strength"},
                    # The new wifi stack calls the same value "signal".
                    {"name": "signal"},
                    {"name": "tx-ccq"},
                    {"name": "tx-rate"},
                    {"name": "rx-rate"},
                ],
            )
        for host in hosts.values():
            if host.get("signal-strength") in ("", None) and host.get("signal") not in ("", None):
                host["signal-strength"] = host["signal"]
        self.ds["wireless_hosts"] = hosts

    # ---------------------------
    #   async_process_host
    # ---------------------------
    async def async_process_host(self) -> None:
        """Get host tracking data"""
        # Add hosts from CAPS-MAN
        capsman_detected = {}
        if self.support_capsman:
            for uid, vals in self.ds["capsman_hosts"].items():
                if uid not in self.ds["host"]:
                    self.ds["host"][uid] = {"source": "capsman"}
                elif self.ds["host"][uid]["source"] == "restored":
                    # A restored entry yields to live data, same as in the
                    # DHCP and ARP blocks below (issue 25).
                    self.ds["host"][uid]["source"] = "capsman"
                elif self.ds["host"][uid]["source"] != "capsman":
                    continue

                capsman_detected[uid] = True
                self.ds["host"][uid]["available"] = True
                self.ds["host"][uid]["last-seen"] = utcnow()
                for key in ["mac-address", "interface"]:
                    self.ds["host"][uid][key] = vals[key]

        # Add hosts from wireless
        wireless_detected = {}
        if self.support_wireless:
            for uid, vals in self.ds["wireless_hosts"].items():
                if vals["ap"]:
                    continue

                if uid not in self.ds["host"]:
                    self.ds["host"][uid] = {"source": "wireless"}
                elif self.ds["host"][uid]["source"] == "capsman":
                    continue
                else:
                    self.ds["host"][uid]["source"] = "wireless"

                wireless_detected[uid] = True
                self.ds["host"][uid]["available"] = True
                self.ds["host"][uid]["last-seen"] = utcnow()
                for key in [
                    "mac-address",
                    "interface",
                    "signal-strength",
                    "tx-ccq",
                    "tx-rate",
                    "rx-rate",
                ]:
                    self.ds["host"][uid][key] = vals[key]

        # Add hosts from DHCP
        for uid, vals in self.ds["dhcp"].items():
            if not vals["enabled"]:
                continue

            if uid not in self.ds["host"]:
                self.ds["host"][uid] = {"source": "dhcp"}
            elif self.ds["host"][uid]["source"] == "restored":
                # The host is back: hand the entry over to live data at once
                # instead of leaving it dormant for another cycle (issue 25).
                self.ds["host"][uid]["source"] = "dhcp"
            elif self.ds["host"][uid]["source"] != "dhcp":
                continue

            for key in ["address", "mac-address", "interface"]:
                self.ds["host"][uid][key] = vals[key]

        # Add hosts from ARP
        for uid, vals in self.ds["arp"].items():
            if uid not in self.ds["host"]:
                self.ds["host"][uid] = {"source": "arp"}
            elif self.ds["host"][uid]["source"] == "restored":
                # Same as above: a restored entry yields to live ARP data.
                self.ds["host"][uid]["source"] = "arp"
            elif self.ds["host"][uid]["source"] != "arp":
                continue

            for key in ["address", "mac-address", "interface"]:
                self.ds["host"][uid][key] = vals[key]

        # Add restored hosts from hass registry. The keys must stay in the
        # case RouterOS uses, which is what _mac_from_host_entity already
        # normalizes to: lowercasing here made the membership test below miss
        # every time, so a dead "restored" twin was seeded for every known
        # host and could never be adopted by live data again (issue 25).
        # The test itself ignores case so that a router reporting lower-case
        # MACs cannot bring the twin back, and an entry that is already live
        # keeps the key the router gave it.
        if not self.host_hass_recovered:
            self.host_hass_recovered = True
            live = {str(uid).upper() for uid in self.ds["host"]}
            for uid in self.ds["host_hass"]:
                if str(uid).upper() not in live:
                    self.ds["host"][uid] = {"source": "restored"}
                    self.ds["host"][uid]["mac-address"] = uid
                    self.ds["host"][uid]["host-name"] = self.ds["host_hass"][uid]

        for uid, _vals in self.ds["host"].items():
            # Add missing default values
            for key, default in zip(
                [
                    "address",
                    "mac-address",
                    "interface",
                    "host-name",
                    "manufacturer",
                    "last-seen",
                    "available",
                ],
                ["unknown", "unknown", "unknown", "unknown", "detect", False, False],
                strict=False,
            ):
                if key not in self.ds["host"][uid]:
                    self.ds["host"][uid][key] = default

        # Mark wired hosts available from the current ARP table, and expire
        # those no longer present once they fall outside the tracking timeout.
        # Without this the count only ever grows (departed devices linger).
        timeout = self.option_track_network_hosts_timeout
        for uid, vals in self.ds["host"].items():
            if vals.get("source") in ["capsman", "wireless", "restored"]:
                continue
            # Container veth interfaces are not real clients — never count them.
            # The mark is recomputed every cycle rather than kept, so a host
            # that moves off a container port is not hidden forever. Without
            # interface data nothing is marked, which keeps a real device from
            # disappearing when the types are simply unknown.
            is_container_port = self.ds["interface"].get(self.ds["host"][uid].get("interface"), {}).get("type") == "veth"
            self.ds["host"][uid]["container-port"] = is_container_port
            if is_container_port:
                self.ds["host"][uid]["available"] = False
                continue
            if self.host_off_local_ports(uid):
                # Its ARP entry says nothing about this site: the router can
                # reach the host through the tunnel as well. It decays through
                # the tracking timeout like an unconfirmed entry.
                last_seen = self.ds["host"][uid].get("last-seen")
                self.ds["host"][uid]["available"] = bool(last_seen and utcnow() - last_seen < timeout)
                continue
            arp_entry = self.ds["arp"].get(uid, {})
            arp_present = arp_entry.get("address", "unknown") not in ["unknown", ""]
            # ARP presence alone is not proof of life: on RouterOS 7 entries
            # linger in the table as "stale"/"failed" long after the device
            # left. Only confirmed states refresh last-seen; unconfirmed
            # entries decay through the tracking timeout below. A missing
            # status (RouterOS 6 has no such field) keeps the old behavior.
            unconfirmed_statuses = ["failed", "incomplete"]
            if self.option_track_network_hosts:
                # A stale entry can be a departed device or a live one whose
                # traffic never crosses the router — only an active arp-ping
                # can tell them apart. With tracking on, the ping refreshes
                # last-seen for live hosts, so stale entries may safely decay;
                # without it, dropping them would undercount quiet-but-present
                # devices, so ARP presence keeps counting.
                unconfirmed_statuses.append("stale")
            if arp_present and arp_entry.get("status", "unknown") not in unconfirmed_statuses:
                self.ds["host"][uid]["available"] = True
                self.ds["host"][uid]["last-seen"] = utcnow()
            else:
                last_seen = self.ds["host"][uid].get("last-seen")
                self.ds["host"][uid]["available"] = bool(last_seen and utcnow() - last_seen < timeout)

        # Process hosts
        self.ds["resource"]["clients_wired"] = 0
        self.ds["resource"]["clients_wireless"] = 0
        _wired_clients = []
        _wireless_clients = []
        for uid, vals in self.ds["host"].items():
            # Captive portal data
            if self.option_sensor_client_captive:
                if uid in self.ds["hostspot_host"]:
                    self.ds["host"][uid]["authorized"] = self.ds["hostspot_host"][uid]["authorized"]
                    self.ds["host"][uid]["bypassed"] = self.ds["hostspot_host"][uid]["bypassed"]
                elif "authorized" in self.ds["host"][uid]:
                    del self.ds["host"][uid]["authorized"]
                    del self.ds["host"][uid]["bypassed"]

            # CAPS-MAN availability
            if vals["source"] == "capsman" and uid not in capsman_detected:
                self.ds["host"][uid]["available"] = False

            # Wireless availability
            if vals["source"] == "wireless" and uid not in wireless_detected:
                self.ds["host"][uid]["available"] = False

            # Update IP and interface (DHCP/returned host)
            if uid in self.ds["dhcp"] and self.ds["dhcp"][uid]["enabled"] and "." in self.ds["dhcp"][uid]["address"]:
                if self.ds["dhcp"][uid]["address"] != self.ds["host"][uid]["address"]:
                    self.ds["host"][uid]["address"] = self.ds["dhcp"][uid]["address"]
                    if vals["source"] not in ["capsman", "wireless"]:
                        self.ds["host"][uid]["source"] = "dhcp"
                        self.ds["host"][uid]["interface"] = self.ds["dhcp"][uid]["interface"]

            elif uid in self.ds["arp"] and "." in self.ds["arp"][uid]["address"] and self.ds["arp"][uid]["address"] != self.ds["host"][uid]["address"]:
                self.ds["host"][uid]["address"] = self.ds["arp"][uid]["address"]
                if vals["source"] not in ["capsman", "wireless"]:
                    self.ds["host"][uid]["source"] = "arp"
                    self.ds["host"][uid]["interface"] = self.ds["arp"][uid]["interface"]

            if vals["host-name"] == "unknown":
                # Resolve hostname from static DNS
                if vals["address"] != "unknown":
                    for _dns_uid, dns_vals in self.ds["dns"].items():
                        if dns_vals["address"] == vals["address"]:
                            if dns_vals["comment"].split("#", 1)[0] != "":
                                self.ds["host"][uid]["host-name"] = dns_vals["comment"].split("#", 1)[0]
                            elif uid in self.ds["dhcp"] and self.ds["dhcp"][uid]["enabled"] and self.ds["dhcp"][uid]["comment"].split("#", 1)[0] != "":
                                # Override name if DHCP comment exists
                                self.ds["host"][uid]["host-name"] = self.ds["dhcp"][uid]["comment"].split("#", 1)[0]
                            else:
                                self.ds["host"][uid]["host-name"] = dns_vals["name"].split(".")[0]
                            break

                if self.ds["host"][uid]["host-name"] == "unknown":
                    # Resolve hostname from DHCP comment
                    if uid in self.ds["dhcp"] and self.ds["dhcp"][uid]["enabled"] and self.ds["dhcp"][uid]["comment"].split("#", 1)[0] != "":
                        self.ds["host"][uid]["host-name"] = self.ds["dhcp"][uid]["comment"].split("#", 1)[0]
                    # Resolve hostname from DHCP hostname
                    elif uid in self.ds["dhcp"] and self.ds["dhcp"][uid]["enabled"] and self.ds["dhcp"][uid]["host-name"] != "unknown":
                        self.ds["host"][uid]["host-name"] = self.ds["dhcp"][uid]["host-name"]
                    # Fallback to mac address for hostname
                    else:
                        self.ds["host"][uid]["host-name"] = uid

            # Resolve manufacturer
            if vals["manufacturer"] == "detect" and vals["mac-address"] != "unknown":
                try:
                    self.ds["host"][uid]["manufacturer"] = await self.async_mac_lookup.lookup(vals["mac-address"])
                except Exception:
                    self.ds["host"][uid]["manufacturer"] = ""

            if vals["manufacturer"] == "detect":
                self.ds["host"][uid]["manufacturer"] = ""

            # Count hosts and build client lists
            if self.ds["host"][uid]["available"]:
                client_info = {
                    "mac": vals.get("mac-address", uid),
                    "address": vals.get("address", "unknown"),
                    "host_name": vals.get("host-name", "unknown"),
                    "interface": vals.get("interface", "unknown"),
                }
                if vals["source"] in ["capsman", "wireless"] or self._is_wifi_bridge_port_host(uid):
                    self.ds["resource"]["clients_wireless"] += 1
                    _wireless_clients.append(client_info)
                else:
                    self.ds["resource"]["clients_wired"] += 1
                    _wired_clients.append(client_info)

        self.ds["resource"]["wired_clients_list"] = _wired_clients
        self.ds["resource"]["wireless_clients_list"] = _wireless_clients

    # ---------------------------
    #   _interface_named
    # ---------------------------
    def _interface_named(self, name: str):
        """The interface called ``name``, or None.

        ds["interface"] is keyed by default-name; renamed ports
        (e.g. wifi2 -> wifi2-iot) only match on the name field.
        """
        iface = self.ds["interface"].get(name)
        if iface is None:
            for vals in self.ds["interface"].values():
                if vals.get("name") == name:
                    return vals
        return iface

    # ---------------------------
    #   host_off_local_ports
    # ---------------------------
    def host_off_local_ports(self, uid: str) -> bool:
        """Whether host ``uid`` sits on a bridge without a local port having learned it.

        Only with the option on, and only once a bridge host table was read.
        Sites bridged into one layer 2 share their ARP: the router reaches a
        host at another site through the tunnel, so neither its ARP entry nor
        an answered ping says that the host is here. The bridge host table
        does: it names the port the address was learned on. An address the
        table no longer holds counts as not here too, since pinging it would
        bring it back through whichever port answers. A host that is not on
        a bridge at all is never held back.
        """
        if not self.option_track_hosts_local_ports or self.bridge_host_now is None:
            return False
        ports = self.bridge_host_now.get(uid)
        if ports:
            # Here as soon as one local port holds it.
            return all(is_tunnel_port_type(self._interface_type(port)) for port in ports)
        # No port holds it now. A host the table held before is on a bridge,
        # whatever its ARP entry names: with a VLAN on the bridge that is the
        # VLAN interface.
        arp = self.ds["arp"].get(uid, {})
        if uid in self.ds["bridge_host"] or arp.get("bridge"):
            return True
        for name in (arp.get("interface"), self.ds["host"].get(uid, {}).get("interface")):
            kind = self._interface_type(name) if name else ""
            if kind:
                return kind == "bridge"
        return False

    def _interface_type(self, name: str) -> str:
        """Type of the interface called ``name``; empty when it is not known."""
        kind = self.interface_types.get(name)
        if kind is None:
            iface = self._interface_named(name)
            kind = str(iface.get("type", "")) if iface is not None else ""
        return "" if kind == "unknown" else kind

    # ---------------------------
    #   _is_wifi_bridge_port_host
    # ---------------------------
    def _is_wifi_bridge_port_host(self, uid: str) -> bool:
        """Return True if host ``uid`` was learned on a wifi-type bridge port.

        A wireless device behind a separate AP or repeater is absent from
        this router's registration table, so by source alone it would be
        bucketed as wired. The bridge host table still knows which port its
        MAC was learned on — a wifi-type port means the device is wireless.
        """
        port = self.ds["bridge_host"].get(uid, {}).get("interface", "unknown")
        if port in ["unknown", ""]:
            return False

        iface = self._interface_named(port)
        if iface is None:
            return False

        iface_type = str(iface.get("type", ""))
        return iface_type.startswith(("wifi", "wlan")) or iface_type == "cap"

    # ---------------------------
    #   _get_iface_from_entry
    # ---------------------------
    def _get_iface_from_entry(self, entry):
        """Get interface default-name using name from interface dict"""
        uid = None
        for ifacename in self.ds["interface"]:
            if self.ds["interface"][ifacename]["name"] == entry["interface"]:
                uid = ifacename
                break

        return uid

    # ---------------------------
    #   sync_kid_control_monitoring_profile
    # ---------------------------
    _HA_MONITORING_PROFILE = "ha-monitoring"

    def sync_kid_control_monitoring_profile(self) -> None:
        """Ensure the ha-monitoring kid-control profile exists when client traffic is enabled.

        The periodic sync never removes the profile. Another Home Assistant
        instance or entry pointing at the same router may rely on it, and an
        instance with the option disabled would otherwise fight the owner in
        an endless add and remove loop. Removal happens exactly once, from
        the options flow, when the option is turned off on this entry.
        """
        if not self.option_sensor_client_traffic:
            return

        existing = self.api.query(PATH_IP_KID_CONTROL) or []
        if any(p.get("name") == self._HA_MONITORING_PROFILE for p in existing):
            return

        # The router refuses the add without the write policy. Asking again
        # on every update would only fill the log, so say once what is
        # missing and how to create the profile by hand; it is picked up as
        # soon as it exists.
        if not self._has_access("write"):
            if not self._kid_control_profile_reported:
                self._kid_control_profile_reported = True
                _LOGGER.warning(
                    "Mikrotik %s: Client traffic sensors need the kid-control profile '%s', and the account has no write policy to create it. Create it on the router: /ip/kid-control/add name=%s mon=0s-1d tue=0s-1d wed=0s-1d thu=0s-1d fri=0s-1d sat=0s-1d sun=0s-1d",
                    self.host,
                    self._HA_MONITORING_PROFILE,
                    self._HA_MONITORING_PROFILE,
                )
            return

        success = self.api.execute(
            PATH_IP_KID_CONTROL,
            "add",
            None,
            None,
            attributes={
                "name": self._HA_MONITORING_PROFILE,
                "mon": "0s-1d",
                "tue": "0s-1d",
                "wed": "0s-1d",
                "thu": "0s-1d",
                "fri": "0s-1d",
                "sat": "0s-1d",
                "sun": "0s-1d",
            },
        )
        if success:
            _LOGGER.info(
                "Mikrotik %s: Created kid-control profile '%s' for device traffic monitoring",
                self.host,
                self._HA_MONITORING_PROFILE,
            )
        else:
            _LOGGER.warning(
                "Mikrotik %s: Could not create kid-control profile '%s'. Create it manually: /ip/kid-control/add name=%s mon=0s-1d tue=0s-1d wed=0s-1d thu=0s-1d fri=0s-1d sat=0s-1d sun=0s-1d",
                self.host,
                self._HA_MONITORING_PROFILE,
                self._HA_MONITORING_PROFILE,
            )

    # ---------------------------
    #   remove_kid_control_monitoring_profile
    # ---------------------------
    def remove_kid_control_monitoring_profile(self) -> None:
        """Remove the ha-monitoring kid-control profile from the router.

        Called from the options flow when the client traffic option is
        turned off on this entry.
        """
        existing = self.api.query(PATH_IP_KID_CONTROL) or []
        if not any(p.get("name") == self._HA_MONITORING_PROFILE for p in existing):
            return

        success = self.api.execute(PATH_IP_KID_CONTROL, "remove", "name", self._HA_MONITORING_PROFILE)
        if success:
            _LOGGER.info(
                "Mikrotik %s: Removed kid-control profile '%s'",
                self.host,
                self._HA_MONITORING_PROFILE,
            )

    # ---------------------------
    #   process_kid_control
    # ---------------------------
    def process_kid_control_devices(self) -> None:
        """Get Kid Control Device data from Mikrotik"""

        # Build missing hosts from main hosts dict
        for uid, vals in self.ds["host"].items():
            if uid not in self.ds["client_traffic"]:
                self.ds["client_traffic"][uid] = {
                    "address": vals["address"],
                    "mac-address": vals["mac-address"],
                    "host-name": vals["host-name"],
                    "tx": 0.0,
                    "rx": 0.0,
                    "available": False,
                }

        _LOGGER.debug(f"Working with {len(self.ds['client_traffic'])} kid control devices")

        kid_control_devices_data = parse_api(
            data={},
            source=self.api.query("/ip/kid-control/device"),
            key="mac-address",
            vals=[
                {"name": "mac-address"},
                {"name": "rate-down", "default": 0},
                {"name": "rate-up", "default": 0},
                {
                    "name": "enabled",
                    "source": "disabled",
                    "type": "bool",
                    "reverse": True,
                },
            ],
        )

        if not kid_control_devices_data:
            if "kid-control-devices" not in self.notified_flags:
                _LOGGER.warning(
                    "Mikrotik %s: No Kid Control devices found. Either configure Kid Control on your router, or disable 'Kid control' in the integration options.",
                    self.host,
                )
                self.notified_flags.append("kid-control-devices")
            return
        elif "kid-control-devices" in self.notified_flags:
            self.notified_flags.remove("kid-control-devices")

        for uid, vals in kid_control_devices_data.items():
            if uid not in self.ds["client_traffic"]:
                _LOGGER.debug(f"Skipping unknown device {uid}")
                continue

            self.ds["client_traffic"][uid]["available"] = vals["enabled"]
            # Dynamic kid-control entries (created by ha-monitoring profile) report
            # rate-up/rate-down in bits/sec; convert to bytes/sec for the sensor unit
            self.ds["client_traffic"][uid]["tx"] = round(vals["rate-up"] / 8)
            self.ds["client_traffic"][uid]["rx"] = round(vals["rate-down"] / 8)
