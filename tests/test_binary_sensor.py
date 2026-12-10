"""Tests for the binary_sensor platform."""

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mikrotik_extended.binary_sensor import (
    MikrotikBinarySensor,
    MikrotikNetwatchBinarySensor,
    MikrotikPortBinarySensor,
    MikrotikPPPSecretBinarySensor,
    MikrotikRouteBinarySensor,
    MikrotikWireguardPeerBinarySensor,
    async_setup_entry,
)
from custom_components.mikrotik_extended.binary_sensor_types import DEVICE_ATTRIBUTES_NETWATCH
from custom_components.mikrotik_extended.const import (
    CONF_SENSOR_PORT_TRACKER,
    CONF_SENSOR_PPP,
    DOMAIN,
)
from custom_components.mikrotik_extended.helper import format_attribute

ENTRY_DATA = {
    CONF_HOST: "192.168.88.1",
    CONF_USERNAME: "admin",
    CONF_PASSWORD: "test",
    CONF_PORT: 0,
    CONF_SSL: False,
    CONF_VERIFY_SSL: False,
    CONF_NAME: "TestRouter",
}


def _make_description(
    func="MikrotikBinarySensor",
    key="k",
    name="N",
    data_path="resource",
    data_attribute="enabled",
    data_reference=None,
    data_name=None,
    icon_enabled="mdi:on",
    icon_disabled="mdi:off",
    **extra,
):
    desc = MagicMock()
    desc.func = func
    desc.key = key
    desc.name = name
    desc.data_path = data_path
    desc.data_attribute = data_attribute
    desc.data_reference = data_reference
    desc.data_name = data_name
    desc.data_name_comment = False
    desc.data_attributes_list = []
    desc.ha_group = None
    desc.ha_connection = None
    desc.ha_connection_value = None
    desc.entity_registry_enabled_default = True
    desc.icon_enabled = icon_enabled
    desc.icon_disabled = icon_disabled
    for k, v in extra.items():
        setattr(desc, k, v)
    return desc


def _make_coordinator(hass, data, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=ENTRY_DATA,
        options=options or {},
        unique_id="192.168.88.1",
    )
    entry.add_to_hass(hass)
    coord = MagicMock()
    coord.config_entry = entry
    coord.data = data
    return coord


async def test_async_setup_entry_dispatcher(hass):
    """async_setup_entry forwards dispatcher with all 5 binary sensor classes."""
    entry = MagicMock()
    with patch("custom_components.mikrotik_extended.binary_sensor.async_add_entities", new=AsyncMock()) as mock_add:
        await async_setup_entry(hass, entry, MagicMock())
    _, _, dispatcher = mock_add.await_args.args
    assert set(dispatcher.keys()) == {
        "MikrotikBinarySensor",
        "MikrotikNetwatchBinarySensor",
        "MikrotikRouteBinarySensor",
        "MikrotikPPPSecretBinarySensor",
        "MikrotikPortBinarySensor",
        "MikrotikWireguardPeerBinarySensor",
    }


async def test_binary_sensor_is_on_and_icon(hass):
    """MikrotikBinarySensor: is_on reflects attribute; icon branches on enabled/disabled."""
    desc = _make_description(data_attribute="enabled")
    coord = _make_coordinator(hass, {"resource": {"enabled": True}})
    bs = MikrotikBinarySensor(coord, desc)
    assert bs.is_on is True
    assert bs.icon == "mdi:on"
    bs._data = {"enabled": False}
    assert bs.icon == "mdi:off"

    # When no icon_enabled configured, icon returns None
    desc2 = _make_description(data_attribute="enabled", icon_enabled=None)
    coord2 = _make_coordinator(hass, {"resource": {"enabled": True}})
    bs2 = MikrotikBinarySensor(coord2, desc2)
    assert bs2.icon is None


async def test_route_sensor_is_unavailable_while_unverified(hass):
    """A static route restored after a failed read is not known to be down."""
    desc = _make_description(func="MikrotikRouteBinarySensor", name="", data_path="route", data_attribute="active", data_reference="uid-key", data_name="name")
    row = {"uid-key": "k", "name": "10.0.0.0/8 via 10.0.0.1", "active": False, "unverified": True}
    coord = _make_coordinator(hass, {"route": {"k": row}})
    coord.last_update_success = True
    sensor = MikrotikRouteBinarySensor(coord, desc, uid="k")
    assert sensor.available is False
    row["unverified"] = False
    assert sensor.available is True
    assert sensor.is_on is False
    del row["unverified"]
    assert sensor.available is True, "rows read from the router never carry the mark"


def _netwatch_sensor(hass, **row):
    desc = _make_description(func="MikrotikNetwatchBinarySensor", name="Netwatch", data_path="netwatch", data_attribute="status", data_reference="uid-ref", data_name="host")
    desc.data_name_comment = True
    data = {"uid-ref": "1.1.1.1-icmp", "host": "1.1.1.1", "type": "icmp", "status": True, "comment": "", "name": "", **row}
    return MikrotikNetwatchBinarySensor(_make_coordinator(hass, {"netwatch": {"1.1.1.1-icmp": data}}), desc, uid="1.1.1.1-icmp")


async def test_netwatch_that_has_not_run_yet_is_unknown(hass):
    """No verdict from the router is no state, not "connected"."""
    sensor = _netwatch_sensor(hass, status=None)
    assert sensor.is_on is None
    assert sensor.state is None
    assert sensor.icon == sensor.entity_description.icon_disabled
    assert _netwatch_sensor(hass, status=True).state == "on"
    assert _netwatch_sensor(hass, status=False).state == "off"


async def test_netwatch_named_after_the_probe_name(hass):
    """The probe's own name wins over its comment."""
    sensor = _netwatch_sensor(hass, name="DNS", comment="Checks the upstream resolver every ten seconds")
    assert sensor.custom_name == "DNS Netwatch"


async def test_netwatch_without_a_name_is_called_what_it_was(hass):
    """No name on the probe: comment first, then the host, exactly as before."""
    assert _netwatch_sensor(hass, comment="dns probe").custom_name == "dns probe Netwatch"
    assert _netwatch_sensor(hass).custom_name == "1.1.1.1 Netwatch"
    for blank in ("", "   ", None):
        assert _netwatch_sensor(hass, name=blank, comment="dns probe").custom_name == "dns probe Netwatch", repr(blank)


async def test_netwatch_name_does_not_change_the_unique_id(hass):
    """Naming a probe on the router must not turn it into a new entity."""
    plain = _netwatch_sensor(hass, comment="dns probe")
    named = _netwatch_sensor(hass, comment="dns probe", name="DNS")
    # Each helper call makes its own config entry, so compare what follows the entry id.
    assert plain.unique_id.split("-", 1)[1] == named.unique_id.split("-", 1)[1] == "N-1_1_1_1_icmp".replace("N", plain.entity_description.key)


async def test_netwatch_sensor_attributes_and_unrecorded(hass):
    """Netwatch sensor exposes probe statistics; the statistics stay out of the recorder."""
    desc = _make_description(
        func="MikrotikNetwatchBinarySensor",
        data_path="netwatch",
        data_attribute="status",
        data_reference="host",
        data_name="host",
    )
    desc.data_attributes_list = DEVICE_ATTRIBUTES_NETWATCH
    nw = {
        "host": "1.1.1.1",
        "type": "icmp",
        "interval": "10s",
        "port": "",
        "http-codes": "",
        "status": True,
        "comment": "dns probe",
        "since": "2026-08-01 10:00:00",
        "loss-percent": 0,
        "sent-count": 120,
        "response-count": 120,
        "rtt-avg": 11.687,
        "rtt-min": 9.2,
        "rtt-max": 20.0,
        "rtt-jitter": 1.5,
        "rtt-stdev": 0.8,
    }
    coord = _make_coordinator(hass, {"netwatch": nw})
    bs = MikrotikNetwatchBinarySensor(coord, desc)

    assert bs.is_on is True
    attrs = bs.extra_state_attributes
    assert attrs["rtt_avg"] == 11.687
    assert attrs["rtt_stdev"] == 0.8
    assert attrs["loss_percent"] == 0
    assert attrs["sent_count"] == 120
    assert attrs["since"] == "2026-08-01 10:00:00"
    assert attrs["host"] == "1.1.1.1"

    # Every statistic attribute must be excluded from the recorder,
    # while the static fields stay recorded.
    stat_keys = {format_attribute(a) for a in DEVICE_ATTRIBUTES_NETWATCH if a not in ("host", "type", "interval", "port", "http-codes", "status", "comment")}
    assert stat_keys == MikrotikNetwatchBinarySensor._unrecorded_attributes


async def test_ppp_secret_is_on_respects_option(hass):
    """MikrotikPPPSecretBinarySensor.is_on returns False when sensor_ppp option is disabled."""
    desc = _make_description(func="MikrotikPPPSecretBinarySensor", data_attribute="connected")
    # sensor_ppp disabled → is_on is False
    coord = _make_coordinator(hass, {"resource": {"connected": True}}, options={CONF_SENSOR_PPP: False})
    bs = MikrotikPPPSecretBinarySensor(coord, desc)
    assert bs.is_on is False

    # sensor_ppp enabled → value from data
    coord2 = _make_coordinator(hass, {"resource": {"connected": True}}, options={CONF_SENSOR_PPP: True})
    bs2 = MikrotikPPPSecretBinarySensor(coord2, desc)
    assert bs2.is_on is True


async def test_port_binary_sensor_option_and_icon_and_attrs(hass):
    """MikrotikPortBinarySensor: option property, icon branches, extra_state_attributes ether/wlan."""
    desc = _make_description(
        func="MikrotikPortBinarySensor",
        data_path="interface",
        data_reference="name",
        data_name="name",
        data_attribute="running",
    )
    iface = {
        "ether1": {
            "name": "ether1",
            "type": "ether",
            "running": True,
            "enabled": True,
            "rate": "1Gbps",
            "status": "link-ok",
            "sfp-shutdown-temperature": "80C",
            "sfp-temperature": "40C",
        }
    }
    coord = _make_coordinator(
        hass,
        {"interface": iface},
        options={CONF_SENSOR_PORT_TRACKER: True},
    )
    bs = MikrotikPortBinarySensor(coord, desc, uid="ether1")

    # option flag
    assert bs.option_sensor_port_tracker is True

    # icon running+enabled → enabled; running=False → disabled; enabled=False → mdi:lan-disconnect
    assert bs.icon == "mdi:on"
    bs._data["running"] = False
    assert bs.icon == "mdi:off"
    bs._data["enabled"] = False
    assert bs.icon == "mdi:lan-disconnect"

    # extra_state_attributes: ether branch + SFP
    bs._data["running"] = True
    bs._data["enabled"] = True
    attrs = bs.extra_state_attributes
    assert "rate" in attrs
    assert any("sfp" in k for k in attrs)

    # wlan branch
    iface_w = {"wlan1": {"name": "wlan1", "type": "wlan", "running": True, "enabled": True, "ssid": "home-wifi"}}
    coord2 = _make_coordinator(hass, {"interface": iface_w}, options={CONF_SENSOR_PORT_TRACKER: True})
    bs2 = MikrotikPortBinarySensor(coord2, desc, uid="wlan1")
    attrs2 = bs2.extra_state_attributes
    assert "ssid" in attrs2


async def test_wireguard_peer_binary_sensor_is_on(hass):
    """MikrotikWireguardPeerBinarySensor.is_on uses 'connected' from _data (default False)."""
    desc = _make_description(
        func="MikrotikWireguardPeerBinarySensor",
        data_path="wireguard_peer",
        data_reference=".id",
        data_name=".id",
        data_attribute="connected",
    )
    wg = {"p1": {".id": "*p1", "connected": True}}
    coord = _make_coordinator(hass, {"wireguard_peer": wg})
    bs = MikrotikWireguardPeerBinarySensor(coord, desc, uid="p1")
    assert bs.is_on is True

    bs._data = {".id": "*p1"}  # no connected key → default False
    assert bs.is_on is False
