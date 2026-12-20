"""shutdown and set_environment change the router, so only an administrator may call them."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized, UnknownUser

from custom_components.mikrotik_extended import async_setup
from custom_components.mikrotik_extended.const import DOMAIN

from .test_init import _make_entry

HOST = "10.0.0.1"
CALLS = [
    ("shutdown", {"host": HOST}),
    ("set_environment", {"name": "myVar", "value": "x"}),
    ("set_environment", {"name": "myVar", "action": "remove"}),
]


async def _setup(hass):
    await async_setup(hass, {})
    entry = _make_entry(hass, data={"host": HOST, "username": "admin", "password": "x", "port": 0, "ssl": False})
    coordinator = MagicMock()
    coordinator.host = HOST
    coordinator.config_entry = entry
    coordinator.ds = {"access": ["reboot"]}
    coordinator.api.connection_check = MagicMock(return_value=True)
    coordinator.api.set_env_variable = MagicMock(return_value=True)
    coordinator.api.remove_env_variable = MagicMock(return_value=True)
    coordinator.execute = MagicMock(return_value=True)
    coordinator.async_request_refresh = AsyncMock()
    entry.runtime_data = SimpleNamespace(data_coordinator=coordinator, tracker_coordinator=MagicMock())
    return coordinator


def _untouched(coordinator):
    coordinator.execute.assert_not_called()
    coordinator.api.connection_check.assert_not_called()
    coordinator.api.set_env_variable.assert_not_called()
    coordinator.api.remove_env_variable.assert_not_called()


@pytest.mark.parametrize(("service", "data"), CALLS)
async def test_a_user_who_is_no_administrator_is_turned_away(hass, hass_read_only_user, service, data):
    coordinator = await _setup(hass)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, service, data, blocking=True, context=Context(user_id=hass_read_only_user.id))
    _untouched(coordinator)


@pytest.mark.parametrize(("service", "data"), CALLS)
async def test_a_user_nobody_knows_is_turned_away(hass, service, data):
    coordinator = await _setup(hass)
    with pytest.raises(UnknownUser):
        await hass.services.async_call(DOMAIN, service, data, blocking=True, context=Context(user_id="no-such-user"))
    _untouched(coordinator)


async def test_the_check_comes_before_the_look_at_the_input(hass, hass_read_only_user):
    """A user who may not call it learns nothing about what a valid call looks like."""
    await _setup(hass)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, "shutdown", {}, blocking=True, context=Context(user_id=hass_read_only_user.id))
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, "set_environment", {"name": "bad name"}, blocking=True, context=Context(user_id=hass_read_only_user.id))


@pytest.mark.parametrize("user", ["admin", "nobody"])
async def test_an_administrator_and_an_automation_still_get_through(hass, hass_admin_user, user):
    """An automation runs without a user, and Home Assistant trusts it."""
    coordinator = await _setup(hass)
    context = Context(user_id=hass_admin_user.id) if user == "admin" else Context()
    await hass.services.async_call(DOMAIN, "shutdown", {"host": HOST}, blocking=True, context=context)
    coordinator.execute.assert_called_once_with("/system", "shutdown", None, None)
    await hass.services.async_call(DOMAIN, "set_environment", {"name": "myVar", "value": "x"}, blocking=True, context=context)
    coordinator.api.set_env_variable.assert_called_once_with("myVar", "x")
    await hass.services.async_call(DOMAIN, "set_environment", {"name": "myVar", "action": "remove"}, blocking=True, context=context)
    coordinator.api.remove_env_variable.assert_called_once_with("myVar")


@pytest.mark.parametrize("service", ["refresh_data", "send_magic_packet"])
async def test_the_other_actions_stay_open(hass, hass_read_only_user, service):
    coordinator = await _setup(hass)
    coordinator.api.wol = MagicMock(return_value=True)
    data = {"mac": "AA:BB:CC:DD:EE:FF", "interface": "bridge"} if service == "send_magic_packet" else {}
    hass.config_entries.async_entries(DOMAIN)[0].runtime_data.tracker_coordinator.async_request_refresh = AsyncMock()
    await hass.services.async_call(DOMAIN, service, data, blocking=True, context=Context(user_id=hass_read_only_user.id))
