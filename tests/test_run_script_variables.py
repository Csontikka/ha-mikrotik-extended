"""run_script with values for the script, and without waiting for it."""

from __future__ import annotations

import re
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.mikrotik_extended import async_setup
from custom_components.mikrotik_extended.const import DOMAIN
from custom_components.mikrotik_extended.mikrotikapi import MikrotikAPI

from .test_init import _script_router
from .test_mikrotikapi import _ScriptRouter

HOST = "10.0.0.1"
NASTY = 'x" ; /log info "in" ; $a \\ [/system reboot] árvíz\r\n{}'


def _api(router):
    api = MikrotikAPI("192.168.88.1", "admin", "pass")
    api._connected = True
    api._connection = router
    return api


# ---------------------------------------------------------------------------
# the command text
# ---------------------------------------------------------------------------
def test_without_values_the_script_is_run_as_before():
    assert MikrotikAPI._script_call("*5") == "/system script run *5"
    assert MikrotikAPI._script_call("*5", {}) == "/system script run *5"


def test_values_travel_as_arguments_of_the_parsed_source():
    call = MikrotikAPI._script_call("*5", {"target": "ab", "count": "3"})
    assert call == '[[:parse [/system script get *5 source]] target=("\\61\\62") count=("\\33")]'


def test_an_empty_value_is_an_empty_text():
    assert MikrotikAPI._script_call("*5", {"a": ""}) == '[[:parse [/system script get *5 source]] a=("")]'


def test_no_character_of_a_value_is_script_text():
    call = MikrotikAPI._script_call("*5", {"a": NASTY})
    inside = call.split('a=("')[1].split('")')[0]
    assert re.fullmatch(r"(\\[0-9A-F]{2})+", inside)
    # and it is the value, byte for byte
    assert bytes(int(pair, 16) for pair in inside.split("\\")[1:]) == NASTY.encode("utf-8")


def test_text_is_quoted_for_a_string_of_the_script():
    assert MikrotikAPI._script_quoted('a "b" \\41 $c') == 'a \\"b\\" \\\\41 \\$c'


# ---------------------------------------------------------------------------
# run_script_output with values
# ---------------------------------------------------------------------------
def test_a_waited_run_carries_the_values():
    router = _ScriptRouter("out")
    with patch("custom_components.mikrotik_extended.mikrotikapi.sleep"):
        assert _api(router).run_script_output("my script", 10, {"a": "A"}) == (True, "out")
    script = router.sent[0][1]
    # one level deeper, so the escape of the value is itself escaped
    assert '[[:parse [/system script get *5 source]] a=(\\"\\\\41\\")]' in script
    assert "/system script run" not in script


def test_a_waited_run_without_values_sends_what_it_always_sent():
    router = _ScriptRouter("out")
    with patch("custom_components.mikrotik_extended.mikrotikapi.sleep"):
        _api(router).run_script_output("my script", 10)
    script = router.sent[0][1]
    assert re.fullmatch(
        r'=script=:global haScriptOutput\w+ \("script-output-\w+" \. \[:execute script=":do \{ /system script run \*5 \} on-error=\{ :put \\"script-failed-\w+\\" \}" as-string\]\)',
        script,
    )


# ---------------------------------------------------------------------------
# start_script
# ---------------------------------------------------------------------------
class _StartRouter(_ScriptRouter):
    def rawCmd(self, command, *words):
        self.sent.append((command, *words))
        if self.raise_on_execute:
            raise self.raise_on_execute
        return iter([{"ret": "*B7"}])


def test_a_started_script_gives_the_id_of_its_job():
    router = _StartRouter()
    assert _api(router).start_script("my script") == (True, "*B7")
    assert router.sent == [("/execute", "=script=/system script run *5")]
    # nothing is waited for, stored or removed
    assert router.asked == 0
    assert router.removed == []


def test_a_started_script_carries_the_values():
    router = _StartRouter()
    assert _api(router).start_script("my script", {"a": "A"}) == (True, "*B7")
    assert router.sent == [("/execute", '=script=[[:parse [/system script get *5 source]] a=("\\41")]')]


def test_a_script_that_is_not_there_is_not_started():
    router = _StartRouter()
    api = _api(router)
    assert api.start_script("gone") == (False, "")
    assert api.last_write_failure == "script not found"
    assert router.sent == []


def test_a_router_that_refuses_the_start():
    from librouteros.exceptions import TrapError

    router = _StartRouter()
    router.raise_on_execute = TrapError("not enough permissions")
    api = _api(router)
    assert api.start_script("my script") == (False, "")
    assert api.last_write_failure == "refused"


def test_a_link_that_breaks_at_the_start_is_not_a_refusal():
    router = _StartRouter()
    router.raise_on_execute = OSError("reset")
    api = _api(router)
    assert api.start_script("my script") == (False, "")
    assert api.last_write_failure == "connection lost"
    assert api.connected() is False


@pytest.mark.parametrize("reply", [[], [{}], [{"ret": ""}]])
def test_a_start_the_router_names_no_job_for_is_not_a_success(reply):
    """An empty id would read as a script that has already ended."""
    router = _StartRouter()
    router.rawCmd = lambda command, *words: iter(reply)
    api = _api(router)
    assert api.start_script("my script") == (False, "")
    assert api.last_write_failure == "no answer"


def test_nothing_is_sent_while_writes_are_blocked():
    router = _StartRouter()
    api = _api(router)
    with patch.object(api, "_write_blocked", return_value=True):
        assert api.start_script("my script") == (False, "")
    assert router.sent == []


# ---------------------------------------------------------------------------
# the action
# ---------------------------------------------------------------------------
async def _call(hass, data, return_response=True):
    return await hass.services.async_call(DOMAIN, "run_script", {"name": "my script", **data}, blocking=True, return_response=return_response)


async def test_the_action_hands_the_values_on(hass):
    await async_setup(hass, {})
    coordinator = _script_router(hass, HOST, (True, "done"))
    answer = await _call(hass, {"variables": {"target": "10.0.0.9", "count": 3}})
    assert answer == {"result": {HOST: {"success": True, "output": "done"}}}
    # a number arrives as text, as everything does in the script
    coordinator.api.run_script_output.assert_called_once_with("my script", 10, {"target": "10.0.0.9", "count": "3"})


async def test_no_values_is_the_call_it_always_was(hass):
    await async_setup(hass, {})
    coordinator = _script_router(hass, HOST, (True, "done"))
    await _call(hass, {"variables": {}})
    coordinator.api.run_script_output.assert_called_once_with("my script", 10)


@pytest.mark.parametrize("name", ["my var", "a=b", "1a", "a_b", "a-b", "", 'a")]; /system reboot; :put ("', "ár", "a\n", "a\r\n", "\na", "a b\n"])
async def test_a_name_that_is_not_plain_stops_the_call(hass, name):
    await async_setup(hass, {})
    coordinator = _script_router(hass, HOST, (True, "done"))
    coordinator.api.start_script = MagicMock()
    for wait in (True, False):
        with pytest.raises(ServiceValidationError) as err:
            await _call(hass, {"variables": {name: "x"}, "wait": wait})
        assert err.value.translation_key == "invalid_script_variable"
    coordinator.api.run_script_output.assert_not_called()
    coordinator.api.start_script.assert_not_called()


async def test_values_that_are_no_text_are_refused(hass):
    import voluptuous as vol

    await async_setup(hass, {})
    _script_router(hass, HOST, (True, "done"))
    with pytest.raises(vol.Invalid):
        await _call(hass, {"variables": {"a": {"nested": "x"}}})
    with pytest.raises(vol.Invalid):
        await _call(hass, {"variables": "a=b"})


async def test_without_waiting_the_answer_is_the_job(hass):
    await async_setup(hass, {})
    coordinator = _script_router(hass, HOST, (True, "done"))
    coordinator.api.start_script = MagicMock(return_value=(True, "*B7"))
    answer = await _call(hass, {"wait": False})
    assert answer == {"result": {HOST: {"success": True, "job": "*B7"}}}
    coordinator.api.start_script.assert_called_once_with("my script")
    coordinator.api.run_script_output.assert_not_called()
    # the script has only just begun, so there is nothing new to read yet
    coordinator.async_request_refresh.assert_not_awaited()
    assert await _call(hass, {"wait": False, "variables": {"a": "A"}}, return_response=False) is None
    coordinator.api.start_script.assert_called_with("my script", {"a": "A"})


async def test_without_waiting_a_start_that_fails_is_told(hass):
    await async_setup(hass, {})
    coordinator = _script_router(hass, HOST, (True, "done"), "script not found")
    coordinator.api.start_script = MagicMock(return_value=(False, ""))
    answer = await _call(hass, {"wait": False})
    assert answer == {"result": {HOST: {"success": False, "reason": "script not found"}}}
    with pytest.raises(HomeAssistantError):
        await _call(hass, {"wait": False}, return_response=False)


async def test_values_have_a_size_and_a_number(hass):
    """The router drops the connection on a command that is too long, so the call stops before that."""
    import voluptuous as vol

    await async_setup(hass, {})
    coordinator = _script_router(hass, HOST, (True, "done"))
    coordinator.api.start_script = MagicMock()
    await _call(hass, {"variables": {"a": "x" * 4094, "b": "é" * 2048}})
    coordinator.api.run_script_output.assert_called_once()
    for wait in (True, False):
        with pytest.raises(ServiceValidationError) as err:
            await _call(hass, {"variables": {"a": "x" * 4094, "b": "é" * 2048, "c": ""}, "wait": wait})
        assert err.value.translation_key == "script_variables_too_large"
        assert err.value.translation_placeholders == {"size": "8193", "limit": "8192"}
    with pytest.raises(vol.Invalid):
        await _call(hass, {"variables": {f"v{number}": "x" for number in range(33)}})
    # a name counts too, since it is part of the command
    with pytest.raises(ServiceValidationError):
        await _call(hass, {"variables": {"n" * 8193: ""}})
    coordinator.api.run_script_output.assert_called_once()
    coordinator.api.start_script.assert_not_called()


async def test_without_waiting_one_router_of_two_that_fails(hass):
    await async_setup(hass, {})
    good = _script_router(hass, HOST, (True, "done"))
    good.api.start_script = MagicMock(return_value=(True, "*B7"))
    bad = _script_router(hass, "10.0.0.2", (True, "done"), "script not found")
    bad.api.start_script = MagicMock(return_value=(False, ""))
    answer = await _call(hass, {"wait": False})
    assert answer == {"result": {HOST: {"success": True, "job": "*B7"}, "10.0.0.2": {"success": False, "reason": "script not found"}}}
    # without a response the failure is not swallowed, and the other router was still started
    with pytest.raises(HomeAssistantError):
        await _call(hass, {"wait": False}, return_response=False)
    assert good.api.start_script.call_count == 2
