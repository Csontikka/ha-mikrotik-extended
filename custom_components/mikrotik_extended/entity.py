"""Mikrotik HA shared entity model"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from logging import getLogger
from typing import Any, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ATTRIBUTION, CONF_HOST, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_platform as ep,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import (
    ATTRIBUTION,
    CONF_SENSOR_INTERFACES,
    CONF_SENSOR_NETWATCH_TRACKER,
    CONF_SENSOR_PORT_ERRORS,
    CONF_SENSOR_PORT_SWITCH,
    CONF_SENSOR_PORT_TRACKER,
    CONF_SENSOR_PORT_TRAFFIC,
    CONF_TRACK_HOSTS,
    DEFAULT_SENSOR_INTERFACES,
    DEFAULT_SENSOR_NETWATCH_TRACKER,
    DEFAULT_SENSOR_PORT_ERRORS,
    DEFAULT_SENSOR_PORT_SWITCH,
    DEFAULT_SENSOR_PORT_TRACKER,
    DEFAULT_SENSOR_PORT_TRAFFIC,
    DEFAULT_TRACK_HOSTS,
    DOMAIN,
)
from .coordinator import MikrotikCoordinator, MikrotikTrackerCoordinator, core_device_kwargs

# Home Assistant 2026.9 links a device to its parent by registry id; earlier
# releases only know the (domain, identifier) tuple and reject the id.
_VIA_DEVICE_BY_ID = "via_device_id" in DeviceInfo.__annotations__

# Values that arrive where a name is expected without being one. A host
# without a resolvable name carries None or "unknown"; a host restored from a
# previous run may carry the string "None", which is what f"{None}" made of
# it before, and that string is also what earlier releases stored as the
# device name.
_NOT_A_NAME = (None, "", "None", "unknown")
from .helper import format_attribute

_LOGGER = getLogger(__name__)

# Stores whose entities may follow a re-created record to its new list id.
# Only the rule stores qualify: they are keyed by the unstable RouterOS id,
# carry a comment-based uniq-id AND a content signature (legacy-uniq-id) to
# confirm the match. WireGuard peers are deliberately absent: the public key
# is not unique across interfaces, so a match there could bind a switch to a
# different peer.
REBIND_DATA_PATHS = frozenset({"nat", "mangle", "routing_rules", "filter", "raw", "queue", "ipv6_filter", "ipv6_raw", "ipv6_nat", "ipv6_mangle"})

# Stores where an entity stands for one row of a router menu, and where a row
# that has left the menu is gone for good: the firewall and routing rules,
# the simple queues, the netwatch probes, the WireGuard peers and the
# interface list members. An entity there is unavailable from the first read
# without its row, and removed once the row has left the store and three
# reads have passed without it. Stores with
# removal rules of their own (interfaces, hosts, routes, the LTE modem) and
# stores whose rows come and go in normal operation (addresses, containers
# during an upgrade, script variables) are deliberately not listed.
# How many reads in a row an entity's row has to be missing before the
# entity is removed; the same number the stores keep a missing row for.
READS_BEFORE_REMOVAL = 3

ROW_BOUND_DATA_PATHS = REBIND_DATA_PATHS | {"netwatch", "wireguard_peers", "interface_list_member"}

_FIREWALL_GROUPS = {"NAT", "Mangle", "Filter", "Raw", "Routing Rules", "IPv6 Filter", "IPv6 Raw", "IPv6 NAT", "IPv6 Mangle"}
_IFACE_TYPE_CATEGORY = {
    "ether": "port",
    "vlan": "vlan",
    "wlan": "wifi",
    "wifi": "wifi",
    "bridge": "bridge",
    "pppoe-out": "ppp",
    "ppp": "ppp",
    "l2tp-out": "vpn",
    "sstp-out": "vpn",
    "ovpn-out": "vpn",
    "wireguard": "vpn",
}


def _same_text(left, right) -> bool:
    """Two names compared the way a MAC needs it: as text, ignoring case."""
    return left is not None and right is not None and str(left).lower() == str(right).lower()


POE_PORT_CONTROLS = frozenset({"MikrotikPoeSelect", "MikrotikPoePowerCycleButton"})


def _skip_non_poe_port(entity_description, item) -> bool:
    """Only a port that can actually supply power gets the PoE controls.

    Ports without the capability report a placeholder instead of a mode, so
    creating a selector or a power cycle button for them would offer a
    control that does nothing.
    """
    if entity_description.func not in POE_PORT_CONTROLS:
        return False
    return not _has_poe(item)


def _has_poe(item) -> bool:
    return item.get("poe-out") not in (None, "", "N/A", "unknown")


def _waits_for_poe_reading(entity_description, item) -> bool:
    """A PoE measurement sensor needs a port that has measured something.

    Not every port that supplies power also measures it, and the router sends
    the readings only while it does. Until a port has sent one, a sensor for
    it would be a number that never arrives.
    """
    return entity_description.func == "MikrotikPoeSensor" and not item.get("poe-metered")


def _skip_interface_entity(config_entry, entity_description) -> bool:
    """Skip every interface-derived entity when interface entities are disabled.

    The store itself can still hold data: host tracking reads it to filter
    container veth ports out of the client count and to tell a wifi bridge
    port from a wired one. Entity creation therefore needs its own gate
    instead of relying on an empty store.
    """
    if entity_description.data_path not in ("interface", "ip_address"):
        return False
    return not config_entry.options.get(CONF_SENSOR_INTERFACES, DEFAULT_SENSOR_INTERFACES)


def _skip_port_switch(config_entry, entity_description) -> bool:
    """Leave out the switch that takes a port down when the user does not want it.

    The switch disables the interface on the router. On a port that carries
    the uplink, or the connection to Home Assistant itself, one wrong tap
    cuts the network off, so it can be turned off without giving up the
    other entities of the port.
    """
    if entity_description.func != "MikrotikPortSwitch":
        return False
    return not config_entry.options.get(CONF_SENSOR_PORT_SWITCH, DEFAULT_SENSOR_PORT_SWITCH)


def _skip_interface_traffic_sensor(config_entry, entity_description, item) -> bool:
    if entity_description.func != "MikrotikInterfaceTrafficSensor":
        return False
    return not config_entry.options.get(CONF_SENSOR_PORT_TRAFFIC, DEFAULT_SENSOR_PORT_TRAFFIC)


def _skip_interface_error_sensor(config_entry, entity_description, item) -> bool:
    if entity_description.func != "MikrotikInterfaceErrorSensor":
        return False
    if not config_entry.options.get(CONF_SENSOR_PORT_ERRORS, DEFAULT_SENSOR_PORT_ERRORS):
        return True
    # Not every interface type reports every counter.
    return item.get(entity_description.data_attribute) in (None, "")


def _skip_lte_sensor(entity_description, item) -> bool:
    """The 5G sensors exist only for a modem that is set up for 5G."""
    if entity_description.data_path != "lte":
        return False
    return str(entity_description.data_attribute).startswith("nr-") and not item.get("nr-capable")


def _skip_client_traffic(entity_description, item) -> bool:
    if entity_description.data_path != "client_traffic":
        return False
    if not item.get("available", False):
        return True
    return entity_description.data_attribute not in item


def _skip_port_binary_sensor(config_entry, entity_description, item) -> bool:
    if entity_description.func != "MikrotikPortBinarySensor":
        return False
    if item["type"] in ("wlan", "wifi"):
        return True
    return not config_entry.options.get(CONF_SENSOR_PORT_TRACKER, DEFAULT_SENSOR_PORT_TRACKER)


def _skip_netwatch(config_entry, entity_description) -> bool:
    return entity_description.data_path == "netwatch" and not config_entry.options.get(CONF_SENSOR_NETWATCH_TRACKER, DEFAULT_SENSOR_NETWATCH_TRACKER)


def _skip_host_tracker(config_entry, entity_description, item) -> bool:
    if entity_description.func != "MikrotikHostDeviceTracker":
        return False
    if not config_entry.options.get(CONF_TRACK_HOSTS, DEFAULT_TRACK_HOSTS):
        return True
    # A container endpoint is not a client. The client counters have excluded
    # these since the overcounting work, but the tracker never applied the
    # same rule, so every container kept a tracker entity, and a device, that
    # reported home permanently. The mark is set where that check already
    # lives, so the rule stays in one place.
    return bool(item.get("container-port"))


def _skip_sensor(config_entry, entity_description, data, uid) -> bool:
    item = data[uid]
    if _skip_interface_entity(config_entry, entity_description):
        return True
    if _skip_non_poe_port(entity_description, item):
        return True
    if _skip_port_switch(config_entry, entity_description):
        return True
    if _skip_interface_traffic_sensor(config_entry, entity_description, item):
        return True
    if _skip_interface_error_sensor(config_entry, entity_description, item):
        return True
    if _skip_lte_sensor(entity_description, item):
        return True
    if _skip_client_traffic(entity_description, item):
        return True
    if _skip_port_binary_sensor(config_entry, entity_description, item):
        return True
    if _skip_netwatch(config_entry, entity_description):
        return True
    return _skip_host_tracker(config_entry, entity_description, item)


# ---------------------------
#   async_add_entities
# ---------------------------
def _build_unique_id(entry_id, obj, uid) -> str:
    if uid:
        return f"{entry_id}-{obj.entity_description.key}-{slugify(str(obj._data[obj.entity_description.data_reference]).lower())}"
    return f"{entry_id}-{obj.entity_description.key}"


async def _try_re_enable_entity(platform, entity_registry, entity, entity_id, obj, config_entry) -> None:
    """Re-enable a previously disabled integration entity when its option flips on."""
    if entity.disabled_by != er.RegistryEntryDisabler.INTEGRATION:
        return
    enable_on = getattr(obj.entity_description, "enable_on_option", None)
    if enable_on and config_entry.options.get(enable_on, False):
        _LOGGER.debug("Re-enabling entity %s", entity_id)
        entity_registry.async_update_entity(entity_id, disabled_by=None)
        await platform.async_add_entities([obj])


def _cleanup_orphans(hass, platform, config_entry) -> None:
    """Remove orphaned entities and empty devices for this config entry."""
    entity_registry = er.async_get(hass)
    for entry in er.async_entries_for_config_entry(entity_registry, config_entry.entry_id):
        if entry.domain == platform.domain and entry.entity_id not in platform.entities:
            if entry.disabled:
                continue
            _LOGGER.debug("Removing orphaned entity %s", entry.entity_id)
            entity_registry.async_remove(entry.entity_id)

    device_registry = dr.async_get(hass)
    for device_entry in dr.async_entries_for_config_entry(device_registry, config_entry.entry_id):
        _remove_device_without_entities(hass, device_entry.id)


def _remove_device_without_entities(hass, device_id) -> None:
    """Remove a device that no entity, enabled or disabled, belongs to any more."""
    device_registry = dr.async_get(hass)
    device_entry = device_registry.async_get(device_id) if device_id else None
    if device_entry is None:
        return
    if er.async_entries_for_device(er.async_get(hass), device_id, include_disabled_entities=True):
        return
    _LOGGER.debug("Removing empty device %s", device_entry.name)
    device_registry.async_remove_device(device_id)


async def async_add_entities(hass: HomeAssistant, config_entry: ConfigEntry, dispatcher: dict[str, Callable]):
    """Add entities."""
    platform = ep.async_get_current_platform()
    services = platform.platform.SENSOR_SERVICES
    descriptions = platform.platform.SENSOR_TYPES

    for service in services:
        platform.async_register_entity_service(service[0], service[1], service[2])

    async def async_check_exist(obj, uid: str | None = None) -> None:
        """Check entity exists and add or re-enable as appropriate."""
        entity_registry = er.async_get(hass)
        unique_id = _build_unique_id(config_entry.entry_id, obj, uid)
        entity_id = entity_registry.async_get_entity_id(platform.domain, DOMAIN, unique_id)
        entity = entity_registry.async_get(entity_id)
        if entity is None or ((entity_id not in platform.entities) and (entity.disabled is False)):
            _LOGGER.debug("Add entity %s", entity_id)
            await platform.async_add_entities([obj])
        elif entity is not None:
            await _try_re_enable_entity(platform, entity_registry, entity, entity_id, obj, config_entry)

    def _is_registered(obj, uid: str) -> bool:
        unique_id = _build_unique_id(config_entry.entry_id, obj, uid)
        return er.async_get(hass).async_get_entity_id(platform.domain, DOMAIN, unique_id) is not None

    async def _process_singleton(coordinator, entity_description, data) -> None:
        if data.get(entity_description.data_attribute) is None:
            return
        func = dispatcher.get(entity_description.func)
        if func is None:
            return
        obj = func(coordinator, entity_description)
        await async_check_exist(obj)

    async def _process_keyed(coordinator, entity_description, data) -> None:
        if not isinstance(data, (dict, list)):
            return
        for uid in data:
            if _skip_sensor(config_entry, entity_description, data, uid):
                continue
            func = dispatcher.get(entity_description.func)
            if func is None:
                continue
            obj = func(coordinator, entity_description, uid)
            # A port that is switched off sends no reading, also right after a
            # restart. A sensor that already exists is kept through that, or
            # the orphan cleanup below would remove it and its history link.
            # A port that can no longer supply power loses them like any other.
            if _waits_for_poe_reading(entity_description, data[uid]) and not (_has_poe(data[uid]) and _is_registered(obj, uid)):
                continue
            await async_check_exist(obj, uid)

    @callback
    async def async_update_controller(coordinator):
        """Update the values of the controller."""
        if coordinator.data is None:
            return

        for entity_description in descriptions:
            data = coordinator.data.get(entity_description.data_path)
            if data is None:
                continue
            if not entity_description.data_reference:
                await _process_singleton(coordinator, entity_description, data)
            else:
                await _process_keyed(coordinator, entity_description, data)

        _cleanup_orphans(hass, platform, config_entry)

    await async_update_controller(config_entry.runtime_data.data_coordinator)

    unsub = async_dispatcher_connect(hass, f"update_sensors_{config_entry.entry_id}", async_update_controller)
    config_entry.async_on_unload(unsub)


_MikrotikCoordinatorT = TypeVar(
    "_MikrotikCoordinatorT",
    bound=MikrotikCoordinator | MikrotikTrackerCoordinator,
)


# ---------------------------
#   MikrotikEntity
# ---------------------------
def raise_write_failed(coordinator, target: str, reason: str | None = None) -> None:
    """A write returned False: tell the user, not just the log.

    A service call that silently reports success while the router kept its
    state would leave an automation believing the change was made. The
    wording follows what happened, which the API recorded: "refused" only
    when the router answered and said no; "could not be confirmed" when the
    request was sent and the answer never came, or a script failed part way,
    because then repeating it blindly may do the first half twice; a link
    that was down or an entry that is no longer there is "did not go
    through". Either way the details are already in the log, where they
    happened.
    """
    reason = reason or getattr(coordinator.api, "last_write_failure", None)
    if reason == "refused":
        key = "write_refused"
    elif reason in ("connection lost", "script error", "timed out"):
        key = "write_unconfirmed"
    else:
        key = "write_failed"
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={"host": coordinator.host, "target": target},
    )


def raise_no_write_access(host: str) -> None:
    """The configured account has no write policy; nothing was even sent."""
    raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_write_access", translation_placeholders={"host": host})


class MikrotikEntity(CoordinatorEntity[_MikrotikCoordinatorT], Entity):
    """Define entity"""

    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"leases", "wired_clients_list", "wireless_clients_list"})

    def __init__(
        self,
        coordinator: MikrotikCoordinator,
        entity_description,
        uid: str | None = None,
    ):
        """Initialize entity"""
        super().__init__(coordinator)
        self.entity_description = entity_description
        self._inst = coordinator.config_entry.data[CONF_NAME]
        self._config_entry = self.coordinator.config_entry
        self._attr_extra_state_attributes = {ATTR_ATTRIBUTION: ATTRIBUTION}
        self._uid = uid
        self._reads_without_row = 0
        self._data = coordinator.data[self.entity_description.data_path]
        if self._uid:
            self._data = coordinator.data[self.entity_description.data_path][self._uid]

        self._attr_name = self.custom_name

    @callback
    def _handle_coordinator_update(self) -> None:
        path_data = self.coordinator.data.get(self.entity_description.data_path)
        if path_data is None:
            return
        if self._uid:
            get_counters = getattr(self.coordinator, "_get_stale_counters", None)
            stale = get_counters(self.entity_description.data_path) if get_counters else {}
            if self._uid not in path_data or self._uid in stale:
                # Stores keyed by the RouterOS list id lose their key when a
                # record is re-created (the id is not stable). Follow the row
                # to its new key via the stable uniq-id, otherwise the entity
                # would stay bound to the dead row forever (issue 23 family).
                # A row on the pruning grace is already gone from the router,
                # so a live row with the same reference supersedes it at once.
                new_uid = self._replacement_uid(path_data, stale)
                if new_uid is not None:
                    self._uid = new_uid
                else:
                    # A cycle that failed read nothing, so it is no read
                    # without the row either.
                    if self.coordinator.last_update_success:
                        self._reads_without_row += 1
                    if self._uid not in path_data:
                        if self.entity_description.data_path in ROW_BOUND_DATA_PATHS:
                            # Most rows are only dropped from the store after
                            # three reads. One that a reader drops at once,
                            # a list member moved to another list, is given
                            # the same three reads here before the entity
                            # and what the user set on it are removed.
                            if self._reads_without_row >= READS_BEFORE_REMOVAL:
                                self._async_remove_gone()
                            else:
                                self.async_write_ha_state()
                        return
            if self._uid in path_data and self._uid not in stale:
                self._reads_without_row = 0
            self._data = path_data[self._uid]
        else:
            self._data = path_data
        self._attr_name = self.custom_name
        super()._handle_coordinator_update()

    def _row_is_gone(self) -> bool:
        """True from the first read that did not bring this entity's row.

        Only in the stores where a missing row means the object was removed
        on the router. The row may still be in the store, kept for a few
        reads in case the read was incomplete, but the RouterOS id it holds
        can by then belong to something else, so it is no longer shown as a
        state and never written to.
        """
        path = self.entity_description.data_path
        if not self._uid or path not in ROW_BOUND_DATA_PATHS:
            return False
        path_data = (self.coordinator.data or {}).get(path)
        if path_data is None:
            return False
        if self._uid not in path_data:
            return True
        get_counters = getattr(self.coordinator, "_get_stale_counters", None)
        return self._uid in (get_counters(path) if get_counters else {})

    @property
    def available(self) -> bool:
        """Return True while the router can be read and still has the row."""
        return super().available and not self._row_is_gone()

    def _row_with_unique_id(self, unique_id: str) -> bool:
        """True when a row on the router, one no entity stands for yet, is due ``unique_id``."""
        path = self.entity_description.data_path
        reference = self.entity_description.data_reference
        get_counters = getattr(self.coordinator, "_get_stale_counters", None)
        stale = get_counters(path) if get_counters else {}
        claimed = {getattr(other, "_uid", None) for other in self.platform.entities.values() if other is not self and getattr(other, "entity_description", None) is self.entity_description}
        prefix = f"{self._config_entry.entry_id}-{self.entity_description.key}-"
        for uid, vals in (self.coordinator.data.get(path) or {}).items():
            if uid in stale or uid in claimed:
                continue
            if f"{prefix}{slugify(str(vals.get(reference, '')).lower())}" == unique_id:
                return True
        return False

    @callback
    def _async_remove_gone(self) -> None:
        """Take the entity out of Home Assistant: its row has left the router for good.

        The registry entry goes with it, as it would at the next reload, and
        so does the device once nothing belongs to it. Home Assistant removes
        the entity object itself when its registry entry is removed, which
        also clears the platform's record of it, so the same object coming
        back on the router is added as a new entity.
        """
        self.async_write_ha_state()
        if self.platform is None:
            # Never added to Home Assistant, so there is nothing to take out.
            return
        registry = er.async_get(self.hass)
        entry = registry.async_get(self.entity_id)
        if entry is None or self._row_with_unique_id(entry.unique_id):
            # Another row is due the unique id this entity is registered
            # under: a WireGuard peer added again with its key, a rule
            # re-created under its comment with other contents. The entity
            # object goes, the registry entry stays, and the platform gives
            # it to that row on the next cycle, which is also what a restart
            # would do. The entity id, the name and the area the user set
            # are kept that way.
            self.hass.async_create_task(self.async_remove())
            return
        _LOGGER.debug("Removing %s, it is gone from the router", self.entity_id)
        registry.async_remove(self.entity_id)
        _remove_device_without_entities(self.hass, entry.device_id)

    def _replacement_uid(self, path_data, stale) -> str | None:
        """Find the live store key of a re-created record by its uniq-id."""
        if self.entity_description.data_path not in REBIND_DATA_PATHS:
            return None
        ref = self._data.get("uniq-id")
        if not ref:
            return None
        # The comment alone cannot tell a re-created rule apart from a
        # different rule that happens to share it, and following the wrong
        # one would put this switch in control of an unrelated firewall
        # rule. The stored content signature settles it.
        signature = self._data.get("legacy-uniq-id")
        # Rows on the pruning grace are already gone from the router; binding
        # to one would just trade a dead row for another dead row.
        for uid, vals in path_data.items():
            if uid == self._uid or uid in stale:
                continue
            if vals.get("uniq-id") == ref and vals.get("legacy-uniq-id") == signature:
                return uid
        return None

    @property
    def custom_name(self) -> str:
        """Return the name for this entity"""
        if not self._uid:
            if self.entity_description.data_name_comment and self._data.get("comment"):
                comment = self._data["comment"]
                if self.entity_description.name:
                    return f"{comment} {self.entity_description.name}"
                return comment

            return f"{self.entity_description.name}"

        if self.entity_description.data_name_comment and self._data.get("comment"):
            comment = self._data["comment"]
            if self.entity_description.name:
                return f"{comment} {self.entity_description.name}"
            return comment

        if self.entity_description.name:
            if self._data[self.entity_description.data_reference] == self._data[self.entity_description.data_name]:
                return f"{self.entity_description.name}"

            return f"{self._data[self.entity_description.data_name]} {self.entity_description.name}"

        return f"{self._data[self.entity_description.data_name]}"

    @property
    def unique_id(self) -> str:
        """Return a unique id for this entity"""
        entry_id = self._config_entry.entry_id
        if self._uid:
            return f"{entry_id}-{self.entity_description.key}-{slugify(str(self._data[self.entity_description.data_reference]).lower())}"
        else:
            return f"{entry_id}-{self.entity_description.key}"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return if entity should be enabled by default."""
        if self.entity_description.entity_registry_enabled_default:
            return True
        enable_on = getattr(self.entity_description, "enable_on_option", None)
        if enable_on:
            return bool(self._config_entry.options.get(enable_on, False))
        return False

    def _resolve_device_identity(self) -> tuple[str, Any, str]:
        """Resolve (dev_connection, dev_connection_value, dev_group) from entity description."""
        dev_connection = DOMAIN
        dev_connection_value = self.entity_description.data_reference
        dev_group = self.entity_description.ha_group
        if self.entity_description.ha_group == "System":
            dev_group = self.coordinator.data["resource"]["board-name"]
            dev_connection_value = self.coordinator.data["routerboard"]["serial-number"]

        if self.entity_description.ha_group.startswith("data__"):
            dev_group = self.entity_description.ha_group[6:]
            if dev_group in self._data:
                dev_group = self._data[dev_group]
                dev_connection_value = dev_group

        if self.entity_description.ha_connection:
            dev_connection = self.entity_description.ha_connection

        if self.entity_description.ha_connection_value:
            dev_connection_value = self.entity_description.ha_connection_value
            if dev_connection_value.startswith("data__"):
                dev_connection_value = dev_connection_value[6:]
                dev_connection_value = self._data[dev_connection_value]

        return dev_connection, dev_connection_value, dev_group

    def _build_system_device_info(self, entry_id, dev_connection, dev_connection_value) -> DeviceInfo:
        return DeviceInfo(
            **core_device_kwargs(
                entry_id,
                self._inst,
                self.coordinator.config_entry.data[CONF_HOST],
                self.coordinator.data,
            )
        )

    def _fields_for_new_device(self, connection: tuple[str, str], entry_id: str, placeholder: str | None = None, **fields) -> dict:
        """Descriptive fields for a device, set on creation only.

        This is what default_name and its siblings used to do, and the plain
        fields that replaced them in 2026.9 do not: they also overwrite an
        existing device on every start. On releases before 2026.9 a MAC
        connection is shared across integrations, so the plain name would
        rename a Shelly or ESPHome device to whatever the router calls the
        host, on every reload. A live diff of 243 devices also showed our own
        devices renamed wholesale on update. So: an existing device keeps
        what it has, a new one gets the fields, and empty values are never
        sent. A name the user typed in is stored separately either way.
        """
        registry = dr.async_get(self.coordinator.hass)
        lookup = getattr(registry, "async_get_device_by_connection", None)
        if lookup is not None:
            # 2026.8 and later: the lookup is scoped to our config entry, so
            # whatever it returns is ours.
            existing = lookup(connection, entry_id)
            ours = existing is not None
        else:
            # Earlier: one shared device per MAC across integrations.
            existing = registry.async_get_device(connections={connection})
            ours = existing is not None and entry_id in existing.config_entries
        # A device that an earlier release of ours created as "None" (the
        # string, from default_name=f"{None}") is not one to preserve; it gets
        # a name now. Another integration's device is left alone whatever it
        # is called.
        #
        # The same goes for a device of ours that still carries the
        # placeholder it was created with: a host seen before it had a name
        # is called by its MAC, and without this it would keep the MAC for
        # good once the name turns up.
        has_real_name = existing is not None and existing.name not in _NOT_A_NAME and not _same_text(existing.name, placeholder)
        if existing is not None and (not ours or has_real_name):
            return {}
        return {key: value for key, value in fields.items() if value not in _NOT_A_NAME}

    def _via_core(self, entry_id) -> dict:
        """Link a device to the router Core device.

        Home Assistant 2026.9 replaced the via_device tuple with via_device_id
        and removes the tuple in 2027.8; releases before 2026.9 do not accept
        the id. Each release gets the form it understands. The Core device is
        registered at setup, before the platforms load, so its id is known
        here; when it is not (the serial was unknown), the link is left out
        rather than pointed at nothing.
        """
        if _VIA_DEVICE_BY_ID:
            # Host trackers run on the tracker coordinator, which hangs off
            # the main one; the Core device id lives on the main one.
            main = self.coordinator.coordinator if isinstance(self.coordinator, MikrotikTrackerCoordinator) else self.coordinator
            core_id = getattr(main, "core_device_id", None)
            # An id the registry no longer knows (the user deleted the Core
            # device) would make the registry reject the whole device info
            # and the platform drop the entity. No link beats no entity.
            if isinstance(core_id, str) and dr.async_get(self.coordinator.hass).async_get(core_id) is not None:
                return {"via_device_id": core_id}
            return {}
        return {
            "via_device": (
                DOMAIN,
                f"{entry_id}-{self.coordinator.data['routerboard']['serial-number']}",
            )
        }

    def _build_mac_device_info(self, entry_id, dev_connection, dev_connection_value) -> DeviceInfo:
        dev_group = self._data[self.entity_description.data_name]
        dev_manufacturer = ""
        if dev_connection_value in self.coordinator.data["host"]:
            host = self.coordinator.data["host"][dev_connection_value]
            # A host without a resolvable name carries None or "unknown" here.
            # Neither is a name: the old default_name silently stored the
            # string "None" on new devices, and the plain name field would
            # now overwrite a good existing name with it on every restart.
            # Fall back to the interface's own value, which is the MAC.
            if host.get("host-name") not in _NOT_A_NAME:
                dev_group = host["host-name"]
            dev_manufacturer = host.get("manufacturer") or ""
        if dev_group in _NOT_A_NAME:
            # For a host tracker the entity's own record is the host, so the
            # first fallback above is the same None; the MAC is what is left.
            dev_group = dev_connection_value

        connection = (dev_connection, f"{dev_connection_value}")
        return DeviceInfo(
            connections={connection},
            **self._fields_for_new_device(connection, entry_id, placeholder=f"{dev_connection_value}", name=f"{dev_group}", manufacturer=dev_manufacturer),
            **self._via_core(entry_id),
        )

    def _build_generic_device_info(self, entry_id, dev_connection, dev_connection_value, dev_group) -> DeviceInfo:
        orig_ha_group = self.entity_description.ha_group
        if orig_ha_group.startswith("data__"):
            iface_type = self._data.get("type", "")
            category = _IFACE_TYPE_CATEGORY.get(iface_type, "port")
            dev_display_name = f"{self._inst} router {category} {dev_group}"
        elif orig_ha_group in _FIREWALL_GROUPS:
            dev_display_name = f"{self._inst} router firewall {dev_group}"
        else:
            dev_display_name = f"{self._inst} router {dev_group}"
        connection = (dev_connection, f"{entry_id}-{dev_connection_value}")
        return DeviceInfo(
            connections={connection},
            **self._fields_for_new_device(
                connection,
                entry_id,
                name=dev_display_name,
                model=f"{self.coordinator.data['resource']['board-name']}",
                manufacturer=f"{self.coordinator.data['resource']['platform']}",
            ),
            **self._via_core(entry_id),
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return a description for device registry."""
        dev_connection, dev_connection_value, dev_group = self._resolve_device_identity()
        entry_id = self._config_entry.entry_id
        if self.entity_description.ha_group == "System":
            return self._build_system_device_info(entry_id, dev_connection, dev_connection_value)
        elif "mac-address" in self.entity_description.data_reference:
            return self._build_mac_device_info(entry_id, dev_connection, dev_connection_value)
        else:
            return self._build_generic_device_info(entry_id, dev_connection, dev_connection_value, dev_group)

    @property
    def extra_state_attributes(self) -> Mapping[str, Any]:
        """Return the state attributes.

        Built anew on every read. The base class hands out the one dict the
        entity keeps, and adding to that left an attribute in place after its
        field was gone from the router: a host that had left the hotspot was
        still shown as authorized.
        """
        attributes = dict(super().extra_state_attributes or {})
        for variable in self.entity_description.data_attributes_list:
            if variable in self._data:
                attributes[format_attribute(variable)] = self._data[variable]

        return attributes

    async def start(self):
        """Dummy run function"""
        raise NotImplementedError()

    async def stop(self):
        """Dummy stop function"""
        raise NotImplementedError()

    async def restart(self):
        """Dummy restart function"""
        raise NotImplementedError()

    async def reload(self):
        """Dummy reload function"""
        raise NotImplementedError()
