"""MikroTik Extended integration."""

from __future__ import annotations

import logging
import re
from collections import deque

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}$")
# RouterOS script environment variable names are identifiers. Restricting the
# name to this charset keeps it from being interpolated into the scheduler
# script that creates the variable.
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A name the scripting language of the router reads without quoting.
# The router drops the connection on a command of about 64 kB, and every
# byte of a value is four characters of it. Measured on RouterOS 7.25: 8192
# bytes pass, 16384 do not.
SCRIPT_VARIABLES_BYTES = 8192
SCRIPT_VARIABLES_MAX = 32
_SCRIPT_VARIABLE_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*")

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_SSL, CONF_USERNAME

from .const import DEFAULT_VERIFY_SSL, DOMAIN, PLATFORMS
from .coordinator import MikrotikCoordinator, MikrotikData, MikrotikTrackerCoordinator
from .entity import raise_write_failed
from .log_redaction import mask_secrets, mask_store
from .mikrotikapi import SCRIPT_OUTPUT_TIMEOUT, MikrotikAPI
from .watchdog import async_start_watchdog

SCRIPT_SCHEMA = vol.Schema({vol.Required("router"): cv.string, vol.Required("script"): cv.string})

WOL_SCHEMA = vol.Schema(
    {
        vol.Required("mac"): cv.string,
        vol.Optional("interface"): cv.string,
    }
)

API_TEST_SCHEMA = vol.Schema(
    {
        vol.Required("path"): cv.string,
        vol.Optional("limit", default=10): vol.All(vol.Coerce(int), vol.Range(min=1, max=500)),
        vol.Optional("host"): cv.string,
        vol.Optional("coordinator_data", default=False): cv.boolean,
    }
)

_LOGGER = logging.getLogger(__name__)

# Ring buffer for diagnostics log capture
_LOG_BUFFER = deque(maxlen=1000)


class _RingBufferHandler(logging.Handler):
    """Logging handler that stores records in a ring buffer for diagnostics."""

    def __init__(self, buffer):
        super().__init__()
        self._buffer = buffer

    def emit(self, record):
        self._buffer.append(self.format(record))


_log_handler = _RingBufferHandler(_LOG_BUFFER)
_log_handler.setLevel(logging.DEBUG)
_log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
_integration_logger = logging.getLogger("custom_components.mikrotik_extended")
_integration_logger.addHandler(_log_handler)
# Never force the logger level here: doing so pushed every debug record
# through the root handlers and flooded the journal and home-assistant.log
# regardless of the user's logger configuration (#11). The ring buffer
# simply captures whatever level the user has enabled, e.g. via the
# "Enable debug logging" button or the logger integration.


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _iter_runtime_entries(hass: HomeAssistant, host_filter: str | None = None):
    """Yield (entry, entry_data, router_host) for every configured router, optionally filtered by host."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if not hasattr(entry, "runtime_data"):
            continue
        entry_data = entry.runtime_data
        router_host = entry_data.data_coordinator.config_entry.data.get("host", "unknown")
        if host_filter and router_host != host_filter:
            continue
        yield entry, entry_data, router_host


def _format_coordinator_data(data, limit):
    """Shape coordinator data into the api_test response structure."""
    if data is None:
        return None
    if isinstance(data, dict):
        items = list(data.items())[:limit]
        safe_items = {str(k): {str(ik): str(iv) for ik, iv in v.items()} if isinstance(v, dict) else str(v) for k, v in items}
        return {"total_keys": len(data), "items": safe_items}
    return {"value": str(data)}


def _format_raw_api_result(raw, limit):
    """Shape a raw api.query response into the api_test response structure."""
    if raw is None:
        return {"error": "No response or not connected"}
    items = raw[:limit]
    safe_items = []
    for item in items:
        if isinstance(item, dict):
            safe_items.append({str(k): str(v) for k, v in item.items()})
        else:
            safe_items.append(str(item))
    return {"total_returned": len(raw), "items": safe_items}


def _make_send_magic_packet(hass: HomeAssistant):
    async def async_send_magic_packet(call) -> None:
        """Send a WoL magic packet via all connected MikroTik routers."""
        mac = call.data["mac"]
        if not _MAC_RE.match(mac):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_mac",
                translation_placeholders={"mac": mac},
            )
        interface = call.data.get("interface")
        for _entry, entry_data, router_host in _iter_runtime_entries(hass):
            success = await hass.async_add_executor_job(entry_data.data_coordinator.api.wol, mac, interface)
            if not success:
                _LOGGER.warning(
                    "WoL: failed to send magic packet to %s via router %s",
                    mac,
                    router_host,
                )

    return async_send_magic_packet


async def _require_admin(hass: HomeAssistant, call) -> None:
    """Turn the call away unless an administrator made it, or nobody did.

    The rule Home Assistant applies to its own admin services: a call with no
    user behind it passes. An automation runs that way, and only an
    administrator can write one. A Home Assistant script carries the user
    who started it, and is checked like that user. The helper that registers
    such a service drops whatever the service returns, in every version supported
    here, so a service that answers has to check by itself.
    """
    if not call.context.user_id:
        return
    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context)
    if not user.is_admin:
        raise Unauthorized(context=call.context)


def _make_api_test(hass: HomeAssistant):
    async def async_api_test(call):
        """Test a raw Mikrotik API call and return the response."""
        # It reads any menu of the router, so it is for administrators only.
        await _require_admin(hass, call)
        path = call.data["path"]
        limit = call.data.get("limit", 10)
        host_filter = call.data.get("host")
        use_coordinator_data = call.data.get("coordinator_data", False)

        results = {}
        for _entry, entry_data, router_host in _iter_runtime_entries(hass, host_filter):
            coordinator = entry_data.data_coordinator
            try:
                if use_coordinator_data:
                    data = coordinator.data.get(path) if coordinator.data else None
                    # The answer is meant for an issue, like a diagnostics
                    # download, and leaves out the same secrets.
                    formatted = _format_coordinator_data(mask_store(path, data), limit)
                    results[router_host] = formatted if formatted is not None else {"error": f"No coordinator data for path '{path}'"}
                else:
                    raw = await hass.async_add_executor_job(coordinator.api.query, path)
                    menu = "/" + path.strip("/ ")
                    results[router_host] = _format_raw_api_result(mask_secrets(raw, menu), limit)
            except Exception as exc:
                results[router_host] = {"error": str(exc)}

        return {"result": results}

    return async_api_test


def _make_refresh_data(hass: HomeAssistant):
    async def async_refresh_data(call) -> None:
        """Force an immediate data refresh on all (or a specific) router."""
        host_filter = call.data.get("host")
        for _entry, entry_data, _router_host in _iter_runtime_entries(hass, host_filter):
            entry_data.data_coordinator.force_hwinfo_refresh()
            await entry_data.data_coordinator.async_request_refresh()
            await entry_data.tracker_coordinator.async_request_refresh()

    return async_refresh_data


def _make_set_environment(hass: HomeAssistant):
    async def async_set_environment(call) -> None:
        """Set, create or remove a RouterOS script environment variable."""
        # The scripts of the router read these variables, so writing one
        # steers what the router does.
        await _require_admin(hass, call)
        name = call.data["name"]
        value = call.data.get("value")
        action = call.data.get("action", "set")
        host_filter = call.data.get("host")

        if not _ENV_NAME_RE.fullmatch(name):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_env_name",
                translation_placeholders={"name": name},
            )

        if action in ("add", "set") and value is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="missing_value",
            )

        for _entry, entry_data, router_host in _iter_runtime_entries(hass, host_filter):
            coordinator = entry_data.data_coordinator
            if action == "remove":
                success = await hass.async_add_executor_job(coordinator.api.remove_env_variable, name)
            else:  # add or set
                success = await hass.async_add_executor_job(coordinator.api.set_env_variable, name, value)

            if not success:
                _LOGGER.warning(
                    "set_environment: %s '%s' failed on %s",
                    action,
                    name,
                    router_host,
                )
            else:
                await entry_data.data_coordinator.async_request_refresh()

    return async_set_environment


def _make_run_script(hass: HomeAssistant):
    async def async_run_script(call):
        """Run a script of the router and hand back what it printed.

        The script button starts a script inside the API command. This action
        starts it as a job of its own, the way a terminal does, which is what
        a script that reads the answer of /tool/fetch needs.
        """
        # It runs any script of the router and reads what it prints, so it is
        # for administrators only.
        await _require_admin(hass, call)
        name = call.data["name"]
        host_filter = call.data.get("host")
        timeout = call.data["timeout"]
        variables = call.data.get("variables") or {}
        # The names become part of the command, so only plain ones pass.
        # The values never do, whatever they hold.
        for variable in variables:
            if not _SCRIPT_VARIABLE_RE.fullmatch(variable):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_script_variable",
                    translation_placeholders={"name": variable},
                )
        # The names are part of the command as well.
        size = sum(len(variable) + len(value.encode("utf-8")) for variable, value in variables.items())
        if size > SCRIPT_VARIABLES_BYTES:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="script_variables_too_large",
                translation_placeholders={"size": str(size), "limit": str(SCRIPT_VARIABLES_BYTES)},
            )
        # Without values the call is the one it always was.
        extra = (variables,) if variables else ()

        results = {}
        failed_on = None
        for _entry, entry_data, router_host in _iter_runtime_entries(hass, host_filter):
            coordinator = entry_data.data_coordinator
            if not call.data["wait"]:
                # Started and left alone: no output, no outcome, and nothing
                # to refresh yet, since the script has only just begun.
                success, job = await hass.async_add_executor_job(coordinator.api.start_script, name, *extra)
                reason = coordinator.api.last_write_failure
                results[router_host] = {"success": success, "job": job} if success else {"success": False, "reason": reason or "unknown"}
                if not success:
                    failed_on = failed_on or (coordinator, reason)
                continue
            success, output = await hass.async_add_executor_job(coordinator.api.run_script_output, name, timeout, *extra)
            # Read before anything else writes to the router: the refresh
            # below can, and each write starts by clearing the reason.
            reason = coordinator.api.last_write_failure
            # The router sends text as single bytes; read it the way the
            # names and comments of the router are read.
            results[router_host] = {"success": success, "output": coordinator._decode_text(output)}
            if not success:
                results[router_host]["reason"] = reason or "unknown"
                failed_on = failed_on or (coordinator, reason)
            # A script that stopped half way may have changed something too.
            await coordinator.async_request_refresh()

        if not results:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_router_matches",
                translation_placeholders={"host": host_filter or "(any)"},
            )
        if call.return_response:
            # The caller reads the outcome, and the output of a script that
            # stopped half way is part of it.
            return {"result": results}
        if failed_on is not None:
            coordinator, reason = failed_on
            raise_write_failed(coordinator, f"script {name}", reason)
        return None

    return async_run_script


def _make_shutdown(hass: HomeAssistant):
    async def async_shutdown(call) -> None:
        """Power off a router.

        Deliberately an action rather than a button: the legitimate uses are
        automated ones, such as a clean shutdown while a UPS still has charge,
        and a button on a dashboard would only add the risk of a stray click.
        The router has to be named, so no single call can take down every
        router at once, and it cannot be started again over the network.
        """
        await _require_admin(hass, call)
        host_filter = call.data.get("host")
        # Validated here rather than in the schema so the message is a readable,
        # translatable one instead of the raw "required key not provided" that
        # a schema failure produces.
        if not host_filter:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="shutdown_host_required",
            )

        matched = False
        for _entry, entry_data, router_host in _iter_runtime_entries(hass, host_filter):
            matched = True
            coordinator = entry_data.data_coordinator
            if "reboot" not in coordinator.ds["access"]:
                _LOGGER.warning(
                    "shutdown: user does not have reboot access rights on %s",
                    router_host,
                )
                continue

            if not await hass.async_add_executor_job(coordinator.api.connection_check):
                # Nothing was sent. Without this check the silence of a
                # router that is down reads exactly like the silence of a
                # router that obeyed, and the API layer says nothing while
                # it is inside its retry window.
                _LOGGER.error("shutdown: %s is unreachable, the command was not sent", router_host)
                continue

            _LOGGER.warning("Shutting down Mikrotik device %s", router_host)
            success = await hass.async_add_executor_job(coordinator.execute, "/system", "shutdown", None, None)
            if success:
                continue
            if coordinator.connected():
                # The router answered and said no. The session is intact,
                # so this is a refusal and the router is still running,
                # which is the opposite of what the caller asked for.
                _LOGGER.error(
                    "shutdown: %s refused the command and is still running",
                    router_host,
                )
                continue
            # A router that obeys takes the API session down with it,
            # so no confirmation is the expected shape of success here.
            # Permission and reachability were both checked above.
            _LOGGER.info(
                "shutdown: no confirmation from %s, which is expected when the router powers off",
                router_host,
            )

        # Saying nothing would look like success on an action that cannot be
        # undone, so a name that matches no router is an error.
        if not matched:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="router_not_found",
                translation_placeholders={"host": host_filter},
            )

    return async_shutdown


# ---------------------------
#   async_setup
# ---------------------------
async def async_setup(hass: HomeAssistant, _config: dict) -> bool:  # NOSONAR — HA contract requires async
    """Register global actions (services) once at integration load time."""
    hass.services.async_register(
        DOMAIN,
        "send_magic_packet",
        _make_send_magic_packet(hass),
        schema=WOL_SCHEMA,
    )

    hass.services.async_register(
        DOMAIN,
        "api_test",
        _make_api_test(hass),
        schema=API_TEST_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN,
        "refresh_data",
        _make_refresh_data(hass),
        schema=vol.Schema({vol.Optional("host"): cv.string}),
    )

    hass.services.async_register(
        DOMAIN,
        "shutdown",
        _make_shutdown(hass),
        # Optional in the schema so the handler can report a readable error;
        # services.yaml still marks it required for the user interface.
        schema=vol.Schema({vol.Optional("host"): cv.string}),
    )

    hass.services.async_register(
        DOMAIN,
        "run_script",
        _make_run_script(hass),
        schema=vol.Schema(
            {
                vol.Required("name"): cv.string,
                vol.Optional("host"): cv.string,
                vol.Optional("timeout", default=SCRIPT_OUTPUT_TIMEOUT): vol.All(vol.Coerce(int), vol.Range(min=1, max=300)),
                vol.Optional("variables"): vol.All(vol.Schema({cv.string: cv.string}), vol.Length(max=SCRIPT_VARIABLES_MAX)),
                vol.Optional("wait", default=True): cv.boolean,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    hass.services.async_register(
        DOMAIN,
        "set_environment",
        _make_set_environment(hass),
        schema=vol.Schema(
            {
                vol.Required("name"): cv.string,
                vol.Optional("value"): cv.string,
                vol.Optional("action", default="set"): vol.In(["set", "add", "remove"]),
                vol.Optional("host"): cv.string,
            }
        ),
    )

    return True


@callback
def _data_update_wanted() -> None:
    """Listener that only keeps the data update of an entry scheduled."""


# ---------------------------
#   async_setup_entry
# ---------------------------
async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Set up a config entry."""
    host = config_entry.data.get(CONF_HOST, "unknown")
    _LOGGER.info("Setting up MikroTik Extended integration for %s", host)

    # Early credential check — raises ConfigEntryAuthFailed immediately
    # so HA triggers reauth flow instead of setup_retry loop.
    api = MikrotikAPI(
        config_entry.data[CONF_HOST],
        config_entry.data[CONF_USERNAME],
        config_entry.data[CONF_PASSWORD],
        config_entry.data[CONF_PORT],
        config_entry.data[CONF_SSL],
        config_entry.data.get(CONF_VERIFY_SSL, DEFAULT_VERIFY_SSL),
    )
    connected = await hass.async_add_executor_job(api.connect)
    if not connected:
        if api.error == "wrong_login":
            raise ConfigEntryAuthFailed(f"Invalid credentials for {host}")
        raise ConfigEntryNotReady(f"Cannot connect to {host}")
    api.close()

    coordinator = MikrotikCoordinator(hass, config_entry)
    await coordinator.async_config_entry_first_refresh()
    # The Core device exists before any platform loads, so the other devices
    # can point at it by registry id.
    coordinator.register_core_device()
    coordinator_tracker = MikrotikTrackerCoordinator(hass, config_entry, coordinator)
    await coordinator_tracker.async_config_entry_first_refresh()
    config_entry.runtime_data = MikrotikData(
        data_coordinator=coordinator,
        tracker_coordinator=coordinator_tracker,
    )

    if coordinator.option_track_network_hosts:
        # The host trackers read the tables the data update fetched, and Home
        # Assistant only keeps the timer of a coordinator that something
        # listens to. With every entity of the data update disabled, the
        # trackers would go on with the tables of the start, without a word.
        config_entry.async_on_unload(coordinator.async_add_listener(_data_update_wanted))

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    config_entry.async_on_unload(config_entry.add_update_listener(async_reload_entry))
    config_entry.async_on_unload(async_start_watchdog(hass, config_entry, {"data": coordinator, "host tracking": coordinator_tracker}))

    return True


# ---------------------------
#   async_reload_entry
# ---------------------------
async def async_reload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:  # NOSONAR — HA contract requires async
    """Reload the config entry when its options changed.

    Scheduling the reload lets Home Assistant run it after the update listener
    returns. Awaiting the reload here instead would deadlock the very entry
    being reloaded, which Home Assistant warns about and stops allowing in
    2026.12.
    """
    hass.config_entries.async_schedule_reload(config_entry.entry_id)


# ---------------------------
#   async_unload_entry
# ---------------------------
async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Unload a config entry."""

    # Suppress disconnect error logs before platform unload cancels the coordinator
    if hasattr(config_entry, "runtime_data") and config_entry.runtime_data:
        coordinator = config_entry.runtime_data.data_coordinator
        if coordinator and coordinator.api:
            coordinator.api.connection_error_reported = True

    unload_ok = await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS)

    if hasattr(config_entry, "runtime_data") and config_entry.runtime_data:
        coordinator = config_entry.runtime_data.data_coordinator
        if coordinator and coordinator.api:
            await hass.async_add_executor_job(coordinator.api.close)
        # Only an entry that did unload stops saving. One that Home Assistant
        # keeps, because a platform would not unload, goes on reading the
        # router, and has to go on saving what it reads.
        if coordinator and unload_ok:
            await coordinator.async_write_rule_numbers()

    return unload_ok


# ---------------------------
#   async_remove_entry
# ---------------------------
async def async_remove_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Clean up router-side resources and repair issues when the integration is removed."""
    # The repair issues of this entry would otherwise stay listed until
    # Home Assistant restarts, pointing at a router that is no longer set up.
    for key in (*MikrotikCoordinator._LEGACY_ISSUE_IDS, MikrotikCoordinator.ENCODING_ISSUE_ID, MikrotikCoordinator.DUPLICATE_RULES_ISSUE_ID):
        ir.async_delete_issue(hass, DOMAIN, f"{key}_{config_entry.entry_id}")
    # So would the numbers kept for its identical rules. An entry that would
    # not unload is removed all the same, with its coordinator still reading
    # the router, so that one is told to save no more first.
    runtime = getattr(config_entry, "runtime_data", None)
    coordinator = getattr(runtime, "data_coordinator", None)
    if coordinator:
        await coordinator.async_write_rule_numbers()
    await MikrotikCoordinator.rule_numbers_store(hass, config_entry.entry_id).async_remove()

    api = MikrotikAPI(
        config_entry.data[CONF_HOST],
        config_entry.data[CONF_USERNAME],
        config_entry.data[CONF_PASSWORD],
        config_entry.data[CONF_PORT],
        config_entry.data[CONF_SSL],
        config_entry.data[CONF_VERIFY_SSL],
    )

    connected = await hass.async_add_executor_job(api.connect)
    if not connected:
        _LOGGER.warning(
            "Mikrotik %s: Could not connect during removal — skipping cleanup",
            config_entry.data.get(CONF_HOST),
        )
        return

    def _cleanup():
        try:
            existing = api.query("/ip/kid-control") or []
            if any(p.get("name") == "ha-monitoring" for p in existing):
                api.execute("/ip/kid-control", "remove", "name", "ha-monitoring")
                _LOGGER.info(
                    "Mikrotik %s: Removed ha-monitoring kid-control profile",
                    config_entry.data.get(CONF_HOST),
                )
        finally:
            api.disconnect()

    await hass.async_add_executor_job(_cleanup)


# ---------------------------
#   async_remove_config_entry_device
# ---------------------------
async def async_remove_config_entry_device(  # NOSONAR — HA contract requires async
    _hass: HomeAssistant,
    _config_entry: ConfigEntry,
    _device_entry: device_registry.DeviceEntry,
) -> bool:
    """Remove a config entry from a device."""
    return True


# ---------------------------
#   async_migrate_entry
# ---------------------------
async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry):  # NOSONAR — HA contract requires async
    _LOGGER.debug(
        "Migrating configuration from version %s.%s",
        config_entry.version,
        config_entry.minor_version,
    )

    if config_entry.version < 2:
        new_data = {**config_entry.data}
        new_data[CONF_VERIFY_SSL] = DEFAULT_VERIFY_SSL
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=2)

    if config_entry.version < 3:
        # IP address sensors were keyed on the unstable RouterOS list id and
        # duplicated on every PPPoE or DHCP reconnect (issue #20). Drop their
        # registry entries once so they re-register under the interface based
        # unique_id and the clean entity ids are reclaimed by live entities.
        registry = er.async_get(hass)
        for entity in er.async_entries_for_config_entry(registry, config_entry.entry_id):
            if entity.unique_id.startswith(f"{config_entry.entry_id}-ip_address-"):
                registry.async_remove(entity.entity_id)
        hass.config_entries.async_update_entry(config_entry, version=3)

    if config_entry.version < 4:
        # Container entities were keyed on the unstable RouterOS list id and
        # duplicated when a container was re-created (the standard upgrade
        # workflow). Same cleanup as the IP address migration above.
        registry = er.async_get(hass)
        prefixes = (
            f"{config_entry.entry_id}-container-",
            f"{config_entry.entry_id}-container_status-",
        )
        for entity in er.async_entries_for_config_entry(registry, config_entry.entry_id):
            if entity.unique_id.startswith(prefixes):
                registry.async_remove(entity.entity_id)
        hass.config_entries.async_update_entry(config_entry, version=4)

    if config_entry.version < 5:
        # Netwatch entities were keyed on the watched host alone, so several
        # probes for the same address collapsed into one entity. They are now
        # keyed on host, type and port, which changes every unique_id once.
        registry = er.async_get(hass)
        for entity in er.async_entries_for_config_entry(registry, config_entry.entry_id):
            if entity.unique_id.startswith(f"{config_entry.entry_id}-netwatch-"):
                registry.async_remove(entity.entity_id)
        hass.config_entries.async_update_entry(config_entry, version=5)

    _LOGGER.debug(
        "Migration to configuration version %s.%s successful",
        config_entry.version,
        config_entry.minor_version,
    )
    return True
