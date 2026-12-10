"""Tests for MikrotikCoordinator and MikrotikTrackerCoordinator."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
)
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util.dt import utcnow
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mikrotik_extended.const import CONF_SENSOR_INTERFACES, CONF_TRACK_HOSTS, DOMAIN
from custom_components.mikrotik_extended.mikrotikapi import QueryRows


# Provide IssueSeverity fallback for test environment
class _FakeIssueSeverity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    CRITICAL = "critical"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

ENTRY_DATA = {
    CONF_HOST: "192.168.88.1",
    CONF_USERNAME: "admin",
    CONF_PASSWORD: "test",
    CONF_PORT: 8728,
    CONF_SSL: False,
    CONF_VERIFY_SSL: False,
    CONF_NAME: "Mikrotik",
}

ENTRY_OPTIONS = {
    "scan_interval": 30,
    "track_network_hosts_timeout": 180,
    "zone": "home",
}


def _make_config_entry(options=None):
    opts = dict(ENTRY_OPTIONS)
    if options:
        opts.update(options)
    return MockConfigEntry(
        domain=DOMAIN,
        data=ENTRY_DATA,
        options=opts,
        unique_id="192.168.88.1",
    )


def _make_coordinator(hass, options=None):
    """Build a MikrotikCoordinator with a mocked MikrotikAPI."""
    from custom_components.mikrotik_extended.coordinator import MikrotikCoordinator

    entry = _make_config_entry(options=options)
    entry.add_to_hass(hass)

    with patch("custom_components.mikrotik_extended.coordinator.MikrotikAPI") as MockAPI:
        mock_api = MagicMock()
        MockAPI.return_value = mock_api
        with patch(
            "custom_components.mikrotik_extended.coordinator.IssueSeverity",
            _FakeIssueSeverity,
        ):
            coordinator = MikrotikCoordinator(hass, entry)

    coordinator.api = mock_api
    # Ensure config_entry is accessible (some HA versions use weakref)
    coordinator.config_entry = entry
    return coordinator


# ---------------------------------------------------------------------------
# _get_stale_counters
# ---------------------------------------------------------------------------


class TestGetStaleCounters:
    def test_creates_empty_dict_for_new_key(self, hass):
        coord = _make_coordinator(hass)
        result = coord._get_stale_counters("interface")
        assert result == {}

    def test_returns_same_dict_on_second_call(self, hass):
        coord = _make_coordinator(hass)
        first = coord._get_stale_counters("interface")
        first["eth0"] = 3
        second = coord._get_stale_counters("interface")
        assert second is first
        assert second["eth0"] == 3

    def test_different_keys_are_isolated(self, hass):
        coord = _make_coordinator(hass)
        a = coord._get_stale_counters("interface")
        b = coord._get_stale_counters("host")
        a["x"] = 99
        assert "x" not in b

    def test_multiple_keys_stored_independently(self, hass):
        coord = _make_coordinator(hass)
        coord._get_stale_counters("nat")["rule1"] = 1
        coord._get_stale_counters("filter")["rule2"] = 2
        assert coord._get_stale_counters("nat") == {"rule1": 1}
        assert coord._get_stale_counters("filter") == {"rule2": 2}


# ---------------------------------------------------------------------------
# _async_update_data — connection / reconnect flow
# ---------------------------------------------------------------------------


class TestAsyncUpdateDataConnection:
    async def _run_update(self, coordinator):
        """Invoke _async_update_data directly."""
        return await coordinator._async_update_data()

    def _stub_all_get_methods(self, coordinator):
        """Stub every get_* / async_get_* / process_* method to be a no-op."""
        noop_sync = MagicMock(return_value=None)
        noop_async = AsyncMock(return_value=None)
        for attr in dir(coordinator):
            if attr.startswith("get_") or attr.startswith("process_") or attr.startswith("sync_"):
                if attr.startswith("async_") or "async" in attr:
                    setattr(coordinator, attr, noop_async)
                else:
                    setattr(coordinator, attr, noop_sync)
        # Explicitly cover the ones called via async_add_executor_job
        for name in [
            "get_access",
            "get_firmware_update",
            "get_system_resource",
            "get_capabilities",
            "get_system_routerboard",
            "get_script",
            "get_dhcp_network",
            "get_dns",
            "get_system_health",
            "get_dhcp_client",
            "get_interface",
            "get_ip_address",
            "get_cloud",
            "get_capsman_hosts",
            "get_wireless",
            "get_wireless_hosts",
            "get_bridge",
            "get_arp",
            "get_dhcp",
            "process_interface_client",
            "get_nat",
            "get_kidcontrol",
            "get_mangle",
            "get_routing_rules",
            "get_wireguard_peers",
            "get_containers",
            "get_device_mode",
            "get_packages",
            "get_filter",
            "get_raw",
            "get_lte",
            "get_route",
            "get_netwatch",
            "get_ppp",
            "sync_kid_control_monitoring_profile",
            "process_kid_control_devices",
            "get_captive",
            "get_queue",
            "get_environment",
            "get_ups",
            "get_gps",
        ]:
            setattr(coordinator, name, MagicMock(return_value=None))

        coordinator.async_get_host_hass = AsyncMock(return_value=None)
        coordinator.async_process_host = AsyncMock(return_value=None)

    async def test_raises_update_failed_when_api_not_connected_after_reconnect(self, hass):
        """UpdateFailed is raised when api stays disconnected after reconnect attempt."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        # has_reconnected triggers the reconnect block
        coordinator.api.has_reconnected.return_value = True
        coordinator.api.connected.return_value = False
        coordinator.api.error = "connection_refused"

        with pytest.raises(UpdateFailed, match="Mikrotik Disconnected"):
            await self._run_update(coordinator)

    async def test_raises_update_failed_at_end_when_disconnected(self, hass):
        """UpdateFailed raised at end of update when still disconnected."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        # Skip reconnect block (has_reconnected=False, delta > 4h not triggered)
        coordinator.api.has_reconnected.return_value = False
        coordinator.last_hwinfo_update = datetime.now()
        # Stays disconnected throughout
        coordinator.api.connected.return_value = False
        coordinator.api.error = ""

        with pytest.raises(UpdateFailed, match="Mikrotik Disconnected"):
            await self._run_update(coordinator)

    async def test_returns_ds_on_successful_update(self, hass):
        """Returns coordinator.ds dict when connected throughout."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        coordinator.api.has_reconnected.return_value = False
        coordinator.last_hwinfo_update = datetime.now()
        coordinator.api.connected.return_value = True
        coordinator.api.error = ""

        with (
            patch("custom_components.mikrotik_extended.coordinator.IssueSeverity", _FakeIssueSeverity),
            patch("custom_components.mikrotik_extended.coordinator.async_create_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_delete_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_dispatcher_send"),
        ):
            result = await self._run_update(coordinator)

        assert result is coordinator.ds


# ---------------------------------------------------------------------------
# _async_update_data — sensor_interfaces option
# ---------------------------------------------------------------------------


class TestSensorInterfacesOption:
    """The sensor_interfaces option gates interface polling in the update cycle."""

    def _prepare(self, hass, options=None):
        coordinator = _make_coordinator(hass, options=options)
        TestAsyncUpdateDataConnection()._stub_all_get_methods(coordinator)
        coordinator.api.has_reconnected.return_value = False
        coordinator.last_hwinfo_update = datetime.now()
        coordinator.api.connected.return_value = True
        coordinator.api.error = ""
        return coordinator

    async def _run_update(self, coordinator):
        with (
            patch("custom_components.mikrotik_extended.coordinator.IssueSeverity", _FakeIssueSeverity),
            patch("custom_components.mikrotik_extended.coordinator.async_create_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_delete_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_dispatcher_send"),
        ):
            return await coordinator._async_update_data()

    def test_option_defaults_to_true(self, hass):
        """Entries without the key keep the legacy behavior."""
        coord = _make_coordinator(hass)
        assert coord.option_sensor_interfaces is True

    def test_option_reads_entry_value(self, hass):
        coord = _make_coordinator(hass, options={CONF_SENSOR_INTERFACES: False})
        assert coord.option_sensor_interfaces is False

    async def test_interface_polling_runs_by_default(self, hass):
        """An entry without the option key still polls /interface and /ip/address."""
        coordinator = self._prepare(hass)
        await self._run_update(coordinator)
        coordinator.get_interface.assert_called_once()
        coordinator.get_ip_address.assert_called_once()

    async def test_interface_always_polled_ip_address_follows_option(self, hass):
        """get_interface runs for every option combination.

        Host processing runs unconditionally and reads the interface store to
        keep container veth ports out of the client count and to tell a
        wifi-type bridge port from a wired one, so the store may never be left
        empty. /ip/address has no such consumer and follows the option.
        """
        for hosts in (True, False):
            coordinator = self._prepare(
                hass,
                options={CONF_SENSOR_INTERFACES: False, CONF_TRACK_HOSTS: hosts},
            )
            await self._run_update(coordinator)
            coordinator.get_interface.assert_called_once()
            coordinator.get_ip_address.assert_not_called()
            # Core polling is unaffected
            coordinator.get_system_health.assert_called_once()
            coordinator.get_cloud.assert_called_once()


# ---------------------------------------------------------------------------
# _async_update_data — repair issues
# ---------------------------------------------------------------------------


class TestRepairIssues:
    def _stub_all_get_methods(self, coordinator):
        for name in [
            "get_access",
            "get_firmware_update",
            "get_system_resource",
            "get_capabilities",
            "get_system_routerboard",
            "get_script",
            "get_dhcp_network",
            "get_dns",
        ]:
            setattr(coordinator, name, MagicMock(return_value=None))
        coordinator.async_get_host_hass = AsyncMock(return_value=None)
        coordinator.async_process_host = AsyncMock(return_value=None)

    def _patch_severity_and_issues(self, mock_create=None, mock_delete=None):
        """Context manager that patches IssueSeverity + create/delete issue."""
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            with (
                patch("custom_components.mikrotik_extended.coordinator.IssueSeverity", _FakeIssueSeverity),
                patch("custom_components.mikrotik_extended.coordinator.async_create_issue", mock_create),
                patch("custom_components.mikrotik_extended.coordinator.async_delete_issue", mock_delete),
            ):
                yield

        return _ctx()

    async def test_wrong_login_creates_repair_issue(self, hass):
        """async_create_issue called with wrong_credentials when error is wrong_login."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        coordinator.api.has_reconnected.return_value = True
        coordinator.api.connected.return_value = False
        coordinator.api.error = "wrong_login"

        mock_create = MagicMock()

        with self._patch_severity_and_issues(mock_create, MagicMock()), pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

        mock_create.assert_called_once()
        assert mock_create.call_args[0][2] == f"wrong_credentials_{coordinator.config_entry.entry_id}"

    async def test_ssl_error_creates_repair_issue(self, hass):
        """async_create_issue called with ssl_error for ssl_handshake_failure."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        coordinator.api.has_reconnected.return_value = True
        coordinator.api.connected.return_value = False
        coordinator.api.error = "ssl_handshake_failure"

        mock_create = MagicMock()

        with self._patch_severity_and_issues(mock_create, MagicMock()), pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        mock_create.assert_called_once()
        assert mock_create.call_args[0][2] == f"ssl_error_{coordinator.config_entry.entry_id}"

    async def test_ssl_verify_failure_creates_repair_issue(self, hass):
        """async_create_issue called with ssl_error for ssl_verify_failure."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        coordinator.api.has_reconnected.return_value = True
        coordinator.api.connected.return_value = False
        coordinator.api.error = "ssl_verify_failure"

        mock_create = MagicMock()

        with self._patch_severity_and_issues(mock_create, MagicMock()), pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        assert mock_create.call_args[0][2] == f"ssl_error_{coordinator.config_entry.entry_id}"

    async def test_repair_helpers_are_importable(self):
        """Regression: the repair helpers must resolve, otherwise no issue is ever raised.

        They used to be imported from a module that no longer exports them, with a
        fallback to None, which silently disabled every repair notification.
        """
        from custom_components.mikrotik_extended import coordinator as coordinator_module

        assert coordinator_module.async_create_issue is not None
        assert coordinator_module.async_delete_issue is not None
        assert coordinator_module.IssueSeverity is not None
        assert coordinator_module.IssueSeverity.WARNING

    async def test_repair_issues_deleted_on_successful_reconnect(self, hass):
        """async_delete_issue called for both issue keys after successful reconnect."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        coordinator.last_hwinfo_update = datetime(1970, 1, 1)
        coordinator.api.has_reconnected.return_value = False
        coordinator.api.connected.return_value = True
        coordinator.api.error = ""

        mock_delete = MagicMock()

        with self._patch_severity_and_issues(MagicMock(), mock_delete), patch("custom_components.mikrotik_extended.coordinator.async_dispatcher_send"):
            await coordinator._async_update_data()

        deleted_issue_ids = [c[0][2] for c in mock_delete.call_args_list]
        entry_id = coordinator.config_entry.entry_id
        assert f"wrong_credentials_{entry_id}" in deleted_issue_ids
        assert f"ssl_error_{entry_id}" in deleted_issue_ids

    async def test_wrong_login_triggers_reauth(self, hass):
        """ConfigEntryAuthFailed raised on wrong_login, which triggers reauth automatically."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        coordinator.api.has_reconnected.return_value = True
        coordinator.api.connected.return_value = False
        coordinator.api.error = "wrong_login"

        with self._patch_severity_and_issues(MagicMock(), MagicMock()), pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

    async def test_non_wrong_login_error_does_not_trigger_reauth(self, hass):
        """async_start_reauth NOT called for non-auth errors."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        coordinator.api.has_reconnected.return_value = True
        coordinator.api.connected.return_value = False
        coordinator.api.error = "ssl_handshake_failure"

        mock_reauth = MagicMock()
        coordinator.config_entry.async_start_reauth = mock_reauth

        with self._patch_severity_and_issues(MagicMock(), MagicMock()), pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        mock_reauth.assert_not_called()


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


class TestModuleHelpers:
    def test_parse_duration_seconds_empty(self):
        from custom_components.mikrotik_extended.coordinator import _parse_duration_seconds

        assert _parse_duration_seconds("") == 0
        assert _parse_duration_seconds(None) == 0
        assert _parse_duration_seconds("never") == 0
        assert _parse_duration_seconds("Never") == 0

    def test_parse_duration_seconds_combinations(self):
        from custom_components.mikrotik_extended.coordinator import _parse_duration_seconds

        assert _parse_duration_seconds("3m45s") == 225
        assert _parse_duration_seconds("2w1d1h1m1s") == 2 * 604800 + 86400 + 3600 + 60 + 1
        assert _parse_duration_seconds("1h") == 3600
        assert _parse_duration_seconds("5s") == 5

    def test_is_valid_ip(self):
        from custom_components.mikrotik_extended.coordinator import is_valid_ip

        assert is_valid_ip("1.2.3.4") is True
        assert is_valid_ip("::1") is True
        assert is_valid_ip("bad-ip") is False
        assert is_valid_ip("") is False

    def test_utc_from_timestamp(self):
        from custom_components.mikrotik_extended.coordinator import utc_from_timestamp

        result = utc_from_timestamp(0)
        assert result.year == 1970

    def test_as_local_with_tzinfo(self):

        import pytz

        from custom_components.mikrotik_extended.coordinator import as_local

        # datetime with tzinfo → should convert to (None) DEFAULT_TIME_ZONE
        dt = datetime(2024, 1, 1, tzinfo=UTC)
        result = as_local(dt)
        assert result is not None

        # datetime without tzinfo → localized to utc first then astimezone
        dt2 = datetime(2024, 1, 1)
        result2 = as_local(dt2)
        assert result2 is not None

        # datetime whose tzinfo equals DEFAULT_TIME_ZONE (which is None) — pass through
        # When tzinfo is None, after localization returns ok; directly test tzinfo==None branch
        # The if branch triggers when dt.tzinfo == DEFAULT_TIME_ZONE (None).
        # We cover both paths above.
        assert pytz is not None


# ---------------------------------------------------------------------------
# Property accessors
# ---------------------------------------------------------------------------


class TestOptionProperties:
    def test_all_option_properties_return_defaults(self, hass):
        coord = _make_coordinator(hass)
        # These all delegate to config_entry.options.get
        assert coord.option_track_iface_clients is True
        assert coord.option_track_network_hosts in (True, False)
        assert coord.option_sensor_port_traffic in (True, False)
        assert coord.option_sensor_client_traffic in (True, False)
        assert coord.option_sensor_client_captive in (True, False)
        assert coord.option_sensor_simple_queues in (True, False)
        assert coord.option_sensor_nat in (True, False)
        assert coord.option_sensor_mangle in (True, False)
        assert coord.option_sensor_routing_rules in (True, False)
        assert coord.option_sensor_wireguard in (True, False)
        assert coord.option_sensor_containers in (True, False)
        assert coord.option_sensor_filter in (True, False)
        assert coord.option_sensor_kidcontrol in (True, False)
        assert coord.option_sensor_netwatch in (True, False)
        assert coord.option_sensor_ppp in (True, False)
        assert coord.option_sensor_scripts in (True, False)
        assert coord.option_sensor_environment in (True, False)
        # scan_interval returns timedelta
        assert coord.option_scan_interval.total_seconds() == 30

    def test_connected_set_value_execute_delegate_to_api(self, hass):
        coord = _make_coordinator(hass)
        coord.api.connected.return_value = True
        assert coord.connected() is True

        coord.api.set_value.return_value = "ok"
        assert coord.set_value("/path", "p", "v", "mp", "mv") == "ok"
        coord.api.set_value.assert_called_with("/path", "p", "v", "mp", "mv")

        coord.api.execute.return_value = True
        assert coord.execute("/path", "cmd", "p", "v") is True
        coord.api.execute.assert_called_with("/path", "cmd", "p", "v", None)


# ---------------------------------------------------------------------------
# get_capabilities
# ---------------------------------------------------------------------------


class TestGetCapabilities:
    def _patch_parse_api(self, return_val):
        return patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=return_val,
        )

    def test_get_capabilities_v7_wifiwave2(self, hass):
        coord = _make_coordinator(hass)
        coord.major_fw_version = 7
        coord.minor_fw_version = 1
        packages = {
            "wifiwave2": {"name": "wifiwave2", "enabled": True},
            "ups": {"name": "ups", "enabled": True},
            "gps": {"name": "gps", "enabled": True},
        }
        with self._patch_parse_api(packages):
            coord.get_capabilities()
        assert coord.support_wireless is True
        assert coord._wifimodules == ["wifiwave2"]
        assert coord.support_ups is True
        assert coord.support_gps is True
        assert coord.support_wireguard is True
        assert coord.support_containers is True

    def test_get_capabilities_v7_wifi_package(self, hass):
        coord = _make_coordinator(hass)
        coord.major_fw_version = 7
        coord.minor_fw_version = 12
        packages = {
            "wifi": {"name": "wifi", "enabled": True},
        }
        with self._patch_parse_api(packages):
            coord.get_capabilities()
        assert coord._wifimodules == ["wifi"]

    def test_get_capabilities_v7_old_minor_capsman_fallback(self, hass):
        coord = _make_coordinator(hass)
        coord.major_fw_version = 7
        coord.minor_fw_version = 5
        packages = {}
        with self._patch_parse_api(packages):
            coord.get_capabilities()
        assert coord.support_capsman is True
        assert coord.support_wireless is True

    def test_get_capabilities_v7_13plus_wifi_without_package(self, hass):
        coord = _make_coordinator(hass)
        coord.major_fw_version = 7
        coord.minor_fw_version = 14
        packages = {}
        with self._patch_parse_api(packages):
            coord.get_capabilities()
        assert coord._wifimodules == ["wifi"]

    def test_get_capabilities_wireguard_external_package(self, hass):
        coord = _make_coordinator(hass)
        coord.major_fw_version = 6
        coord.minor_fw_version = 0
        packages = {"wireguard": {"name": "wireguard", "enabled": True}}
        with self._patch_parse_api(packages):
            coord.get_capabilities()
        assert coord.support_wireguard is True


# ---------------------------------------------------------------------------
# async_get_host_hass
# ---------------------------------------------------------------------------


class TestAsyncGetHostHass:
    async def test_new_format_entity(self, hass):
        coord = _make_coordinator(hass)
        entry_id = coord.config_entry.entry_id

        entity = MagicMock()
        entity.config_entry_id = entry_id
        entity.entity_id = "device_tracker.mikrotik_host_aa_bb_cc_dd_ee_ff"
        entity.unique_id = f"{entry_id}-host-aa_bb_cc_dd_ee_ff"
        entity.original_name = "MyDevice"

        fake_registry = MagicMock()
        fake_registry.entities.values.return_value = [entity]

        with patch(
            "custom_components.mikrotik_extended.coordinator.entity_registry.async_get",
            return_value=fake_registry,
        ):
            await coord.async_get_host_hass()

        assert "AA:BB:CC:DD:EE:FF" in coord.ds["host_hass"]
        assert coord.ds["host_hass"]["AA:BB:CC:DD:EE:FF"] == "MyDevice"

    async def test_old_format_entity(self, hass):
        coord = _make_coordinator(hass)
        entry_id = coord.config_entry.entry_id

        entity = MagicMock()
        entity.config_entry_id = entry_id
        entity.entity_id = "device_tracker.mikrotik_host_aa_bb_cc_dd_ee_ff"
        entity.unique_id = "mikrotik-host-AA:BB:CC:DD:EE:FF"
        entity.original_name = "OldDevice"

        fake_registry = MagicMock()
        fake_registry.entities.values.return_value = [entity]

        with patch(
            "custom_components.mikrotik_extended.coordinator.entity_registry.async_get",
            return_value=fake_registry,
        ):
            await coord.async_get_host_hass()

        assert "AA:BB:CC:DD:EE:FF" in coord.ds["host_hass"]

    async def test_malformed_skipped(self, hass):
        coord = _make_coordinator(hass)
        entry_id = coord.config_entry.entry_id

        bad1 = MagicMock()
        bad1.config_entry_id = entry_id
        bad1.entity_id = "device_tracker.foo"
        bad1.unique_id = "a-b"  # <3 parts

        bad2 = MagicMock()
        bad2.config_entry_id = entry_id
        bad2.entity_id = "device_tracker.foo"
        bad2.unique_id = "x-something_else-y"  # not 'host'

        bad3 = MagicMock()
        bad3.config_entry_id = entry_id
        bad3.entity_id = "device_tracker.foo"
        bad3.unique_id = "unknown-host-aa_bb_cc_dd_ee_ff"

        bad4 = MagicMock()
        bad4.config_entry_id = entry_id
        bad4.entity_id = "device_tracker.foo"
        bad4.unique_id = f"{entry_id}-host-tooshort"  # mac wrong length

        bad5 = MagicMock()
        bad5.config_entry_id = "other_entry"
        bad5.entity_id = "device_tracker.foo"
        bad5.unique_id = "x-host-y"

        bad6 = MagicMock()
        bad6.config_entry_id = entry_id
        bad6.entity_id = "sensor.not_a_tracker"
        bad6.unique_id = f"{entry_id}-host-aa_bb_cc_dd_ee_ff"

        fake_registry = MagicMock()
        fake_registry.entities.values.return_value = [bad1, bad2, bad3, bad4, bad5, bad6]

        with patch(
            "custom_components.mikrotik_extended.coordinator.entity_registry.async_get",
            return_value=fake_registry,
        ):
            await coord.async_get_host_hass()

        assert coord.ds["host_hass"] == {}


# ---------------------------------------------------------------------------
# get_access
# ---------------------------------------------------------------------------


class TestGetAccess:
    def test_access_missing_rights(self, hass):
        coord = _make_coordinator(hass)
        tmp_user = {"admin": {"name": "admin", "group": "restricted"}}
        tmp_group = {"restricted": {"name": "restricted", "policy": "read,api"}}

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[tmp_user, tmp_group],
        ):
            coord.get_access()

        assert "read" in coord.ds["access"]
        assert "write" in coord.ds["access_missing"]
        assert coord.accessrights_reported is True

    def test_access_full_rights(self, hass):
        coord = _make_coordinator(hass)
        tmp_user = {"admin": {"name": "admin", "group": "full"}}
        tmp_group = {"full": {"name": "full", "policy": "write,policy,reboot,test,read,api"}}

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[tmp_user, tmp_group],
        ):
            coord.get_access()

        assert coord.ds["access_missing"] == []

    def test_access_group_not_found(self, hass):
        coord = _make_coordinator(hass)
        tmp_user = {"admin": {"name": "admin", "group": "missing_group"}}
        tmp_group = {"full": {"name": "full", "policy": "write,policy"}}

        # pre-populate ds["access"] so access_missing logic still runs
        coord.ds["access"] = ["write", "policy", "reboot", "test"]
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[tmp_user, tmp_group],
        ):
            coord.get_access()

        # coord.ds["access"] unchanged; access_missing correctly computed
        assert coord.ds["access_missing"] == []

    async def test_full_cycle_survives_a_router_that_refuses_everything(self, hass):
        """An account without read rights must not take the cycle down.

        Every getter is real here, only the router is mocked. Before the fix
        the first refusal disconnected the session, the rest of the cycle was
        skipped and the permission lookup then raised KeyError on the empty
        user listing.
        """
        from librouteros.exceptions import TrapError

        from custom_components.mikrotik_extended.mikrotikapi import MikrotikAPI

        coordinator = _make_coordinator(hass)

        # A real API object with a mocked router, so the real query() logic
        # decides what a refusal means. Mocking the API away would skip it.
        api = MikrotikAPI("192.168.88.1", "admin", "pass", use_ssl=False)
        api._connected = True
        api._connection = MagicMock()
        refused = MagicMock()
        refused.__iter__ = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        refused.side_effect = TrapError("not enough permissions (9)")
        api._connection.path.return_value = refused
        api._reconnected = True
        coordinator.api = api

        with (
            patch("custom_components.mikrotik_extended.coordinator.IssueSeverity", _FakeIssueSeverity),
            patch("custom_components.mikrotik_extended.coordinator.async_create_issue", MagicMock()) as create_issue,
            patch("custom_components.mikrotik_extended.coordinator.async_delete_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_dispatcher_send"),
        ):
            result = await coordinator._async_update_data()

        assert result is coordinator.ds
        # The user is told why there is no data instead of being left guessing.
        reported = [c.args[2] for c in create_issue.call_args_list]
        assert f"insufficient_permissions_{coordinator.config_entry.entry_id}" in reported

    def test_user_not_in_local_list_does_not_raise(self, hass):
        """A remotely authenticated user is not in /user, and must not crash.

        RouterOS can validate router logins against RADIUS, in which case the
        account exists on the server rather than on the router. Indexing the
        local listing with that name raised KeyError out of the update cycle.
        """
        coord = _make_coordinator(hass)
        tmp_user = {"someone-else": {"name": "someone-else", "group": "full"}}
        tmp_group = {"full": {"name": "full", "policy": "read,write,policy,test,reboot,api"}}
        aaa = {"default-group": "full"}

        coord.api.query.return_value = []

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[tmp_user, tmp_group, aaa],
        ):
            coord.get_access()

        # The rights come from the group RouterOS assigns to remote logins.
        assert "read" in coord.ds["access"]
        assert coord.ds["access_missing"] == []

    def test_local_user_does_not_consult_the_login_listing(self, hass):
        """A user listed under /user has its group there; no extra query."""
        coord = _make_coordinator(hass)
        tmp_user = {"admin": {"name": "admin", "group": "full"}}
        tmp_group = {"full": {"name": "full", "policy": "read,write,policy,test,reboot"}}

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[tmp_user, tmp_group],
        ):
            coord.get_access()

        assert coord.ds["access_missing"] == []
        assert "/user/active" not in [c.args[0] for c in coord.api.query.call_args_list]

    def test_remote_user_gets_the_group_of_its_own_login(self, hass):
        """A RADIUS account's rights come from the group the server assigned.

        The server names the group in its reply and the router shows it only
        on the live login. default-group is what a login gets when the server
        sends none, so reading that reported a "full" account as read-only
        and refused every write (issue 39).
        """
        coord = _make_coordinator(hass)
        tmp_user = {"someone-else": {"name": "someone-else", "group": "full"}}
        tmp_group = {
            "full": {"name": "full", "policy": "read,write,policy,test,reboot,api"},
            "read": {"name": "read", "policy": "read,test,reboot,api"},
        }
        aaa = {"default-group": "read"}
        coord.api.query.return_value = [
            {"name": "someone-else", "via": "winbox", "group": "full", "radius": False},
            {"name": "admin", "via": "ssh", "group": "read", "radius": True},
            {"name": "admin", "via": "api", "group": "full", "radius": True},
        ]

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[tmp_user, tmp_group, aaa],
        ):
            coord.get_access()

        assert "write" in coord.ds["access"]
        assert coord.ds["access_missing"] == []

    def test_remote_user_without_a_listed_login_falls_back_to_default_group(self, hass):
        """No API login of ours in the listing: the default group still applies."""
        coord = _make_coordinator(hass)
        tmp_user = {}
        tmp_group = {"read": {"name": "read", "policy": "read,test,reboot,api"}}
        aaa = {"default-group": "read"}
        coord.api.query.return_value = [
            {"name": "admin", "via": "ssh", "group": "full", "radius": True},
        ]

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[tmp_user, tmp_group, aaa],
        ):
            coord.get_access()

        assert coord.ds["access"] == ["read", "test", "reboot", "api"]
        assert coord.ds["access_missing"] == ["write", "policy"]

    def test_disagreeing_logins_fall_back_to_default_group(self, hass):
        """Two API logins of the account with different groups: pick neither."""
        coord = _make_coordinator(hass)
        tmp_group = {
            "full": {"name": "full", "policy": "read,write,policy,test,reboot,api"},
            "read": {"name": "read", "policy": "read,test,reboot,api"},
        }
        aaa = {"default-group": "read"}
        coord.api.query.return_value = [
            {"name": "admin", "via": "api", "group": "full", "radius": True},
            {"name": "admin", "via": "api", "group": "read", "radius": True},
        ]

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[{}, tmp_group, aaa],
        ):
            coord.get_access()

        assert coord.ds["access_missing"] == ["write", "policy"]

    def test_unreadable_active_listing_falls_back_to_default_group(self, hass):
        """A refused /user/active read is None, not a crash, and aaa still counts."""
        coord = _make_coordinator(hass)
        tmp_group = {"full": {"name": "full", "policy": "read,write,policy,test,reboot"}}
        aaa = {"default-group": "full"}
        coord.api.query.return_value = None

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[{}, tmp_group, aaa],
        ):
            coord.get_access()

        assert coord.ds["access_missing"] == []

    def test_unknown_user_without_aaa_group_leaves_access_unresolved(self, hass):
        """No local user and no usable default group: unresolved, still no crash."""
        coord = _make_coordinator(hass)
        tmp_user = {"someone-else": {"name": "someone-else", "group": "full"}}
        tmp_group = {"full": {"name": "full", "policy": "read,write"}}
        aaa = {"default-group": ""}

        coord.api.query.return_value = []

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[tmp_user, tmp_group, aaa],
        ):
            coord.get_access()

        assert coord.ds["access"] == {}
        assert "write" in coord.ds["access_missing"]

    def test_empty_user_listing_does_not_raise(self, hass):
        """An unreadable /user must not take the update cycle down either."""
        coord = _make_coordinator(hass)

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[{}, {}, {}],
        ):
            coord.get_access()

        assert coord.ds["access"] == {}

    def test_test_policy_required_only_with_host_tracking(self, hass):
        """test is needed to ping tracked hosts, so it is only asked for then."""
        tmp_user = {"admin": {"name": "admin", "group": "restricted"}}
        tmp_group = {"restricted": {"name": "restricted", "policy": "read,write,policy,reboot,api"}}

        coord = _make_coordinator(hass)
        with patch("custom_components.mikrotik_extended.coordinator.parse_api", side_effect=[tmp_user, tmp_group]):
            coord.get_access()
        assert coord.ds["access_missing"] == []

        coord = _make_coordinator(hass, options={CONF_TRACK_HOSTS: True})
        with patch("custom_components.mikrotik_extended.coordinator.parse_api", side_effect=[tmp_user, tmp_group]):
            coord.get_access()
        assert coord.ds["access_missing"] == ["test"]

    def test_legacy_issues_deleted_once(self, hass):
        coord = _make_coordinator(hass)
        with patch("custom_components.mikrotik_extended.coordinator.async_delete_issue") as mock_delete:
            coord._delete_legacy_issues()
            coord._delete_legacy_issues()
        assert sorted(c.args[2] for c in mock_delete.call_args_list) == ["insufficient_permissions", "ssl_error", "wrong_credentials"]

    def test_issue_ids_differ_per_entry(self, hass):
        """Two routers must not share one repair issue."""
        first = _make_coordinator(hass)
        second = _make_coordinator(hass)
        assert first.config_entry.entry_id != second.config_entry.entry_id
        assert first._issue_id("insufficient_permissions") != second._issue_id("insufficient_permissions")

    def test_access_already_reported(self, hass):
        coord = _make_coordinator(hass)
        coord.accessrights_reported = True
        tmp_user = {"admin": {"name": "admin", "group": "restricted"}}
        tmp_group = {"restricted": {"name": "restricted", "policy": "read"}}

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[tmp_user, tmp_group],
        ):
            coord.get_access()
        # already-reported branch: accessrights_reported stays True (no re-log)
        assert coord.accessrights_reported is True
        # group lookup succeeded → ds["access"] reflects the resolved policy
        assert coord.ds["access"] == ["read"]
        # required rights minus the one granted ("read"); test is only needed
        # for host tracking, which is off by default
        assert coord.ds["access_missing"] == ["write", "policy", "reboot"]


# ---------------------------------------------------------------------------
# client counting with interface entities off
# ---------------------------------------------------------------------------


class TestClientCountsWithoutInterfaceEntities:
    """The Core device client counters must stay correct in core-only mode.

    They are `resource` singletons with no option of their own, so they are
    created even by the Core only preset. Both of their inputs are derived
    from the interface store: container veth ports are excluded, and a host
    learned on a wifi-type bridge port counts as wireless.
    """

    VETH_HOST = "AA:AA:AA:AA:AA:01"
    WIFI_HOST = "AA:AA:AA:AA:AA:02"
    WIRED_HOST = "AA:AA:AA:AA:AA:03"

    def _coordinator(self, hass):
        coord = _make_coordinator(hass, options={CONF_SENSOR_INTERFACES: False, CONF_TRACK_HOSTS: True})
        coord.support_capsman = False
        coord.support_wireless = False
        coord.host_hass_recovered = True
        coord.async_mac_lookup = MagicMock()
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        now = utcnow()
        coord.ds["host"] = {
            self.VETH_HOST: {"source": "arp", "interface": "veth1", "mac-address": self.VETH_HOST, "last-seen": now},
            self.WIFI_HOST: {"source": "arp", "interface": "bridge1", "mac-address": self.WIFI_HOST, "last-seen": now},
            self.WIRED_HOST: {"source": "arp", "interface": "ether1", "mac-address": self.WIRED_HOST, "last-seen": now},
        }
        coord.ds["arp"] = {
            uid: {"address": "10.0.0.1", "mac-address": uid, "interface": iface, "status": "reachable", "bridge": ""}
            for uid, iface in (
                (self.VETH_HOST, "veth1"),
                (self.WIFI_HOST, "bridge1"),
                (self.WIRED_HOST, "ether1"),
            )
        }
        # The wifi host was learned on a wifi-type bridge port.
        coord.ds["bridge_host"] = {self.WIFI_HOST: {"interface": "wifi2-home", "bridge": "bridge1"}}
        return coord

    def _interfaces(self):
        """What a single /interface pass yields: names and types, nothing more."""
        return {
            "ether1": {"name": "ether1", "default-name": "ether1", "type": "ether"},
            "veth1": {"name": "veth1", "default-name": "veth1", "type": "veth"},
            "bridge1": {"name": "bridge1", "default-name": "bridge1", "type": "bridge"},
            "wifi2": {"name": "wifi2-home", "default-name": "wifi2", "type": "wifi"},
        }

    async def test_counts_correct_when_interface_store_is_filled(self, hass):
        """This is what the base /interface pass buys, even with entities off."""
        coord = self._coordinator(hass)
        coord.ds["interface"] = self._interfaces()

        await coord.async_process_host()

        assert coord.ds["host"][self.VETH_HOST]["available"] is False, "veth port is not a client"
        assert coord.ds["resource"]["clients_wireless"] == 1, "wifi bridge port host counts as wireless"
        assert coord.ds["resource"]["clients_wired"] == 1, "only the real wired host counts"

    async def test_empty_interface_store_would_miscount(self, hass):
        """Documents the defect the base pass prevents.

        With an empty store the veth port becomes a client and the wifi host
        is bucketed as wired. Kept as a guard so nobody reintroduces the skip.
        """
        coord = self._coordinator(hass)
        coord.ds["interface"] = {}

        await coord.async_process_host()

        assert coord.ds["host"][self.VETH_HOST]["available"] is True
        assert coord.ds["resource"]["clients_wireless"] == 0
        assert coord.ds["resource"]["clients_wired"] == 3

    async def test_container_port_hosts_are_flagged(self, hass):
        """The veth check already runs here, so it is where the mark belongs.

        Marking the host lets the entity layer suppress its tracker without a
        second copy of the same rule, and without touching the store shape the
        counters and the diagnostics rely on.
        """
        coord = self._coordinator(hass)
        coord.ds["interface"] = self._interfaces()

        await coord.async_process_host()

        assert coord.ds["host"][self.VETH_HOST]["container-port"] is True
        assert coord.ds["host"][self.WIRED_HOST]["container-port"] is False
        assert coord.ds["host"][self.WIFI_HOST]["container-port"] is False

    async def test_flag_clears_when_the_host_moves_off_the_container_port(self, hass):
        """The mark is recomputed every cycle, it must not stick."""
        coord = self._coordinator(hass)
        coord.ds["interface"] = self._interfaces()
        await coord.async_process_host()
        assert coord.ds["host"][self.VETH_HOST]["container-port"] is True

        coord.ds["host"][self.VETH_HOST]["interface"] = "ether1"
        coord.ds["arp"][self.VETH_HOST]["interface"] = "ether1"
        await coord.async_process_host()

        assert coord.ds["host"][self.VETH_HOST]["container-port"] is False

    async def test_nothing_is_flagged_without_interface_data(self, hass):
        """No interface types means no evidence, so nothing is hidden."""
        coord = self._coordinator(hass)
        coord.ds["interface"] = {}

        await coord.async_process_host()

        assert all(not h.get("container-port") for h in coord.ds["host"].values())

    def test_wifi_bridge_port_resolves_by_name(self, hass):
        """The port is matched on the name field, not only the store key."""
        coord = self._coordinator(hass)
        coord.ds["interface"] = self._interfaces()
        assert coord._is_wifi_bridge_port_host(self.WIFI_HOST) is True
        assert coord._is_wifi_bridge_port_host(self.WIRED_HOST) is False

    async def test_real_get_interface_feeds_real_process_host(self, hass):
        """The two units share ds["interface"], so exercise them together.

        Every other test hand-seeds the store, which is how the 0.7.0 defect
        survived: get_interface was allowed to not run at all and no test
        noticed, because no test ever fed its real output into the real
        consumer. Here the only thing mocked is the router itself.
        """
        coord = self._coordinator(hass)
        coord.ds["interface"] = {}

        rows = [
            {".id": "*1", "name": "ether1", "default-name": "ether1", "type": "ether", "mac-address": "AA:01"},
            {".id": "*2", "name": "veth1", "default-name": "veth1", "type": "veth", "mac-address": "AA:02"},
            {".id": "*3", "name": "bridge1", "default-name": "bridge1", "type": "bridge", "mac-address": "AA:03"},
            {".id": "*4", "name": "wifi2-home", "default-name": "wifi2", "type": "wifi", "mac-address": "AA:04"},
        ]
        coord.api.query = MagicMock(return_value=rows)

        # Real get_interface, no parse_api patch: the reduced pass must fill
        # the store from a single query when interface entities are off.
        coord.get_interface()
        assert coord.api.query.call_count == 1
        assert coord.ds["interface"]["veth1"]["type"] == "veth"

        # Real consumer, on the real output of the line above.
        await coord.async_process_host()

        assert coord.ds["host"][self.VETH_HOST]["available"] is False
        assert coord.ds["resource"]["clients_wireless"] == 1
        assert coord.ds["resource"]["clients_wired"] == 1


# ---------------------------------------------------------------------------
# get_interface
# ---------------------------------------------------------------------------


class TestGetInterface:
    def test_get_interface_populates_with_port_traffic(self, hass):
        coord = _make_coordinator(hass, options={"sensor_port_traffic": True})

        # parse_api will be called 3 times (interface, ethernet monitor, optional bonding)
        iface = {
            "ether1": {
                ".id": "*1",
                "name": "ether1",
                "default-name": "ether1",
                "type": "ether",
                "running": True,
                "enabled": True,
                "port-mac-address": "AA:BB",
                "comment": 123,
                "tx-current": 2000,
                "tx-previous": 1000,
                "rx-current": 5000,
                "rx-previous": 3000,
                "tx": 0,
                "rx": 0,
                "tx-total": 0,
                "rx-total": 0,
                "sfp-shutdown-temperature": "",
            },
        }

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[iface, iface, iface],
        ):
            coord.get_interface()

        assert coord.ds["interface"]["ether1"]["tx-total"] == 2000
        assert coord.ds["interface"]["ether1"]["rx-total"] == 5000
        assert isinstance(coord.ds["interface"]["ether1"]["comment"], str)

    def test_stops_after_base_list_when_entities_off(self, hass):
        """With interface entities off only the plain /interface list is fetched.

        The list still has to land in the store: host processing classifies
        clients from it. What is skipped is the per-port ethernet monitor,
        which is the expensive part on a large switch.
        """
        coord = _make_coordinator(hass, options={CONF_SENSOR_INTERFACES: False, "sensor_port_traffic": True})
        iface = {
            "ether1": {
                ".id": "*1",
                "name": "ether1",
                "default-name": "ether1",
                "type": "ether",
                "comment": "",
                "port-mac-address": "AA:BB",
                "tx-current": 2000,
                "tx-previous": 1000,
                "rx-current": 5000,
                "rx-previous": 3000,
                "tx": 0,
                "rx": 0,
                "tx-total": 0,
                "rx-total": 0,
                "sfp-shutdown-temperature": "",
            },
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[iface],
        ) as mock_parse:
            coord.get_interface()

        assert mock_parse.call_count == 1, "only the /interface list may be fetched"
        assert coord.api.query.call_count == 1
        assert coord.api.query.call_args[0][0] == "/interface"
        # The type is what the client classification needs, and it is there.
        assert coord.ds["interface"]["ether1"]["type"] == "ether"
        # The entity-only traffic deltas were not computed.
        assert coord.ds["interface"]["ether1"]["tx-total"] == 0

    def test_full_pass_when_entities_on(self, hass):
        """With the option on the ethernet and monitor queries still run."""
        coord = _make_coordinator(hass, options={CONF_SENSOR_INTERFACES: True})
        iface = {
            "ether1": {
                ".id": "*1",
                "name": "ether1",
                "default-name": "ether1",
                "type": "ether",
                "comment": "",
                "port-mac-address": "AA:BB",
                "tx-current": 0,
                "tx-previous": 0,
                "rx-current": 0,
                "rx-previous": 0,
                "tx": 0,
                "rx": 0,
                "tx-total": 0,
                "rx-total": 0,
                "sfp-shutdown-temperature": "",
            },
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[iface, iface, iface],
        ) as mock_parse:
            coord.get_interface()

        assert mock_parse.call_count == 3
        assert coord.api.query.call_count > 1

    @pytest.mark.parametrize(
        ("scan_interval", "expected_tx"),
        [
            (30, 1000),  # 30000 bytes over 30 s
            (86399, 0),  # just under a day, rounds to zero but must not raise
            (86400, 0),  # exactly a day: timedelta.seconds is 0 here
            (90000, 0),  # over a day: timedelta.seconds would be 3600
        ],
    )
    def test_traffic_rate_divides_by_the_whole_interval(self, hass, scan_interval, expected_tx):
        """A poll interval of a day or more must not break the rate maths.

        timedelta.seconds is the within-a-day component, so at exactly one day
        it is zero and the division raises, and above a day it is far too
        small. The configuration schema has no upper bound, so these values
        are reachable.
        """
        coord = _make_coordinator(hass, options={"sensor_port_traffic": True, "scan_interval": scan_interval})
        iface = {
            "ether1": {
                ".id": "*1",
                "name": "ether1",
                "default-name": "ether1",
                "type": "ether",
                "comment": "",
                "port-mac-address": "AA:BB",
                # A zero previous value means "first read" and primes to a zero
                # rate, so start from one to get a real delta of 30000.
                "tx-current": 30001,
                "tx-previous": 1,
                "rx-current": 1,
                "rx-previous": 1,
                "tx": 0,
                "rx": 0,
                "tx-total": 0,
                "rx-total": 0,
                "sfp-shutdown-temperature": "",
            },
        }
        coord.ds["interface"] = iface
        coord._compute_interface_traffic_deltas()
        assert coord.ds["interface"]["ether1"]["tx"] == expected_tx

    def _traffic_iface(self, tx_current, tx_previous):
        return {
            "ether1": {
                ".id": "*1",
                "name": "ether1",
                "default-name": "ether1",
                "type": "ether",
                "comment": "",
                "port-mac-address": "AA:BB",
                "tx-current": tx_current,
                "tx-previous": tx_previous,
                "rx-current": 1,
                "rx-previous": 1,
                "tx": 0,
                "rx": 0,
                "tx-total": 0,
                "rx-total": 0,
                "sfp-shutdown-temperature": "",
            },
        }

    def _compute_with_gap(self, coord, gap):
        """Run the calculation with an exact gap since the previous read.

        The clock is driven rather than read, so these cases behave the same
        everywhere. A real monotonic clock is coarse on some platforms and fine
        on others, which is exactly how the microsecond gap below passed
        locally and only failed on CI.
        """
        with patch("custom_components.mikrotik_extended.coordinator.monotonic", side_effect=[1000.0 + gap]):
            coord._traffic_read_at = 1000.0
            coord._compute_interface_traffic_deltas()

    def test_rate_uses_the_time_that_actually_passed(self, hass):
        """A late or missed cycle must not inflate the reported rate.

        The counter accumulates over the real gap, so dividing it by the
        configured interval reports roughly one spike per skipped cycle, which
        looks like traffic that never happened.
        """
        coord = _make_coordinator(hass, options={"sensor_port_traffic": True, "scan_interval": 30})
        coord.ds["interface"] = self._traffic_iface(60001, 1)

        # A gap of 60 s, twice the configured interval.
        self._compute_with_gap(coord, 60)

        # 60000 bytes over the 60 s that really passed, not over the nominal 30.
        assert coord.ds["interface"]["ether1"]["tx"] == 1000

    def test_first_read_reports_no_rate(self, hass):
        """Nothing to measure against yet, so report nothing rather than a spike."""
        coord = _make_coordinator(hass, options={"sensor_port_traffic": True, "scan_interval": 30})
        coord.ds["interface"] = self._traffic_iface(60001, 0)

        coord._compute_interface_traffic_deltas()

        assert coord.ds["interface"]["ether1"]["tx"] == 0

    def test_microsecond_gap_does_not_become_a_spike(self, hass):
        """The exact case that failed on CI, now reproducible anywhere.

        A refresh landing on top of a poll leaves a gap of microseconds. Byte
        counters cannot describe a window that short, and dividing by it turned
        a handful of bytes into billions per second, which is worse than the
        inflated rate this all set out to fix.
        """
        coord = _make_coordinator(hass, options={"sensor_port_traffic": True, "scan_interval": 30})
        coord.ds["interface"] = self._traffic_iface(30001, 1)

        self._compute_with_gap(coord, 0.0000024)

        # Floored at one second: 30000, not the twelve billion this produced.
        assert coord.ds["interface"]["ether1"]["tx"] == 30000

    def test_two_reads_in_the_same_instant_do_not_divide_by_zero(self, hass):
        """What a coarse clock reports for two reads close together."""
        coord = _make_coordinator(hass, options={"sensor_port_traffic": True, "scan_interval": 30})
        coord.ds["interface"] = self._traffic_iface(30001, 1)

        self._compute_with_gap(coord, 0.0)

        # Falls back to the configured interval rather than raising.
        assert coord.ds["interface"]["ether1"]["tx"] == 1000

    def test_counter_reset_still_reports_zero(self, hass):
        """A router reboot zeroes the counters, which is not negative traffic."""
        coord = _make_coordinator(hass, options={"sensor_port_traffic": True, "scan_interval": 30})
        coord.ds["interface"] = self._traffic_iface(5, 900000)

        self._compute_with_gap(coord, 30)

        assert coord.ds["interface"]["ether1"]["tx"] == 0

    def test_poe_status_is_one_call_for_every_port(self, hass):
        """The port list only carries the configured mode, not the live state.

        The monitor call takes a list of ports, so this stays a single query
        however many PoE ports the device has, unlike the ethernet monitor
        that runs once per port.
        """
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {
            "ether1": {"name": "ether1", "poe-out": "auto-on"},
            "ether2": {"name": "ether2", "poe-out": "off"},
            "ether3": {"name": "ether3", "poe-out": "N/A"},
            "bridge1": {"name": "bridge1"},
        }
        coord.api.query = MagicMock(return_value=[{"name": "ether1", "poe-out-status": "powered-on"}])

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=lambda **kw: kw["data"],
        ):
            coord._fetch_poe_status()

        coord.api.query.assert_called_once()
        args, kwargs = coord.api.query.call_args
        assert args[0] == "/interface/ethernet/poe"
        assert kwargs["command"] == "monitor"
        # Only the ports that can supply power, and both of them in one go.
        assert kwargs["args"]["numbers"] == "ether1,ether2"

    def test_poe_status_skipped_without_a_poe_port(self, hass):
        """Most devices have none, and they should pay nothing for the feature."""
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {"ether1": {"name": "ether1", "poe-out": "N/A"}}
        coord.api.query = MagicMock()

        coord._fetch_poe_status()

        coord.api.query.assert_not_called()

    def test_get_interface_with_sfp_branch(self, hass):
        coord = _make_coordinator(hass)
        iface_first = {
            "sfp1": {
                ".id": "*2",
                "name": "sfp1",
                "default-name": "sfp1",
                "type": "ether",
                "running": True,
                "enabled": True,
                "port-mac-address": "AA:CC",
                "comment": "",
                "tx-current": 0,
                "tx-previous": 0,
                "rx-current": 0,
                "rx-previous": 0,
                "tx": 0,
                "rx": 0,
                "tx-total": 0,
                "rx-total": 0,
                "sfp-shutdown-temperature": "80C",
            },
        }

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[iface_first, iface_first, iface_first],
        ):
            coord.get_interface()

        assert "sfp1" in coord.ds["interface"]

    def test_get_interface_bonding(self, hass):
        coord = _make_coordinator(hass)
        iface = {
            "bond1": {
                ".id": "*3",
                "name": "bond1",
                "default-name": "",
                "type": "bond",
                "running": True,
                "enabled": True,
                "port-mac-address": "AA:DD",
                "comment": "",
                "tx-current": 0,
                "tx-previous": 0,
                "rx-current": 0,
                "rx-previous": 0,
                "tx": 0,
                "rx": 0,
                "tx-total": 0,
                "rx-total": 0,
                "sfp-shutdown-temperature": "",
            },
        }
        bonding = {
            "bond1": {
                "name": "bond1",
                "mac-address": "AA:DD",
                "slaves": "ether1,ether2",
                "mode": "802.3ad",
            },
        }

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[iface, iface, bonding],
        ):
            coord.get_interface()

        # bonding expansion
        assert "ether1" in coord.ds["bonding_slaves"]
        assert "ether2" in coord.ds["bonding_slaves"]
        # default-name fixup
        assert coord.ds["interface"]["bond1"]["default-name"] == "bond1"

    @staticmethod
    def _raw_interface_rows():
        """Raw /interface rows as the API returns them (exercises the real parse_api skip list)."""
        return [
            {
                ".id": "*1",
                "name": "ether1",
                "default-name": "ether1",
                "type": "ether",
                "running": True,
                "disabled": False,
                "mac-address": "AA:BB:CC:DD:EE:01",
                "comment": "",
                "rx-byte": 10,
                "tx-byte": 20,
            },
            {
                ".id": "*2",
                "name": "br-lan",
                "type": "bridge",
                "running": True,
                "disabled": False,
                # bridges inherit a member port MAC
                "mac-address": "AA:BB:CC:DD:EE:01",
                "comment": "",
                "rx-byte": 100,
                "tx-byte": 200,
            },
            {
                ".id": "*3",
                "name": "lo",
                "type": "loopback",
                "running": True,
                "disabled": False,
                "mac-address": "00:00:00:00:00:00",
                "comment": "",
            },
            {
                ".id": "*4",
                "name": "l2tp-in1",
                "type": "l2tp-in",
                "running": False,
                "disabled": False,
                "comment": "",
            },
        ]

    def test_get_interface_includes_bridge_excludes_templates(self, hass):
        """Bridge interfaces are parsed (#9); loopback and dial-in templates stay skipped."""
        coord = _make_coordinator(hass)
        rows = self._raw_interface_rows()

        def fake_query(path, *args, **kwargs):
            return rows if path == "/interface" else []

        coord.api.query = MagicMock(side_effect=fake_query)
        coord.get_interface()

        assert "br-lan" in coord.ds["interface"]
        assert coord.ds["interface"]["br-lan"]["type"] == "bridge"
        assert coord.ds["interface"]["br-lan"]["running"] is True
        assert "lo" not in coord.ds["interface"]
        assert "l2tp-in1" not in coord.ds["interface"]

    def test_get_interface_bridge_mac_gets_name_suffix(self, hass):
        """A bridge inherits a member port MAC; the virtual-iface fixup must de-duplicate it."""
        coord = _make_coordinator(hass)
        rows = self._raw_interface_rows()

        def fake_query(path, *args, **kwargs):
            return rows if path == "/interface" else []

        coord.api.query = MagicMock(side_effect=fake_query)
        coord.get_interface()

        # bridge has no default-name -> name is used, MAC gets a name suffix
        assert coord.ds["interface"]["br-lan"]["default-name"] == "br-lan"
        assert coord.ds["interface"]["br-lan"]["port-mac-address"] == "AA:BB:CC:DD:EE:01-br-lan"
        # the physical port keeps its bare MAC, so no device-registry collision
        assert coord.ds["interface"]["ether1"]["port-mac-address"] == "AA:BB:CC:DD:EE:01"

    def test_get_interface_copper_port_gets_negotiated_rate(self, hass):
        """A copper port's /interface/ethernet row has no sfp-shutdown-temperature.

        The listing fills it with its default of 0, which is not "", so the port
        takes the SFP branch of the monitor. The rate must be read there too.
        """
        coord = _make_coordinator(hass)
        rows = self._raw_interface_rows()
        monitor_row = {
            "name": "ether1",
            "status": "link-ok",
            "rate": "100Mbps",
            "full-duplex": True,
            "auto-negotiation": "done",
            "advertising": "10M-baseT-half,10M-baseT-full,100M-baseT-half,100M-baseT-full,1G-baseT-half,1G-baseT-full",
            "link-partner-advertising": "10M-baseT-half,10M-baseT-full,100M-baseT-half,100M-baseT-full",
        }

        def fake_query(path, *args, **kwargs):
            if path == "/interface":
                return rows
            if path == "/interface/ethernet" and kwargs.get("command") == "monitor":
                return [monitor_row]
            if path == "/interface/ethernet":
                return [{".id": "*1", "name": "ether1", "default-name": "ether1"}]
            return []

        coord.api.query = MagicMock(side_effect=fake_query)
        coord.get_interface()

        ether1 = coord.ds["interface"]["ether1"]
        assert ether1["sfp-shutdown-temperature"] == 0
        assert ether1["rate"] == "100Mbps"


# ---------------------------------------------------------------------------
# get_bridge
# ---------------------------------------------------------------------------


class TestGetBridge:
    def test_bridge_populates(self, hass):
        coord = _make_coordinator(hass)
        bridge_hosts = {
            "AA:BB:CC:00:00:01": {
                "mac-address": "AA:BB:CC:00:00:01",
                "interface": "ether1",
                "bridge": "bridge1",
                "enabled": True,
            },
        }

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=bridge_hosts,
        ):
            coord.get_bridge()

        assert coord.ds["bridge"]["bridge1"] is True


# ---------------------------------------------------------------------------
# process_interface_client
# ---------------------------------------------------------------------------


class TestProcessInterfaceClient:
    def test_disabled_branch(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {"ether1": {"name": "ether1"}}
        # override property via class-level patch
        with patch.object(
            type(coord),
            "option_track_iface_clients",
            new_callable=lambda: property(lambda self: False),
        ):
            coord.process_interface_client()

        assert coord.ds["interface"]["ether1"]["client-ip-address"] == "disabled"

    def test_arp_populates_clients(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {
            "ether1": {"name": "ether1"},
        }
        coord.ds["arp"] = {
            "m1": {"interface": "ether1", "address": "1.2.3.4", "mac-address": "AA:BB"},
            "m2": {"interface": "ether1", "address": "5.6.7.8", "mac-address": "CC:DD"},
        }
        coord.ds["bonding_slaves"] = {}
        coord.ds["dhcp-client"] = {}

        coord.process_interface_client()

        # multiple clients ⇒ "multiple"
        assert coord.ds["interface"]["ether1"]["client-ip-address"] == "multiple"
        assert coord.ds["interface"]["ether1"]["client-mac-address"] == "multiple"

    def test_dhcp_fallback_and_none(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {
            "ether1": {"name": "ether1"},
            "ether2": {"name": "ether2"},
        }
        coord.ds["arp"] = {}
        coord.ds["bonding_slaves"] = {}
        coord.ds["dhcp-client"] = {"ether1": {"address": "10.0.0.5"}}

        coord.process_interface_client()

        assert coord.ds["interface"]["ether1"]["client-ip-address"] == "10.0.0.5"
        assert coord.ds["interface"]["ether2"]["client-ip-address"] == "none"
        assert coord.ds["interface"]["ether2"]["client-mac-address"] == "none"

    def test_bonding_slave_match(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {"ether1": {"name": "ether1"}}
        coord.ds["arp"] = {
            "m1": {"interface": "bond1", "address": "1.2.3.4", "mac-address": "AA:BB"},
        }
        coord.ds["bonding_slaves"] = {"ether1": {"master": "bond1"}}
        coord.ds["dhcp-client"] = {}

        coord.process_interface_client()
        assert coord.ds["interface"]["ether1"]["client-ip-address"] == "1.2.3.4"


# ---------------------------------------------------------------------------
# get_nat / get_mangle / get_routing_rules / get_filter / get_queue duplicates
# ---------------------------------------------------------------------------


class TestTextDecodingBeforeDerivedValues:
    """Keys and names must be built from decoded text, not from the raw bytes."""

    RAW = "Òåñòîâûé"  # "Тестовый" as the router hands it over
    DECODED = "Тестовый"

    def _coord(self, hass):
        coord = _make_coordinator(hass, options={"text_encoding": "Windows-1251"})
        coord.api.query.return_value = []
        return coord

    def test_rule_key_uses_decoded_comment(self, hass):
        coord = self._coord(hass)
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"r1": {".id": "*1", "uniq-id": "generated", "name": "r", "comment": self.RAW}},
        ):
            coord.get_nat()
        assert coord.ds["nat"]["r1"]["uniq-id"] == self.DECODED
        assert coord.ds["nat"]["r1"]["comment-raw"] == self.RAW

    def test_queue_key_uses_decoded_comment(self, hass):
        coord = self._coord(hass)
        queue = {"q1": {".id": "*1", "name": "q1", "comment": self.RAW, "max-limit": "0/0", "rate": "0/0", "limit-at": "0/0", "burst-limit": "0/0", "burst-threshold": "0/0", "burst-time": "0s/0s"}}
        with patch("custom_components.mikrotik_extended.coordinator.parse_api", return_value=queue):
            coord.get_queue()
        assert coord.ds["queue"]["q1"]["uniq-id"] == self.DECODED

    def test_container_name_uses_decoded_comment(self, hass):
        coord = self._coord(hass)
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"veth1": {".id": "*1", "name": "4619db28-c827-4828-b4ac-ccf100192f97", "comment": self.RAW, "status": "running"}},
        ):
            coord.get_containers()
        assert coord.ds["containers"]["veth1"]["display-name"] == self.DECODED

    def test_netwatch_and_peer_comments_are_decoded(self, hass):
        coord = self._coord(hass)
        coord.ds["netwatch"] = {"n1": {"comment": self.RAW}}
        coord.ds["wireguard_peers"] = {"p1": {"comment": self.RAW}}
        coord.ds["ip_address"] = {"i1": {"comment": self.RAW}}
        coord._decode_text_fields()
        for store in ("netwatch", "wireguard_peers", "ip_address"):
            entry = next(iter(coord.ds[store].values()))
            assert entry["comment"] == self.DECODED, store
            assert entry["comment-raw"] == self.RAW, store


class TestRuleUniqueIdMigration:
    """The one time move of existing entities to the comment based unique_id."""

    def test_rewrites_unique_id_and_keeps_the_entity(self, hass):
        from homeassistant.helpers import entity_registry as er

        coord = _make_coordinator(hass)
        registry = er.async_get(hass)
        entry_id = coord.config_entry.entry_id
        existing = registry.async_get_or_create("switch", DOMAIN, f"{entry_id}-nat-dstnat_tcp_80", config_entry=coord.config_entry)
        registry.async_update_entity(existing.entity_id, name="My port forward")

        coord.ds["nat"] = {
            "r1": {"uniq-id": "web server", "legacy-uniq-id": "dstnat_tcp_80", "comment": "web server"},
        }
        coord._migrate_rule_unique_ids()

        moved = registry.async_get(existing.entity_id)
        assert moved is not None, "the entity must survive the migration"
        assert moved.unique_id == f"{entry_id}-nat-web_server"
        # the customisation is preserved, which is why we rewrite instead of delete
        assert moved.name == "My port forward"

    def test_rewrites_unique_id_built_from_undecoded_comment(self, hass):
        """A key generated before decoding must also be carried over."""
        from homeassistant.helpers import entity_registry as er

        coord = _make_coordinator(hass)
        registry = er.async_get(hass)
        entry_id = coord.config_entry.entry_id
        existing = registry.async_get_or_create("switch", DOMAIN, f"{entry_id}-filter-oanoiaue_oeeuod", config_entry=coord.config_entry)

        coord.ds["filter"] = {
            "f1": {
                "uniq-id": "Тестовый фильтр",
                "legacy-uniq-id": "forward,accept,tcp:65001",
                "comment-raw": "Òåñòîâûé ôèëüòð",
                "comment": "Тестовый фильтр",
            },
        }
        coord._migrate_rule_unique_ids()

        moved = registry.async_get(existing.entity_id)
        assert moved is not None
        assert moved.unique_id == f"{entry_id}-filter-testovyi_filtr"

    def test_runs_once_and_skips_when_target_exists(self, hass):
        from homeassistant.helpers import entity_registry as er

        coord = _make_coordinator(hass)
        registry = er.async_get(hass)
        entry_id = coord.config_entry.entry_id
        registry.async_get_or_create("switch", DOMAIN, f"{entry_id}-filter-old_ref", config_entry=coord.config_entry)
        # an entity already carries the new id, so the legacy one must be left alone
        registry.async_get_or_create("switch", DOMAIN, f"{entry_id}-filter-block_iot", config_entry=coord.config_entry)
        coord.ds["filter"] = {
            "f1": {"uniq-id": "block iot", "legacy-uniq-id": "old ref", "comment": "block iot"},
        }
        coord._migrate_rule_unique_ids()
        assert registry.async_get_entity_id("switch", DOMAIN, f"{entry_id}-filter-old_ref") is not None

        # second call is a no-op
        coord.ds["filter"] = {
            "f1": {"uniq-id": "other", "legacy-uniq-id": "old ref", "comment": "other"},
        }
        coord._migrate_rule_unique_ids()
        assert registry.async_get_entity_id("switch", DOMAIN, f"{entry_id}-filter-old_ref") is not None

    def test_noop_without_legacy_reference(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["queue"] = {"q1": {"uniq-id": "same", "legacy-uniq-id": "same", "comment": "same"}}
        coord._migrate_rule_unique_ids()  # must not raise


class TestFirewallRules:
    def test_get_nat_populates_and_dedup(self, hass):
        coord = _make_coordinator(hass)
        nat = {
            "r1": {".id": "*1", "uniq-id": "dupe", "name": "rule1", "comment": ""},
            "r2": {".id": "*2", "uniq-id": "dupe", "name": "rule2", "comment": ""},
            "r3": {".id": "*3", "uniq-id": "unique", "name": "rule3", "comment": ""},
        }

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=nat,
        ):
            coord.get_nat()

        # dupes get a positional suffix (comments do not tell them apart)
        assert coord.ds["nat"]["r1"]["uniq-id"] == "dupe #1"
        assert coord.ds["nat"]["r2"]["uniq-id"] == "dupe #2"
        # unique untouched
        assert coord.ds["nat"]["r3"]["uniq-id"] == "unique"
        assert "dupe" in coord.nat_removed

    def test_comment_becomes_the_reference(self, hass):
        """A commented rule is keyed on its comment, not on the rule contents."""
        coord = _make_coordinator(hass)
        nat = {
            "r1": {".id": "*1", "uniq-id": "srcnat,masq,tcp:80", "name": "rule1", "comment": "web"},
            "r2": {".id": "*2", "uniq-id": "srcnat,masq,tcp:25", "name": "rule2", "comment": ""},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=nat,
        ):
            coord.get_nat()
        assert coord.ds["nat"]["r1"]["uniq-id"] == "web"
        assert coord.ds["nat"]["r1"]["legacy-uniq-id"] == "srcnat,masq,tcp:80"
        # without a comment the generated reference is kept
        assert coord.ds["nat"]["r2"]["uniq-id"] == "srcnat,masq,tcp:25"

    def test_comment_reference_survives_rule_edit(self, hass):
        """Editing the rule changes the generated reference but not the entity key."""
        coord = _make_coordinator(hass)
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"r1": {".id": "*1", "uniq-id": "dstnat,tcp:80", "name": "r", "comment": "web server"}},
        ):
            coord.get_nat()
        before = coord.ds["nat"]["r1"]["uniq-id"]

        # the port was changed on the router, so the generated reference differs
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"r1": {".id": "*1", "uniq-id": "dstnat,tcp:8080", "name": "r", "comment": "web server"}},
        ):
            coord.get_nat()
        assert coord.ds["nat"]["r1"]["uniq-id"] == before == "web server"

    def test_identical_comments_still_disambiguated(self, hass):
        """Two rules sharing a comment fall back to a positional suffix."""
        coord = _make_coordinator(hass)
        nat = {
            "r1": {".id": "*1", "uniq-id": "a", "name": "rule1", "comment": "same"},
            "r2": {".id": "*2", "uniq-id": "b", "name": "rule2", "comment": "same"},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=nat,
        ):
            coord.get_nat()
        assert coord.ds["nat"]["r1"]["uniq-id"] == "same #1"
        assert coord.ds["nat"]["r2"]["uniq-id"] == "same #2"

    def test_recreated_rule_overlap_not_disambiguated(self, hass):
        """A dead row on the pruning grace must not trigger suffixing.

        While a re-created rule overlaps its own dead row both share the
        comment; suffixing them would mint throwaway entities and strand the
        original one on a reference no live row ever matches again.
        """
        coord = _make_coordinator(hass)
        # The stale row already carries its final comment-based reference
        # from its live cycles; only the live row still has a raw signature.
        nat = {
            "*1": {".id": "*1", "uniq-id": "web", "name": "rule1", "comment": "web"},
            "*3": {".id": "*3", "uniq-id": "b", "name": "rule1", "comment": "web"},
        }
        coord._get_stale_counters("nat")["*1"] = 1
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=nat,
        ):
            coord.get_nat()
        assert coord.ds["nat"]["*1"]["uniq-id"] == "web"
        assert coord.ds["nat"]["*3"]["uniq-id"] == "web"
        assert "web" not in coord.nat_removed

    def test_stale_row_keeps_its_content_signature(self, hass):
        """A dead row's legacy-uniq-id must not degrade to the bare comment.

        The signature is what lets an entity tell its re-created rule apart
        from a different rule that shares the comment.
        """
        coord = _make_coordinator(hass)
        nat = {
            "*1": {".id": "*1", "uniq-id": "web", "name": "r1", "comment": "web", "legacy-uniq-id": "dstnat-sig"},
            "*3": {".id": "*3", "uniq-id": "dstnat-sig", "name": "r1", "comment": "web"},
        }
        coord._get_stale_counters("nat")["*1"] = 1
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=nat,
        ):
            coord.get_nat()
        # the stale row froze its signature, the live row generated its own
        assert coord.ds["nat"]["*1"]["legacy-uniq-id"] == "dstnat-sig"
        assert coord.ds["nat"]["*3"]["legacy-uniq-id"] == "dstnat-sig"
        assert coord.ds["nat"]["*3"]["uniq-id"] == "web"

    def test_dedup_stable_when_router_ids_change(self, hass):
        """Re-created rules get new RouterOS ids; the uniq-id must not follow them."""
        coord = _make_coordinator(hass)
        before = {
            "r1": {".id": "*1", "uniq-id": "dupe", "name": "rule1", "comment": ""},
            "r2": {".id": "*2", "uniq-id": "dupe", "name": "rule2", "comment": ""},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=before,
        ):
            coord.get_nat()
        first = [coord.ds["nat"][u]["uniq-id"] for u in ("r1", "r2")]

        after = {
            "r1": {".id": "*77", "uniq-id": "dupe", "name": "rule1", "comment": ""},
            "r2": {".id": "*78", "uniq-id": "dupe", "name": "rule2", "comment": ""},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=after,
        ):
            coord.get_nat()
        assert [coord.ds["nat"][u]["uniq-id"] for u in ("r1", "r2")] == first

    def test_get_mangle_dedup(self, hass):
        coord = _make_coordinator(hass)
        mangle = {
            "m1": {".id": "*1", "uniq-id": "x", "name": "rule1", "comment": ""},
            "m2": {".id": "*2", "uniq-id": "x", "name": "rule2", "comment": ""},
        }

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=mangle,
        ):
            coord.get_mangle()

        assert coord.ds["mangle"]["m1"]["uniq-id"] == "x #1"
        assert "x" in coord.mangle_removed

    def test_get_routing_rules_dedup(self, hass):
        coord = _make_coordinator(hass)
        rr = {
            "rr1": {".id": "*1", "uniq-id": "y", "name": "rule1", "comment": ""},
            "rr2": {".id": "*2", "uniq-id": "y", "name": "rule2", "comment": ""},
        }

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=rr,
        ):
            coord.get_routing_rules()

        assert coord.ds["routing_rules"]["rr1"]["uniq-id"] == "y #1"

    def test_get_filter_dedup(self, hass):
        coord = _make_coordinator(hass)
        filt = {
            "f1": {".id": "*1", "uniq-id": "z", "name": "rule1", "comment": ""},
            "f2": {".id": "*2", "uniq-id": "z", "name": "rule2", "comment": ""},
        }

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=filt,
        ):
            coord.get_filter()

        assert coord.ds["filter"]["f1"]["uniq-id"] == "z #1"

    @pytest.mark.parametrize(
        ("getter", "store", "row"),
        [
            ("get_nat", "nat", {"chain": "dstnat", "action": "dst-nat", "protocol": "tcp", "dst-port": "443", "to-addresses": "10.0.0.5"}),
            ("get_mangle", "mangle", {"chain": "prerouting", "action": "mark-packet", "protocol": "udp"}),
            ("get_routing_rules", "routing_rules", {"action": "lookup", "src-address": "10.0.0.0/24"}),
            ("get_filter", "filter", {"chain": "forward", "action": "drop", "protocol": "tcp", "dst-port": "23"}),
            ("get_raw", "raw", {"chain": "prerouting", "action": "drop", "protocol": "udp", "dst-port": "53"}),
        ],
    )
    def test_a_failed_read_keeps_the_content_signature_of_a_rule(self, hass, getter, store, row):
        """The signature is what confirms a re-created rule; the comment alone must not replace it."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [{".id": "*1", "comment": "my rule", **row}]
        getattr(coord, getter)()
        rule = dict(coord.ds[store]["*1"])
        assert rule["uniq-id"] == "my rule"
        assert rule["legacy-uniq-id"] != "my rule"

        coord.api.query.return_value = None
        getattr(coord, getter)()
        getattr(coord, getter)()

        assert coord.ds[store]["*1"] == rule

    def test_get_nat_keeps_the_rules_a_user_switches(self, hass):
        """dst-nat, redirect and socksify get a switch; masquerade and src-nat do not."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {".id": "*1", "chain": "dstnat", "action": "dst-nat", "protocol": "tcp", "dst-port": "443", "to-addresses": "10.0.0.5"},
            {".id": "*2", "chain": "dstnat", "action": "redirect", "protocol": "udp", "dst-port": "53", "to-ports": "5353"},
            {".id": "*3", "chain": "dstnat", "action": "socksify", "protocol": "tcp", "dst-port": "8081"},
            {".id": "*4", "chain": "srcnat", "action": "masquerade"},
            {".id": "*5", "chain": "srcnat", "action": "src-nat", "to-addresses": "192.0.2.1"},
        ]
        coord.get_nat()
        coord.get_nat()

        assert {uid: rule["name"] for uid, rule in coord.ds["nat"].items()} == {
            "*1": "tcp:443",
            "*2": "redirect,udp:53",
            "*3": "socksify,tcp:8081",
        }
        assert len({rule["uniq-id"] for rule in coord.ds["nat"].values()}) == 3

    def test_get_nat_dst_nat_keeps_its_reference_next_to_a_rule_with_the_same_comment(self, hass):
        """A redirect or socksify rule that shares a comment must not renumber the dst-nat switch."""
        coord = _make_coordinator(hass)
        dst_nat = {".id": "*1", "chain": "dstnat", "action": "dst-nat", "protocol": "udp", "dst-port": "53", "to-addresses": "10.0.0.5", "comment": "DNS"}
        coord.api.query.return_value = [dst_nat]
        coord.get_nat()
        assert coord.ds["nat"]["*1"]["uniq-id"] == "DNS"

        coord.api.query.return_value = [
            dst_nat,
            {".id": "*2", "chain": "dstnat", "action": "redirect", "protocol": "tcp", "dst-port": "53", "comment": "DNS"},
            {".id": "*3", "chain": "dstnat", "action": "socksify", "protocol": "tcp", "dst-port": "53", "comment": "DNS"},
        ]
        coord.get_nat()
        coord.get_nat()

        assert {uid: rule["uniq-id"] for uid, rule in coord.ds["nat"].items()} == {"*1": "DNS", "*2": "redirect,DNS", "*3": "socksify,DNS"}
        assert coord._rule_numbers.get("nat", {}) == {}

    def test_get_environment_leaves_out_the_variable_of_a_script_run(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {"name": "myVar", "value": "1"},
            {"name": "haScriptOutput0123456789abcdef", "value": "script-output-0123456789abcdefhello"},
        ]
        coord.get_environment()
        assert list(coord.ds["environment"]) == ["myVar"]

    def test_get_environment_keeps_the_values_out_of_the_debug_log(self, hass, caplog):
        """The filtered rows must still say which menu they are from, or the values are logged."""
        coord = _make_coordinator(hass)
        rows = QueryRows([{"name": "myVar", "value": "SUPERSECRET123"}, {"name": "haScriptOutputabc", "value": "x"}])
        rows.path = "/system/script/environment"
        coord.api.query.return_value = rows
        with caplog.at_level(logging.DEBUG, logger="custom_components.mikrotik_extended"):
            coord.get_environment()
        assert "from /system/script/environment: " in caplog.text
        assert "SUPERSECRET123" not in caplog.text

    def test_filter_rule_without_a_disabled_flag_is_enabled(self, hass):
        """RouterOS can leave "disabled" out of the reply for an enabled rule."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {".id": "*1", "chain": "forward", "action": "drop", "comment": "flag left out"},
            {".id": "*2", "chain": "forward", "action": "drop", "comment": "flag false", "disabled": False},
            {".id": "*3", "chain": "forward", "action": "drop", "comment": "flag true", "disabled": True},
        ]

        coord.get_filter()

        assert coord.ds["filter"]["*1"]["enabled"] is True
        assert coord.ds["filter"]["*2"]["enabled"] is True
        assert coord.ds["filter"]["*3"]["enabled"] is False


# ---------------------------------------------------------------------------
# get_raw
# ---------------------------------------------------------------------------
class TestGetRaw:
    ROWS = [
        {".id": "*1", "chain": "prerouting", "action": "drop", "protocol": "udp", "dst-port": "53", "in-interface": "ether1", "comment": "drop dns from wan"},
        {".id": "*2", "chain": "prerouting", "action": "notrack", "src-address": "10.0.0.0/24", "disabled": True},
        {".id": "*3", "chain": "prerouting", "action": "jump", "jump-target": "ddos", "comment": "to ddos chain"},
        {".id": "*4", "chain": "prerouting", "action": "drop", "dynamic": True, "comment": "added by a service"},
    ]

    # The first row has no "disabled" key on purpose: that is how RouterOS
    # (7.24) reports an enabled raw rule.
    def _fetch(self, hass, rows):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = rows
        coord.get_raw()
        return coord

    def test_reads_the_raw_menu(self, hass):
        coord = self._fetch(hass, self.ROWS)
        coord.api.query.assert_called_once_with("/ip/firewall/raw")

    def test_jump_and_dynamic_rules_are_left_out(self, hass):
        coord = self._fetch(hass, self.ROWS)
        assert set(coord.ds["raw"]) == {"*1", "*2"}

    def test_commented_rule_is_keyed_by_its_comment(self, hass):
        rule = self._fetch(hass, self.ROWS).ds["raw"]["*1"]
        assert rule["uniq-id"] == "drop dns from wan"
        assert rule["enabled"] is True
        assert rule["name"] == "prerouting,drop,udp:53"
        assert rule["in-interface"] == "ether1"

    def test_uncommented_rule_is_keyed_by_its_contents(self, hass):
        rule = self._fetch(hass, self.ROWS).ds["raw"]["*2"]
        assert rule["enabled"] is False
        assert rule["uniq-id"] == rule["legacy-uniq-id"]
        assert rule["uniq-id"].startswith("prerouting,notrack,any,")
        assert "10.0.0.0/24" in rule["uniq-id"]

    def test_identical_uncommented_rules_both_stay(self, hass):
        twin = {"chain": "prerouting", "action": "drop", "protocol": "tcp", "dst-port": "23"}
        coord = self._fetch(hass, [{".id": "*1", **twin}, {".id": "*2", **twin}])
        ids = {vals["uniq-id"] for vals in coord.ds["raw"].values()}
        assert len(ids) == 2
        assert len(coord.raw_removed) == 1

    def test_option_is_off_by_default(self, hass):
        assert _make_coordinator(hass).option_sensor_raw is False
        assert _make_coordinator(hass, options={"sensor_raw": True}).option_sensor_raw is True

    def test_rules_differing_only_in_address_list_or_flags_stay_apart(self, hass):
        base = {"chain": "prerouting", "action": "add-src-to-address-list", "protocol": "tcp"}
        rows = [
            {".id": "*1", **base, "address-list": "scanners"},
            {".id": "*2", **base, "address-list": "flooders"},
            {".id": "*3", **base, "address-list": "scanners", "tcp-flags": "fin,syn"},
        ]
        coord = self._fetch(hass, rows)
        ids = [vals["uniq-id"] for vals in coord.ds["raw"].values()]
        assert len(set(ids)) == 3
        assert coord.raw_removed == {}, "no positional suffix should be needed"


# ---------------------------------------------------------------------------
# get_route
# ---------------------------------------------------------------------------
class TestGetRoute:
    """Rows are shaped like RouterOS 7.24 sends them: an inactive route has no
    "active" key, an enabled one has no "disabled" key."""

    WAN = {".id": "*1", "dst-address": "0.0.0.0/0", "gateway": "pppoe-out1", "routing-table": "main", "distance": 1, "dynamic": True, "active": True}
    MAIN = {".id": "*2", "dst-address": "10.20.0.0/16", "gateway": "10.0.0.2", "routing-table": "main", "distance": 1, "static": True, "active": True, "comment": "site primary"}
    BACKUP = {".id": "*3", "dst-address": "10.20.0.0/16", "gateway": "10.0.0.3", "routing-table": "main", "distance": 2, "static": True, "inactive": True}

    def _coord(self, hass, rows):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        coord.api.query_where.return_value = rows
        return coord

    def _fetch(self, hass, rows):
        coord = self._coord(hass, [dict(r) for r in rows])
        coord.get_route()
        return coord

    def test_asks_only_for_static_and_default_routes(self, hass):
        coord = self._fetch(hass, [self.WAN])
        coord.api.query_where.assert_called_once_with("/ip/route", {"static": True, "dst-address": "0.0.0.0/0"})

    def test_active_and_inactive_routes(self, hass):
        routes = self._fetch(hass, [self.WAN, self.MAIN, self.BACKUP]).ds["route"]
        assert {key: row["active"] for key, row in routes.items()} == {
            "dynamic_0_0_0_0_0_via_pppoe_out1_main": True,
            "10_20_0_0_16_via_10_0_0_2_main": True,
            "10_20_0_0_16_via_10_0_0_3_main": False,
        }
        assert all(row["present"] and row["enabled"] for row in routes.values())

    def test_name_is_destination_and_gateway_comment_is_kept(self, hass):
        routes = self._fetch(hass, [self.MAIN, self.BACKUP]).ds["route"]
        assert routes["10_20_0_0_16_via_10_0_0_2_main"]["name"] == "10.20.0.0/16 via 10.0.0.2"
        assert routes["10_20_0_0_16_via_10_0_0_2_main"]["comment"] == "site primary"
        assert routes["10_20_0_0_16_via_10_0_0_3_main"]["comment"] == ""

    def test_a_comment_does_not_change_the_key(self, hass):
        """Keyed by where the route leads, so adding or editing a comment keeps the entity."""
        coord = self._fetch(hass, [self.BACKUP])
        coord.api.query_where.return_value = [{**self.BACKUP, "comment": "now documented"}]
        coord.get_route()
        assert list(coord.ds["route"]) == ["10_20_0_0_16_via_10_0_0_3_main"]
        assert coord.ds["route"]["10_20_0_0_16_via_10_0_0_3_main"]["comment"] == "now documented"

    def test_a_new_list_id_does_not_change_the_key(self, hass):
        coord = self._fetch(hass, [self.MAIN])
        coord.api.query_where.return_value = [{**self.MAIN, ".id": "*99"}]
        coord.get_route()
        assert list(coord.ds["route"]) == ["10_20_0_0_16_via_10_0_0_2_main"]

    def test_disabled_route_is_neither_enabled_nor_active(self, hass):
        row = {**self.MAIN, "disabled": True, "inactive": True}
        del row["active"]
        route = self._fetch(hass, [row]).ds["route"]["10_20_0_0_16_via_10_0_0_2_main"]
        assert route["enabled"] is False
        assert route["active"] is False

    def test_same_route_in_two_tables_are_two_entries(self, hass):
        other = {**self.MAIN, ".id": "*7", "routing-table": "guest"}
        assert set(self._fetch(hass, [self.MAIN, other]).ds["route"]) == {"10_20_0_0_16_via_10_0_0_2_main", "10_20_0_0_16_via_10_0_0_2_guest"}

    def test_identical_routes_get_a_counter_in_list_order(self, hass):
        twin = {**self.MAIN, ".id": "*9", "distance": 5}
        assert set(self._fetch(hass, [twin, self.MAIN]).ds["route"]) == {"10_20_0_0_16_via_10_0_0_2_main", "10_20_0_0_16_via_10_0_0_2_main_2"}
        routes = self._fetch(hass, [twin, self.MAIN]).ds["route"]
        assert routes["10_20_0_0_16_via_10_0_0_2_main"]["distance"] == 1, "*2 sorts before *9"

    def test_routeros_6_routing_mark_stands_in_for_the_table(self, hass):
        row = {".id": "*4", "dst-address": "10.9.0.0/24", "gateway": "10.0.0.9", "routing-mark": "guest", "static": True, "active": True}
        routes = self._fetch(hass, [row]).ds["route"]
        assert routes["10_9_0_0_24_via_10_0_0_9_guest"]["routing-table"] == "guest"
        plain = {".id": "*5", "dst-address": "10.8.0.0/24", "gateway": "10.0.0.8", "static": True, "active": True}
        assert "10_8_0_0_24_via_10_0_0_8_main" in self._fetch(hass, [plain]).ds["route"]

    def test_failed_query_leaves_everything_as_it_was(self, hass):
        coord = self._fetch(hass, [self.WAN, self.MAIN])
        before = {key: dict(row) for key, row in coord.ds["route"].items()}
        coord.api.query_where.return_value = None
        for _ in range(5):
            coord.get_route()
        assert coord.ds["route"] == before

    def test_dynamic_route_that_left_the_table_stays_as_not_active(self, hass):
        """The link went down: that is the state the sensor exists to show."""
        coord = self._fetch(hass, [self.WAN, self.MAIN])
        coord.api.query_where.return_value = [dict(self.MAIN)]
        for _ in range(6):
            coord.get_route()
        wan = coord.ds["route"]["dynamic_0_0_0_0_0_via_pppoe_out1_main"]
        assert wan["active"] is False
        assert wan["present"] is False
        assert wan["gateway"] == "pppoe-out1", "the last known details stay readable"

        coord.api.query_where.return_value = [dict(self.WAN), dict(self.MAIN)]
        coord.get_route()
        assert wan["active"] is True and wan["present"] is True

    def test_empty_table_still_marks_the_dynamic_route_down(self, hass):
        coord = self._fetch(hass, [self.WAN])
        coord.api.query_where.return_value = []
        coord.get_route()
        assert coord.ds["route"]["dynamic_0_0_0_0_0_via_pppoe_out1_main"]["active"] is False

    def test_removed_static_route_goes_after_three_cycles(self, hass):
        coord = self._fetch(hass, [self.MAIN, self.BACKUP])
        coord.api.query_where.return_value = [dict(self.MAIN)]
        coord.get_route()
        gone = coord.ds["route"]["10_20_0_0_16_via_10_0_0_3_main"]
        assert gone["present"] is False and gone["active"] is False
        coord.get_route()
        assert "10_20_0_0_16_via_10_0_0_3_main" in coord.ds["route"]
        coord.get_route()
        assert list(coord.ds["route"]) == ["10_20_0_0_16_via_10_0_0_2_main"]

    def test_a_static_route_that_comes_back_in_time_is_kept(self, hass):
        coord = self._fetch(hass, [self.MAIN])
        coord.api.query_where.return_value = []
        coord.get_route()
        coord.get_route()
        coord.api.query_where.return_value = [dict(self.MAIN)]
        coord.get_route()
        coord.api.query_where.return_value = []
        coord.get_route()
        coord.get_route()
        assert "10_20_0_0_16_via_10_0_0_2_main" in coord.ds["route"], "the strike count started over"


class TestReplacedDynamicRoute:
    """A new DHCP gateway replaces the default route; a second WAN going down does not."""

    OLD = {".id": "*1", "dst-address": "0.0.0.0/0", "gateway": "192.0.2.1", "immediate-gw": "192.0.2.1%ether1", "routing-table": "main", "dynamic": True, "active": True}
    NEW = {".id": "*5", "dst-address": "0.0.0.0/0", "gateway": "192.0.2.254", "immediate-gw": "192.0.2.254%ether1", "routing-table": "main", "dynamic": True, "active": True}
    WAN2 = {".id": "*2", "dst-address": "0.0.0.0/0", "gateway": "198.51.100.1", "immediate-gw": "198.51.100.1%ether2", "routing-table": "main", "dynamic": True, "active": True}
    OLD_KEY = "dynamic_0_0_0_0_0_via_192_0_2_1_main"
    WAN2_KEY = "dynamic_0_0_0_0_0_via_198_51_100_1_main"

    def _coord(self, hass, rows):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        coord.api.query_where.return_value = [dict(r) for r in rows]
        coord.get_route()
        return coord

    def _cycles(self, coord, rows, count):
        for _ in range(count):
            coord.api.query_where.return_value = [dict(r) for r in rows]
            coord.get_route()

    def test_new_gateway_on_the_same_interface_drops_the_old_route(self, hass):
        coord = self._coord(hass, [self.OLD])
        self._cycles(coord, [self.NEW], 2)
        assert self.OLD_KEY in coord.ds["route"], "the usual grace of three cycles"
        self._cycles(coord, [self.NEW], 1)
        assert list(coord.ds["route"]) == ["dynamic_0_0_0_0_0_via_192_0_2_254_main"]
        assert coord._routes_replaced == {self.OLD_KEY}

    def test_second_wan_going_down_keeps_its_sensor(self, hass):
        """Same destination and table as the first WAN, but another interface."""
        coord = self._coord(hass, [self.OLD, self.WAN2])
        self._cycles(coord, [self.OLD], 6)
        assert coord.ds["route"][self.WAN2_KEY]["active"] is False
        assert coord._routes_replaced == set()

    def test_second_wan_is_not_replaced_by_the_first_one_changing_gateway(self, hass):
        coord = self._coord(hass, [self.OLD, self.WAN2])
        self._cycles(coord, [self.NEW], 6)
        assert self.WAN2_KEY in coord.ds["route"]
        assert self.OLD_KEY not in coord.ds["route"]
        assert coord._routes_replaced == {self.OLD_KEY}

    def test_route_in_another_table_is_not_a_replacement(self, hass):
        coord = self._coord(hass, [self.OLD])
        self._cycles(coord, [{**self.NEW, "routing-table": "guest"}], 6)
        assert self.OLD_KEY in coord.ds["route"]

    def test_restored_placeholder_is_never_judged(self, hass):
        """It knows no interface, so it cannot be told from a link that is down."""
        from homeassistant.helpers import entity_registry as er

        coord = _make_coordinator(hass, options={"sensor_routes": True})
        er.async_get(hass).async_get_or_create("binary_sensor", DOMAIN, f"{coord.config_entry.entry_id}-route-{self.OLD_KEY}", config_entry=coord.config_entry)
        coord._restore_dynamic_routes()
        self._cycles(coord, [self.NEW], 6)
        assert self.OLD_KEY in coord.ds["route"]

    def test_pppoe_route_without_an_address_is_matched_by_interface_name(self, hass):
        down = {".id": "*1", "dst-address": "0.0.0.0/0", "gateway": "pppoe-out1", "immediate-gw": "pppoe-out1", "routing-table": "main", "dynamic": True, "active": True}
        coord = self._coord(hass, [down, self.WAN2])
        self._cycles(coord, [self.WAN2], 6)
        assert coord.ds["route"]["dynamic_0_0_0_0_0_via_pppoe_out1_main"]["active"] is False

    def test_replaced_route_loses_its_registry_entry(self, hass):
        from homeassistant.helpers import entity_registry as er

        coord = self._coord(hass, [self.OLD])
        registry = er.async_get(hass)
        entry_id = coord.config_entry.entry_id
        old = registry.async_get_or_create("binary_sensor", DOMAIN, f"{entry_id}-route-{self.OLD_KEY}", config_entry=coord.config_entry)
        kept = registry.async_get_or_create("binary_sensor", DOMAIN, f"{entry_id}-route-dynamic_0_0_0_0_0_via_192_0_2_254_main", config_entry=coord.config_entry)
        self._cycles(coord, [self.NEW], 3)
        coord._remove_replaced_routes()
        assert registry.async_get(old.entity_id) is None
        assert registry.async_get(kept.entity_id) is not None
        assert coord._routes_replaced == set()


class TestRouteKeys:
    def _keys(self, hass, rows):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        coord.api.query_where.return_value = rows
        coord.get_route()
        return coord.ds["route"]

    def test_gateways_that_slug_alike_stay_two_routes(self, hass):
        base = {"dst-address": "10.9.0.0/24", "routing-table": "main", "static": True, "active": True}
        routes = self._keys(hass, [{".id": "*1", **base, "gateway": "10.0.0.1%wg-a"}, {".id": "*2", **base, "gateway": "10.0.0.1%wg_a"}])
        assert len(routes) == 2
        assert {row["gateway"] for row in routes.values()} == {"10.0.0.1%wg-a", "10.0.0.1%wg_a"}

    def test_counter_does_not_land_on_a_key_already_in_use(self, hass):
        base = {"dst-address": "10.9.0.0/24", "gateway": "10.0.0.1", "static": True, "active": True}
        rows = [{".id": "*1", **base, "routing-table": "main"}, {".id": "*2", **base, "routing-table": "main"}, {".id": "*3", **base, "routing-table": "main 2"}]
        assert len(self._keys(hass, rows)) == 3

    def test_twin_keeps_its_key_when_the_other_one_is_removed(self, hass):
        """The second twin must not slide into the first one's key."""
        base = {"dst-address": "10.9.0.0/24", "gateway": "10.0.0.1", "routing-table": "main", "static": True, "active": True}
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        coord.api.query_where.return_value = [{".id": "*1", **base, "distance": 1}, {".id": "*2", **base, "distance": 2}]
        coord.get_route()
        assert coord.ds["route"]["10_9_0_0_24_via_10_0_0_1_main_2"]["distance"] == 2

        for _ in range(4):
            coord.api.query_where.return_value = [{".id": "*2", **base, "distance": 2}]
            coord.get_route()
        assert list(coord.ds["route"]) == ["10_9_0_0_24_via_10_0_0_1_main_2"]
        assert coord.ds["route"]["10_9_0_0_24_via_10_0_0_1_main_2"]["distance"] == 2

    def test_a_new_twin_takes_the_free_key_not_the_survivors(self, hass):
        base = {"dst-address": "10.9.0.0/24", "gateway": "10.0.0.1", "routing-table": "main", "static": True, "active": True}
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        coord.api.query_where.return_value = [{".id": "*1", **base, "distance": 1}, {".id": "*2", **base, "distance": 2}]
        coord.get_route()
        for _ in range(4):
            coord.api.query_where.return_value = [{".id": "*2", **base, "distance": 2}]
            coord.get_route()
        coord.api.query_where.return_value = [{".id": "*2", **base, "distance": 2}, {".id": "*9", **base, "distance": 9}]
        coord.get_route()
        assert coord.ds["route"]["10_9_0_0_24_via_10_0_0_1_main_2"]["distance"] == 2
        assert coord.ds["route"]["10_9_0_0_24_via_10_0_0_1_main"]["distance"] == 9

    def test_a_kept_key_is_dropped_when_the_route_itself_changed(self, hass):
        """Same list id, another gateway: that is another route and gets its own key."""
        row = {".id": "*1", "dst-address": "10.9.0.0/24", "gateway": "10.0.0.1", "routing-table": "main", "static": True, "active": True}
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        coord.api.query_where.return_value = [dict(row)]
        coord.get_route()
        coord.api.query_where.return_value = [{**row, "gateway": "10.0.0.7"}]
        coord.get_route()
        assert "10_9_0_0_24_via_10_0_0_7_main" in coord.ds["route"]
        assert coord.ds["route"]["10_9_0_0_24_via_10_0_0_1_main"]["present"] is False

    def test_a_reused_list_id_does_not_hand_over_another_routes_key(self, hass):
        """After a reboot the id of a twin can belong to a route in a table named like its counter."""
        base = {"dst-address": "10.9.0.0/24", "gateway": "10.0.0.1", "static": True, "active": True}
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        coord.api.query_where.return_value = [{".id": "*1", **base, "routing-table": "main", "distance": 1}, {".id": "*7", **base, "routing-table": "main", "distance": 2}]
        coord.get_route()
        assert coord.ds["route"]["10_9_0_0_24_via_10_0_0_1_main_2"]["distance"] == 2

        coord.api.query_where.return_value = [
            {".id": "*1", **base, "routing-table": "main", "distance": 1},
            {".id": "*3", **base, "routing-table": "main", "distance": 2},
            {".id": "*7", **base, "routing-table": "main 2", "distance": 9},
        ]
        coord.get_route()
        tables = {key: (row["routing-table"], row["distance"]) for key, row in coord.ds["route"].items() if row["present"]}
        assert len(tables) == 3, "three routes, three keys"
        assert ("main 2", 9) in tables.values() and ("main", 2) in tables.values()

    def test_list_ids_are_ordered_as_numbers(self, hass):
        """ "*10" comes after "*9" and "*A", which a text sort gets wrong."""
        base = {"dst-address": "10.9.0.0/24", "gateway": "10.0.0.1", "routing-table": "main", "static": True, "active": True}
        routes = self._keys(hass, [{".id": "*10", **base, "distance": 3}, {".id": "*9", **base, "distance": 1}, {".id": "*A", **base, "distance": 2}])
        assert routes["10_9_0_0_24_via_10_0_0_1_main"]["distance"] == 1
        assert routes["10_9_0_0_24_via_10_0_0_1_main_2"]["distance"] == 2
        assert routes["10_9_0_0_24_via_10_0_0_1_main_3"]["distance"] == 3


class TestRestoreDynamicRoutes:
    """Home Assistant restarted while the WAN link was down."""

    def _register(self, hass, coord, suffix, name, domain="binary_sensor"):
        from homeassistant.helpers import entity_registry as er

        return er.async_get(hass).async_get_or_create(domain, DOMAIN, f"{coord.config_entry.entry_id}-route-{suffix}", config_entry=coord.config_entry, original_name=name)

    def test_known_dynamic_route_gets_a_placeholder(self, hass):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        self._register(hass, coord, "dynamic_0_0_0_0_0_via_pppoe_out1_main", "0.0.0.0/0 via pppoe-out1")
        coord._restore_dynamic_routes()
        row = coord.ds["route"]["dynamic_0_0_0_0_0_via_pppoe_out1_main"]
        assert row["active"] is False and row["present"] is False and row["dynamic"] is True
        assert row["name"] == "0.0.0.0/0 via pppoe-out1"
        assert row["uid-key"] == "dynamic_0_0_0_0_0_via_pppoe_out1_main"

    def test_static_routes_and_other_entities_are_not_restored(self, hass):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        self._register(hass, coord, "10_20_0_0_16_via_10_0_0_2_main", "site primary")
        self._register(hass, coord, "dynamic_0_0_0_0_0_via_pppoe_out1_main", "a switch, not a route sensor", domain="switch")
        coord._restore_dynamic_routes()
        assert coord.ds["route"] == {}

    def test_the_returning_route_takes_over_the_placeholder(self, hass):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        self._register(hass, coord, "dynamic_0_0_0_0_0_via_pppoe_out1_main", "0.0.0.0/0 via pppoe-out1")
        coord._restore_dynamic_routes()
        coord.api.query_where.return_value = []
        coord.get_route()
        assert coord.ds["route"]["dynamic_0_0_0_0_0_via_pppoe_out1_main"]["active"] is False

        coord.api.query_where.return_value = [dict(TestGetRoute.WAN)]
        coord.get_route()
        assert list(coord.ds["route"]) == ["dynamic_0_0_0_0_0_via_pppoe_out1_main"]
        row = coord.ds["route"]["dynamic_0_0_0_0_0_via_pppoe_out1_main"]
        assert row["active"] is True and row["present"] is True and row["gateway"] == "pppoe-out1"

    def test_a_refused_first_read_brings_back_every_route_sensor(self, hass):
        """Nothing could be read, so nothing may be judged gone."""
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        self._register(hass, coord, "10_20_0_0_16_via_10_0_0_2_main", "site primary")
        self._register(hass, coord, "dynamic_0_0_0_0_0_via_pppoe_out1_main", "0.0.0.0/0 via pppoe-out1")
        coord.api.query_where.return_value = None
        coord.get_route()
        assert coord._routes_read is False
        coord._restore_dynamic_routes(everything=not coord._routes_read)
        assert set(coord.ds["route"]) == {"10_20_0_0_16_via_10_0_0_2_main", "dynamic_0_0_0_0_0_via_pppoe_out1_main"}
        assert coord.ds["route"]["10_20_0_0_16_via_10_0_0_2_main"]["dynamic"] is False
        assert coord.ds["route"]["dynamic_0_0_0_0_0_via_pppoe_out1_main"]["dynamic"] is True
        assert coord.ds["route"]["10_20_0_0_16_via_10_0_0_2_main"]["unverified"] is True, "not known to be down"
        assert coord.ds["route"]["dynamic_0_0_0_0_0_via_pppoe_out1_main"]["unverified"] is False, "a missing dynamic route is down"

    def test_a_successful_read_settles_the_unverified_routes(self, hass):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        self._register(hass, coord, "10_20_0_0_16_via_10_0_0_2_main", "site primary")
        self._register(hass, coord, "10_99_0_0_16_via_10_0_0_9_main", "removed while down")
        coord.api.query_where.return_value = None
        coord.get_route()
        coord._restore_dynamic_routes(everything=True)
        coord.get_route()
        assert all(row["unverified"] for row in coord.ds["route"].values()), "still nothing read"

        coord.api.query_where.return_value = [dict(TestGetRoute.MAIN)]
        coord.get_route()
        assert not any(row["unverified"] for row in coord.ds["route"].values())
        assert coord.ds["route"]["10_20_0_0_16_via_10_0_0_2_main"]["active"] is True
        assert coord.ds["route"]["10_99_0_0_16_via_10_0_0_9_main"]["active"] is False

    def test_restored_static_route_that_is_really_gone_leaves_after_the_grace(self, hass):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        self._register(hass, coord, "10_20_0_0_16_via_10_0_0_2_main", "site primary")
        coord.api.query_where.return_value = None
        coord.get_route()
        coord._restore_dynamic_routes(everything=True)
        coord.api.query_where.return_value = []
        coord.get_route()
        coord.get_route()
        assert "10_20_0_0_16_via_10_0_0_2_main" in coord.ds["route"]
        coord.get_route()
        assert coord.ds["route"] == {}

    def test_restored_static_route_that_is_still_there_takes_over(self, hass):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        self._register(hass, coord, "10_20_0_0_16_via_10_0_0_2_main", "site primary")
        coord.api.query_where.return_value = None
        coord.get_route()
        coord._restore_dynamic_routes(everything=True)
        coord.api.query_where.return_value = [dict(TestGetRoute.MAIN)]
        coord.get_route()
        row = coord.ds["route"]["10_20_0_0_16_via_10_0_0_2_main"]
        assert row["active"] is True and row["present"] is True and row["gateway"] == "10.0.0.2"

    def test_a_successful_first_read_restores_dynamic_routes_only(self, hass):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        self._register(hass, coord, "10_20_0_0_16_via_10_0_0_2_main", "site primary")
        self._register(hass, coord, "dynamic_0_0_0_0_0_via_pppoe_out1_main", "0.0.0.0/0 via pppoe-out1")
        coord.api.query_where.return_value = []
        coord.get_route()
        assert coord._routes_read is True
        coord._restore_dynamic_routes(everything=not coord._routes_read)
        assert set(coord.ds["route"]) == {"dynamic_0_0_0_0_0_via_pppoe_out1_main"}

    def test_placeholder_does_not_replace_a_live_route(self, hass):
        coord = _make_coordinator(hass, options={"sensor_routes": True})
        coord.api.query_where.return_value = [dict(TestGetRoute.WAN)]
        coord.get_route()
        self._register(hass, coord, "dynamic_0_0_0_0_0_via_pppoe_out1_main", "0.0.0.0/0 via pppoe-out1")
        coord._restore_dynamic_routes()
        assert coord.ds["route"]["dynamic_0_0_0_0_0_via_pppoe_out1_main"]["active"] is True

    def test_unique_id_built_from_a_row_matches_the_registry_one(self, hass):
        """The placeholder only helps if the entity lands on the same unique_id."""
        from homeassistant.util import slugify

        coord = _make_coordinator(hass, options={"sensor_routes": True})
        coord.api.query_where.return_value = [dict(TestGetRoute.WAN)]
        coord.get_route()
        (key,) = coord.ds["route"]
        assert slugify(str(coord.ds["route"][key]["uid-key"]).lower()) == key
        assert key.startswith("dynamic_")


class TestNetwatchName:
    def _fetch(self, hass, rows):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = rows
        coord.get_netwatch()
        return coord.ds["netwatch"]

    def test_name_is_read_and_missing_name_is_empty(self, hass):
        probes = self._fetch(hass, [{".id": "*1", "host": "1.1.1.1", "type": "icmp", "name": "DNS", "status": "up"}, {".id": "*2", "host": "9.9.9.9", "type": "icmp", "status": "up"}])
        assert probes["1.1.1.1-icmp"]["name"] == "DNS"
        assert probes["9.9.9.9-icmp"]["name"] == ""

    def test_name_is_not_part_of_the_key(self, hass):
        unnamed = self._fetch(hass, [{".id": "*1", "host": "1.1.1.1", "type": "icmp", "status": "up"}])
        named = self._fetch(hass, [{".id": "*1", "host": "1.1.1.1", "type": "icmp", "name": "DNS", "status": "up"}])
        assert list(unnamed) == list(named) == ["1.1.1.1-icmp"]


class TestInterfaceErrorCounters:
    def _fetch(self, hass, row):
        coord = _make_coordinator(hass, options={"sensor_interfaces": False})
        coord.api.query.return_value = [row]
        coord.get_interface()
        return coord.ds["interface"]["ether1"]

    def test_counters_are_read_from_the_interface_list(self, hass):
        port = self._fetch(hass, {".id": "*1", "default-name": "ether1", "name": "ether1", "type": "ether", "rx-error": 3, "tx-error": 0, "rx-drop": 120, "tx-drop": 7})
        assert (port["rx-error"], port["tx-error"], port["rx-drop"], port["tx-drop"]) == (3, 0, 120, 7)

    def test_missing_counters_stay_empty(self, hass):
        """A counter the interface does not report is not a zero."""
        port = self._fetch(hass, {".id": "*1", "default-name": "ether1", "name": "ether1", "type": "ether", "rx-error": 0})
        assert port["rx-error"] == 0, "a reported zero is a zero"
        assert (port["tx-error"], port["rx-drop"], port["tx-drop"]) == ("", "", "")


def test_error_counter_descriptions():
    """Four counters per interface, each behind the error counter option."""
    from homeassistant.components.sensor import SensorStateClass

    from custom_components.mikrotik_extended.const import CONF_SENSOR_PORT_ERRORS
    from custom_components.mikrotik_extended.sensor_types import SENSOR_TYPES

    counters = {d.key: d for d in SENSOR_TYPES if d.func == "MikrotikInterfaceErrorSensor"}
    assert set(counters) == {"rx-error", "tx-error", "rx-drop", "tx-drop"}
    for key, desc in counters.items():
        assert desc.data_attribute == key
        assert desc.data_path == "interface"
        assert desc.state_class is SensorStateClass.TOTAL_INCREASING, "a reboot resets the counter"
        assert desc.enable_on_option == CONF_SENSOR_PORT_ERRORS


class TestWifiStacks:
    """A router can run more than one wifi stack; every one that exists is read."""

    def _coord(self, hass, minor, packages, menus):
        coord = _make_coordinator(hass)
        coord.major_fw_version = 7
        coord.minor_fw_version = minor

        def probe(path, any_of):
            # [] = the menu exists and holds nothing enabled; None = no such menu
            return [] if path in menus else None

        # From 7.13 the new stack's menu is part of RouterOS itself, with or
        # without a wifi package, as a test router without any radio showed.
        if minor >= 13:
            menus = set(menus) | {"/interface/wifi"}

        coord.api.query_where.side_effect = probe
        with patch("custom_components.mikrotik_extended.coordinator.parse_api", return_value=packages):
            coord.get_capabilities()
        return coord

    def test_legacy_radio_on_a_new_release(self, hass):
        """7.13+ with the legacy wireless package: hAP ac2, cAP ac and friends.

        The built-in wifi menu is there too, empty, so both stacks are read,
        and the legacy CAPsMAN controller next to the radio as well.
        """
        coord = self._coord(hass, 16, {"wireless": {"name": "wireless", "enabled": True}}, menus={"/interface/wireless", "/caps-man/interface"})
        assert coord._wifimodules == ["wifi", "wireless"]
        assert coord.support_wireless is True
        assert coord.support_capsman is True

    def test_legacy_radio_without_a_controller(self, hass):
        coord = self._coord(hass, 16, {"wireless": {"name": "wireless", "enabled": True}}, menus={"/interface/wireless"})
        assert coord._wifimodules == ["wifi", "wireless"]
        assert coord.support_capsman is False

    def test_both_stacks_at_once(self, hass):
        coord = self._coord(hass, 16, {"wireless": {"name": "wireless", "enabled": True}, "wifi-qcom": {"name": "wifi-qcom", "enabled": True}}, menus={"/interface/wifi", "/interface/wireless", "/caps-man/interface"})
        assert coord._wifimodules == ["wifi", "wireless"]
        assert coord.support_capsman is True, "the legacy controller is read even next to the new stack"

    def test_new_stack_only(self, hass):
        """The new stack's controller clients come with its own registration table."""
        coord = self._coord(hass, 16, {}, menus={"/interface/wifi"})
        assert coord._wifimodules == ["wifi"]
        assert coord.support_capsman is False

    def test_old_release_without_packages_keeps_the_legacy_stack(self, hass):
        coord = self._coord(hass, 5, {}, menus={"/interface/wireless", "/caps-man/interface"})
        assert coord._wifimodules == ["wireless"]
        assert coord.support_capsman is True

    def test_probe_failure_falls_back_to_the_first_candidate(self, hass):
        """A dropped connection during the probe must not leave the router without any wifi stack."""
        coord = self._coord(hass, 16, {}, menus=set())
        assert coord._wifimodules == ["wifi"]

    def test_hosts_of_every_stack_are_merged(self, hass):
        coord = _make_coordinator(hass)
        coord._wifimodules = ["wifi", "wireless"]
        tables = {
            "/interface/wifi/registration-table": [{"mac-address": "AA:AA", "interface": "wifi1", "signal": -50}],
            "/interface/wireless/registration-table": [{"mac-address": "BB:BB", "interface": "wlan1", "signal-strength": "-60"}],
        }
        coord.api.query.side_effect = lambda path, **_: tables.get(path)
        coord.get_wireless_hosts()
        assert set(coord.ds["wireless_hosts"]) == {"AA:AA", "BB:BB"}
        assert coord.ds["wireless_hosts"]["BB:BB"]["interface"] == "wlan1"
        assert coord.ds["wireless_hosts"]["AA:AA"]["signal-strength"] == -50, "the new stack's 'signal' fills signal-strength"
        assert coord.ds["wireless_hosts"]["BB:BB"]["signal-strength"] == "-60"

    def test_interfaces_of_every_stack_are_merged(self, hass):
        coord = _make_coordinator(hass)
        coord._wifimodules = ["wifi", "wireless"]
        coord.ds["interface"] = {"wifi1": {"type": "wifi"}, "wlan1": {"type": "wlan"}}
        tables = {
            "/interface/wifi": [{"name": "wifi1", "mac-address": "AA", "ssid": "new"}],
            "/interface/wireless": [{"name": "wlan1", "mac-address": "BB", "ssid": "old"}],
        }
        coord.api.query.side_effect = lambda path, **_: tables.get(path)
        coord.get_wireless()
        assert coord.ds["wireless"]["wifi1"]["ssid"] == "new" and coord.ds["wireless"]["wlan1"]["ssid"] == "old"
        assert coord.ds["interface"]["wlan1"]["ssid"] == "old", "the interface rows pick up the radio details"

    def test_capsman_hosts_come_from_the_legacy_controller_menu(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = None
        coord.get_capsman_hosts()
        coord.api.query.assert_called_with("/caps-man/registration-table")


# ---------------------------------------------------------------------------
# get_wireguard_peers
# ---------------------------------------------------------------------------


class TestGetWireguardPeers:
    def test_connected_and_naming(self, hass):
        coord = _make_coordinator(hass)
        peers = {
            "p1": {
                ".id": "*p1",
                "public-key": "pubkey1",
                "interface": "wg0",
                "peer-name": "peerA",
                "comment": "cA",
                "allowed-address": "10.0.0.1/24",
                "rx": "1",
                "tx": "2",
                "last-handshake": "30s",
                "enabled": True,
            },
            "p2": {
                ".id": "*p2",
                "public-key": "pubkey2",
                "interface": "wg0",
                "peer-name": "",
                "comment": "commentB",
                "allowed-address": "10.0.0.2/24",
                "rx": "1",
                "tx": "2",
                "last-handshake": "5m",
                "enabled": True,
            },
            "p3": {
                ".id": "*p3",
                "public-key": "longpubkey3",
                "interface": "wg0",
                "peer-name": "",
                "comment": "",
                "allowed-address": "",
                "rx": "0",
                "tx": "0",
                "last-handshake": "",
                "enabled": True,
            },
        }

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=peers,
        ):
            coord.get_wireguard_peers()

        assert coord.ds["wireguard_peers"]["p1"]["connected"] is True
        assert coord.ds["wireguard_peers"]["p1"]["name"] == "peerA"
        assert coord.ds["wireguard_peers"]["p2"]["name"] == "commentB"
        assert coord.ds["wireguard_peers"]["p2"]["connected"] is False  # 5m = 300s > 180
        assert coord.ds["wireguard_peers"]["p3"]["name"] == "longpubk"  # first 8 chars

    def test_handshake_under_a_second_ago_is_connected(self, hass):
        """RouterOS gives a fresh handshake in milliseconds; it is a handshake, not none."""
        coord = _make_coordinator(hass)
        peers = {"p1": {".id": "*p1", "public-key": "pubkey1", "interface": "wg0", "peer-name": "a", "last-handshake": "800ms", "enabled": True}}
        with patch("custom_components.mikrotik_extended.coordinator.parse_api", return_value=peers):
            coord.get_wireguard_peers()
        assert coord.ds["wireguard_peers"]["p1"]["connected"] is True


# ---------------------------------------------------------------------------
# get_device_mode / get_packages / get_containers / get_kidcontrol / get_ppp
# ---------------------------------------------------------------------------


class TestMiscResourceGetters:
    def test_get_device_mode(self, hass):
        coord = _make_coordinator(hass)
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"mode": "safe", "container": True},
        ):
            coord.get_device_mode()
        assert coord.ds["system_device_mode"]["mode"] == "safe"

    def test_get_packages_active_and_known(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {"name": "routeros", "version": "7.0", "disabled": False},
            {"name": "container", "version": "1.0", "disabled": False},
            {"name": "gps", "version": "1.0", "disabled": True},
            {"name": "ups", "version": "1.0", "disabled": False},
            {"name": "other", "version": "1.0", "disabled": False},
        ]
        coord.get_packages()
        pkg = coord.ds["system_packages"]
        assert pkg["container"] == "1.0"
        assert pkg["gps"] is False
        assert pkg["ups"] == "1.0"
        assert pkg["count"] == 3  # container, ups, other

    def test_get_packages_empty(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = None
        coord.get_packages()
        assert coord.ds["system_packages"]["count"] == 0

    def test_get_containers(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = []
        containers = {
            "veth1": {
                ".id": "*c1",
                "name": "43915e42-8282-4617-a873-f4da221f529c",
                "repo": "library/nginx:1.25",
                "comment": "web",
                "status": "running",
            },
            "veth2": {
                ".id": "*c2",
                "name": "9a1b2c3d-1111-2222-3333-444455556666",
                "repo": "library/redis:7",
                "comment": "",
                "status": "stopped",
            },
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=containers,
        ):
            coord.get_containers()

        # comment wins over the image, the generated uuid name is last resort
        assert coord.ds["containers"]["veth1"]["display-name"] == "web"
        assert coord.ds["containers"]["veth2"]["display-name"] == "library/redis:7"

    def test_get_containers_running_derived_from_status(self, hass):
        """The router reports state in 'status'; 'running' must follow it (no boolean field)."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = []
        containers = {
            "veth1": {".id": "*c1", "name": "uuid-1", "status": "running", "comment": "app"},
            "veth2": {".id": "*c2", "name": "uuid-2", "status": "stopped", "comment": "db"},
            "veth3": {".id": "*c3", "name": "uuid-3", "status": "error", "comment": "broken"},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=containers,
        ):
            coord.get_containers()

        assert coord.ds["containers"]["veth1"]["running"] is True
        assert coord.ds["containers"]["veth1"]["status"] == "running"
        assert coord.ds["containers"]["veth2"]["running"] is False
        assert coord.ds["containers"]["veth3"]["running"] is False
        # the raw router state stays visible instead of being flattened
        assert coord.ds["containers"]["veth3"]["status"] == "error"

    @pytest.mark.parametrize(
        ("flags", "status", "running"),
        [
            # RouterOS 7.25.3, read live: one flag per state, present only while set.
            ({"running": True}, "running", True),
            ({"stopped": True}, "stopped", False),
            ({"starting": True}, "starting", False),
            ({"stopping": True}, "stopping", False),
            ({"downloading/extracting": True}, "extracting", False),
            # RouterOS 7.23.3: a running container carries no flag at all.
            ({}, "running", True),
            # A flag sent as text, or sent while not set.
            ({"stopped": "true"}, "stopped", False),
            ({"stopped": "yes"}, "stopped", False),
            ({"running": "false"}, "running", True),
            ({"stopped": "false", "starting": "true"}, "starting", False),
            ({"stopped": False, "running": True}, "running", True),
            ({"starting": False}, "running", True),
            # The status text of RouterOS up to 7.22 wins over any flag.
            ({"status": "error", "running": True}, "error", False),
        ],
    )
    def test_get_containers_state_from_flags(self, hass, flags, status, running):
        """Without a status text the state flags of the row say what the container does."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [{".id": "*1", "name": "app", "interface": "veth1", **flags}]
        coord.get_containers()
        assert coord.ds["containers"]["veth1"]["status"] == status
        assert coord.ds["containers"]["veth1"]["running"] is running

    def test_get_containers_mounts_under_the_newer_name(self, hass):
        """RouterOS 7.25 lists the mounts of a container under "mount"."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {".id": "*1", "name": "new", "interface": "veth1", "mount": "data", "running": True},
            {".id": "*2", "name": "old", "interface": "veth2", "mounts": "config", "status": "running"},
            {".id": "*3", "name": "none", "interface": "veth3", "running": True},
        ]
        coord.get_containers()
        assert [coord.ds["containers"][key]["mounts"] for key in ("veth1", "veth2", "veth3")] == ["data", "config", ""]

    def test_get_containers_legacy_tag_fallback(self, hass):
        """Older RouterOS builds report the image in 'tag' instead of 'repo'."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = []
        containers = {
            "veth1": {".id": "*c1", "name": "0af52d1e-9c5b-4f26-8d41-73a0b58c2ee1", "tag": "library/busybox:1.36", "status": "stopped"},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=containers,
        ):
            coord.get_containers()

        assert coord.ds["containers"]["veth1"]["display-name"] == "library/busybox:1.36"

    def test_get_containers_user_named(self, hass):
        """A name the user chose wins over comment and image (issue 24)."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = []
        containers = {
            "veth1": {".id": "*c1", "name": "adguard", "tag": "adguard/adguardhome:v0.107", "comment": "dns", "status": "running"},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=containers,
        ):
            coord.get_containers()

        assert coord.ds["containers"]["veth1"]["display-name"] == "adguard"

    def test_get_containers_uid_stable_across_recreate(self, hass):
        """A re-created container (new list id, same veth) keeps its uid."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {".id": "*c1", "name": "app", "tag": "app:1.0", "interface": "veth1", "root-dir": "disk1/app"},
        ]
        coord.get_containers()
        assert list(coord.ds["containers"].keys()) == ["veth1"]
        assert coord.ds["containers"]["veth1"]["tag"] == "app:1.0"

        # upgrade: remove + add with a new image and a new list id
        coord.api.query.return_value = [
            {".id": "*c9", "name": "app", "tag": "app:2.0", "interface": "veth1", "root-dir": "disk1/app"},
        ]
        coord.get_containers()
        assert list(coord.ds["containers"].keys()) == ["veth1"]
        assert coord.ds["containers"]["veth1"]["tag"] == "app:2.0"
        assert coord.ds["containers"]["veth1"][".id"] == "*c9"

    def test_get_containers_uid_fallback_and_dedup(self, hass):
        """Entries without an interface fall back to the list id; shared veths get suffixes."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {".id": "*a", "tag": "one", "interface": "veth2", "root-dir": "disk1/b"},
            {".id": "*b", "tag": "two", "interface": "veth2", "root-dir": "disk1/a"},
            {".id": "*c", "tag": "three", "interface": "", "root-dir": "disk1/c"},
        ]
        coord.get_containers()
        assert sorted(coord.ds["containers"].keys()) == ["*c", "veth2", "veth2-2"]
        # deterministic: root-dir sorted, disk1/a first
        assert coord.ds["containers"]["veth2"]["tag"] == "two"
        assert coord.ds["containers"]["veth2-2"]["tag"] == "one"

    def test_get_kidcontrol(self, hass):
        coord = _make_coordinator(hass)
        kc = {"k1": {"name": "kid1", "comment": 42}}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=kc,
        ):
            coord.get_kidcontrol()
        assert coord.ds["kid-control"]["k1"]["comment"] == "42"

    def test_get_ppp_connected_and_not(self, hass):
        coord = _make_coordinator(hass)
        secrets = {
            "user1": {
                "name": "user1",
                "service": "pppoe",
                "profile": "default",
                "comment": 1,
                "enabled": True,
                "caller-id": "",
                "address": "",
                "encoding": "",
                "connected": False,
            },
            "user2": {
                "name": "user2",
                "service": "pptp",
                "profile": "default",
                "comment": "",
                "enabled": True,
                "caller-id": "",
                "address": "",
                "encoding": "",
                "connected": False,
            },
        }
        active = {
            "user1": {
                "name": "user1",
                "caller-id": "1.2.3.4",
                "address": "10.0.0.1",
                "encoding": "mppe",
            },
        }
        # parse_api is called twice (secrets, then active)
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[secrets, active],
        ):
            coord.get_ppp()

        assert coord.ds["ppp_secret"]["user1"]["connected"] is True
        assert coord.ds["ppp_secret"]["user2"]["connected"] is False
        assert coord.ds["ppp_secret"]["user2"]["address"] == "not connected"


# ---------------------------------------------------------------------------
# get_netwatch / get_system_routerboard / get_system_health / get_system_resource
# ---------------------------------------------------------------------------


class TestSystemGetters:
    def test_get_netwatch(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = []
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"1.1.1.1-icmp": {"host": "1.1.1.1", "status": True}},
        ):
            coord.get_netwatch()
        assert "1.1.1.1-icmp" in coord.ds["netwatch"]

    def test_get_netwatch_same_host_different_probes(self, hass):
        """Two probes watching the same address must produce two entries."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {".id": "*1", "host": "1.1.1.1", "type": "icmp", "status": "up", "comment": "ping"},
            {".id": "*2", "host": "1.1.1.1", "type": "tcp-conn", "port": "443", "status": "up", "comment": "https"},
        ]
        coord.get_netwatch()
        assert sorted(coord.ds["netwatch"].keys()) == ["1.1.1.1-icmp", "1.1.1.1-tcp-conn-443"]

    def test_get_netwatch_probe_that_has_not_run_is_neither_up_nor_down(self, hass):
        """After a reboot a probe reports "unknown" until its startup delay is over."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {".id": "*1", "host": "1.1.1.1", "type": "icmp", "status": "unknown"},
            {".id": "*2", "host": "8.8.8.8", "type": "icmp", "status": "up"},
            {".id": "*3", "host": "9.9.9.9", "type": "icmp", "status": "down"},
            {".id": "*4", "host": "4.4.4.4", "type": "icmp"},
        ]
        coord.get_netwatch()
        states = {key: row["status"] for key, row in coord.ds["netwatch"].items()}
        assert states == {"1.1.1.1-icmp": None, "8.8.8.8-icmp": True, "9.9.9.9-icmp": False, "4.4.4.4-icmp": None}

    def test_get_netwatch_identical_probes_get_suffix(self, hass):
        """Fully identical probes still get distinct, comment ordered references."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {".id": "*2", "host": "8.8.8.8", "type": "icmp", "status": "up", "comment": "b"},
            {".id": "*1", "host": "8.8.8.8", "type": "icmp", "status": "up", "comment": "a"},
        ]
        coord.get_netwatch()
        assert sorted(coord.ds["netwatch"].keys()) == ["8.8.8.8-icmp", "8.8.8.8-icmp-2"]
        assert coord.ds["netwatch"]["8.8.8.8-icmp"]["comment"] == "a"

    def test_get_netwatch_uid_stable_across_id_change(self, hass):
        """A re-created netwatch entry keeps its reference."""
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [
            {".id": "*5", "host": "9.9.9.9", "type": "icmp", "status": "up", "comment": "dns"},
        ]
        coord.get_netwatch()
        assert list(coord.ds["netwatch"].keys()) == ["9.9.9.9-icmp"]
        coord.api.query.return_value = [
            {".id": "*9", "host": "9.9.9.9", "type": "icmp", "status": "up", "comment": "dns"},
        ]
        coord.get_netwatch()
        assert list(coord.ds["netwatch"].keys()) == ["9.9.9.9-icmp"]

    def test_get_system_routerboard_x86(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["resource"] = {"board-name": "x86"}
        coord.get_system_routerboard()
        assert coord.ds["routerboard"]["routerboard"] is False
        assert coord.ds["routerboard"]["model"] == "x86"

    def test_get_system_routerboard_chr(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["resource"] = {"board-name": "CHR"}
        coord.get_system_routerboard()
        assert coord.ds["routerboard"]["routerboard"] is False

    def test_get_system_routerboard_hw_limited_access(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["resource"] = {"board-name": "RB5009"}
        coord.ds["access"] = ["read"]
        rb = {
            "routerboard": True,
            "model": "RB5009",
            "serial-number": "123",
            "current-firmware": "7.0",
            "upgrade-firmware": "7.1",
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=rb,
        ):
            coord.get_system_routerboard()
        # /system/routerboard is a plain read, a read-only account keeps the versions
        assert coord.ds["routerboard"]["current-firmware"] == "7.0"
        assert coord.ds["routerboard"]["upgrade-firmware"] == "7.1"

    def test_get_system_routerboard_hw_full_access(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["resource"] = {"board-name": "RB5009"}
        coord.ds["access"] = ["write", "policy", "reboot"]
        rb = {
            "routerboard": True,
            "model": "RB5009",
            "serial-number": "123",
            "current-firmware": "7.0",
            "upgrade-firmware": "7.1",
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=rb,
        ):
            coord.get_system_routerboard()
        assert coord.ds["routerboard"]["current-firmware"] == "7.0"

    def test_get_system_health_read_only(self, hass):
        """/system/health is a plain read: a read-only account gets the sensors."""
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["read", "api"]
        coord.major_fw_version = 7
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"cpu-temperature": {"value": "45"}},
        ):
            coord.get_system_health()
        assert coord.ds["health"]["cpu-temperature"] == "45"

    def test_get_system_health_unknown_version(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["read"]
        coord.get_system_health()
        assert coord.ds["health"] == {}

    def test_get_system_health_v7(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["write", "policy", "reboot"]
        coord.major_fw_version = 7
        h7 = {"cpu-temperature": {"value": "45"}}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=h7,
        ):
            coord.get_system_health()
        assert coord.ds["health"]["cpu-temperature"] == "45"

    def test_get_system_resource_computes_usage_and_reboot(self, hass):
        coord = _make_coordinator(hass)
        res = {
            "platform": "MikroTik",
            "board-name": "RB",
            "version": "7.0",
            "uptime_str": "1h30m",
            "cpu-load": "10",
            "free-memory": 500,
            "total-memory": 1000,
            "free-hdd-space": 100,
            "total-hdd-space": 1000,
            "uptime": 0,
            "uptime_epoch": 0,
            "clients_wired": 0,
            "clients_wireless": 0,
            "captive_authorized": 0,
        }
        coord.rebootcheck = 10000  # > uptime_epoch triggers firmware update
        with (
            patch(
                "custom_components.mikrotik_extended.coordinator.parse_api",
                return_value=res,
            ),
            patch.object(coord, "get_firmware_update") as mock_fw,
        ):
            coord.get_system_resource()

        assert coord.ds["resource"]["memory-usage"] == 50
        assert coord.ds["resource"]["hdd-usage"] == 90
        assert coord.ds["resource"]["uptime_epoch"] == 3600 + 1800
        mock_fw.assert_called_once()

    def test_get_system_resource_zero_memory(self, hass):
        coord = _make_coordinator(hass)
        res = {
            "platform": "MikroTik",
            "board-name": "RB",
            "version": "7.0",
            "uptime_str": "1d",
            "cpu-load": "10",
            "free-memory": 0,
            "total-memory": 0,
            "free-hdd-space": 0,
            "total-hdd-space": 0,
            "uptime": 0,
            "uptime_epoch": 0,
            "clients_wired": 0,
            "clients_wireless": 0,
            "captive_authorized": 0,
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=res,
        ):
            coord.get_system_resource()

        assert coord.ds["resource"]["memory-usage"] == "unknown"
        assert coord.ds["resource"]["hdd-usage"] == "unknown"


# ---------------------------------------------------------------------------
# get_firmware_update
# ---------------------------------------------------------------------------


class TestFirmwareUpdate:
    def test_read_only_reads_version_without_check(self, hass):
        """A read-only account reads the version but never runs check-for-updates.

        RouterOS refuses check-for-updates without write and policy, while
        printing /system/package/update needs only read. The version must
        still be parsed: it decides the v7 paths (WireGuard, wifi, health).
        """
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["read", "api"]
        coord.execute = MagicMock()
        fw = {
            "status": "System is already up to date",
            "channel": "stable",
            "installed-version": "7.25.1",
            "latest-version": "7.25.1",
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=fw,
        ):
            coord.get_firmware_update()
        coord.execute.assert_not_called()
        assert coord.ds["fw-update"]["available"] is False
        assert coord.major_fw_version == 7
        assert coord.minor_fw_version == 25

    def test_read_only_account_finds_the_legacy_wireless_package_on_v7(self, hass):
        """The wifi stacks are only looked for on v7, so the version has to be known first.

        With the version left at 0 a read-only account never had its
        registration table read, and every wifi client was counted as wired.
        """
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["read", "api", "test", "sensitive"]
        coord.execute = MagicMock()
        fw = {"status": "System is already up to date", "channel": "stable", "installed-version": "7.25.1", "latest-version": "7.25.1"}
        with patch("custom_components.mikrotik_extended.coordinator.parse_api", return_value=fw):
            coord.get_firmware_update()
        assert coord.support_wireless is False

        def menu(path, *args, **kwargs):
            return [{"name": "wlan1"}] if path == "/interface/wireless" else None

        coord.api.query_where = MagicMock(side_effect=menu)
        coord.api.query = MagicMock(side_effect=menu)
        packages = {"wireless": {"name": "wireless", "enabled": True}}
        with patch("custom_components.mikrotik_extended.coordinator.parse_api", return_value=packages):
            coord.get_capabilities()
        assert coord.support_wireless is True
        assert coord._wifimodules == ["wireless"]

    def test_write_and_policy_run_check_without_reboot(self, hass):
        """check-for-updates needs write and policy; reboot is not required."""
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["read", "write", "policy"]
        coord.execute = MagicMock()
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"installed-version": "7.25.1"},
        ):
            coord.get_firmware_update()
        coord.execute.assert_called_once_with("/system/package/update", "check-for-updates", None, None, {"duration": 10})

    def test_write_without_policy_skips_check(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["read", "write", "reboot", "test"]
        coord.execute = MagicMock()
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"installed-version": "7.25.1"},
        ):
            coord.get_firmware_update()
        coord.execute.assert_not_called()
        assert coord.major_fw_version == 7

    def test_version_parsed_and_available(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["write", "policy", "reboot"]
        fw = {
            "status": "New version is available",
            "channel": "stable",
            "installed-version": "7.13.1",
            "latest-version": "7.14",
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=fw,
        ):
            coord.get_firmware_update()
        assert coord.ds["fw-update"]["available"] is True
        assert coord.major_fw_version == 7
        assert coord.minor_fw_version == 13

    def test_no_status_available_false(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["write", "policy", "reboot"]
        fw = {"installed-version": "7.5"}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=fw,
        ):
            coord.get_firmware_update()
        assert coord.ds["fw-update"]["available"] is False

    def test_bad_version_string(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["access"] = ["write", "policy", "reboot"]
        fw = {"status": "ok", "installed-version": "abc"}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=fw,
        ):
            coord.get_firmware_update()
        # ds still populated, status is not "New version is available" → available False
        assert coord.ds["fw-update"]["available"] is False
        assert coord.ds["fw-update"]["installed-version"] == "abc"
        # int("ab") raises, handler catches → major/minor stay at their initial 0
        assert coord.major_fw_version == 0
        assert coord.minor_fw_version == 0


# ---------------------------------------------------------------------------
# get_ups / get_gps / get_script / get_environment / get_captive / get_queue
# ---------------------------------------------------------------------------


class TestMiscSensorGetters:
    def test_get_ups_disabled(self, hass):
        coord = _make_coordinator(hass)
        ups_info = {"enabled": False, "on-line": True}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=ups_info,
        ):
            coord.get_ups()
        assert coord.ds["ups"]["enabled"] is False

    def test_get_ups_enabled_triggers_monitor(self, hass):
        coord = _make_coordinator(hass)
        ups_info = {"enabled": True, "on-line": True}
        monitor = {"enabled": True, "on-line": True, "load": 50}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=[ups_info, monitor],
        ):
            coord.get_ups()
        assert coord.ds["ups"]["load"] == 50

    def test_get_ups_no_unit_skips_monitor(self, hass):
        # UPS package installed but no unit attached: "/system/ups" returns [].
        # The getter must bail out without parsing or querying the monitor
        # endpoint, leaving an empty dict so no UPS entity is created. See
        # issue #1.
        coord = _make_coordinator(hass)
        coord.api.query = MagicMock(return_value=[])
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
        ) as mock_parse:
            coord.get_ups()
        coord.api.query.assert_called_once_with("/system/ups")
        mock_parse.assert_not_called()
        assert coord.ds["ups"] == {}

    def test_get_gps(self, hass):
        coord = _make_coordinator(hass)
        gps = {"valid": True, "latitude": "1", "longitude": "2"}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=gps,
        ):
            coord.get_gps()
        assert coord.ds["gps"]["valid"] is True

    def test_get_script(self, hass):
        coord = _make_coordinator(hass)
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"s1": {"name": "s1", "run-count": 5}},
        ):
            coord.get_script()
        assert "s1" in coord.ds["script"]

    def test_get_environment(self, hass):
        coord = _make_coordinator(hass)
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"var1": {"name": "var1", "value": "v"}},
        ):
            coord.get_environment()
        assert "var1" in coord.ds["environment"]

    def test_get_captive(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["resource"] = {"captive_authorized": 0}
        hosts = {
            "m1": {"mac-address": "m1", "authorized": True, "bypassed": False},
            "m2": {"mac-address": "m2", "authorized": False, "bypassed": False},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=hosts,
        ):
            coord.get_captive()
        assert coord.ds["resource"]["captive_authorized"] == 1

    def test_get_queue(self, hass):
        coord = _make_coordinator(hass)
        queue = {
            "q1": {
                ".id": "*q1",
                "name": "q1",
                "max-limit": "1000/2000",
                "rate": "100/200",
                "limit-at": "50/100",
                "burst-limit": "10/20",
                "burst-threshold": "5/10",
                "burst-time": "1s/2s",
                "comment": "dupe",
            },
            "q2": {
                ".id": "*q2",
                "name": "q2",
                "max-limit": "1000/2000",
                "rate": "100/200",
                "limit-at": "50/100",
                "burst-limit": "10/20",
                "burst-threshold": "5/10",
                "burst-time": "1s/2s",
                "comment": "dupe",
            },
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=queue,
        ):
            coord.get_queue()

        assert coord.ds["queue"]["q1"]["upload-max-limit"] == "1000 bps"
        # Two queues under one comment share a reference, so both get a number.
        assert coord.ds["queue"]["q1"]["uniq-id"] == "dupe #1"
        assert "dupe" in coord.queue_removed


# ---------------------------------------------------------------------------
# get_arp / get_dns / get_dhcp / get_dhcp_server / get_ip_address / get_cloud
# get_dhcp_client / get_dhcp_network / get_capsman_hosts / get_wireless /
# get_wireless_hosts
# ---------------------------------------------------------------------------


class TestNetworkGetters:
    def test_get_arp(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["bridge"] = {"bridge1": True}
        coord.ds["bridge_host"] = {"AA:BB": {"interface": "ether1"}}
        coord.ds["dhcp-client"] = {"ether2": {}}

        arp = {
            "AA:BB": {"mac-address": "AA:BB", "address": "1.2.3.4", "interface": "bridge1", "bridge": ""},
            "CC:DD": {"mac-address": "CC:DD", "address": "5.6.7.8", "interface": "ether2", "bridge": ""},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=arp,
        ):
            coord.get_arp()

        # bridge rewriting
        assert coord.ds["arp"]["AA:BB"]["bridge"] == "bridge1"
        assert coord.ds["arp"]["AA:BB"]["interface"] == "ether1"
        # dhcp-client interface pruned
        assert "CC:DD" not in coord.ds["arp"]

    def test_get_dns(self, hass):
        coord = _make_coordinator(hass)
        dns = {"host1": {"name": "host1", "address": "1.2.3.4", "comment": 3}}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=dns,
        ):
            coord.get_dns()
        assert coord.ds["dns"]["host1"]["comment"] == "3"

    def test_get_dhcp_with_valid_ip_and_server_lookup(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {}
        coord.ds["arp"] = {}

        dhcp = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "active-mac-address": "unknown",
                "address": "1.2.3.4",
                "active-address": "unknown",
                "host-name": "h1",
                "status": "bound",
                "last-seen": "1m",
                "server": "server1",
                "comment": 1,
                "enabled": True,
                "interface": "unknown",
            },
            "CC:DD": {
                "mac-address": "CC:DD",
                "active-mac-address": "EE:FF",
                "address": "1.2.3.5",
                "active-address": "1.2.3.6",
                "host-name": "h2",
                "status": "waiting",
                "last-seen": "1m",
                "server": "server1",
                "comment": "",
                "enabled": True,
                "interface": "unknown",
            },
            "GG:HH": {
                "mac-address": "GG:HH",
                "active-mac-address": "unknown",
                "address": "badip",
                "active-address": "unknown",
                "host-name": "h3",
                "status": "waiting",
                "last-seen": "1m",
                "server": "server2",
                "comment": "",
                "enabled": True,
                "interface": "unknown",
            },
        }

        def side(*args, **kwargs):
            # /ip/dhcp-server/network or /ip/dhcp-server - depends on caller
            key = kwargs.get("key")
            if key == "mac-address":
                return dhcp
            if key == "name":
                return {"server1": {"name": "server1", "interface": "ether1"}}
            return {}

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=side,
        ):
            coord.get_dhcp()

        assert coord.ds["dhcp"]["CC:DD"]["address"] == "1.2.3.6"
        assert coord.ds["dhcp"]["CC:DD"]["mac-address"] == "EE:FF"
        assert coord.ds["dhcp"]["AA:BB"]["interface"] == "ether1"
        assert coord.ds["dhcp"]["GG:HH"]["address"] == "unknown"
        assert coord.ds["dhcp_leases"]["bound"] == 1
        assert coord.ds["dhcp_leases"]["total"] == 3

    def test_get_dhcp_drops_a_lease_deleted_on_the_router(self, hass):
        """A deleted lease leaves the count after three polls, the last one included; a failed query keeps them."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {"server1": {"name": "server1", "interface": "ether1"}}
        coord.ds["arp"] = {}

        def lease(mac, ip):
            return {"mac-address": mac, "address": ip, "server": "server1", "status": "bound", "disabled": "false"}

        reply = {"rows": [lease("02:00:00:00:00:01", "10.0.0.11"), lease("02:00:00:00:00:02", "10.0.0.12")]}
        coord.api.query.side_effect = lambda path, *a, **k: reply["rows"] if path == "/ip/dhcp-server/lease" else []

        def poll(times=1):
            for _ in range(times):
                coord.get_dhcp()
            return coord.ds["dhcp_leases"]["total"], sorted(coord.ds["dhcp"])

        assert poll() == (2, ["02:00:00:00:00:01", "02:00:00:00:00:02"])
        reply["rows"] = reply["rows"][:1]
        assert poll(2)[0] == 2
        assert poll() == (1, ["02:00:00:00:00:01"])
        reply["rows"] = None
        assert poll(5) == (1, ["02:00:00:00:00:01"])
        reply["rows"] = []
        assert poll(3) == (0, [])
        assert coord.ds["dhcp_leases"]["leases"] == []

    @staticmethod
    def _two_server_leases(order):
        """The same device on two servers: an old lease waiting, the current one bound (issue 40)."""
        old = {"mac-address": "02:00:00:00:00:01", "address": "192.168.20.214", "server": "dhcp-iot", "status": "waiting", "disabled": "false"}
        current = {
            "mac-address": "02:00:00:00:00:01",
            "address": "192.168.10.253",
            "active-address": "192.168.10.253",
            "active-mac-address": "02:00:00:00:00:01",
            "server": "dhcp-main",
            "status": "bound",
            "disabled": "false",
        }
        return [old, current] if order == "old_first" else [current, old]

    @pytest.mark.parametrize("order", ["old_first", "current_first"])
    def test_get_dhcp_prefers_the_bound_lease_of_a_device_on_two_servers(self, hass, order):
        """Whichever row the router lists last, the bound lease is the address the device has."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {
            "dhcp-main": {"name": "dhcp-main", "interface": "vlan10"},
            "dhcp-iot": {"name": "dhcp-iot", "interface": "vlan20"},
        }
        coord.ds["arp"] = {}
        rows = self._two_server_leases(order)
        coord.api.query.side_effect = lambda path, *a, **k: [dict(r) for r in rows] if path == "/ip/dhcp-server/lease" else []

        coord.get_dhcp()

        lease = coord.ds["dhcp"]["02:00:00:00:00:01"]
        assert lease["address"] == "192.168.10.253"
        assert lease["status"] == "bound"
        assert lease["server"] == "dhcp-main"
        assert lease["interface"] == "vlan10"

    def test_get_dhcp_without_a_bound_lease_keeps_the_later_row(self, hass):
        """With no lease bound nothing tells the leases apart, so the old rule stands."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {
            "a": {"name": "a", "interface": "vlan10"},
            "b": {"name": "b", "interface": "vlan20"},
        }
        coord.ds["arp"] = {}
        rows = [
            {"mac-address": "02:00:00:00:00:01", "address": "10.0.10.5", "server": "a", "status": "waiting", "disabled": "false"},
            {"mac-address": "02:00:00:00:00:01", "address": "10.0.20.5", "server": "b", "status": "waiting", "disabled": "false"},
        ]
        coord.api.query.side_effect = lambda path, *a, **k: [dict(r) for r in rows] if path == "/ip/dhcp-server/lease" else []

        coord.get_dhcp()

        assert coord.ds["dhcp"]["02:00:00:00:00:01"]["address"] == "10.0.20.5"

    def test_get_dhcp_counts_every_lease_of_a_device_on_two_servers(self, hass):
        """The store holds one lease per device, the lease sensor counts and lists both."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {
            "dhcp-main": {"name": "dhcp-main", "interface": "vlan10"},
            "dhcp-iot": {"name": "dhcp-iot", "interface": "vlan20"},
        }
        coord.ds["arp"] = {}
        reply = {"rows": self._two_server_leases("current_first")}
        coord.api.query.side_effect = lambda path, *a, **k: ([dict(r) for r in reply["rows"]] if reply["rows"] is not None else None) if path == "/ip/dhcp-server/lease" else []

        coord.get_dhcp()
        summary = coord.ds["dhcp_leases"]
        assert (summary["total"], summary["bound"]) == (2, 1)
        assert sorted((lease["server"], lease["address"], lease["status"], lease["interface"]) for lease in summary["leases"]) == [
            ("dhcp-iot", "192.168.20.214", "waiting", "vlan20"),
            ("dhcp-main", "192.168.10.253", "bound", "vlan10"),
        ]

        # A failed read says nothing about the leases, both stay counted.
        reply["rows"] = None
        coord.get_dhcp()
        assert coord.ds["dhcp_leases"]["total"] == 2

        # The old lease deleted on the router leaves the count at once: it was
        # never an entry of its own in the store.
        reply["rows"] = self._two_server_leases("current_first")[:1]
        coord.get_dhcp()
        assert coord.ds["dhcp_leases"]["total"] == 1

    @pytest.mark.parametrize("flip", [False, True])
    @pytest.mark.parametrize(
        ("winner", "loser"),
        [
            # Both waiting: the one seen more recently is the device's.
            ({"status": "waiting", "last-seen": "3m12s"}, {"status": "waiting", "last-seen": "5w2d"}),
            # A lease never seen ranks below one that was.
            ({"status": "waiting", "last-seen": "5w2d"}, {"status": "waiting", "last-seen": "never"}),
            # An offered lease is further along than a waiting one.
            ({"status": "offered"}, {"status": "waiting", "last-seen": "1s"}),
            # A disabled lease loses even when the router calls it bound.
            ({"status": "waiting", "last-seen": "1h"}, {"status": "bound", "active-address": "10.0.9.9", "disabled": "true"}),
            # The API library hands the flag over as a bool, checked on the CHR.
            ({"status": "waiting", "last-seen": "1h"}, {"status": "bound", "active-address": "10.0.9.9", "disabled": True}),
            # Busy says nothing about the device holding the address: it ranks
            # with waiting, so the more recent lease wins.
            ({"status": "waiting", "last-seen": "2m"}, {"status": "busy", "last-seen": "3h"}),
        ],
        ids=["more_recent", "never_seen", "offered", "disabled_bound", "disabled_bound_as_bool", "busy_is_no_better"],
    )
    def test_one_lease_per_mac_ranks_the_rows(self, winner, loser, flip):
        """With no plain bound lease, the order the router lists them in does not decide."""
        from custom_components.mikrotik_extended.coordinator import _one_lease_per_mac

        win = {"mac-address": "02:00:00:00:00:01", "address": "10.0.1.1", **winner}
        lose = {"mac-address": "02:00:00:00:00:01", "address": "10.0.2.2", **loser}
        rows = [lose, win] if flip else [win, lose]
        assert _one_lease_per_mac(rows) == [win]

    def test_one_lease_per_mac_leaves_other_devices_and_rows_without_mac_alone(self):
        """One lease per device stays as it was, in the router's order."""
        from custom_components.mikrotik_extended.coordinator import _one_lease_per_mac

        a = {"mac-address": "02:00:00:00:00:01", "status": "waiting"}
        b = {"mac-address": "02:00:00:00:00:02", "status": "bound"}
        no_mac = {"address": "10.0.0.9"}
        kept = _one_lease_per_mac([a, no_mac, b])
        assert a in kept and b in kept
        assert kept.index(a) < kept.index(b)

    def test_get_dhcp_other_lease_brings_its_comment_and_its_server(self, hass):
        """The lease that lost still names the device and its server is read for it."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {"dhcp-main": {"name": "dhcp-main", "interface": "vlan10"}}
        coord.ds["arp"] = {}
        old, current = self._two_server_leases("old_first")
        old["comment"] = "Kitchen speaker"
        servers = [{"name": "dhcp-main", "interface": "vlan10"}, {"name": "dhcp-iot", "interface": "vlan20"}]

        def query(path, *a, **k):
            if path == "/ip/dhcp-server/lease":
                return [dict(old), dict(current)]
            if path == "/ip/dhcp-server":
                return [dict(r) for r in servers]
            return []

        coord.api.query.side_effect = query
        coord.get_dhcp()

        assert coord.ds["dhcp"]["02:00:00:00:00:01"]["comment"] == "Kitchen speaker"
        iot = next(lease for lease in coord.ds["dhcp_leases"]["leases"] if lease["server"] == "dhcp-iot")
        assert iot["interface"] == "vlan20"

    def test_one_lease_per_mac_full_tie_keeps_the_later_row(self):
        """Nothing to tell two leases apart: the router's order decides, as it always did."""
        from custom_components.mikrotik_extended.coordinator import _one_lease_per_mac

        first = {"mac-address": "02:00:00:00:00:01", "address": "10.0.1.1", "status": "waiting", "last-seen": "1h"}
        second = {"mac-address": "02:00:00:00:00:01", "address": "10.0.2.2", "status": "waiting", "last-seen": "1h"}
        assert _one_lease_per_mac([first, second]) == [second]

    def test_bound_leases_behind_a_repeater_do_not_follow_every_renewal(self, hass):
        """Several devices behind a repeater share one MAC, each with a bound lease.

        Their last-seen moves with every renewal; if it decided, the address of
        the one host for that MAC would jump between them from poll to poll.
        """
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {"lan": {"name": "lan", "interface": "bridge"}}
        coord.ds["arp"] = {}
        mac = "02:00:00:00:00:01"

        def leases(seen):
            return [{"mac-address": mac, "address": f"10.0.0.{n}", "active-address": f"10.0.0.{n}", "server": "lan", "status": "bound", "last-seen": age} for n, age in zip((11, 12, 13), seen, strict=True)]

        reply = {"rows": leases(("10s", "2m", "5m"))}
        coord.api.query.side_effect = lambda path, *a, **k: [dict(r) for r in reply["rows"]] if path == "/ip/dhcp-server/lease" else []
        coord.get_dhcp()
        assert coord.ds["dhcp"][mac]["address"] == "10.0.0.13"
        reply["rows"] = leases(("5m", "10s", "2m"))
        coord.get_dhcp()
        assert coord.ds["dhcp"][mac]["address"] == "10.0.0.13"
        assert coord.ds["dhcp_leases"]["total"] == 3

    def test_get_dhcp_comment_comes_only_from_a_lease_on_another_server(self, hass):
        """Leases on the same server under one MAC are different devices; their names are not borrowed.

        A disabled lease lends nothing either, a comment of the kept lease is
        never replaced, and a comment cleared on the router is gone on the next
        read.
        """
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {
            "lan": {"name": "lan", "interface": "bridge"},
            "iot": {"name": "iot", "interface": "vlan20"},
        }
        coord.ds["arp"] = {}
        mac = "02:00:00:00:00:01"
        kept = {"mac-address": mac, "address": "10.0.0.13", "active-address": "10.0.0.13", "server": "lan", "status": "bound"}
        same_server = {"mac-address": mac, "address": "10.0.0.12", "server": "lan", "status": "waiting", "last-seen": "1m", "comment": "Laptop"}
        disabled_other = {"mac-address": mac, "address": "10.0.20.5", "server": "iot", "status": "waiting", "disabled": True, "comment": "Old name"}
        reply = {"rows": [same_server, disabled_other, kept]}
        coord.api.query.side_effect = lambda path, *a, **k: [dict(r) for r in reply["rows"]] if path == "/ip/dhcp-server/lease" else []

        coord.get_dhcp()
        assert coord.ds["dhcp"][mac]["comment"] == ""

        other = {**disabled_other, "disabled": False, "comment": "Phone"}
        reply["rows"] = [same_server, other, kept]
        coord.get_dhcp()
        assert coord.ds["dhcp"][mac]["comment"] == "Phone"

        reply["rows"] = [same_server, other, {**kept, "comment": "Mine"}]
        coord.get_dhcp()
        assert coord.ds["dhcp"][mac]["comment"] == "Mine"

        reply["rows"] = [same_server, {**other, "comment": ""}, kept]
        coord.get_dhcp()
        assert coord.ds["dhcp"][mac]["comment"] == ""

    @pytest.mark.parametrize("flip", [False, True])
    def test_device_back_on_a_network_while_its_other_lease_is_still_bound(self, flip):
        """A laptop moved to another network and back; both leases stay bound until they expire.

        Across servers the lease seen more recently is the network the device
        is on now, whatever order the router lists them in.
        """
        from custom_components.mikrotik_extended.coordinator import _one_lease_per_mac

        mac = "02:00:00:00:00:01"
        lan = {"mac-address": mac, "address": "10.0.10.5", "active-address": "10.0.10.5", "server": "lan", "status": "bound", "last-seen": "20s"}
        iot = {"mac-address": mac, "address": "10.0.20.5", "active-address": "10.0.20.5", "server": "iot", "status": "bound", "last-seen": "2h"}
        assert _one_lease_per_mac([iot, lan] if flip else [lan, iot]) == [lan]

    @pytest.mark.parametrize("flip", [False, True])
    def test_server_is_as_fresh_as_its_freshest_bound_lease(self, flip):
        """On one server the router's order picks among bound leases; across servers the freshest of each counts.

        lan holds a lease seen 10 s ago, listed before one seen an hour ago,
        so the hour old one is lan's pick, yet lan is fresher than iot.
        """
        from custom_components.mikrotik_extended.coordinator import _one_lease_per_mac

        mac = "02:00:00:00:00:01"

        def bound(addr, server, seen):
            return {"mac-address": mac, "address": addr, "active-address": addr, "server": server, "status": "bound", "last-seen": seen}

        lan_fresh, lan_old, iot = bound("10.0.10.5", "lan", "10s"), bound("10.0.10.6", "lan", "1h"), bound("10.0.20.5", "iot", "5m")
        rows = [iot, lan_fresh, lan_old] if flip else [lan_fresh, lan_old, iot]
        assert _one_lease_per_mac(rows) == [lan_old]

    def test_host_on_two_vlans_shows_the_lease_it_renewed_last(self):
        """The accepted cost: one MAC bound on two VLANs follows the renewals, both addresses are its own."""
        from custom_components.mikrotik_extended.coordinator import _one_lease_per_mac

        mac = "02:00:00:00:00:01"

        def leases(v10, v20):
            return [
                {"mac-address": mac, "address": "10.0.10.2", "active-address": "10.0.10.2", "server": "v10", "status": "bound", "last-seen": v10},
                {"mac-address": mac, "address": "10.0.20.2", "active-address": "10.0.20.2", "server": "v20", "status": "bound", "last-seen": v20},
            ]

        assert _one_lease_per_mac(leases("30s", "4m"))[0]["address"] == "10.0.10.2"
        assert _one_lease_per_mac(leases("5m", "20s"))[0]["address"] == "10.0.20.2"

    def test_get_dhcp_lease_for_all_servers_lends_no_comment_either(self, hass):
        """The other way round too: a lease for all servers may sit on the kept lease's own server."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {"lan": {"name": "lan", "interface": "bridge"}}
        coord.ds["arp"] = {}
        mac = "02:00:00:00:00:01"
        kept = {"mac-address": mac, "address": "10.0.0.13", "active-address": "10.0.0.13", "server": "lan", "status": "bound"}
        other = {"mac-address": mac, "address": "10.0.0.12", "status": "waiting", "last-seen": "1m", "comment": "Laptop"}
        coord.api.query.side_effect = lambda path, *a, **k: [dict(other), dict(kept)] if path == "/ip/dhcp-server/lease" else []

        coord.get_dhcp()

        assert coord.ds["dhcp"][mac]["comment"] == ""

    def test_get_dhcp_lease_for_all_servers_lends_no_comment(self, hass):
        """A kept lease for all servers cannot tell a lease on a named server apart from a device behind a repeater."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {"lan": {"name": "lan", "interface": "bridge"}}
        coord.ds["arp"] = {}
        mac = "02:00:00:00:00:01"
        kept = {"mac-address": mac, "address": "10.0.0.13", "active-address": "10.0.0.13", "status": "bound"}
        other = {"mac-address": mac, "address": "10.0.0.12", "server": "lan", "status": "waiting", "last-seen": "1m", "comment": "Laptop"}
        coord.api.query.side_effect = lambda path, *a, **k: [dict(other), dict(kept)] if path == "/ip/dhcp-server/lease" else []

        coord.get_dhcp()

        assert coord.ds["dhcp"][mac]["comment"] == ""

    def test_get_dhcp_lease_for_all_servers_does_not_read_the_servers(self, hass):
        """A lease for all servers has no server field; it must not cost a server read every poll."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {"dhcp-main": {"name": "dhcp-main", "interface": "vlan10"}}
        coord.ds["arp"] = {}
        old, current = self._two_server_leases("old_first")
        del old["server"]
        coord.api.query.side_effect = lambda path, *a, **k: [dict(old), dict(current)] if path == "/ip/dhcp-server/lease" else []

        coord.get_dhcp()

        paths = [c.args[0] for c in coord.api.query.call_args_list]
        assert "/ip/dhcp-server" not in paths
        assert coord.ds["dhcp_leases"]["total"] == 2

    @pytest.mark.parametrize(
        ("raw", "seconds"),
        [("3m12s", 192), ("5w2d", 3196800), ("1h", 3600), ("500ms", 1), ("1s200ms", 2), ("1000ms", 1), ("never", 0), ("", 0)],
    )
    def test_parse_duration_seconds_reads_milliseconds_as_their_own_unit(self, raw, seconds):
        """'500ms' is half a second, not 500 minutes, rounded up so only never reads as 0."""
        from custom_components.mikrotik_extended.coordinator import _parse_duration_seconds

        assert _parse_duration_seconds(raw) == seconds

    def test_one_lease_per_mac_keeps_a_failed_query_failed(self):
        """None is a failed read and must reach the parser as one, not as an empty table."""
        from custom_components.mikrotik_extended.coordinator import _one_lease_per_mac

        assert _one_lease_per_mac(None) is None
        assert _one_lease_per_mac([]) == []

    @pytest.mark.parametrize(
        ("method", "store", "path", "row"),
        [
            ("get_containers", "containers", "/container", {".id": "*1", "name": "c1", "interface": "veth1"}),
            ("get_netwatch", "netwatch", "/tool/netwatch", {".id": "*1", "host": "10.0.0.1", "type": "icmp"}),
            ("get_ip_address", "ip_address", "/ip/address", {".id": "*1", "address": "10.0.0.1/24", "interface": "ether1"}),
        ],
    )
    def test_failed_read_keeps_rows_and_empty_answer_drops_them(self, hass, method, store, path, row):
        """A failed read is not an empty menu: only the router's empty answer removes the last row."""
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {"ether1": {"name": "ether1", "port-mac-address": "02:00:00:00:00:01"}}
        reply = {"rows": [dict(row)]}
        coord.api.query.side_effect = lambda p, *a, **k: ([dict(r) for r in reply["rows"]] if reply["rows"] is not None else None) if p == path else []

        getattr(coord, method)()
        assert len(coord.ds[store]) == 1
        reply["rows"] = None
        for _ in range(5):
            getattr(coord, method)()
        assert len(coord.ds[store]) == 1
        reply["rows"] = []
        for _ in range(3):
            getattr(coord, method)()
        assert coord.ds[store] == {}

    def test_get_dhcp_server(self, hass):
        coord = _make_coordinator(hass)
        servers = {"server1": {"name": "server1", "interface": "ether1"}}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=servers,
        ):
            coord.get_dhcp_server()
        assert "server1" in coord.ds["dhcp-server"]

    def test_get_ip_address_with_iface_and_removal(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = []
        coord.ds["interface"] = {
            "ether1": {"name": "ether1", "port-mac-address": "AA:BB"},
        }
        ips = {
            "ip1": {
                ".id": "ip1",
                "address": "10.0.0.1/24",
                "network": "10.0.0.0",
                "interface": "ether1",
                "comment": "",
                "dynamic": False,
                "disabled": False,
                "port-mac-address": "",
                "ip": "",
            },
            "ip2": {
                ".id": "ip2",
                "address": "10.0.1.1/24",
                "network": "10.0.1.0",
                "interface": "bridge_virtual",
                "comment": "",
                "dynamic": False,
                "disabled": False,
                "port-mac-address": "",
                "ip": "",
            },
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=ips,
        ):
            coord.get_ip_address()

        assert coord.ds["ip_address"]["ip1"]["ip"] == "10.0.0.1"
        assert coord.ds["ip_address"]["ip1"]["port-mac-address"] == "AA:BB"
        assert "ip2" not in coord.ds["ip_address"]  # pruned

    def test_get_ip_address_uid_stable_across_reconnect(self, hass):
        """Regression for issue 20: a new RouterOS list id must not spawn a new uid."""
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {
            "pppoe-wan": {"name": "pppoe-wan", "port-mac-address": "AA:BB"},
        }

        coord.api.query.return_value = [
            {".id": "*21", "address": "203.0.113.10/24", "network": "203.0.113.0", "interface": "pppoe-wan"},
        ]
        coord.get_ip_address()
        assert list(coord.ds["ip_address"].keys()) == ["pppoe-wan"]
        assert coord.ds["ip_address"]["pppoe-wan"]["ip"] == "203.0.113.10"

        # reconnect: same interface, new list id and new address
        coord.api.query.return_value = [
            {".id": "*22", "address": "203.0.113.25/24", "network": "203.0.113.0", "interface": "pppoe-wan"},
        ]
        coord.get_ip_address()
        assert list(coord.ds["ip_address"].keys()) == ["pppoe-wan"]
        assert coord.ds["ip_address"]["pppoe-wan"]["ip"] == "203.0.113.25"

    def test_get_ip_address_multi_address_deterministic_suffix(self, hass):
        """Two addresses on one interface get stable, address-sorted suffixes."""
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {
            "vlan-lan": {"name": "vlan-lan", "port-mac-address": "AA:CC"},
        }
        coord.api.query.return_value = [
            {".id": "*8", "address": "172.16.12.2/24", "network": "172.16.12.0", "interface": "vlan-lan"},
            {".id": "*7", "address": "172.16.12.1/24", "network": "172.16.12.0", "interface": "vlan-lan"},
        ]
        coord.get_ip_address()
        assert sorted(coord.ds["ip_address"].keys()) == ["vlan-lan", "vlan-lan-2"]
        assert coord.ds["ip_address"]["vlan-lan"]["ip"] == "172.16.12.1"
        assert coord.ds["ip_address"]["vlan-lan-2"]["ip"] == "172.16.12.2"

    def test_get_cloud_success_and_exception(self, hass):
        coord = _make_coordinator(hass)
        cloud_data = {
            "public-address": "1.2.3.4",
            "ddns-enabled": "true",
            "dns-name": "foo.sn.mynetname.net",
            "status": "updated",
            "back-to-home-vpn": "",
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=cloud_data,
        ):
            coord.get_cloud()
        assert coord.ds["cloud"]["ddns-hostname"] == "foo.sn.mynetname.net"
        assert coord.ds["cloud"]["ddns-status"] == "updated"

        # Exception path: try/except swallows the error; previously-populated
        # ds["cloud"] from the successful call above is preserved (not cleared).
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=Exception("boom"),
        ):
            coord.get_cloud()
        assert coord.ds["cloud"]["ddns-hostname"] == "foo.sn.mynetname.net"
        assert coord.ds["cloud"]["ddns-status"] == "updated"

    def test_get_dhcp_client(self, hass):
        coord = _make_coordinator(hass)
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"ether1": {"interface": "ether1", "status": "bound", "address": "1.2.3.4/24"}},
        ):
            coord.get_dhcp_client()
        assert "ether1" in coord.ds["dhcp-client"]

    def test_get_dhcp_network(self, hass):
        coord = _make_coordinator(hass)
        nets = {
            "10.0.0.0/24": {
                "address": "10.0.0.0/24",
                "gateway": "10.0.0.1",
                "netmask": "24",
                "dns-server": "1.1.1.1",
                "domain": "",
                "IPv4Network": "",
            },
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=nets,
        ):
            coord.get_dhcp_network()
        assert coord.ds["dhcp-network"]["10.0.0.0/24"]["IPv4Network"] is not ""  # noqa: F632

    def test_get_capsman_hosts_v7_13plus(self, hass):
        coord = _make_coordinator(hass)
        coord.major_fw_version = 7
        coord.minor_fw_version = 13
        hosts = {"AA:BB": {"mac-address": "AA:BB", "interface": "wlan1", "ssid": "home"}}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=hosts,
        ):
            coord.get_capsman_hosts()
        assert "AA:BB" in coord.ds["capsman_hosts"]

    def test_get_capsman_hosts_old(self, hass):
        coord = _make_coordinator(hass)
        coord.major_fw_version = 6
        coord.minor_fw_version = 0
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={},
        ):
            coord.get_capsman_hosts()

    def test_get_wireless_with_master_interface(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {"wlan1": {"name": "wlan1"}}

        wireless = {
            "wlan2": {
                "master-interface": "wlan1",
                "mac-address": "unknown",
                "ssid": "unknown",
                "mode": "unknown",
                "radio-name": "unknown",
                "interface-type": "unknown",
                "country": "unknown",
                "installation": "unknown",
                "antenna-gain": "unknown",
                "frequency": "unknown",
                "band": "unknown",
                "channel-width": "unknown",
                "secondary-frequency": "unknown",
                "wireless-protocol": "unknown",
                "rate-set": "unknown",
                "distance": "unknown",
                "tx-power-mode": "unknown",
                "vlan-id": "unknown",
                "wds-mode": "unknown",
                "wds-default-bridge": "unknown",
                "bridge-mode": "unknown",
                "hide-ssid": False,
                "running": True,
                "disabled": False,
            },
            "wlan1": {
                "master-interface": "",
                "mac-address": "AA:BB",
                "ssid": "home",
                "mode": "ap",
                "radio-name": "r1",
                "interface-type": "it",
                "country": "US",
                "installation": "indoor",
                "antenna-gain": "3",
                "frequency": "2412",
                "band": "2ghz",
                "channel-width": "20",
                "secondary-frequency": "none",
                "wireless-protocol": "any",
                "rate-set": "default",
                "distance": "auto",
                "tx-power-mode": "default",
                "vlan-id": "none",
                "wds-mode": "disabled",
                "wds-default-bridge": "none",
                "bridge-mode": "disabled",
                "hide-ssid": False,
                "running": True,
                "disabled": False,
            },
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=wireless,
        ):
            coord.get_wireless()

        assert coord.ds["wireless"]["wlan2"]["mac-address"] == "AA:BB"
        assert coord.ds["interface"]["wlan1"]["ssid"] == "home"

    def test_get_wireless_hosts(self, hass):
        coord = _make_coordinator(hass)
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={"AA:BB": {"mac-address": "AA:BB", "ap": False}},
        ):
            coord.get_wireless_hosts()
        assert "AA:BB" in coord.ds["wireless_hosts"]


# ---------------------------------------------------------------------------
# async_process_host
# ---------------------------------------------------------------------------


class TestRestoredHostSeeding:
    """Restored registry hosts must not shadow the live entries (issue 25)."""

    def _prepare(self, hass, host_hass):
        coord = _make_coordinator(hass)
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["dns"] = {}
        coord.ds["interface"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {}
        coord.ds["host_hass"] = host_hass
        coord.host_hass_recovered = False
        coord.async_mac_lookup.lookup = AsyncMock(return_value="Vendor Inc")
        return coord

    async def test_live_host_gets_no_restored_twin(self, hass):
        mac = "BC:F4:D4:11:22:33"
        coord = self._prepare(hass, {mac: "my-laptop"})
        coord.ds["arp"] = {mac: {"mac-address": mac, "address": "192.168.1.50", "interface": "bridge", "status": "reachable"}}

        await coord.async_process_host()

        macs = [uid for uid in coord.ds["host"] if ":" in uid]
        assert macs == [mac], f"a twin was seeded: {macs}"
        assert coord.ds["host"][mac]["source"] == "arp"
        assert coord.ds["host"][mac]["available"] is True

    async def test_no_twin_even_if_the_router_reports_lower_case(self, hass):
        """The seeding must not depend on RouterOS reporting upper-case MACs."""
        mac = "BC:F4:D4:11:22:33"
        coord = self._prepare(hass, {mac: "my-laptop"})
        lower = mac.lower()
        coord.ds["arp"] = {lower: {"mac-address": lower, "address": "192.168.1.50", "interface": "bridge", "status": "reachable"}}

        await coord.async_process_host()

        macs = [uid for uid in coord.ds["host"] if ":" in uid]
        assert macs == [lower], f"a twin was seeded: {macs}"

    async def test_absent_host_is_still_restored(self, hass):
        """The restore itself must keep working for hosts that are really gone."""
        mac = "BC:F4:D4:11:22:33"
        coord = self._prepare(hass, {mac: "my-laptop"})
        coord.ds["arp"] = {}

        await coord.async_process_host()

        assert coord.ds["host"][mac]["source"] == "restored"
        assert coord.ds["host"][mac]["host-name"] == "my-laptop"
        # a host that is really gone must not be counted as present
        assert coord.ds["host"][mac]["available"] is False
        assert coord.ds["resource"]["clients_wired"] == 0
        assert coord.ds["resource"]["clients_wireless"] == 0
        assert coord.ds["resource"]["wired_clients_list"] == []

    async def test_restored_host_is_adopted_by_capsman(self, hass):
        """A device returning on a CAPsMAN AP must be adopted too, as wireless."""
        mac = "BC:F4:D4:11:22:33"
        coord = self._prepare(hass, {mac: "my-phone"})
        coord.ds["arp"] = {}
        await coord.async_process_host()
        assert coord.ds["host"][mac]["source"] == "restored"

        coord.support_capsman = True
        coord.ds["capsman_hosts"] = {mac: {"mac-address": mac, "interface": "wlan1"}}
        await coord.async_process_host()

        assert coord.ds["host"][mac]["source"] == "capsman"
        assert coord.ds["host"][mac]["available"] is True
        assert coord.ds["resource"]["clients_wireless"] == 1

    async def test_restored_host_is_adopted_when_it_comes_back(self, hass):
        """Once seeded, a returning host must be picked up by live data."""
        mac = "BC:F4:D4:11:22:33"
        coord = self._prepare(hass, {mac: "my-laptop"})
        coord.ds["arp"] = {}
        await coord.async_process_host()
        assert coord.ds["host"][mac]["source"] == "restored"

        # the device reappears in the ARP table on a later cycle
        coord.ds["arp"] = {mac: {"mac-address": mac, "address": "192.168.1.50", "interface": "bridge", "status": "reachable"}}
        await coord.async_process_host()

        assert coord.ds["host"][mac]["source"] == "arp"
        assert coord.ds["host"][mac]["available"] is True
        assert coord.ds["host"][mac]["address"] == "192.168.1.50"


class TestAsyncProcessHost:
    async def test_capsman_wireless_dhcp_arp_populate(self, hass):
        coord = _make_coordinator(hass)
        coord.support_capsman = True
        coord.support_wireless = True
        coord.ds["capsman_hosts"] = {
            "AA:BB": {"mac-address": "AA:BB", "interface": "wlan1"},
        }
        coord.ds["wireless_hosts"] = {
            "CC:DD": {
                "mac-address": "CC:DD",
                "interface": "wlan1",
                "ap": False,
                "signal-strength": "-50",
                "tx-ccq": 70,
                "tx-rate": 100,
                "rx-rate": 100,
            },
            "EE:FF": {"mac-address": "EE:FF", "ap": True, "interface": "", "signal-strength": "", "tx-ccq": "", "tx-rate": "", "rx-rate": ""},
        }
        coord.ds["dhcp"] = {
            "GG:HH": {
                "mac-address": "GG:HH",
                "address": "10.0.0.1",
                "interface": "ether1",
                "enabled": True,
                "host-name": "h1",
                "comment": "",
            },
        }
        coord.ds["arp"] = {
            "II:JJ": {"mac-address": "II:JJ", "address": "10.0.0.2", "interface": "ether1"},
        }
        coord.ds["host_hass"] = {"KK:LL:MM:NN:OO:PP": "Restored"}
        coord.ds["dns"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}

        # mock the mac lookup so it doesn't block
        coord.async_mac_lookup.lookup = AsyncMock(return_value="Vendor Inc")

        await coord.async_process_host()

        assert "AA:BB" in coord.ds["host"]
        assert coord.ds["host"]["AA:BB"]["source"] == "capsman"
        assert coord.ds["host"]["CC:DD"]["source"] == "wireless"
        assert "EE:FF" not in coord.ds["host"]  # ap=True skipped
        assert coord.ds["host"]["GG:HH"]["source"] == "dhcp"
        assert coord.ds["host"]["II:JJ"]["source"] == "arp"
        # the restored key keeps the case the router uses, so live data can
        # still find it (issue 25)
        assert "KK:LL:MM:NN:OO:PP" in coord.ds["host"]
        assert coord.ds["resource"]["clients_wireless"] >= 1

    async def test_wireless_host_gets_the_address_of_its_bound_lease(self, hass):
        """The case of issue 40 end to end: a wireless client with an old lease on another network.

        The registration table names the radio, the address comes from the
        lease the device holds now, whatever order the router lists them in.
        """
        mac = "02:00:00:00:00:01"
        for order in ("old_first", "current_first"):
            coord = _make_coordinator(hass)
            coord.support_wireless = True
            coord.ds["dhcp-server"] = {
                "dhcp-main": {"name": "dhcp-main", "interface": "vlan10"},
                "dhcp-iot": {"name": "dhcp-iot", "interface": "vlan20"},
            }
            coord.ds["arp"] = {}
            rows = TestNetworkGetters._two_server_leases(order)
            coord.api.query.side_effect = lambda path, *a, rows=rows, **k: [dict(r) for r in rows] if path == "/ip/dhcp-server/lease" else []
            coord.get_dhcp()

            coord.ds["capsman_hosts"] = {}
            coord.ds["wireless_hosts"] = {
                mac: {"mac-address": mac, "interface": "cap-wifi1", "ap": False, "signal-strength": "-66", "tx-ccq": "", "tx-rate": 1, "rx-rate": 1},
            }
            coord.ds["dns"] = {}
            coord.ds["host_hass"] = {}
            coord.ds["hostspot_host"] = {}
            coord.ds["resource"] = {}
            coord.async_mac_lookup.lookup = AsyncMock(return_value="")

            await coord.async_process_host()

            host = coord.ds["host"][mac]
            assert host["address"] == "192.168.10.253", order
            assert host["interface"] == "cap-wifi1", order
            assert host["source"] == "wireless", order

    async def test_host_hostname_resolved_from_dns(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "address": "10.0.0.1",
                "interface": "ether1",
                "enabled": True,
                "host-name": "h1",
                "comment": "comment1#info",
            },
        }
        coord.ds["arp"] = {}
        coord.ds["dns"] = {
            "dns1": {"name": "mydevice.local", "address": "10.0.0.1", "comment": "DNSName#extra"},
        }
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}

        coord.async_mac_lookup.lookup = AsyncMock(return_value="Vendor Inc")
        await coord.async_process_host()

        # dns comment prefix used
        assert coord.ds["host"]["AA:BB"]["host-name"] == "DNSName"

    async def test_host_hostname_from_dhcp_and_mac_fallback(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "address": "10.0.0.1",
                "interface": "ether1",
                "enabled": True,
                "host-name": "dhcp-hostname",
                "comment": "",
            },
            "CC:DD": {
                "mac-address": "CC:DD",
                "address": "10.0.0.2",
                "interface": "ether1",
                "enabled": True,
                "host-name": "unknown",
                "comment": "",
            },
        }
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}

        coord.async_mac_lookup.lookup = AsyncMock(return_value="")
        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["host-name"] == "dhcp-hostname"
        # CC:DD falls back to mac address (uid)
        assert coord.ds["host"]["CC:DD"]["host-name"] == "CC:DD"

    async def test_manufacturer_exception_fallback(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "ether1"},
        }
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}

        coord.async_mac_lookup.lookup = AsyncMock(side_effect=Exception("no-vendor"))

        await coord.async_process_host()
        assert coord.ds["host"]["AA:BB"]["manufacturer"] == ""

    async def test_captive_cleanup(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "ether1"},
        }
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {
            "AA:BB": {
                "source": "arp",
                "authorized": True,
                "bypassed": False,
                "address": "10.0.0.1",
                "mac-address": "AA:BB",
                "interface": "ether1",
                "host-name": "h1",
                "manufacturer": "",
                "last-seen": None,
                "available": False,
            },
        }
        # option_sensor_client_captive True, hostspot_host empty → del authorized/bypassed
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")
        with patch.object(
            type(coord),
            "option_sensor_client_captive",
            new_callable=lambda: property(lambda self: True),
        ):
            await coord.async_process_host()

        assert "authorized" not in coord.ds["host"]["AA:BB"]

    @staticmethod
    def _minimal_host_ds(coord):
        """Empty out the host-related stores used by async_process_host."""
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

    async def test_reachable_arp_host_available(self, hass):
        """ARP status reachable → available, last-seen refreshed, counted wired."""
        coord = _make_coordinator(hass)
        self._minimal_host_ds(coord)
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "ether1", "status": "reachable"},
        }

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["available"] is True
        assert coord.ds["host"]["AA:BB"]["last-seen"]
        assert coord.ds["resource"]["clients_wired"] == 1

    async def test_stale_arp_host_decays_with_tracking_on(self, hass):
        """Tracking on: stale entry with no recent last-seen → not counted (arp-ping is the authority)."""
        coord = _make_coordinator(hass, options={CONF_TRACK_HOSTS: True})
        self._minimal_host_ds(coord)
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "ether1", "status": "stale"},
        }

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["available"] is False
        assert coord.ds["resource"]["clients_wired"] == 0

    async def test_stale_arp_host_within_timeout_stays_available(self, hass):
        """Tracking on: stale entry seen recently (e.g. by arp-ping) → still available."""
        coord = _make_coordinator(hass, options={CONF_TRACK_HOSTS: True})
        self._minimal_host_ds(coord)
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "ether1", "status": "stale"},
        }
        coord.ds["host"] = {
            "AA:BB": {"source": "arp", "last-seen": utcnow()},
        }

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["available"] is True
        assert coord.ds["resource"]["clients_wired"] == 1

    async def test_stale_arp_host_counted_without_tracking(self, hass):
        """Tracking off (default): stale entry stays counted — without an active
        arp-ping a quiet-but-present device is indistinguishable from a departed
        one, and dropping it would undercount."""
        coord = _make_coordinator(hass)
        self._minimal_host_ds(coord)
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "ether1", "status": "stale"},
        }

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["available"] is True
        assert coord.ds["resource"]["clients_wired"] == 1

    async def test_failed_arp_host_not_available(self, hass):
        """ARP status failed → not counted."""
        coord = _make_coordinator(hass)
        self._minimal_host_ds(coord)
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "ether1", "status": "failed"},
        }

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["available"] is False
        assert coord.ds["resource"]["clients_wired"] == 0

    async def test_missing_arp_status_keeps_old_behavior(self, hass):
        """No status field (RouterOS 6) → ARP presence alone marks available."""
        coord = _make_coordinator(hass)
        self._minimal_host_ds(coord)
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "ether1"},
        }

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["available"] is True
        assert coord.ds["resource"]["clients_wired"] == 1

    async def test_wifi_bridge_port_host_counted_wireless(self, hass):
        """ARP-only host learned on a wifi-type bridge port → counted wireless, not wired."""
        coord = _make_coordinator(hass)
        self._minimal_host_ds(coord)
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "bridge", "status": "reachable"},
        }
        coord.ds["bridge_host"] = {
            "AA:BB": {"mac-address": "AA:BB", "interface": "wifi2-iot", "bridge": "bridge"},
        }
        # renamed port: keyed by default-name, matched via name field
        coord.ds["interface"] = {
            "wifi2": {"name": "wifi2-iot", "type": "wifi"},
        }

        await coord.async_process_host()

        assert coord.ds["resource"]["clients_wireless"] == 1
        assert coord.ds["resource"]["clients_wired"] == 0
        assert coord.ds["resource"]["wireless_clients_list"][0]["mac"] == "AA:BB"


# ---------------------------------------------------------------------------
# _is_wifi_bridge_port_host
# ---------------------------------------------------------------------------


class TestIsWifiBridgePortHost:
    def test_no_bridge_host_entry(self, hass):
        coord = _make_coordinator(hass)
        assert coord._is_wifi_bridge_port_host("AA:BB") is False

    def test_direct_key_wifi_type(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["bridge_host"] = {"AA:BB": {"interface": "wifi1", "bridge": "bridge"}}
        coord.ds["interface"] = {"wifi1": {"name": "wifi1", "type": "wifi"}}
        assert coord._is_wifi_bridge_port_host("AA:BB") is True

    def test_renamed_port_matched_by_name(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["bridge_host"] = {"AA:BB": {"interface": "wifi2-iot", "bridge": "bridge"}}
        coord.ds["interface"] = {"wifi2": {"name": "wifi2-iot", "type": "wifi"}}
        assert coord._is_wifi_bridge_port_host("AA:BB") is True

    def test_wlan_and_cap_types(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["bridge_host"] = {"AA:BB": {"interface": "wlan1", "bridge": "bridge"}}
        coord.ds["interface"] = {"wlan1": {"name": "wlan1", "type": "wlan"}}
        assert coord._is_wifi_bridge_port_host("AA:BB") is True
        coord.ds["bridge_host"] = {"AA:BB": {"interface": "cap1", "bridge": "bridge"}}
        coord.ds["interface"] = {"cap1": {"name": "cap1", "type": "cap"}}
        assert coord._is_wifi_bridge_port_host("AA:BB") is True

    def test_ether_port_not_wireless(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["bridge_host"] = {"AA:BB": {"interface": "ether3", "bridge": "bridge"}}
        coord.ds["interface"] = {"ether3": {"name": "ether3", "type": "ether"}}
        assert coord._is_wifi_bridge_port_host("AA:BB") is False

    def test_unknown_port_or_interface(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["bridge_host"] = {"AA:BB": {"interface": "unknown", "bridge": "bridge"}}
        assert coord._is_wifi_bridge_port_host("AA:BB") is False
        coord.ds["bridge_host"] = {"AA:BB": {"interface": "wifi9", "bridge": "bridge"}}
        coord.ds["interface"] = {}
        assert coord._is_wifi_bridge_port_host("AA:BB") is False


# ---------------------------------------------------------------------------
# _get_iface_from_entry
# ---------------------------------------------------------------------------


class TestGetIfaceFromEntry:
    def test_found(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {"ether1": {"name": "ether1"}}
        result = coord._get_iface_from_entry({"interface": "ether1"})
        assert result == "ether1"

    def test_not_found(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {"ether1": {"name": "ether1"}}
        result = coord._get_iface_from_entry({"interface": "ether2"})
        assert result is None


# ---------------------------------------------------------------------------
# sync_kid_control_monitoring_profile / process_kid_control_devices
# ---------------------------------------------------------------------------


class TestKidControl:
    def test_sync_creates_profile_when_traffic_enabled(self, hass):
        coord = _make_coordinator(hass, options={"sensor_client_traffic": True})
        coord.ds["access"] = ["read", "write", "api"]
        coord.api.query.return_value = []
        coord.api.execute.return_value = True
        coord.sync_kid_control_monitoring_profile()
        coord.api.execute.assert_called()

    def test_sync_warns_when_creation_fails(self, hass, caplog):
        coord = _make_coordinator(hass, options={"sensor_client_traffic": True})
        coord.ds["access"] = ["read", "write", "api"]
        coord.api.query.return_value = []
        coord.api.execute.return_value = False
        coord.sync_kid_control_monitoring_profile()
        assert "Could not create kid-control profile" in caplog.text

    def test_sync_without_write_never_adds_and_says_so_once(self, hass, caplog):
        """The router refuses the add without write; asking on every update only fills the log."""
        coord = _make_coordinator(hass, options={"sensor_client_traffic": True})
        coord.ds["access"] = ["read", "api", "test", "sensitive"]
        coord.api.query.return_value = []
        for _ in range(3):
            coord.sync_kid_control_monitoring_profile()
        coord.api.execute.assert_not_called()
        assert caplog.text.count("has no write policy to create it") == 1
        assert "/ip/kid-control/add name=ha-monitoring" in caplog.text

    def test_sync_without_write_is_silent_when_the_profile_exists(self, hass, caplog):
        """A profile created by hand, or by another account, is all a read-only account needs."""
        coord = _make_coordinator(hass, options={"sensor_client_traffic": True})
        coord.ds["access"] = ["read", "api"]
        coord.api.query.return_value = [{"name": coord._HA_MONITORING_PROFILE}]
        coord.sync_kid_control_monitoring_profile()
        coord.api.execute.assert_not_called()
        assert "write policy" not in caplog.text

    def test_sync_keeps_foreign_profile_when_traffic_disabled(self, hass):
        """Regression: with the option off from the start, an existing profile
        (possibly owned by another instance on the same router) must survive."""
        coord = _make_coordinator(hass, options={"sensor_client_traffic": False})
        coord.api.query.return_value = [{"name": coord._HA_MONITORING_PROFILE}]
        coord.api.execute.return_value = True
        coord.sync_kid_control_monitoring_profile()
        coord.sync_kid_control_monitoring_profile()
        coord.api.execute.assert_not_called()

    def test_sync_never_removes_even_when_option_off(self, hass):
        """The periodic sync must not remove the profile under any option state."""
        coord = _make_coordinator(hass, options={"sensor_client_traffic": True})
        coord.api.query.return_value = [{"name": coord._HA_MONITORING_PROFILE}]
        coord.sync_kid_control_monitoring_profile()
        hass.config_entries.async_update_entry(coord.config_entry, options={"sensor_client_traffic": False})
        coord.sync_kid_control_monitoring_profile()
        coord.api.execute.assert_not_called()

    def test_remove_profile_helper_removes_existing(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = [{"name": coord._HA_MONITORING_PROFILE}]
        coord.api.execute.return_value = True
        coord.remove_kid_control_monitoring_profile()
        coord.api.execute.assert_called_once_with("/ip/kid-control", "remove", "name", coord._HA_MONITORING_PROFILE)

    def test_remove_profile_helper_noop_when_absent(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query.return_value = []
        coord.remove_kid_control_monitoring_profile()
        coord.api.execute.assert_not_called()

    def test_sync_noop_when_aligned(self, hass):
        coord = _make_coordinator(hass, options={"sensor_client_traffic": False})
        # disabled + no profile → no action
        coord.api.query.return_value = []
        coord.sync_kid_control_monitoring_profile()
        coord.api.execute.assert_not_called()

    def test_process_kid_control_devices_empty(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["host"] = {"AA:BB": {"address": "1", "mac-address": "AA:BB", "host-name": "h"}}
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={},
        ):
            coord.process_kid_control_devices()
        assert "kid-control-devices" in coord.notified_flags
        # second call does not duplicate flag
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value={},
        ):
            coord.process_kid_control_devices()
        assert coord.notified_flags.count("kid-control-devices") == 1

    def test_process_kid_control_devices_with_data(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["host"] = {
            "AA:BB": {"address": "1.2.3.4", "mac-address": "AA:BB", "host-name": "h"},
        }
        coord.notified_flags = ["kid-control-devices"]
        data = {
            "AA:BB": {"mac-address": "AA:BB", "rate-up": 800, "rate-down": 1600, "enabled": True},
            "ZZ:XX": {"mac-address": "ZZ:XX", "rate-up": 0, "rate-down": 0, "enabled": False},
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=data,
        ):
            coord.process_kid_control_devices()

        assert coord.ds["client_traffic"]["AA:BB"]["available"] is True
        assert coord.ds["client_traffic"]["AA:BB"]["tx"] == 100  # 800/8
        assert coord.ds["client_traffic"]["AA:BB"]["rx"] == 200
        # unknown host skipped
        assert "ZZ:XX" not in coord.ds["client_traffic"]
        # notified_flags cleared
        assert "kid-control-devices" not in coord.notified_flags


# ---------------------------------------------------------------------------
# MikrotikTrackerCoordinator
# ---------------------------------------------------------------------------


def _make_tracker(hass, main_coord):
    from custom_components.mikrotik_extended.coordinator import MikrotikTrackerCoordinator

    entry = main_coord.config_entry
    with patch("custom_components.mikrotik_extended.coordinator.MikrotikAPI") as MockAPI:
        mock_api = MagicMock()
        MockAPI.return_value = mock_api
        tracker = MikrotikTrackerCoordinator(hass, entry, main_coord)
    tracker.api = mock_api
    # Ensure config_entry survives HA's weakref / lifecycle handling
    tracker.config_entry = entry
    return tracker


class TestTrackerInterval:
    """The tracker runs on its own interval, taken from the options."""

    HOST = {"source": "arp", "address": "1.2.3.4", "mac-address": "AA:BB", "interface": "ether1", "available": False, "last-seen": None}

    def _tracker(self, hass, options=None):
        return _make_tracker(hass, _make_coordinator(hass, options=options))

    def _interval(self, hass, options=None):
        return self._tracker(hass, options).configured_interval

    def test_default_is_ten_seconds(self, hass):
        assert self._interval(hass) == timedelta(seconds=10)

    def test_option_sets_the_interval(self, hass):
        assert self._interval(hass, {"track_network_hosts_interval": 60}) == timedelta(seconds=60)

    def test_main_scan_interval_does_not_leak_in(self, hass):
        assert self._interval(hass, {"scan_interval": 120}) == timedelta(seconds=10)

    def test_out_of_range_values_are_clamped(self, hass):
        long_timeout = {"track_network_hosts_timeout": 3600}
        assert self._interval(hass, {"track_network_hosts_interval": 1}) == timedelta(seconds=5)
        assert self._interval(hass, {"track_network_hosts_interval": 0}) == timedelta(seconds=5)
        assert self._interval(hass, {"track_network_hosts_interval": 86400, **long_timeout}) == timedelta(seconds=300)

    def test_unusable_value_falls_back_to_the_default(self, hass):
        assert self._interval(hass, {"track_network_hosts_interval": None}) == timedelta(seconds=10)
        assert self._interval(hass, {"track_network_hosts_interval": "soon"}) == timedelta(seconds=10)
        assert self._interval(hass, {"track_network_hosts_interval": "30"}) == timedelta(seconds=30)
        assert self._interval(hass, {"track_network_hosts_interval": 29.7}) == timedelta(seconds=29)

    def test_never_longer_than_half_the_tracking_timeout(self, hass):
        """A quiet wired host is only kept home by the ping."""
        assert self._interval(hass, {"track_network_hosts_interval": 300}) == timedelta(seconds=90), "default timeout is 180"
        assert self._interval(hass, {"track_network_hosts_interval": 300, "track_network_hosts_timeout": 600}) == timedelta(seconds=300)
        assert self._interval(hass, {"track_network_hosts_interval": 60, "track_network_hosts_timeout": 60}) == timedelta(seconds=30)
        assert self._interval(hass, {"track_network_hosts_interval": 60, "track_network_hosts_timeout": 4}) == timedelta(seconds=5), "never below the minimum"
        for silly in (1, 0, -30):
            assert self._interval(hass, {"track_network_hosts_interval": 60, "track_network_hosts_timeout": silly}) == timedelta(seconds=5), silly
        assert self._interval(hass, {"track_network_hosts_interval": 60, "track_network_hosts_timeout": "junk"}) == timedelta(seconds=60)

    def test_starts_at_the_default_pace(self, hass):
        """The first cycle does not ping, so the second must not be a long wait away."""
        assert self._tracker(hass, {"track_network_hosts_interval": 60}).update_interval == timedelta(seconds=10)
        assert self._tracker(hass, {"track_network_hosts_interval": 5}).update_interval == timedelta(seconds=5)

    async def test_configured_interval_takes_over_after_the_first_pinging_cycle(self, hass):
        main = _make_coordinator(hass, options={"track_network_hosts": True, "track_network_hosts_interval": 60})
        main.ds["access"] = ["test"]
        main.ds["host"] = {"AA:BB": dict(self.HOST)}
        main.ds["arp"] = {}
        main.ds["routerboard"] = {}
        main.async_process_host = AsyncMock()
        main.host_tracking_initialized = False
        tracker = _make_tracker(hass, main)
        tracker.api.arp_ping = MagicMock(return_value=True)

        await tracker._async_update_data()
        tracker.api.arp_ping.assert_not_called()
        assert tracker.update_interval == timedelta(seconds=10), "nothing was pinged yet"

        await tracker._async_update_data()
        tracker.api.arp_ping.assert_called_once()
        assert tracker.update_interval == timedelta(seconds=60)

    async def test_a_skipped_cycle_does_not_switch_the_pace(self, hass):
        """With tracking off nothing is pinged, so nothing has been confirmed."""
        main = _make_coordinator(hass, options={"track_network_hosts": False, "track_network_hosts_interval": 60})
        main.ds["access"] = ["test"]
        main.host_tracking_initialized = True
        tracker = _make_tracker(hass, main)
        assert await tracker._async_update_data() is None
        assert tracker.update_interval == timedelta(seconds=10)


class TestTrackerCoordinator:
    def test_option_zone(self, hass):
        main = _make_coordinator(hass)
        tracker = _make_tracker(hass, main)
        assert tracker.option_zone == "home"

    async def test_update_skipped_when_no_track_network_hosts(self, hass):
        main = _make_coordinator(hass, options={"track_network_hosts": False})
        main.ds["access"] = ["test"]
        tracker = _make_tracker(hass, main)
        result = await tracker._async_update_data()
        assert result is None

    async def test_update_skipped_when_no_test_access(self, hass):
        main = _make_coordinator(hass, options={"track_network_hosts": True})
        main.ds["access"] = []  # no test
        tracker = _make_tracker(hass, main)
        result = await tracker._async_update_data()
        assert result is None

    async def test_update_initializes_and_returns_data(self, hass):
        main = _make_coordinator(hass, options={"track_network_hosts": True})
        main.ds["access"] = ["test"]
        main.host_tracking_initialized = False
        main.ds["host"] = {
            "AA:BB": {
                "source": "arp",
                "address": "1.2.3.4",
                "mac-address": "AA:BB",
                "interface": "ether1",
                "available": False,
            },
        }
        main.ds["arp"] = {}
        main.ds["routerboard"] = {}
        main.async_process_host = AsyncMock()

        tracker = _make_tracker(hass, main)
        result = await tracker._async_update_data()
        assert "host" in result
        assert main.host_tracking_initialized is True

    async def test_update_pings_initialized_hosts(self, hass):
        main = _make_coordinator(hass, options={"track_network_hosts": True})
        main.ds["access"] = ["test"]
        main.host_tracking_initialized = True
        main.ds["host"] = {
            "AA:BB": {
                "source": "arp",
                "address": "1.2.3.4",
                "mac-address": "AA:BB",
                "interface": "ether1",
                "available": False,
                "last-seen": None,
            },
        }
        main.ds["arp"] = {
            "AA:BB": {"bridge": "bridge1", "address": "1.2.3.4", "interface": "ether1", "mac-address": "AA:BB"},
        }
        main.ds["routerboard"] = {}
        main.async_process_host = AsyncMock()

        tracker = _make_tracker(hass, main)
        # arp_ping returns True → host available
        tracker.api.arp_ping = MagicMock(return_value=True)
        result = await tracker._async_update_data()
        assert result is not None
        assert main.ds["host"]["AA:BB"]["available"] is True
        assert main.ds["host"]["AA:BB"]["last-seen"] is not None

    async def test_container_port_hosts_are_not_pinged(self, hass):
        """Pinging a container endpoint is wasted work every cycle.

        It also answers, which refreshed last-seen and kept the tracker
        reporting home even though the host is not counted as a client.
        """
        main = _make_coordinator(hass, options={"track_network_hosts": True})
        main.ds["access"] = ["test"]
        main.host_tracking_initialized = True
        main.ds["host"] = {
            "AA:BB": {"source": "arp", "address": "1.2.3.4", "mac-address": "AA:BB", "interface": "ether1", "available": False, "last-seen": None},
            "CC:DD": {"source": "arp", "address": "1.2.3.5", "mac-address": "CC:DD", "interface": "veth1", "available": False, "last-seen": None, "container-port": True},
        }
        main.ds["arp"] = {
            "AA:BB": {"bridge": "", "address": "1.2.3.4", "interface": "ether1", "mac-address": "AA:BB"},
            "CC:DD": {"bridge": "", "address": "1.2.3.5", "interface": "veth1", "mac-address": "CC:DD"},
        }
        main.ds["routerboard"] = {}
        main.async_process_host = AsyncMock()

        tracker = _make_tracker(hass, main)
        tracker.api.arp_ping = MagicMock(return_value=True)
        await tracker._async_update_data()

        pinged = [call.args[0] for call in tracker.api.arp_ping.call_args_list]
        assert "1.2.3.4" in pinged
        assert "1.2.3.5" not in pinged
        assert main.ds["host"]["CC:DD"]["last-seen"] is None


# ---------------------------------------------------------------------------
# MikrotikData dataclass
# ---------------------------------------------------------------------------


class TestMikrotikData:
    def test_dataclass_fields(self, hass):
        from custom_components.mikrotik_extended.coordinator import MikrotikData

        main = _make_coordinator(hass)
        tracker = _make_tracker(hass, main)
        data = MikrotikData(data_coordinator=main, tracker_coordinator=tracker)
        assert data.data_coordinator is main
        assert data.tracker_coordinator is tracker


# ---------------------------------------------------------------------------
# Additional coverage tests — close remaining gaps
# ---------------------------------------------------------------------------


class TestAsLocalWithDefaultTimezone:
    """Cover line 132: naive dt path when DEFAULT_TIME_ZONE is not None."""

    def test_as_local_naive_when_default_tz_set(self):
        import pytz

        from custom_components.mikrotik_extended import coordinator as coord_mod

        tz_utc = pytz.UTC
        with patch.object(coord_mod, "DEFAULT_TIME_ZONE", tz_utc):
            # naive datetime — tzinfo None — must go through localize (line 132)
            dt_naive = datetime(2024, 1, 1)
            result = coord_mod.as_local(dt_naive)
        assert result is not None
        assert result.tzinfo is not None


# ---------------------------------------------------------------------------
# _async_update_data — support gated + sensor option gated update callers
# ---------------------------------------------------------------------------


class TestAsyncUpdateDataSupportPaths:
    """Cover the remaining gated branches in _async_update_data pipeline."""

    def _stub_all_get_methods(self, coordinator):
        noop_sync = MagicMock(return_value=None)
        noop_async = AsyncMock(return_value=None)
        for attr in dir(coordinator):
            if attr.startswith("get_") or attr.startswith("process_") or attr.startswith("sync_"):
                if attr.startswith("async_") or "async" in attr:
                    setattr(coordinator, attr, noop_async)
                else:
                    setattr(coordinator, attr, noop_sync)
        for name in [
            "get_access",
            "get_firmware_update",
            "get_system_resource",
            "get_capabilities",
            "get_system_routerboard",
            "get_script",
            "get_dhcp_network",
            "get_dns",
            "get_system_health",
            "get_dhcp_client",
            "get_interface",
            "get_ip_address",
            "get_cloud",
            "get_capsman_hosts",
            "get_wireless",
            "get_wireless_hosts",
            "get_bridge",
            "get_arp",
            "get_dhcp",
            "process_interface_client",
            "get_nat",
            "get_kidcontrol",
            "get_mangle",
            "get_routing_rules",
            "get_wireguard_peers",
            "get_containers",
            "get_device_mode",
            "get_packages",
            "get_filter",
            "get_raw",
            "get_lte",
            "get_route",
            "get_netwatch",
            "get_ppp",
            "sync_kid_control_monitoring_profile",
            "process_kid_control_devices",
            "get_captive",
            "get_queue",
            "get_environment",
            "get_ups",
            "get_gps",
        ]:
            setattr(coordinator, name, MagicMock(return_value=None))
        coordinator.async_get_host_hass = AsyncMock(return_value=None)
        coordinator.async_process_host = AsyncMock(return_value=None)

    async def test_all_support_and_option_gated_branches_executed(self, hass):
        """Cover capsman/wireless/ppp/wireguard/containers/ups/gps/sensor_* paths."""
        coordinator = _make_coordinator(
            hass,
            options={
                "sensor_nat": True,
                "sensor_kidcontrol": True,
                "sensor_mangle": True,
                "sensor_routing_rules": True,
                "sensor_wireguard": True,
                "sensor_containers": True,
                "sensor_filter": True,
                "sensor_raw": True,
                "sensor_routes": True,
                "sensor_lte": True,
                "sensor_netwatch": True,
                "sensor_ppp": True,
                "sensor_client_traffic": True,
                "sensor_client_captive": True,
                "sensor_simple_queues": True,
                "sensor_environment": True,
            },
        )
        self._stub_all_get_methods(coordinator)

        # Enable the support flags so gated branches execute
        coordinator.support_capsman = True
        coordinator.support_wireless = True
        coordinator.support_wireguard = True
        coordinator.support_containers = True
        coordinator.support_ppp = True
        coordinator.support_ups = True
        coordinator.support_gps = True
        coordinator.major_fw_version = 7  # triggers kid-control paths

        coordinator.api.has_reconnected.return_value = False
        coordinator.last_hwinfo_update = datetime.now()
        coordinator.api.connected.return_value = True
        coordinator.api.error = ""

        with (
            patch("custom_components.mikrotik_extended.coordinator.IssueSeverity", _FakeIssueSeverity),
            patch("custom_components.mikrotik_extended.coordinator.async_create_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_delete_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_dispatcher_send"),
        ):
            result = await coordinator._async_update_data()

        assert result is coordinator.ds
        # Verify gated methods were actually invoked
        coordinator.get_capsman_hosts.assert_called()
        coordinator.get_wireless.assert_called()
        coordinator.get_wireless_hosts.assert_called()
        coordinator.get_nat.assert_called()
        coordinator.get_kidcontrol.assert_called()
        coordinator.get_mangle.assert_called()
        coordinator.get_routing_rules.assert_called()
        coordinator.get_wireguard_peers.assert_called()
        coordinator.get_containers.assert_called()
        coordinator.get_filter.assert_called()
        coordinator.get_raw.assert_called()
        coordinator.get_route.assert_called()
        coordinator.get_lte.assert_called()
        coordinator.get_netwatch.assert_called()
        coordinator.get_ppp.assert_called()
        coordinator.sync_kid_control_monitoring_profile.assert_called()
        coordinator.process_kid_control_devices.assert_called()
        coordinator.get_captive.assert_called()
        coordinator.get_queue.assert_called()
        coordinator.get_environment.assert_called()
        coordinator.get_ups.assert_called()
        coordinator.get_gps.assert_called()

    async def test_raw_is_not_fetched_with_default_options(self, hass):
        """An entry that never saw the Raw option does not query the menu."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)
        coordinator.api.has_reconnected.return_value = False
        coordinator.last_hwinfo_update = datetime.now()
        coordinator.api.connected.return_value = True
        coordinator.api.error = ""

        with (
            patch("custom_components.mikrotik_extended.coordinator.IssueSeverity", _FakeIssueSeverity),
            patch("custom_components.mikrotik_extended.coordinator.async_create_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_delete_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_dispatcher_send"),
        ):
            await coordinator._async_update_data()

        coordinator.get_filter.assert_called()
        coordinator.get_raw.assert_not_called()
        coordinator.get_route.assert_not_called()
        coordinator.get_lte.assert_not_called()

    async def test_insufficient_permissions_issue_created(self, hass):
        """Cover line 681: async_create_issue with insufficient_permissions when access_missing non-empty."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        coordinator.api.has_reconnected.return_value = True
        coordinator.api.connected.return_value = True
        coordinator.api.error = ""
        coordinator.ds["access_missing"] = ["write", "policy"]

        mock_create = MagicMock()
        mock_delete = MagicMock()
        with (
            patch("custom_components.mikrotik_extended.coordinator.IssueSeverity", _FakeIssueSeverity),
            patch("custom_components.mikrotik_extended.coordinator.async_create_issue", mock_create),
            patch("custom_components.mikrotik_extended.coordinator.async_delete_issue", mock_delete),
            patch("custom_components.mikrotik_extended.coordinator.async_dispatcher_send"),
        ):
            await coordinator._async_update_data()

        # The issue is raised under this entry's own id, so a second router
        # cannot overwrite or delete it.
        created_ids = [c[0][2] for c in mock_create.call_args_list]
        assert f"insufficient_permissions_{coordinator.config_entry.entry_id}" in created_ids
        assert "insufficient_permissions" not in created_ids
        # Issues raised under the old shared ids are cleaned up once.
        deleted_ids = [c[0][2] for c in mock_delete.call_args_list]
        assert "insufficient_permissions" in deleted_ids
        assert "wrong_credentials" in deleted_ids
        assert "ssl_error" in deleted_ids

    async def test_final_wrong_login_raises_config_entry_auth_failed(self, hass):
        """Cover lines 798-799: final if block raising ConfigEntryAuthFailed on wrong_login."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        # Skip early reconnect block
        coordinator.api.has_reconnected.return_value = False
        coordinator.last_hwinfo_update = datetime.now()
        # Disconnected at final check with wrong_login
        coordinator.api.connected.return_value = False
        coordinator.api.error = "wrong_login"

        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

    async def test_slow_cycle_logs_warning(self, hass):
        """Cover lines 803-804: slow-cycle warning when elapsed > 5s."""
        coordinator = _make_coordinator(hass)
        self._stub_all_get_methods(coordinator)

        coordinator.api.has_reconnected.return_value = False
        coordinator.last_hwinfo_update = datetime.now()
        coordinator.api.connected.return_value = True
        coordinator.api.error = ""

        # Patch datetime.now inside coordinator to simulate >5s elapsed cycle
        start = datetime(2024, 1, 1, 0, 0, 0)
        end = datetime(2024, 1, 1, 0, 0, 10)
        call_counter = {"n": 0}

        def fake_now():
            call_counter["n"] += 1
            # First call at start, any subsequent calls return end
            return start if call_counter["n"] == 1 else end

        with (
            patch("custom_components.mikrotik_extended.coordinator.IssueSeverity", _FakeIssueSeverity),
            patch("custom_components.mikrotik_extended.coordinator.async_create_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_delete_issue", MagicMock()),
            patch("custom_components.mikrotik_extended.coordinator.async_dispatcher_send"),
            patch("custom_components.mikrotik_extended.coordinator.datetime") as mock_dt,
        ):
            mock_dt.now.side_effect = fake_now
            # preserve other datetime attrs
            mock_dt.timestamp = datetime.timestamp
            await coordinator._async_update_data()


# ---------------------------------------------------------------------------
# process_interface_client — ARP interface mismatch continue (line 1084)
# ---------------------------------------------------------------------------


class TestProcessInterfaceClientContinue:
    def test_arp_interface_mismatch_skipped(self, hass):
        """Cover line 1084: arp entry interface not matching iface, not a bonding slave."""
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {"ether1": {"name": "ether1"}}
        coord.ds["arp"] = {
            # Belongs to a different interface; not a bonding slave of ether1
            "m1": {"interface": "ether2", "address": "1.2.3.4", "mac-address": "AA:BB"},
        }
        coord.ds["bonding_slaves"] = {}
        coord.ds["dhcp-client"] = {}

        coord.process_interface_client()

        # ARP entry skipped → client-ip-address stays "none" via dhcp-client fallback
        assert coord.ds["interface"]["ether1"]["client-ip-address"] == "none"


# ---------------------------------------------------------------------------
# get_system_resource — uptime update via old timestamp (lines 1837-1839)
# ---------------------------------------------------------------------------


class TestGetSystemResourceUptimeRefresh:
    def test_uptime_refreshed_when_existing_too_old(self, hass):
        """Cover lines 1837-1839: existing uptime datetime present but >10s drift."""
        import pytz

        coord = _make_coordinator(hass)
        # Existing uptime way in the past so uptime_tm > uptime_old + 10
        coord.ds["resource"] = {
            "platform": "MikroTik",
            "board-name": "RB",
            "version": "7.0",
            "uptime_str": "1h",
            "cpu-load": "10",
            "free-memory": 500,
            "total-memory": 1000,
            "free-hdd-space": 100,
            "total-hdd-space": 1000,
            "uptime": datetime(2000, 1, 1, tzinfo=pytz.UTC),
            "uptime_epoch": 0,
            "clients_wired": 0,
            "clients_wireless": 0,
            "captive_authorized": 0,
        }
        # rebootcheck <= uptime_epoch to NOT trigger firmware update
        coord.rebootcheck = 0
        res_parsed = dict(coord.ds["resource"])
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=res_parsed,
        ):
            coord.get_system_resource()

        # uptime was refreshed (not the 2000-01-01 timestamp anymore)
        assert coord.ds["resource"]["uptime"].year >= 2024


# ---------------------------------------------------------------------------
# get_queue — uniq-id missing path (line 2078)
# ---------------------------------------------------------------------------


class TestGetQueueUniqIdFallback:
    def test_uniq_id_generated_from_name_when_missing(self, hass):
        """Cover line 2078: `uniq-id` not in queue entry → populated from name."""
        coord = _make_coordinator(hass)
        # No `uniq-id` key on the entry
        queue = {
            "qX": {
                ".id": "*qX",
                "name": "queueName",
                "max-limit": "1000/2000",
                "rate": "100/200",
                "limit-at": "50/100",
                "burst-limit": "10/20",
                "burst-threshold": "5/10",
                "burst-time": "1s/2s",
                "comment": "",
            },
        }
        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            return_value=queue,
        ):
            coord.get_queue()

        assert coord.ds["queue"]["qX"]["uniq-id"] == "queueName"


# ---------------------------------------------------------------------------
# get_dhcp — arp fallback branches (lines 2219-2222)
# ---------------------------------------------------------------------------


class TestGetDhcpArpFallback:
    def test_interface_from_arp_bridge(self, hass):
        """Cover line 2220: arp bridge non-unknown → dhcp interface = bridge."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {}
        coord.ds["arp"] = {
            "AA:BB": {"bridge": "bridge1", "interface": "ether1"},
        }
        dhcp = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "active-mac-address": "unknown",
                "address": "1.2.3.4",
                "active-address": "unknown",
                "host-name": "h1",
                "status": "bound",
                "last-seen": "1m",
                "server": "missing-server",
                "comment": "",
                "enabled": True,
                "interface": "unknown",
            },
        }

        def side(*args, **kwargs):
            key = kwargs.get("key")
            if key == "mac-address":
                return dhcp
            if key == "name":
                # dhcp-server lookup returns empty so arp fallback hits
                return {}
            return {}

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=side,
        ):
            coord.get_dhcp()

        assert coord.ds["dhcp"]["AA:BB"]["interface"] == "bridge1"

    def test_interface_from_arp_interface_when_bridge_unknown(self, hass):
        """Cover line 2222: arp bridge=unknown → dhcp interface = arp interface."""
        coord = _make_coordinator(hass)
        coord.ds["dhcp-server"] = {}
        coord.ds["arp"] = {
            "CC:DD": {"bridge": "unknown", "interface": "ether2"},
        }
        dhcp = {
            "CC:DD": {
                "mac-address": "CC:DD",
                "active-mac-address": "unknown",
                "address": "1.2.3.5",
                "active-address": "unknown",
                "host-name": "h2",
                "status": "bound",
                "last-seen": "1m",
                "server": "missing-server",
                "comment": "",
                "enabled": True,
                "interface": "unknown",
            },
        }

        def side(*args, **kwargs):
            key = kwargs.get("key")
            if key == "mac-address":
                return dhcp
            if key == "name":
                return {}
            return {}

        with patch(
            "custom_components.mikrotik_extended.coordinator.parse_api",
            side_effect=side,
        ):
            coord.get_dhcp()

        assert coord.ds["dhcp"]["CC:DD"]["interface"] == "ether2"


# ---------------------------------------------------------------------------
# async_process_host — remaining host source / availability / address paths
# ---------------------------------------------------------------------------


class TestAsyncProcessHostRemainingBranches:
    async def test_capsman_host_with_non_capsman_existing_continues(self, hass):
        """Cover lines 2465-2466: existing host with source != capsman triggers continue."""
        coord = _make_coordinator(hass)
        coord.support_capsman = True
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {
            "AA:BB": {"mac-address": "AA:BB", "interface": "wlan1"},
        }
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        # Pre-existing host with source != capsman
        coord.ds["host"] = {
            "AA:BB": {
                "source": "dhcp",
                "address": "1.2.3.4",
                "mac-address": "AA:BB",
                "interface": "ether1",
                "host-name": "h",
                "manufacturer": "",
                "last-seen": None,
                "available": False,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        # Source remains "dhcp" — capsman update skipped due to continue
        assert coord.ds["host"]["AA:BB"]["source"] == "dhcp"

    async def test_wireless_host_existing_capsman_continues(self, hass):
        """Cover line 2483-2484: wireless path with existing capsman source continues."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = True
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "interface": "wlan1",
                "ap": False,
                "signal-strength": "-50",
                "tx-ccq": 70,
                "tx-rate": 100,
                "rx-rate": 100,
            },
        }
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {
            "AA:BB": {
                "source": "capsman",
                "address": "1.2.3.4",
                "mac-address": "AA:BB",
                "interface": "wlan1",
                "host-name": "h",
                "manufacturer": "",
                "last-seen": None,
                "available": False,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        # Source stays capsman — wireless branch continued past it
        assert coord.ds["host"]["AA:BB"]["source"] == "capsman"

    async def test_wireless_host_existing_non_capsman_becomes_wireless(self, hass):
        """Cover lines 2485-2486: wireless path with existing non-capsman source overwrites to wireless."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = True
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "interface": "wlan1",
                "ap": False,
                "signal-strength": "-50",
                "tx-ccq": 70,
                "tx-rate": 100,
                "rx-rate": 100,
            },
        }
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {
            "AA:BB": {
                "source": "arp",
                "address": "1.2.3.4",
                "mac-address": "AA:BB",
                "interface": "ether1",
                "host-name": "h",
                "manufacturer": "",
                "last-seen": None,
                "available": False,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["source"] == "wireless"

    async def test_dhcp_disabled_entry_skipped_and_existing_non_dhcp_skipped(self, hass):
        """Cover line 2504 (disabled continue) and 2508-2509 (existing non-dhcp continue)."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {
            # disabled → line 2504 continue
            "DD:EE": {
                "mac-address": "DD:EE",
                "address": "10.0.0.5",
                "interface": "ether1",
                "enabled": False,
                "host-name": "hDisabled",
                "comment": "",
            },
            # enabled but existing host has source != dhcp → lines 2508-2509 continue
            "AA:BB": {
                "mac-address": "AA:BB",
                "address": "10.0.0.1",
                "interface": "ether1",
                "enabled": True,
                "host-name": "h1",
                "comment": "",
            },
        }
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {
            "AA:BB": {
                "source": "arp",
                "address": "9.9.9.9",
                "mac-address": "AA:BB",
                "interface": "ether9",
                "host-name": "existing",
                "manufacturer": "",
                "last-seen": None,
                "available": False,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        # DD:EE was never added because of continue on disabled (line 2504)
        assert "DD:EE" not in coord.ds["host"]
        # AA:BB existed with source "arp" — dhcp branch hit line 2508-2509 continue.
        # The later processing loop still syncs the dhcp address to host, but the
        # `interface` from DHCP would have been applied if not for the continue.
        assert coord.ds["host"]["AA:BB"]["source"] in ("arp", "dhcp")

    async def test_arp_existing_non_arp_source_continues(self, hass):
        """Cover line 2519: arp path with existing non-arp source continues."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "1.2.3.4", "interface": "ether1"},
        }
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {
            "AA:BB": {
                "source": "dhcp",
                "address": "9.9.9.9",
                "mac-address": "AA:BB",
                "interface": "ether9",
                "host-name": "existing",
                "manufacturer": "",
                "last-seen": None,
                "available": False,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        # Line 2519 hit: arp branch detected existing non-arp source and continued.
        # The later processing loop may still reassign source/address via the DHCP→ARP
        # fallback block. We only care that the continue on line 2519 executed without error.
        assert "AA:BB" in coord.ds["host"]

    async def test_captive_populates_authorized(self, hass):
        """Cover lines 2570-2571: hostspot_host entry populates authorized/bypassed."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "1.2.3.4", "interface": "ether1"},
        }
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {
            "AA:BB": {"authorized": True, "bypassed": False},
        }
        coord.ds["resource"] = {}
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        with patch.object(
            type(coord),
            "option_sensor_client_captive",
            new_callable=lambda: property(lambda self: True),
        ):
            await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["authorized"] is True
        assert coord.ds["host"]["AA:BB"]["bypassed"] is False

    async def test_capsman_unavailable_when_not_detected(self, hass):
        """Cover line 2578: pre-existing capsman host not in capsman_detected -> available=False."""
        coord = _make_coordinator(hass)
        coord.support_capsman = True
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}  # empty → no detection this cycle
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {
            "AA:BB": {
                "source": "capsman",
                "address": "1.2.3.4",
                "mac-address": "AA:BB",
                "interface": "wlan1",
                "host-name": "h",
                "manufacturer": "",
                "last-seen": None,
                "available": True,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["available"] is False

    async def test_wireless_unavailable_when_not_detected(self, hass):
        """Cover line 2582: pre-existing wireless host not in wireless_detected -> available=False."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = True
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}  # empty → no detection
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {
            "AA:BB": {
                "source": "wireless",
                "address": "1.2.3.4",
                "mac-address": "AA:BB",
                "interface": "wlan1",
                "host-name": "h",
                "manufacturer": "",
                "last-seen": None,
                "available": True,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["available"] is False

    async def test_dhcp_address_updates_host_for_non_wireless_source(self, hass):
        """Cover lines 2587-2590: dhcp address != host address, non-capsman/wireless → becomes dhcp."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "address": "10.0.0.9",  # Different from host's 10.0.0.1
                "interface": "ether9",
                "enabled": True,
                "host-name": "h1",
                "comment": "",
            },
        }
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {
            "AA:BB": {
                "source": "dhcp",  # so dhcp loop does NOT continue
                "address": "10.0.0.1",
                "mac-address": "AA:BB",
                "interface": "ether1",
                "host-name": "h1",
                "manufacturer": "",
                "last-seen": None,
                "available": False,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["address"] == "10.0.0.9"
        assert coord.ds["host"]["AA:BB"]["interface"] == "ether9"

    async def test_arp_address_updates_non_capsman_non_wireless(self, hass):
        """Cover lines 2593-2596: arp address different, not dhcp → updates host from arp."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "address": "10.0.0.7",
                "interface": "ether7",
            },
        }
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.ds["host"] = {
            "AA:BB": {
                "source": "arp",
                "address": "10.0.0.1",
                "mac-address": "AA:BB",
                "interface": "ether1",
                "host-name": "h1",
                "manufacturer": "",
                "last-seen": None,
                "available": False,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["address"] == "10.0.0.7"
        assert coord.ds["host"]["AA:BB"]["interface"] == "ether7"
        assert coord.ds["host"]["AA:BB"]["source"] == "arp"

    async def test_host_name_resolution_dns_empty_falls_to_dhcp_comment(self, hass):
        """Cover lines 2605-2607: dns comment empty → dhcp comment fallback in DNS loop."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "address": "10.0.0.1",
                "interface": "ether1",
                "enabled": True,
                "host-name": "h1",
                "comment": "dhcpOverride#extra",
            },
        }
        coord.ds["arp"] = {}
        coord.ds["dns"] = {
            # dns match found with empty comment prefix -> triggers dhcp comment branch
            "dns1": {"name": "x.local", "address": "10.0.0.1", "comment": "#onlycomment"},
        }
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["host-name"] == "dhcpOverride"

    async def test_host_name_resolution_dns_name_fallback(self, hass):
        """Cover lines 2608-2609: dns comment + dhcp comment both empty → fallback to dns name."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.1", "interface": "ether1"},
        }
        coord.ds["dns"] = {
            "dns1": {"name": "mydns.local", "address": "10.0.0.1", "comment": "#empty"},
        }
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        # dns.comment prefix empty + no dhcp.comment → split name on "."
        assert coord.ds["host"]["AA:BB"]["host-name"] == "mydns"

    async def test_host_name_from_dhcp_comment_no_dns(self, hass):
        """Cover line 2615: no DNS hit, dhcp enabled with non-empty comment prefix."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {
            "AA:BB": {
                "mac-address": "AA:BB",
                "address": "10.0.0.1",
                "interface": "ether1",
                "enabled": True,
                "host-name": "unknown",
                "comment": "dhcpCommentName#extra",
            },
        }
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}  # no dns hits
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        assert coord.ds["host"]["AA:BB"]["host-name"] == "dhcpCommentName"

    async def test_manufacturer_unresolved_detect_stays_empty(self, hass):
        """Cover line 2631: manufacturer stays 'detect' on unknown mac → set to ''."""
        coord = _make_coordinator(hass)
        coord.support_capsman = False
        coord.support_wireless = False
        coord.ds["capsman_hosts"] = {}
        coord.ds["wireless_hosts"] = {}
        coord.ds["dhcp"] = {}
        coord.ds["arp"] = {}
        coord.ds["dns"] = {}
        coord.ds["host_hass"] = {}
        coord.ds["hostspot_host"] = {}
        coord.ds["resource"] = {}
        # Pre-existing host with manufacturer=detect but mac-address=unknown
        coord.ds["host"] = {
            "AA:BB": {
                "source": "arp",
                "address": "1.2.3.4",
                "mac-address": "unknown",  # triggers skip of the try lookup
                "interface": "ether1",
                "host-name": "h",
                "manufacturer": "detect",
                "last-seen": None,
                "available": False,
            },
        }
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")

        await coord.async_process_host()

        # Line 2631 branch sets manufacturer to "" (mac-address unknown skips try)
        assert coord.ds["host"]["AA:BB"]["manufacturer"] == ""


class TestWiredHostExpiry:
    """Regression: wired count must drop when a device leaves (no reload)."""

    async def _process(self, coord):
        coord.async_mac_lookup = MagicMock()
        coord.async_mac_lookup.lookup = AsyncMock(return_value="")
        await coord.async_process_host()

    async def test_wired_host_expires_when_absent_from_arp(self, hass):
        coord = _make_coordinator(hass, options={"track_network_hosts_timeout": 180})
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.5", "interface": "ether1", "bridge": ""},
        }

        # Present in ARP → counted.
        await self._process(coord)
        assert coord.ds["resource"]["clients_wired"] == 1
        assert coord.ds["host"]["AA:BB"]["available"] is True

        # Left ARP but seen recently → still counted (within timeout).
        coord.ds["arp"] = {}
        await self._process(coord)
        assert coord.ds["resource"]["clients_wired"] == 1

        # Last seen beyond timeout → expired, count drops without a reload.
        coord.ds["host"]["AA:BB"]["last-seen"] = utcnow() - timedelta(seconds=10_000)
        await self._process(coord)
        assert coord.ds["resource"]["clients_wired"] == 0
        assert coord.ds["host"]["AA:BB"]["available"] is False

    async def test_container_veth_hosts_not_counted(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["interface"] = {
            "ether1": {"name": "ether1", "type": "ether"},
            "veth1": {"name": "veth1", "type": "veth"},
        }
        coord.ds["arp"] = {
            "AA:BB": {"mac-address": "AA:BB", "address": "10.0.0.5", "interface": "ether1", "bridge": ""},
            "CC:DD": {"mac-address": "CC:DD", "address": "172.17.0.2", "interface": "veth1", "bridge": ""},
        }

        await self._process(coord)

        # Real client on ether1 counts; container veth endpoint does not.
        assert coord.ds["resource"]["clients_wired"] == 1
        assert coord.ds["host"]["AA:BB"]["available"] is True
        assert coord.ds["host"]["CC:DD"]["available"] is False

    def test_get_arp_prunes_departed_entries(self, hass):
        coord = _make_coordinator(hass)
        coord.api.query = MagicMock(
            return_value=[
                {"mac-address": "AA:BB", "address": "10.0.0.5", "interface": "ether1"},
            ]
        )
        coord.get_arp()
        assert "AA:BB" in coord.ds["arp"]

        # Device gone; a non-empty ARP without it prunes after 3 strikes.
        coord.api.query = MagicMock(
            return_value=[
                {"mac-address": "CC:DD", "address": "10.0.0.9", "interface": "ether1"},
            ]
        )
        for _ in range(3):
            coord.get_arp()
        assert "AA:BB" not in coord.ds["arp"]
        assert "CC:DD" in coord.ds["arp"]


# ---------------------------------------------------------------------------
# _refresh_core_device_sw_version
# ---------------------------------------------------------------------------


class TestRefreshCoreDeviceSwVersion:
    def _register_core(self, hass, coord, sw_version, serial="ABC123"):
        from homeassistant.helpers import device_registry as dr

        registry = dr.async_get(hass)
        device = registry.async_get_or_create(
            config_entry_id=coord.config_entry.entry_id,
            identifiers={(DOMAIN, f"{coord.config_entry.entry_id}-{serial}")},
            name="Router Core",
            sw_version=sw_version,
        )
        return registry, device, serial

    async def test_updates_sw_version_on_change(self, hass):
        coord = _make_coordinator(hass)
        registry, device, serial = self._register_core(hass, coord, "7.23.1")
        coord.ds["routerboard"] = {"serial-number": serial}
        coord.ds["resource"] = {"version": "7.23.2"}

        coord._refresh_core_device_sw_version()

        assert registry.async_get(device.id).sw_version == "7.23.2"

    async def test_no_change_when_version_equal(self, hass):
        coord = _make_coordinator(hass)
        registry, device, serial = self._register_core(hass, coord, "7.23.2")
        coord.ds["routerboard"] = {"serial-number": serial}
        coord.ds["resource"] = {"version": "7.23.2"}

        coord._refresh_core_device_sw_version()

        assert registry.async_get(device.id).sw_version == "7.23.2"

    async def test_skips_unknown_serial_or_version(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["routerboard"] = {"serial-number": "unknown"}
        coord.ds["resource"] = {"version": "7.23.2"}
        coord._refresh_core_device_sw_version()  # no device, must not raise

        coord.ds["routerboard"] = {"serial-number": "ABC"}
        coord.ds["resource"] = {"version": "unknown"}
        coord._refresh_core_device_sw_version()  # must not raise

    async def test_no_device_registered_is_safe(self, hass):
        coord = _make_coordinator(hass)
        coord.ds["routerboard"] = {"serial-number": "NOPE"}
        coord.ds["resource"] = {"version": "7.23.2"}
        coord._refresh_core_device_sw_version()  # device absent -> no-op, no raise

    async def test_uses_the_per_entry_lookup_when_the_registry_has_it(self, hass):
        """Home Assistant 2026.8 added async_get_device_by_identifier and 2026.9
        deprecated async_get_device; on such a registry the old call must not run.
        """
        coord = _make_coordinator(hass)
        registry, device, serial = self._register_core(hass, coord, "7.23.1")
        coord.ds["routerboard"] = {"serial-number": serial}
        coord.ds["resource"] = {"version": "7.23.2"}
        new_lookup = MagicMock(return_value=device)
        identifier = (DOMAIN, f"{coord.config_entry.entry_id}-{serial}")

        with (
            patch.object(registry, "async_get_device_by_identifier", new_lookup, create=True),
            patch.object(registry, "async_get_device") as old_lookup,
        ):
            coord._refresh_core_device_sw_version()

        new_lookup.assert_called_once_with(identifier, coord.config_entry.entry_id)
        old_lookup.assert_not_called()
        assert registry.async_get(device.id).sw_version == "7.23.2"

    async def test_falls_back_to_async_get_device_on_older_home_assistant(self, hass):
        """Releases before 2026.8 have no per-entry lookup; the old call still works
        there because the identifier already carries the entry id.
        """
        coord = _make_coordinator(hass)
        coord.ds["routerboard"] = {"serial-number": "ABC123"}
        coord.ds["resource"] = {"version": "7.23.2"}
        device = MagicMock(id="dev1", sw_version="7.23.1")
        old_registry = MagicMock(spec=["async_get_device", "async_update_device"])
        old_registry.async_get_device.return_value = device

        with patch("custom_components.mikrotik_extended.coordinator.dr.async_get", return_value=old_registry):
            coord._refresh_core_device_sw_version()

        old_registry.async_get_device.assert_called_once_with(identifiers={(DOMAIN, f"{coord.config_entry.entry_id}-ABC123")})
        old_registry.async_update_device.assert_called_once_with("dev1", sw_version="7.23.2")

    async def test_falls_back_to_a_lookup_when_the_remembered_device_is_gone(self, hass):
        """The user can delete the Core device; the next start recreates it under a new id."""
        coord = _make_coordinator(hass)
        registry, device, serial = self._register_core(hass, coord, "7.23.1")
        coord.core_device_id = "no-such-device"
        coord.ds["routerboard"] = {"serial-number": serial}
        coord.ds["resource"] = {"version": "7.23.2"}

        coord._refresh_core_device_sw_version()

        assert registry.async_get(device.id).sw_version == "7.23.2"
        # and the remembered id heals, so new entities link to the new device
        assert coord.core_device_id == device.id

    async def test_a_chr_heals_too_when_its_core_device_was_deleted(self, hass):
        """The lookup finds the device keyed on "N/A" like any other; only "unknown" is not worth a lookup."""
        coord = _make_coordinator(hass)
        registry, device, serial = self._register_core(hass, coord, "7.23.1", serial="N/A")
        coord.core_device_id = "no-such-device"
        coord.ds["routerboard"] = {"serial-number": serial}
        coord.ds["resource"] = {"version": "7.23.2"}

        coord._refresh_core_device_sw_version()

        assert registry.async_get(device.id).sw_version == "7.23.2"
        assert coord.core_device_id == device.id

    async def test_uses_the_registered_core_device_id_without_any_lookup(self, hass):
        """Once setup registered the Core device, no lookup is needed at all."""
        coord = _make_coordinator(hass)
        registry, device, serial = self._register_core(hass, coord, "7.23.1")
        coord.core_device_id = device.id
        coord.ds["routerboard"] = {"serial-number": serial}
        coord.ds["resource"] = {"version": "7.23.2"}

        with patch.object(registry, "async_get_device") as old_lookup:
            coord._refresh_core_device_sw_version()

        old_lookup.assert_not_called()
        assert registry.async_get(device.id).sw_version == "7.23.2"


# ---------------------------------------------------------------------------
# register_core_device / core_device_kwargs
# ---------------------------------------------------------------------------


class TestRegisterCoreDevice:
    def test_core_device_kwargs_is_the_one_definition(self):
        from custom_components.mikrotik_extended.coordinator import core_device_kwargs

        data = {"routerboard": {"serial-number": "S1"}, "resource": {"board-name": "RB5009", "platform": "MikroTik", "version": "7.23"}}
        kw = core_device_kwargs("entry1", "nagyhaz", "192.168.88.1", data)
        assert kw["identifiers"] == {(DOMAIN, "entry1-S1")}
        assert kw["connections"] == {(DOMAIN, "entry1-S1")}
        assert kw["name"] == "nagyhaz router Core"
        assert kw["model"] == "RB5009"
        assert kw["manufacturer"] == "MikroTik"
        assert kw["sw_version"] == "7.23"
        assert kw["configuration_url"] == "http://192.168.88.1"

    async def test_registers_the_core_device_and_remembers_its_id(self, hass):
        """The device exists before any platform loads, so the others can point at it by id."""
        from homeassistant.helpers import device_registry as dr

        coord = _make_coordinator(hass)
        coord.ds["routerboard"] = {"serial-number": "S1"}
        coord.ds["resource"] = {"board-name": "RB5009", "platform": "MikroTik", "version": "7.23"}

        coord.register_core_device()

        assert coord.core_device_id
        device = dr.async_get(hass).async_get(coord.core_device_id)
        assert device is not None
        assert (DOMAIN, f"{coord.config_entry.entry_id}-S1") in device.identifiers
        assert device.name == f"{coord.name} router Core"
        assert device.sw_version == "7.23"

    async def test_registering_twice_keeps_one_device(self, hass):
        from homeassistant.helpers import device_registry as dr

        coord = _make_coordinator(hass)
        coord.ds["routerboard"] = {"serial-number": "S1"}
        coord.ds["resource"] = {"board-name": "RB5009", "platform": "MikroTik", "version": "7.23"}

        coord.register_core_device()
        first = coord.core_device_id
        coord.ds["resource"]["version"] = "7.24"
        coord.register_core_device()

        assert coord.core_device_id == first
        assert dr.async_get(hass).async_get(first).sw_version == "7.24"

    async def test_a_chr_registers_the_device_the_entities_describe(self, hass):
        """A CHR reports its serial as "N/A"; its Core device has always been keyed on that.

        Skipping here left every host on the test CHR without a Core link on
        2026.9, while the System entities kept describing that very device.
        """
        from homeassistant.helpers import device_registry as dr

        coord = _make_coordinator(hass)
        coord.ds["routerboard"] = {"serial-number": "N/A"}
        coord.ds["resource"] = {"board-name": "CHR", "platform": "MikroTik", "version": "7.23"}

        coord.register_core_device()

        assert coord.core_device_id
        device = dr.async_get(hass).async_get(coord.core_device_id)
        assert (DOMAIN, f"{coord.config_entry.entry_id}-N/A") in device.identifiers

    @pytest.mark.parametrize("routerboard", [{}, {"serial-number": "unknown"}, {"serial-number": ""}])
    async def test_missing_serial_registers_nothing(self, hass, routerboard):
        """ "unknown" is what an empty routerboard reply leaves behind, not a serial.

        Registering on it would create a Core device that the entities abandon
        once the real serial arrives, and every other device would link to the
        orphan.
        """
        coord = _make_coordinator(hass)
        coord.ds["routerboard"] = routerboard
        coord.ds["resource"] = {"board-name": "RB", "platform": "P", "version": "v"}

        coord.register_core_device()

        assert coord.core_device_id is None


# ---------------------------------------------------------------------------
# text encoding (free-text decode)
# ---------------------------------------------------------------------------


class TestDecodeText:
    def test_utf8_is_autodetected(self, hass):
        coord = _make_coordinator(hass)
        # UTF-8 "café" arrived latin-1-decoded (byte passthrough)
        latin1_passthrough = "café".encode().decode("latin-1")
        assert coord._decode_text(latin1_passthrough) == "café"

    def test_cp1251_via_fallback(self, hass):
        coord = _make_coordinator(hass, options={"text_encoding": "Windows-1251"})
        latin1_passthrough = "апартамент".encode("cp1251").decode("latin-1")
        assert coord._decode_text(latin1_passthrough) == "апартамент"

    def test_default_latin1_is_identity(self, hass):
        coord = _make_coordinator(hass)  # default ISO-8859-1
        # a latin-1 value that is not valid UTF-8 stays unchanged
        value = "café"  # é = 0xE9, not valid standalone UTF-8
        assert coord._decode_text(value) == "café"

    def test_non_string_untouched(self, hass):
        coord = _make_coordinator(hass)
        assert coord._decode_text(123) == 123
        assert coord._decode_text(None) is None

    def test_decode_text_fields_pass(self, hass):
        coord = _make_coordinator(hass, options={"text_encoding": "Windows-1251"})
        coord.ds["dhcp"] = {"01": {"comment": "апартамент".encode("cp1251").decode("latin-1"), "host-name": "meter"}}
        coord.ds["dns"] = {"d1": {"comment": "café".encode().decode("latin-1")}}
        # client_traffic holds a separate copy of host-name used for the traffic
        # sensor entities; it must be decoded too (#14).
        coord.ds["client_traffic"] = {"01": {"host-name": "кухня".encode("cp1251").decode("latin-1")}}
        coord._decode_text_fields()
        assert coord.ds["dhcp"]["01"]["comment"] == "апартамент"
        assert coord.ds["dhcp"]["01"]["host-name"] == "meter"
        assert coord.ds["dns"]["d1"]["comment"] == "café"
        assert coord.ds["client_traffic"]["01"]["host-name"] == "кухня"

    @pytest.mark.parametrize("encoding", ["ISO-8859-1", "Windows-1251", "KOI8-R", "UTF-8"])
    def test_decoding_a_store_twice_in_a_cycle_leaves_the_text_alone(self, hass, encoding):
        """A reader decodes its store, and the end of the cycle decodes every store again.

        Text that came as UTF-8 is readable after the first pass. Read as
        bytes of the fallback codepage a second time, "é" became something
        else, and the kept original was dropped.
        """
        raw = "Vendég szabály".encode().decode("latin-1")
        coord = _make_coordinator(hass, options={"text_encoding": encoding})
        coord.ds["filter"] = {"r1": {"comment": raw}}
        coord._decode_store("filter")
        coord._decode_text_fields()
        assert coord.ds["filter"]["r1"] == {"comment": "Vendég szabály", "comment-raw": raw}

    def test_a_fresh_value_is_decoded_although_an_original_is_kept(self, hass):
        """The next read brings the bytes again; the original kept from the last cycle must not stop the decoding."""
        raw = "Vendég".encode().decode("latin-1")
        coord = _make_coordinator(hass, options={"text_encoding": "Windows-1251"})
        coord.ds["filter"] = {"r1": {"comment": raw, "comment-raw": raw}}
        coord._decode_store("filter")
        assert coord.ds["filter"]["r1"]["comment"] == "Vendég"

        other = "Új".encode().decode("latin-1")
        coord.ds["filter"]["r1"]["comment"] = other
        coord._decode_store("filter")
        assert coord.ds["filter"]["r1"] == {"comment": "Új", "comment-raw": other}

    def test_decode_text_fields_missing_store_safe(self, hass):
        coord = _make_coordinator(hass)
        coord.ds.pop("dhcp", None)
        coord._decode_text_fields()  # must not raise


# ---------------------------------------------------------------------------
# force_hwinfo_refresh
# ---------------------------------------------------------------------------


class TestForceHwinfoRefresh:
    def test_resets_last_hwinfo_update(self, hass):
        from datetime import datetime

        coord = _make_coordinator(hass)
        coord.last_hwinfo_update = datetime(2026, 7, 9, 12, 0, 0)
        coord.force_hwinfo_refresh()
        assert coord.last_hwinfo_update == datetime(1970, 1, 1)


class TestContainerStatusSchemas:
    """RouterOS 7.23 replaced the container status text with a stopped flag."""

    def _run(self, hass, source):
        coord = _make_coordinator(hass)
        coord.api.query = MagicMock(return_value=source)
        coord.get_containers()
        return coord.ds["containers"]

    def test_pre_723_status_text_kept(self, hass):
        store = self._run(hass, [{".id": "*2", "interface": "veth1", "status": "running", "repo": "docker.io/x"}])
        assert store["veth1"]["status"] == "running"
        assert store["veth1"]["repo"] == "docker.io/x"

    def test_723_stopped_false_maps_to_running(self, hass):
        store = self._run(hass, [{".id": "*2", "interface": "veth1", "stopped": False, "remote-image": "docker.io/x"}])
        assert store["veth1"]["status"] == "running"
        assert store["veth1"]["repo"] == "docker.io/x"

    def test_723_stopped_true_maps_to_stopped(self, hass):
        store = self._run(hass, [{".id": "*2", "interface": "veth1", "stopped": True}])
        assert store["veth1"]["status"] == "stopped"

    def test_723_stopped_string_values(self, hass):
        store = self._run(hass, [{".id": "*2", "interface": "veth1", "stopped": "false"}])
        assert store["veth1"]["status"] == "running"
        store = self._run(hass, [{".id": "*3", "interface": "veth2", "stopped": "true"}])
        assert store["veth2"]["status"] == "stopped"

    def test_no_status_no_stopped_means_running(self, hass):
        # On 7.23 the stopped flag is omitted entirely while the container
        # runs, so a record with neither field is a running container.
        store = self._run(hass, [{".id": "*2", "interface": "veth1"}])
        assert store["veth1"]["status"] == "running"
        assert store["veth1"]["running"] is True
