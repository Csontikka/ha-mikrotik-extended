"""Config flow to configure MikroTik Extended."""

import logging

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigFlow,
    OptionsFlow,
)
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
    UnitOfTime,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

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
    CONF_SENSOR_PORT_ERRORS,
    CONF_SENSOR_PORT_SWITCH,
    CONF_SENSOR_PORT_TRACKER,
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
    DEFAULT_DEVICE_NAME,
    DEFAULT_HOST,
    DEFAULT_PORT,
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
    DEFAULT_SENSOR_PORT_ERRORS,
    DEFAULT_SENSOR_PORT_SWITCH,
    DEFAULT_SENSOR_PORT_TRACKER,
    DEFAULT_SENSOR_PORT_TRAFFIC,
    DEFAULT_SENSOR_PPP,
    DEFAULT_SENSOR_RAW,
    DEFAULT_SENSOR_ROUTES,
    DEFAULT_SENSOR_ROUTING_RULES,
    DEFAULT_SENSOR_SCRIPTS,
    DEFAULT_SENSOR_SIMPLE_QUEUES,
    DEFAULT_SENSOR_WIREGUARD,
    DEFAULT_SSL,
    DEFAULT_TEXT_ENCODING,
    DEFAULT_TRACK_HOST_TIMEOUT,
    DEFAULT_TRACK_HOSTS,
    DEFAULT_TRACK_HOSTS_INTERVAL,
    DEFAULT_TRACK_HOSTS_LOCAL_PORTS,
    DEFAULT_USERNAME,
    DEFAULT_VERIFY_SSL,
    DOMAIN,
    MAX_TRACK_HOSTS_INTERVAL,
    MIN_TRACK_HOSTS_INTERVAL,
    TEXT_ENCODING_OPTIONS,
)
from .mikrotikapi import MikrotikAPI
from .mndp import MndpDevice, async_scan_mndp

_LOGGER = logging.getLogger(__name__)


def _ssl_mode_from_bools(ssl: bool, verify_ssl: bool) -> str:
    if ssl and verify_ssl:
        return "ssl_verify"
    if ssl:
        return "ssl"
    return "none"


# A box rather than the slider a plain min/max range is drawn as: picking an
# exact number of seconds on a 5 to 300 slider is guesswork.
# Only validators Home Assistant can serialise belong in here: the form is
# sent to the frontend as data, and a plain function in the chain makes the
# whole form fail to open.
_TRACKER_INTERVAL_FIELD = vol.All(
    NumberSelector(NumberSelectorConfig(min=MIN_TRACK_HOSTS_INTERVAL, max=MAX_TRACK_HOSTS_INTERVAL, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement=UnitOfTime.SECONDS)), vol.Coerce(int)
)

# Drawn masked by the frontend.
_PASSWORD_FIELD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

# The port switch option is deliberately not part of any preset. Turning it
# off is a safeguard, and picking a preset later, to enable something
# unrelated, must not quietly put the switch back on the uplink port.
_SENSOR_PRESETS = {
    "core": {
        CONF_SENSOR_INTERFACES: False,
        CONF_SENSOR_PORT_ERRORS: False,
        CONF_SENSOR_PORT_TRACKER: False,
        CONF_SENSOR_PORT_TRAFFIC: False,
        CONF_SENSOR_CLIENT_TRAFFIC: False,
        CONF_SENSOR_CLIENT_CAPTIVE: False,
        CONF_SENSOR_SIMPLE_QUEUES: False,
        CONF_SENSOR_NAT: False,
        CONF_SENSOR_LTE: False,
        CONF_SENSOR_MANGLE: False,
        CONF_SENSOR_ROUTING_RULES: False,
        CONF_SENSOR_FILTER: False,
        CONF_SENSOR_RAW: False,
        CONF_SENSOR_IPV6_FIREWALL: False,
        CONF_SENSOR_INTERFACE_LISTS: False,
        CONF_SENSOR_ROUTES: False,
        CONF_SENSOR_WIREGUARD: False,
        CONF_SENSOR_CONTAINERS: False,
        CONF_SENSOR_PPP: False,
        CONF_SENSOR_KIDCONTROL: False,
        CONF_SENSOR_SCRIPTS: False,
        CONF_SENSOR_ENVIRONMENT: False,
        CONF_SENSOR_NETWATCH_TRACKER: False,
        CONF_TRACK_HOSTS: False,
    },
    "minimal": {
        CONF_SENSOR_INTERFACES: True,
        CONF_SENSOR_PORT_ERRORS: False,
        CONF_SENSOR_PORT_TRACKER: True,
        CONF_SENSOR_PORT_TRAFFIC: False,
        CONF_SENSOR_CLIENT_TRAFFIC: False,
        CONF_SENSOR_CLIENT_CAPTIVE: False,
        CONF_SENSOR_SIMPLE_QUEUES: False,
        CONF_SENSOR_NAT: False,
        CONF_SENSOR_LTE: False,
        CONF_SENSOR_MANGLE: False,
        CONF_SENSOR_ROUTING_RULES: False,
        CONF_SENSOR_FILTER: False,
        CONF_SENSOR_RAW: False,
        CONF_SENSOR_IPV6_FIREWALL: False,
        CONF_SENSOR_INTERFACE_LISTS: False,
        CONF_SENSOR_ROUTES: False,
        CONF_SENSOR_WIREGUARD: False,
        CONF_SENSOR_CONTAINERS: False,
        CONF_SENSOR_PPP: False,
        CONF_SENSOR_KIDCONTROL: False,
        CONF_SENSOR_SCRIPTS: False,
        CONF_SENSOR_ENVIRONMENT: False,
        CONF_SENSOR_NETWATCH_TRACKER: False,
        CONF_TRACK_HOSTS: False,
    },
    "recommended": {
        CONF_SENSOR_INTERFACES: True,
        CONF_SENSOR_PORT_ERRORS: False,
        CONF_SENSOR_PORT_TRACKER: True,
        CONF_SENSOR_PORT_TRAFFIC: False,
        CONF_SENSOR_CLIENT_TRAFFIC: False,
        CONF_SENSOR_CLIENT_CAPTIVE: False,
        CONF_SENSOR_SIMPLE_QUEUES: False,
        CONF_SENSOR_NAT: True,
        CONF_SENSOR_LTE: False,
        CONF_SENSOR_MANGLE: True,
        CONF_SENSOR_ROUTING_RULES: False,
        CONF_SENSOR_FILTER: True,
        CONF_SENSOR_RAW: False,
        CONF_SENSOR_IPV6_FIREWALL: False,
        CONF_SENSOR_INTERFACE_LISTS: False,
        CONF_SENSOR_ROUTES: False,
        CONF_SENSOR_WIREGUARD: False,
        CONF_SENSOR_CONTAINERS: False,
        CONF_SENSOR_PPP: False,
        CONF_SENSOR_KIDCONTROL: False,
        CONF_SENSOR_SCRIPTS: True,
        CONF_SENSOR_ENVIRONMENT: False,
        CONF_SENSOR_NETWATCH_TRACKER: True,
        CONF_TRACK_HOSTS: False,
    },
    "full": {
        CONF_SENSOR_INTERFACES: True,
        CONF_SENSOR_PORT_ERRORS: True,
        CONF_SENSOR_PORT_TRACKER: True,
        CONF_SENSOR_PORT_TRAFFIC: True,
        CONF_SENSOR_CLIENT_TRAFFIC: True,
        CONF_SENSOR_CLIENT_CAPTIVE: True,
        CONF_SENSOR_SIMPLE_QUEUES: True,
        CONF_SENSOR_NAT: True,
        CONF_SENSOR_LTE: True,
        CONF_SENSOR_MANGLE: True,
        CONF_SENSOR_ROUTING_RULES: True,
        CONF_SENSOR_FILTER: True,
        CONF_SENSOR_RAW: True,
        CONF_SENSOR_IPV6_FIREWALL: True,
        CONF_SENSOR_INTERFACE_LISTS: True,
        CONF_SENSOR_ROUTES: True,
        CONF_SENSOR_WIREGUARD: True,
        CONF_SENSOR_CONTAINERS: True,
        CONF_SENSOR_PPP: True,
        CONF_SENSOR_KIDCONTROL: True,
        CONF_SENSOR_SCRIPTS: True,
        CONF_SENSOR_ENVIRONMENT: True,
        CONF_SENSOR_NETWATCH_TRACKER: True,
        CONF_TRACK_HOSTS: True,
    },
}


# ---------------------------
#   MikrotikControllerConfigFlow
# ---------------------------
class MikrotikControllerConfigFlow(ConfigFlow, domain=DOMAIN):
    """MikrotikControllerConfigFlow class"""

    VERSION = 5

    def __init__(self):
        """Initialize MikrotikControllerConfigFlow."""
        self._user_input = {}
        self._options = {}
        self._discovered: list[MndpDevice] = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get the options flow for this handler."""
        return MikrotikControllerOptionsFlowHandler(config_entry)

    def _update_entry_and_reload(self, entry, **changes) -> None:
        """Update the entry and make sure it is reloaded exactly once.

        A loaded entry has an update listener that schedules the reload, but
        it is only notified when something changed, and an entry whose setup
        failed has no listener at all. Those are the cases where the reload
        is scheduled here: an unchanged entry may be waiting to retry, and a
        failed one is the very thing the user is trying to bring back.
        """
        changed = self.hass.config_entries.async_update_entry(entry, **changes)
        if not (changed and entry.update_listeners):
            self.hass.config_entries.async_schedule_reload(entry.entry_id)

    async def _test_connection(self, api: MikrotikAPI) -> bool:
        """Try the account once, and hang up again whatever the answer was.

        The form only needs to know whether the router lets the account in.
        The entry opens its own connections when it loads, so the one made
        here is closed at once and not left to be cleaned up some time later.
        """
        try:
            return await self.hass.async_add_executor_job(api.connect)
        finally:
            await self.hass.async_add_executor_job(api.close)

    async def async_step_import(self, user_input=None):
        """Occurs when a previously entry setup fails and is re-initiated."""
        return await self.async_step_user(user_input)

    async def async_step_reauth(self, entry_data):
        """Handle re-authentication triggered by an auth failure."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Handle re-authentication confirmation form."""
        errors = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            api = MikrotikAPI(
                host=reauth_entry.data[CONF_HOST],
                username=user_input[CONF_USERNAME],
                password=user_input[CONF_PASSWORD],
                port=reauth_entry.data[CONF_PORT],
                use_ssl=reauth_entry.data.get(CONF_SSL, False),
                ssl_verify=reauth_entry.data.get(CONF_VERIFY_SSL, False),
            )
            if not await self._test_connection(api):
                errors[CONF_PASSWORD] = api.error
            else:
                self._update_entry_and_reload(
                    reauth_entry,
                    data={
                        **reauth_entry.data,
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME,
                        default=reauth_entry.data.get(CONF_USERNAME, ""),
                    ): str,
                    vol.Required(CONF_PASSWORD): _PASSWORD_FIELD,
                }
            ),
            description_placeholders={"host": reauth_entry.data[CONF_HOST]},
            errors=errors,
        )

    async def async_step_pick_device(self, user_input=None):
        """Handle device selection from MNDP scan results."""
        if user_input is not None:
            host = user_input["router"]
            prefill = {
                CONF_NAME: DEFAULT_DEVICE_NAME,
                CONF_HOST: DEFAULT_HOST,
                CONF_USERNAME: DEFAULT_USERNAME,
                CONF_PASSWORD: "",
                CONF_PORT: DEFAULT_PORT,
                CONF_SSL: DEFAULT_SSL,
                CONF_VERIFY_SSL: DEFAULT_VERIFY_SSL,
            }
            if host != "manual":
                prefill[CONF_HOST] = host
                for dev in self._discovered:
                    if dev.ip == host:
                        if dev.identity:
                            prefill[CONF_NAME] = f"Mikrotik {dev.identity}"
                        break
            return self._show_config_form(user_input=prefill)

        sorted_devices = sorted(
            self._discovered,
            key=lambda d: tuple(int(p) for p in d.ip.split(".") if p.isdigit()),
        )
        options = [SelectOptionDict(value=dev.ip, label=dev.label()) for dev in sorted_devices]
        options.append(SelectOptionDict(value="manual", label="Enter manually"))

        return self.async_show_form(
            step_id="pick_device",
            data_schema=vol.Schema(
                {
                    vol.Required("router", default=sorted_devices[0].ip): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    async def async_step_discovery(self, user_input=None):
        """Ask the user whether to scan for MikroTik routers."""
        if user_input is not None:
            if user_input.get("scan", True):
                try:
                    self._discovered = await async_scan_mndp(timeout=2.0)
                except Exception:
                    self._discovered = []
                if self._discovered:
                    return await self.async_step_pick_device()
                # Scan ran but found nothing
                return self._show_config_form(
                    user_input={
                        CONF_NAME: DEFAULT_DEVICE_NAME,
                        CONF_HOST: DEFAULT_HOST,
                        CONF_USERNAME: DEFAULT_USERNAME,
                        CONF_PASSWORD: "",
                        CONF_PORT: DEFAULT_PORT,
                        CONF_SSL: DEFAULT_SSL,
                        CONF_VERIFY_SSL: DEFAULT_VERIFY_SSL,
                    },
                    errors={"base": "no_devices_found"},
                )
            # User chose to skip scan
            return self._show_config_form(
                user_input={
                    CONF_NAME: DEFAULT_DEVICE_NAME,
                    CONF_HOST: DEFAULT_HOST,
                    CONF_USERNAME: DEFAULT_USERNAME,
                    CONF_PASSWORD: "",
                    CONF_PORT: DEFAULT_PORT,
                    CONF_SSL: DEFAULT_SSL,
                    CONF_VERIFY_SSL: DEFAULT_VERIFY_SSL,
                },
            )

        return self.async_show_form(
            step_id="discovery",
            data_schema=vol.Schema(
                {
                    vol.Required("scan", default=True): bool,
                }
            ),
        )

    async def async_step_user(self, user_input=None):
        """Handle a flow initialized by the user."""
        errors = {}
        if user_input is not None:
            # Convert ssl_mode selector to ssl + verify_ssl booleans
            ssl_mode = user_input.pop("ssl_mode", "none")
            user_input[CONF_SSL] = ssl_mode in ("ssl", "ssl_verify")
            user_input[CONF_VERIFY_SSL] = ssl_mode == "ssl_verify"

            # Test connection
            api = MikrotikAPI(
                host=user_input[CONF_HOST],
                username=user_input[CONF_USERNAME],
                password=user_input[CONF_PASSWORD],
                port=user_input[CONF_PORT],
                use_ssl=user_input[CONF_SSL],
                ssl_verify=user_input[CONF_VERIFY_SSL],
            )
            if not await self._test_connection(api):
                errors[CONF_HOST] = api.error

            # Save instance
            if not errors:
                await self.async_set_unique_id(user_input[CONF_HOST])
                self._abort_if_unique_id_configured()
                self._user_input = user_input
                return await self.async_step_basic_options()

            return self._show_config_form(user_input=user_input, errors=errors)

        return await self.async_step_discovery()

    # ---------------------------
    #   async_step_basic_options
    # ---------------------------
    async def async_step_basic_options(self, user_input=None):
        """Handle basic options step during initial setup."""
        if user_input is not None:
            self._options.update(user_input)
            return await self.async_step_sensor_mode()

        return self.async_show_form(
            step_id="basic_options",
            last_step=False,
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): vol.All(int, vol.Range(min=10)),
                    vol.Optional(CONF_TRACK_HOSTS_TIMEOUT, default=DEFAULT_TRACK_HOST_TIMEOUT): vol.All(int, vol.Range(min=1)),
                    vol.Optional(CONF_TRACK_HOSTS_INTERVAL, default=DEFAULT_TRACK_HOSTS_INTERVAL): _TRACKER_INTERVAL_FIELD,
                    vol.Optional(CONF_TRACK_HOSTS_LOCAL_PORTS, default=DEFAULT_TRACK_HOSTS_LOCAL_PORTS): bool,
                    vol.Optional(CONF_ZONE, default=STATE_HOME): str,
                }
            ),
        )

    # ---------------------------
    #   async_step_sensor_mode
    # ---------------------------
    async def async_step_sensor_mode(self, user_input=None):
        """Handle sensor mode selection step during initial setup."""
        if user_input is not None:
            mode = user_input.get("sensor_preset", "recommended")
            if mode == "custom":
                return await self.async_step_sensor_select()
            self._options.update(_SENSOR_PRESETS[mode])
            return self.async_create_entry(
                title=self._user_input[CONF_NAME],
                data=self._user_input,
                options=self._options,
            )

        return self.async_show_form(
            step_id="sensor_mode",
            last_step=False,
            data_schema=vol.Schema(
                {
                    vol.Optional("sensor_preset", default="recommended"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value="core", label="Core only - just the router itself, no interface or rule entities"),
                                SelectOptionDict(value="minimal", label="Minimal - port tracker only"),
                                SelectOptionDict(value="recommended", label="Recommended - port tracker, NAT, mangle, filter, scripts, netwatch"),
                                SelectOptionDict(value="full", label="Full - all sensors enabled (warning: can generate hundreds of entities on large networks)"),
                                SelectOptionDict(value="custom", label="Custom - manually select sensors"),
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    # ---------------------------
    #   async_step_sensor_select
    # ---------------------------
    async def async_step_sensor_select(self, user_input=None):
        """Handle sensor selection step during initial setup."""
        if user_input is not None:
            self._options.update(user_input)
            return self.async_create_entry(
                title=self._user_input[CONF_NAME],
                data=self._user_input,
                options=self._options,
            )

        return self.async_show_form(
            step_id="sensor_select",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_SENSOR_CLIENT_CAPTIVE, default=DEFAULT_SENSOR_CLIENT_CAPTIVE): bool,
                    vol.Optional(CONF_SENSOR_CLIENT_TRAFFIC, default=DEFAULT_SENSOR_CLIENT_TRAFFIC): bool,
                    vol.Optional(CONF_SENSOR_CONTAINERS, default=DEFAULT_SENSOR_CONTAINERS): bool,
                    vol.Optional(CONF_SENSOR_ENVIRONMENT, default=DEFAULT_SENSOR_ENVIRONMENT): bool,
                    vol.Optional(CONF_SENSOR_FILTER, default=DEFAULT_SENSOR_FILTER): bool,
                    vol.Optional(CONF_SENSOR_INTERFACE_LISTS, default=DEFAULT_SENSOR_INTERFACE_LISTS): bool,
                    vol.Optional(CONF_SENSOR_INTERFACES, default=DEFAULT_SENSOR_INTERFACES): bool,
                    vol.Optional(CONF_SENSOR_IPV6_FIREWALL, default=DEFAULT_SENSOR_IPV6_FIREWALL): bool,
                    vol.Optional(CONF_SENSOR_KIDCONTROL, default=DEFAULT_SENSOR_KIDCONTROL): bool,
                    vol.Optional(CONF_SENSOR_LTE, default=DEFAULT_SENSOR_LTE): bool,
                    vol.Optional(CONF_SENSOR_MANGLE, default=DEFAULT_SENSOR_MANGLE): bool,
                    vol.Optional(CONF_SENSOR_NAT, default=DEFAULT_SENSOR_NAT): bool,
                    vol.Optional(CONF_SENSOR_NETWATCH_TRACKER, default=DEFAULT_SENSOR_NETWATCH_TRACKER): bool,
                    vol.Optional(CONF_SENSOR_PORT_ERRORS, default=DEFAULT_SENSOR_PORT_ERRORS): bool,
                    vol.Optional(CONF_SENSOR_PORT_SWITCH, default=DEFAULT_SENSOR_PORT_SWITCH): bool,
                    vol.Optional(CONF_SENSOR_PORT_TRACKER, default=DEFAULT_SENSOR_PORT_TRACKER): bool,
                    vol.Optional(CONF_SENSOR_PORT_TRAFFIC, default=DEFAULT_SENSOR_PORT_TRAFFIC): bool,
                    vol.Optional(CONF_SENSOR_PPP, default=DEFAULT_SENSOR_PPP): bool,
                    vol.Optional(CONF_SENSOR_RAW, default=DEFAULT_SENSOR_RAW): bool,
                    vol.Optional(CONF_SENSOR_ROUTES, default=DEFAULT_SENSOR_ROUTES): bool,
                    vol.Optional(CONF_SENSOR_ROUTING_RULES, default=DEFAULT_SENSOR_ROUTING_RULES): bool,
                    vol.Optional(CONF_SENSOR_SCRIPTS, default=DEFAULT_SENSOR_SCRIPTS): bool,
                    vol.Optional(CONF_SENSOR_SIMPLE_QUEUES, default=DEFAULT_SENSOR_SIMPLE_QUEUES): bool,
                    vol.Optional(CONF_TRACK_HOSTS, default=DEFAULT_TRACK_HOSTS): bool,
                    vol.Optional(CONF_SENSOR_WIREGUARD, default=DEFAULT_SENSOR_WIREGUARD): bool,
                },
            ),
        )

    async def async_step_reconfigure(self, user_input=None):
        """Handle reconfiguration of an existing config entry."""
        errors = {}
        reconfigure_entry = self._get_reconfigure_entry()

        if user_input is not None:
            ssl_mode = user_input.pop("ssl_mode", "none")
            user_input[CONF_SSL] = ssl_mode in ("ssl", "ssl_verify")
            user_input[CONF_VERIFY_SSL] = ssl_mode == "ssl_verify"
            # The form shows no password; an empty field keeps the stored one.
            typed_password = user_input.get(CONF_PASSWORD) or ""
            if not typed_password:
                user_input[CONF_PASSWORD] = reconfigure_entry.data.get(CONF_PASSWORD, "")

            api = MikrotikAPI(
                host=user_input[CONF_HOST],
                username=user_input[CONF_USERNAME],
                password=user_input[CONF_PASSWORD],
                port=user_input[CONF_PORT],
                use_ssl=user_input[CONF_SSL],
                ssl_verify=user_input[CONF_VERIFY_SSL],
            )
            if not await self._test_connection(api):
                errors[CONF_HOST] = api.error

            if not errors:
                self._update_entry_and_reload(
                    reconfigure_entry,
                    title=user_input[CONF_NAME],
                    data={**reconfigure_entry.data, **user_input},
                )
                return self.async_abort(reason="reconfigure_successful")

            # After a failed attempt the field keeps what the user typed, so a
            # mistyped host does not silently fall back to the old password on
            # the retry; the stored password is still never put on the form.
            return self._show_config_form(user_input={**user_input, CONF_PASSWORD: typed_password}, errors=errors, step_id="reconfigure")

        return self._show_config_form(
            user_input={
                CONF_NAME: reconfigure_entry.title,
                CONF_HOST: reconfigure_entry.data.get(CONF_HOST, DEFAULT_HOST),
                CONF_USERNAME: reconfigure_entry.data.get(CONF_USERNAME, DEFAULT_USERNAME),
                CONF_PASSWORD: "",
                CONF_PORT: reconfigure_entry.data.get(CONF_PORT, DEFAULT_PORT),
                CONF_SSL: reconfigure_entry.data.get(CONF_SSL, DEFAULT_SSL),
                CONF_VERIFY_SSL: reconfigure_entry.data.get(CONF_VERIFY_SSL, DEFAULT_VERIFY_SSL),
            },
            step_id="reconfigure",
        )

    # ---------------------------
    #   _show_config_form
    # ---------------------------
    def _show_config_form(self, user_input, errors=None, step_id="user"):
        """Show the configuration form to edit data."""
        ssl_mode = _ssl_mode_from_bools(
            user_input.get(CONF_SSL, DEFAULT_SSL),
            user_input.get(CONF_VERIFY_SSL, DEFAULT_VERIFY_SSL),
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_NAME, default=user_input[CONF_NAME]): str,
                    vol.Required(CONF_HOST, default=user_input[CONF_HOST]): str,
                    vol.Required(CONF_USERNAME, default=user_input[CONF_USERNAME]): str,
                    # Reconfiguring shows an empty password field and keeps the
                    # stored password when it stays empty; the stored one is never
                    # put on a form.
                    (vol.Optional(CONF_PASSWORD, default=user_input[CONF_PASSWORD]) if step_id == "reconfigure" else vol.Required(CONF_PASSWORD, default=user_input[CONF_PASSWORD])): _PASSWORD_FIELD,
                    vol.Optional(CONF_PORT, default=user_input[CONF_PORT]): int,
                    vol.Optional("ssl_mode", default=ssl_mode): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value="none", label="No SSL - unencrypted connection (default, port 8728)"),
                                SelectOptionDict(value="ssl", label="SSL - encrypted, accepts self-signed certificates (port 8729)"),
                                SelectOptionDict(value="ssl_verify", label="SSL with verification - requires a valid CA-signed certificate"),
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
            errors=errors,
        )


# ---------------------------
#   MikrotikControllerOptionsFlowHandler
# ---------------------------
class MikrotikControllerOptionsFlowHandler(OptionsFlow):
    """Handle options."""

    def __init__(self, config_entry):
        """Initialize options flow."""
        self._config_entry = config_entry
        self.options = dict(config_entry.options)

    async def async_step_init(self, user_input=None):
        """Manage the options."""
        return await self.async_step_basic_options(user_input)

    async def async_step_basic_options(self, user_input=None):
        """Manage the basic options options."""
        if user_input is not None:
            self.options.update(user_input)
            return await self.async_step_sensor_mode()

        return self.async_show_form(
            step_id="basic_options",
            last_step=False,
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SCAN_INTERVAL,
                        default=self._config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                    ): vol.All(int, vol.Range(min=10)),
                    vol.Optional(
                        CONF_TRACK_HOSTS_TIMEOUT,
                        default=self._config_entry.options.get(CONF_TRACK_HOSTS_TIMEOUT, DEFAULT_TRACK_HOST_TIMEOUT),
                    ): int,
                    vol.Optional(
                        CONF_TRACK_HOSTS_INTERVAL,
                        default=self._config_entry.options.get(CONF_TRACK_HOSTS_INTERVAL, DEFAULT_TRACK_HOSTS_INTERVAL),
                    ): _TRACKER_INTERVAL_FIELD,
                    vol.Optional(
                        CONF_TRACK_HOSTS_LOCAL_PORTS,
                        default=self._config_entry.options.get(CONF_TRACK_HOSTS_LOCAL_PORTS, DEFAULT_TRACK_HOSTS_LOCAL_PORTS),
                    ): bool,
                    vol.Optional(
                        CONF_ZONE,
                        default=self._config_entry.options.get(CONF_ZONE, STATE_HOME),
                    ): str,
                    vol.Optional(
                        CONF_TEXT_ENCODING,
                        default=self._config_entry.options.get(CONF_TEXT_ENCODING, DEFAULT_TEXT_ENCODING),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[SelectOptionDict(value=e, label=e) for e in TEXT_ENCODING_OPTIONS],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    async def _async_finish_options(self):
        """Finish the flow, removing the monitoring profile when client traffic was turned off.

        The periodic coordinator sync never removes the ha-monitoring
        kid-control profile (another instance on the same router may own it),
        so the one-time cleanup happens here, tied to the actual option
        change on this entry.
        """
        old_enabled = self._config_entry.options.get(CONF_SENSOR_CLIENT_TRAFFIC, DEFAULT_SENSOR_CLIENT_TRAFFIC)
        new_enabled = self.options.get(CONF_SENSOR_CLIENT_TRAFFIC, DEFAULT_SENSOR_CLIENT_TRAFFIC)
        if old_enabled and not new_enabled:
            runtime = getattr(self._config_entry, "runtime_data", None)
            coordinator = getattr(runtime, "data_coordinator", None)
            if coordinator is not None:
                await self.hass.async_add_executor_job(coordinator.remove_kid_control_monitoring_profile)
        return self.async_create_entry(title="", data=self.options)

    async def async_step_sensor_mode(self, user_input=None):
        """Handle sensor mode/preset selection in options flow."""
        if user_input is not None:
            mode = user_input.get("sensor_preset", "custom")
            if mode == "custom":
                return await self.async_step_sensor_select()
            self.options.update(_SENSOR_PRESETS[mode])
            return await self._async_finish_options()

        return self.async_show_form(
            step_id="sensor_mode",
            last_step=False,
            data_schema=vol.Schema(
                {
                    vol.Optional("sensor_preset", default="custom"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value="core", label="Core only - just the router itself, no interface or rule entities"),
                                SelectOptionDict(value="minimal", label="Minimal - port tracker only"),
                                SelectOptionDict(value="recommended", label="Recommended - port tracker, NAT, mangle, filter, scripts, netwatch"),
                                SelectOptionDict(value="full", label="Full - all sensors enabled (warning: can generate hundreds of entities on large networks)"),
                                SelectOptionDict(value="custom", label="Custom - manually select sensors"),
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    async def async_step_sensor_select(self, user_input=None):
        """Manage the sensor select options."""
        if user_input is not None:
            self.options.update(user_input)
            return await self._async_finish_options()

        return self.async_show_form(
            step_id="sensor_select",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SENSOR_CLIENT_CAPTIVE,
                        default=self._config_entry.options.get(CONF_SENSOR_CLIENT_CAPTIVE, DEFAULT_SENSOR_CLIENT_CAPTIVE),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_CLIENT_TRAFFIC,
                        default=self._config_entry.options.get(CONF_SENSOR_CLIENT_TRAFFIC, DEFAULT_SENSOR_CLIENT_TRAFFIC),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_CONTAINERS,
                        default=self._config_entry.options.get(CONF_SENSOR_CONTAINERS, DEFAULT_SENSOR_CONTAINERS),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_ENVIRONMENT,
                        default=self._config_entry.options.get(CONF_SENSOR_ENVIRONMENT, DEFAULT_SENSOR_ENVIRONMENT),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_FILTER,
                        default=self._config_entry.options.get(CONF_SENSOR_FILTER, DEFAULT_SENSOR_FILTER),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_INTERFACE_LISTS,
                        default=self._config_entry.options.get(CONF_SENSOR_INTERFACE_LISTS, DEFAULT_SENSOR_INTERFACE_LISTS),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_INTERFACES,
                        default=self._config_entry.options.get(CONF_SENSOR_INTERFACES, DEFAULT_SENSOR_INTERFACES),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_IPV6_FIREWALL,
                        default=self._config_entry.options.get(CONF_SENSOR_IPV6_FIREWALL, DEFAULT_SENSOR_IPV6_FIREWALL),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_KIDCONTROL,
                        default=self._config_entry.options.get(CONF_SENSOR_KIDCONTROL, DEFAULT_SENSOR_KIDCONTROL),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_LTE,
                        default=self._config_entry.options.get(CONF_SENSOR_LTE, DEFAULT_SENSOR_LTE),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_MANGLE,
                        default=self._config_entry.options.get(CONF_SENSOR_MANGLE, DEFAULT_SENSOR_MANGLE),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_NAT,
                        default=self._config_entry.options.get(CONF_SENSOR_NAT, DEFAULT_SENSOR_NAT),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_NETWATCH_TRACKER,
                        default=self._config_entry.options.get(
                            CONF_SENSOR_NETWATCH_TRACKER,
                            DEFAULT_SENSOR_NETWATCH_TRACKER,
                        ),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_PORT_ERRORS,
                        default=self._config_entry.options.get(CONF_SENSOR_PORT_ERRORS, DEFAULT_SENSOR_PORT_ERRORS),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_PORT_SWITCH,
                        default=self._config_entry.options.get(CONF_SENSOR_PORT_SWITCH, DEFAULT_SENSOR_PORT_SWITCH),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_PORT_TRACKER,
                        default=self._config_entry.options.get(CONF_SENSOR_PORT_TRACKER, DEFAULT_SENSOR_PORT_TRACKER),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_PORT_TRAFFIC,
                        default=self._config_entry.options.get(CONF_SENSOR_PORT_TRAFFIC, DEFAULT_SENSOR_PORT_TRAFFIC),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_PPP,
                        default=self._config_entry.options.get(CONF_SENSOR_PPP, DEFAULT_SENSOR_PPP),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_RAW,
                        default=self._config_entry.options.get(CONF_SENSOR_RAW, DEFAULT_SENSOR_RAW),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_ROUTES,
                        default=self._config_entry.options.get(CONF_SENSOR_ROUTES, DEFAULT_SENSOR_ROUTES),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_ROUTING_RULES,
                        default=self._config_entry.options.get(CONF_SENSOR_ROUTING_RULES, DEFAULT_SENSOR_ROUTING_RULES),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_SCRIPTS,
                        default=self._config_entry.options.get(CONF_SENSOR_SCRIPTS, DEFAULT_SENSOR_SCRIPTS),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_SIMPLE_QUEUES,
                        default=self._config_entry.options.get(CONF_SENSOR_SIMPLE_QUEUES, DEFAULT_SENSOR_SIMPLE_QUEUES),
                    ): bool,
                    vol.Optional(
                        CONF_TRACK_HOSTS,
                        default=self._config_entry.options.get(CONF_TRACK_HOSTS, DEFAULT_TRACK_HOSTS),
                    ): bool,
                    vol.Optional(
                        CONF_SENSOR_WIREGUARD,
                        default=self._config_entry.options.get(CONF_SENSOR_WIREGUARD, DEFAULT_SENSOR_WIREGUARD),
                    ): bool,
                },
            ),
        )
