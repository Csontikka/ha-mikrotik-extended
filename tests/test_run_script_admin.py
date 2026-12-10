"""The run_script service runs a script for an administrator, and for nobody else who is logged in."""

from __future__ import annotations

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized, UnknownUser

from custom_components.mikrotik_extended import async_setup
from custom_components.mikrotik_extended.const import DOMAIN

from .test_init import _script_router

HOST = "10.0.0.1"


async def _setup(hass):
    await async_setup(hass, {})
    return _script_router(hass, HOST, (True, "done"))


async def _call(hass, context, return_response=True):
    return await hass.services.async_call(DOMAIN, "run_script", {"name": "my script"}, blocking=True, return_response=return_response, context=context)


async def test_an_administrator_runs_the_script(hass, hass_admin_user):
    coordinator = await _setup(hass)
    answer = await _call(hass, Context(user_id=hass_admin_user.id))
    assert answer == {"result": {HOST: {"success": True, "output": "done"}}}
    coordinator.api.run_script_output.assert_called_once_with("my script", 10)


@pytest.mark.parametrize("return_response", [True, False])
async def test_a_user_who_is_no_administrator_is_turned_away(hass, hass_read_only_user, return_response):
    coordinator = await _setup(hass)
    with pytest.raises(Unauthorized):
        await _call(hass, Context(user_id=hass_read_only_user.id), return_response)
    # the script is not started and the router is not asked anything
    coordinator.api.run_script_output.assert_not_called()
    coordinator.async_request_refresh.assert_not_awaited()


async def test_a_user_nobody_knows_is_turned_away(hass):
    coordinator = await _setup(hass)
    with pytest.raises(UnknownUser):
        await _call(hass, Context(user_id="no-such-user"))
    coordinator.api.run_script_output.assert_not_called()


async def test_a_call_without_a_user_still_works(hass):
    """An automation or a script runs without a user, and Home Assistant trusts it."""
    coordinator = await _setup(hass)
    assert (await _call(hass, Context()))["result"][HOST]["success"] is True
    assert await _call(hass, None, return_response=False) is None
    assert coordinator.api.run_script_output.call_count == 2
