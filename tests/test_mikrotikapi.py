"""Tests for MikrotikAPI class."""

from time import time
from unittest.mock import MagicMock, patch

import pytest
from librouteros.exceptions import TrapError

from custom_components.mikrotik_extended.mikrotikapi import MikrotikAPI


class TestMikrotikAPIInit:
    def test_default_ssl_port(self):
        api = MikrotikAPI("192.168.88.1", "admin", "pass", port=0, use_ssl=True)
        assert api._port == 8729

    def test_default_plaintext_port(self):
        api = MikrotikAPI("192.168.88.1", "admin", "pass", port=0, use_ssl=False)
        assert api._port == 8728

    def test_custom_port(self):
        api = MikrotikAPI("192.168.88.1", "admin", "pass", port=9999)
        assert api._port == 9999

    def test_initial_state(self):
        api = MikrotikAPI("192.168.88.1", "admin", "pass")
        assert api.connected() is False
        assert api.error is None
        assert api.connection_error_reported is True  # suppressed until first successful connect


class TestErrorToStrings:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")

    def test_wrong_login(self):
        self.api.error_to_strings("invalid user name or password (6)")
        assert self.api.error == "wrong_login"

    def test_ssl_handshake(self):
        self.api.error_to_strings("some ALERT_HANDSHAKE_FAILURE error")
        assert self.api.error == "ssl_handshake_failure"

    def test_ssl_verify(self):
        self.api.error_to_strings("CERTIFICATE_VERIFY_FAILED blah")
        assert self.api.error == "ssl_verify_failure"

    def test_generic_error(self):
        self.api.error_to_strings("connection refused")
        assert self.api.error == "cannot_connect"


class TestConnect:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass", use_ssl=False)

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_successful_connect(self, mock_connect):
        mock_connect.return_value = MagicMock()
        result = self.api.connect()
        assert result is True
        assert self.api.connected() is True
        assert self.api._reconnected is True

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_login_method_passed_as_callable(self, mock_connect):
        """librouteros >=4 is keyword-only: login_method must be the plain
        callable and the misspelled login_methods key must never appear."""
        import librouteros.login

        mock_connect.return_value = MagicMock()
        assert self.api.connect() is True
        kwargs = mock_connect.call_args.kwargs
        assert "login_methods" not in kwargs
        assert kwargs["login_method"] is librouteros.login.plain

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_failed_connect(self, mock_connect):
        mock_connect.side_effect = Exception("connection refused")
        result = self.api.connect()
        assert result is False
        assert self.api.connected() is False
        assert self.api.error == "cannot_connect"

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_wrong_login_connect(self, mock_connect):
        mock_connect.side_effect = Exception("invalid user name or password (6)")
        result = self.api.connect()
        assert result is False
        assert self.api.error == "wrong_login"

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_reconnect_logs_warning(self, mock_connect):
        """Covers lines 161-162: reconnect warning path (first_connect=False)."""
        mock_connect.return_value = MagicMock()
        self.api.connection_error_reported = True
        self.api._first_connect = False
        result = self.api.connect()
        assert result is True
        assert self.api.connection_error_reported is False

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_failed_connect_reports_error_once(self, mock_connect):
        """Covers lines 154-155: connection_error_reported=False logs error then sets True."""
        mock_connect.side_effect = Exception("connection refused")
        self.api.connection_error_reported = False
        result = self.api.connect()
        assert result is False
        assert self.api.connection_error_reported is True


class TestConnectSsl:
    """Covers lines 141-150: SSL-specific connect branches."""

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_ssl_verify_true(self, mock_connect):
        mock_connect.return_value = MagicMock()
        api = MikrotikAPI("192.168.88.1", "admin", "pass", use_ssl=True, ssl_verify=True)
        result = api.connect()
        assert result is True
        assert api._ssl_wrapper is not None

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_ssl_verify_false(self, mock_connect):
        mock_connect.return_value = MagicMock()
        api = MikrotikAPI("192.168.88.1", "admin", "pass", use_ssl=True, ssl_verify=False)
        result = api.connect()
        assert result is True
        assert api._ssl_wrapper is not None

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_ssl_wrapper_cached(self, mock_connect):
        """Second connect reuses ssl_wrapper without re-creating."""
        mock_connect.return_value = MagicMock()
        api = MikrotikAPI("192.168.88.1", "admin", "pass", use_ssl=True)
        api.connect()
        first_wrapper = api._ssl_wrapper
        api.connect()
        assert api._ssl_wrapper is first_wrapper


class TestClose:
    """Covers lines 93-100: close() method."""

    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")

    def test_close_with_connection(self):
        mock_conn = MagicMock()
        self.api._connection = mock_conn
        self.api._connected = True
        self.api.close()
        mock_conn.close.assert_called_once()
        assert self.api._connected is False
        assert self.api._connection is None
        assert self.api._connection_epoch == 0
        assert self.api.connection_error_reported is True

    def test_close_without_connection(self):
        self.api._connection = None
        self.api.close()
        assert self.api._connected is False

    def test_close_swallows_exception(self):
        mock_conn = MagicMock()
        mock_conn.close.side_effect = Exception("close failed")
        self.api._connection = mock_conn
        # Should not raise
        self.api.close()
        assert self.api._connection is None


class TestDisconnect:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_disconnect_clears_state(self):
        self.api.disconnect("test", "some error")
        assert self.api._connected is False
        assert self.api._connection is None
        assert self.api._connection_epoch == 0

    def test_disconnect_sets_error_reported(self):
        self.api.disconnect("test", "some error")
        assert self.api.connection_error_reported is True

    def test_disconnect_only_reports_once(self):
        self.api.disconnect("test", "error1")
        assert self.api.connection_error_reported is True
        # Second disconnect should not re-log
        self.api.connection_error_reported = True
        self.api.disconnect("test2", "error2")
        assert self.api.connection_error_reported is True

    def test_disconnect_no_error_defaults_unknown(self):
        """Covers line 108: error is None -> set to 'unknown'."""
        self.api.connection_error_reported = False
        self.api.disconnect("somewhere", None)
        assert self.api.connection_error_reported is True

    def test_disconnect_unknown_location_debug_path(self):
        """Covers lines 111-112: location == 'unknown' goes down debug branch."""
        self.api.connection_error_reported = False
        self.api.disconnect("unknown", "some error")
        assert self.api.connection_error_reported is True

    def test_disconnect_named_location_warning_path(self):
        """Covers lines 113-116: named location logs warning."""
        self.api.connection_error_reported = False
        self.api.disconnect("query", "timeout")
        assert self.api.connection_error_reported is True


class TestHasReconnected:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")

    def test_returns_true_once(self):
        self.api._reconnected = True
        assert self.api.has_reconnected() is True
        assert self.api.has_reconnected() is False

    def test_returns_false_when_not_reconnected(self):
        self.api._reconnected = False
        assert self.api.has_reconnected() is False


class TestConnectionCheck:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass", use_ssl=False)

    def test_connected_returns_true(self):
        self.api._connected = True
        self.api._connection = MagicMock()
        assert self.api.connection_check() is True

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_disconnected_tries_reconnect(self, mock_connect):
        mock_connect.return_value = MagicMock()
        self.api._connected = False
        self.api._connection = None
        self.api._connection_epoch = 0
        result = self.api.connection_check()
        assert result is True
        mock_connect.assert_called_once()

    def test_recent_failure_skips_reconnect(self):
        self.api._connected = False
        self.api._connection = None
        self.api._connection_epoch = time()  # just failed
        result = self.api.connection_check()
        assert result is False

    @patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect")
    def test_reconnect_fails_returns_false(self, mock_connect):
        """Covers line 84: connect() returns False -> connection_check returns False."""
        mock_connect.side_effect = Exception("down")
        self.api._connected = False
        self.api._connection = None
        self.api._connection_epoch = 0
        result = self.api.connection_check()
        assert result is False


class TestConnected:
    def test_connected_returns_internal_state(self):
        api = MikrotikAPI("192.168.88.1", "admin", "pass")
        api._connected = True
        assert api.connected() is True
        api._connected = False
        assert api.connected() is False


class TestReadRetryAfterLostLink:
    """A read that loses the link reconnects once and is repeated in the same call."""

    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()
        self.connects = 0

    def _reconnect(self, succeed=True):
        """Stand in for connect(): a fresh connection object, or a failure that starts the back-off."""

        def connect(quiet=False):
            self.connects += 1
            self.api._connection_epoch = time()
            if not succeed:
                self.api._connected = False
                self.api._connection = None
                return False
            self.api._connection = MagicMock()
            self.api._connection.path.return_value = _rows([{"name": "eth0"}])
            self.api._connected = True
            self.api._reconnected = True
            return True

        return patch.object(self.api, "connect", side_effect=connect)

    def test_lost_link_then_success(self):
        self.api._connection.path.side_effect = OSError("connection reset")
        with self._reconnect():
            assert self.api.query("/interface") == [{"name": "eth0"}]
        assert self.connects == 1
        assert self.api.connected() is True
        assert self.api.has_reconnected() is True, "the next cycle re-reads what a reconnect re-reads"

    def test_lost_link_twice_gives_up(self):
        self.api._connection.path.side_effect = OSError("connection reset")
        with self._reconnect() as connect:
            # the fresh connection breaks as well
            connect.side_effect = lambda quiet=False: (setattr(self.api, "_connection", MagicMock(path=MagicMock(side_effect=OSError("again")))), setattr(self.api, "_connected", True), True)[-1]
            assert self.api.query("/interface") is None
        assert self.api.connected() is False

    def test_reconnect_failure_leaves_the_next_poll_free_to_try(self):
        """A failed immediate retry must not add the back-off on top: before the
        retry existed a dropped link cost one cycle, and it must not cost two."""
        self.api._connection.path.side_effect = OSError("connection reset")
        with self._reconnect(succeed=False):
            assert self.api.query("/interface") is None
        assert self.api.connected() is False
        assert self.api._connection_epoch == 0
        with self._reconnect():
            assert self.api.connection_check() is True, "the next poll is not held back by the back-off"
        assert self.connects == 2

    def test_a_recovered_hiccup_is_one_info_line(self, caplog):
        import logging

        self.api.connection_error_reported = False
        self.api._connection.path.side_effect = OSError("connection reset")
        with caplog.at_level(logging.DEBUG), self._reconnect():
            assert self.api.query("/interface") == [{"name": "eth0"}]
        records = [r for r in caplog.records if r.levelno >= logging.INFO and "192.168.88.1" in r.getMessage()]
        assert len(records) == 1, [r.getMessage() for r in records]
        assert records[0].levelno == logging.INFO
        assert "connection reset" in records[0].getMessage()
        assert "/interface" in records[0].getMessage()

    def test_a_hiccup_while_iterating_is_one_info_line_too(self, caplog):
        """The loss can come while the rows are being read, not only on opening the path."""
        import logging

        self.api.connection_error_reported = False
        broken = MagicMock()
        broken.__iter__ = MagicMock(side_effect=OSError("reset while reading"))
        self.api._connection.path.return_value = broken
        with caplog.at_level(logging.DEBUG), self._reconnect():
            assert self.api.query("/interface") == [{"name": "eth0"}]
        records = [r for r in caplog.records if r.levelno >= logging.INFO and "192.168.88.1" in r.getMessage()]
        assert len(records) == 1, [r.getMessage() for r in records]
        assert "reset while reading" in records[0].getMessage()

    def test_a_failed_retry_is_still_reported(self, caplog):
        import logging

        self.api.connection_error_reported = False
        self.api._connection.path.side_effect = OSError("connection reset")
        with caplog.at_level(logging.DEBUG), self._reconnect(succeed=False):
            assert self.api.query("/interface") is None
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("connection reset" in m and "/interface" in m for m in warnings), warnings

    def test_a_loss_that_repeats_is_a_warning_once(self, caplog):
        """Reconnect succeeds, the repeated read breaks again: an outage, reported, not an INFO line saying all is well."""
        import logging

        self.api.connection_error_reported = False
        self.api._connection.path.side_effect = OSError("timeout reading")
        with caplog.at_level(logging.DEBUG), self._reconnect() as connect:
            connect.side_effect = lambda quiet=False: (setattr(self.api, "_connection", MagicMock(path=MagicMock(side_effect=OSError("timeout reading")))), setattr(self.api, "_connected", True), True)[-1]
            for _ in range(3):
                assert self.api.query("/ip/arp") is None
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1, warnings
        assert "again" in warnings[0] and "/ip/arp" in warnings[0] and "timeout reading" in warnings[0]
        assert self.api.connection_error_reported is True
        assert not [r for r in caplog.records if "reconnected within the same poll" in r.getMessage()], "no claim of recovery when every poll fails"

    def test_recovery_after_a_reported_outage_is_the_reconnected_line(self, caplog):
        """The outage was already reported; a quiet reconnect that holds still owes the usual Reconnected line."""
        import logging

        self.api.connection_error_reported = True
        self.api._first_connect = False
        self.api._connection.path.side_effect = OSError("connection reset")
        fresh = MagicMock()
        fresh.path.return_value = _rows([{"name": "eth0"}])
        # the real connect(): it must leave the flag to the retry path in quiet mode
        with caplog.at_level(logging.DEBUG), patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect", return_value=fresh):
            assert self.api.query("/interface") == [{"name": "eth0"}]
        msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
        assert msgs == ["Mikrotik Reconnected to 192.168.88.1"], msgs
        assert self.api.connection_error_reported is False

    def test_a_failed_retry_is_one_warning_with_both_reasons(self, caplog):
        """A real outage begins: one line, the read error and the connect error together, nothing else."""
        import logging

        self.api.connection_error_reported = False
        self.api._connection.path.side_effect = OSError("connection reset")
        with caplog.at_level(logging.DEBUG), patch("custom_components.mikrotik_extended.mikrotikapi.librouteros.connect", side_effect=OSError("timed out")):
            assert self.api.query("/interface") is None
        records = [r for r in caplog.records if r.levelno >= logging.INFO and "192.168.88.1" in r.getMessage()]
        assert len(records) == 1, [r.getMessage() for r in records]
        assert records[0].levelno == logging.WARNING
        assert "connection reset" in records[0].getMessage() and "timed out" in records[0].getMessage()
        assert self.api.connection_error_reported is True
        assert self.api._connection_epoch == 0

    def test_the_lock_is_free_while_reconnecting(self):
        """connect() takes the lock itself; the retry must not call it with the lock held."""
        self.api._connection.path.side_effect = OSError("connection reset")
        with self._reconnect() as connect:
            inner = connect.side_effect

            def connect_checking_lock(quiet=False):
                assert not self.api.lock.locked(), "deadlock: the read still holds the lock"
                return inner(quiet=quiet)

            connect.side_effect = connect_checking_lock
            assert self.api.query("/interface") == [{"name": "eth0"}]
        assert self.connects == 1

    def test_a_broken_iteration_is_retried_too(self):
        broken = MagicMock()
        broken.__iter__ = MagicMock(side_effect=OSError("reset while reading"))
        self.api._connection.path.return_value = broken
        with self._reconnect():
            assert self.api.query("/interface") == [{"name": "eth0"}]
        assert self.connects == 1

    def test_a_refusal_is_not_retried(self):
        from librouteros.exceptions import TrapError

        refused = MagicMock()
        refused.__iter__ = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = refused
        with self._reconnect():
            assert self.api.query("/interface") is None
        assert self.connects == 0
        assert self.api.connected() is True

    def test_a_missing_menu_is_not_retried(self):
        from librouteros.exceptions import TrapError

        missing = MagicMock()
        missing.__iter__ = MagicMock(side_effect=TrapError("no such command prefix"))
        self.api._connection.path.return_value = missing
        with self._reconnect():
            assert self.api.query("/interface/wifiwave2") is None
        assert self.connects == 0

    def test_command_read_is_retried(self):
        first = MagicMock(side_effect=OSError("reset"))
        self.api._connection.path.return_value = first
        with self._reconnect() as connect:

            def reconnect(quiet=False):
                self.connects += 1
                fresh = MagicMock()
                fresh.path.return_value = MagicMock(return_value=iter([{"status": "link-ok"}]))
                self.api._connection = fresh
                self.api._connected = True
                return True

            connect.side_effect = reconnect
            assert self.api.query("/interface/ethernet", command="monitor", args={".id": "*1", "once": True}) == [{"status": "link-ok"}]
        assert self.connects == 1

    def test_filtered_read_is_retried(self):
        self.api._connection.path.side_effect = OSError("reset")
        with self._reconnect() as connect:

            def reconnect(quiet=False):
                self.connects += 1
                fresh = MagicMock()
                fresh.path.return_value.select.return_value.where.return_value = _rows([{"dst-address": "0.0.0.0/0"}])
                self.api._connection = fresh
                self.api._connected = True
                return True

            connect.side_effect = reconnect
            assert self.api.query_where("/ip/route", {"static": True}) == [{"dst-address": "0.0.0.0/0"}]
        assert self.connects == 1

    def test_writes_are_not_retried(self):
        """A command run twice is worse than an error; only reads are repeated within a call."""
        self.api._connection.path.side_effect = OSError("reset")
        with self._reconnect():
            assert self.api.set_value("/interface", "name", "ether1", "disabled", True) is False
            assert self.connects == 0, "the lost link ended the write, no second attempt"
            assert self.api.connected() is False
            # The next call starts, as always, by connecting again.
            assert self.api.execute("/system", "reboot", None, None) is True
        assert self.connects == 1


def _rows(rows):
    result = MagicMock()
    result.__iter__ = MagicMock(return_value=iter(rows))
    return result


class TestQueryWhere:
    """A filtered read: the router picks the rows, an empty answer is an answer."""

    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()
        self.query = self.api._connection.path.return_value.select.return_value.where

    def _rows(self, rows):
        result = MagicMock()
        result.__iter__ = MagicMock(return_value=iter(rows))
        self.query.return_value = result

    def test_returns_the_matching_rows(self):
        self._rows([{"dst-address": "0.0.0.0/0"}])
        assert self.api.query_where("/ip/route", {"static": True}) == [{"dst-address": "0.0.0.0/0"}]
        self.api._connection.path.assert_called_once_with("/ip/route")

    def test_no_match_is_an_empty_list_not_none(self):
        self._rows([])
        assert self.api.query_where("/ip/route", {"static": True}) == []

    def test_several_fields_are_sent_as_one_or_condition(self):
        self._rows([])
        self.api.query_where("/ip/route", {"static": True, "dst-address": "0.0.0.0/0"})
        (condition,) = self.query.call_args.args
        words = list(condition)
        assert "?=static=yes" in words
        assert "?=dst-address=0.0.0.0/0" in words
        assert words[-1] == "?#|", "the two tests are joined by OR"

    def test_a_single_field_is_sent_on_its_own(self):
        self._rows([])
        self.api.query_where("/ip/route", {"static": True})
        (condition,) = self.query.call_args.args
        assert list(condition) == ["?=static=yes"]

    def test_no_fields_is_a_programming_error(self):
        import pytest

        with pytest.raises(ValueError):
            self.api.query_where("/ip/route", {})

    def test_none_when_disconnected(self):
        self.api._connected = False
        self.api._connection_epoch = time()
        assert self.api.query_where("/ip/route", {"static": True}) is None

    def test_a_refusal_is_none_and_keeps_the_session(self):
        from librouteros.exceptions import TrapError

        result = MagicMock()
        result.__iter__ = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.query.return_value = result
        assert self.api.query_where("/ip/route", {"static": True}) is None
        assert self.api.connected() is True

    def test_a_broken_link_is_none_and_disconnects(self):
        self.api._connection.path.side_effect = OSError("gone")
        assert self.api.query_where("/ip/route", {"static": True}) is None
        assert self.api.connected() is False


class TestQuery:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_query_returns_list(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{"name": "eth0"}]))
        self.api._connection.path.return_value = mock_path
        result = self.api.query("/interface")
        assert result == [{"name": "eth0"}]

    def test_query_returns_none_when_disconnected(self):
        self.api._connected = False
        self.api._connection_epoch = time()
        result = self.api.query("/interface")
        assert result is None

    def test_query_health_disabled(self):
        self.api.disable_health = True
        result = self.api.query("/system/health")
        assert result is None

    def test_query_path_exception_disconnects(self):
        self.api._connection.path.side_effect = Exception("timeout")
        result = self.api.query("/interface")
        assert result is None
        assert self.api.connected() is False

    def test_query_list_exception_disconnects(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=Exception("broken"))
        self.api._connection.path.return_value = mock_path
        result = self.api.query("/interface")
        assert result is None
        assert self.api.connected() is False

    def test_query_no_such_command_returns_none(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=Exception("no such command prefix"))
        self.api._connection.path.return_value = mock_path
        result = self.api.query("/interface")
        assert result is None
        # Should NOT disconnect for "no such command"
        assert self.api.connected() is True

    def test_query_health_no_such_command_disables(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=Exception("no such command prefix"))
        self.api._connection.path.return_value = mock_path
        result = self.api.query("/system/health")
        assert result is None
        assert self.api.disable_health is True

    def test_query_with_command(self):
        mock_path = MagicMock()
        mock_path.return_value = [{"result": "ok"}]
        self.api._connection.path.return_value = mock_path
        result = self.api.query("/system/reboot", command="reboot")
        assert result == [{"result": "ok"}]

    def test_query_with_command_exception(self):
        """Covers lines 237-239: exception raised when running command."""
        mock_path = MagicMock()
        mock_path.side_effect = Exception("boom")
        self.api._connection.path.return_value = mock_path
        result = self.api.query("/system/reboot", command="reboot")
        assert result is None
        assert self.api.connected() is False

    def test_query_empty_menu_is_an_empty_list(self):
        """No rows is an answer, told apart from a failed read (None), so a pruned table can drop its last row."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([]))
        self.api._connection.path.return_value = mock_path
        assert self.api.query("/interface") == []

    def test_query_command_with_no_rows_is_an_empty_list(self):
        mock_path = MagicMock(return_value=iter([]))
        self.api._connection.path.return_value = mock_path
        assert self.api.query("/interface/ethernet/poe", command="monitor", args={"once": True}) == []

    def test_refused_query_keeps_the_session(self):
        """A trap means the router answered and refused, not that the link died.

        Tearing the session down here aborted the rest of the update cycle and
        took every entity of the router unavailable with it.
        """
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = mock_path

        result = self.api.query("/interface")

        assert result is None
        assert self.api.connected() is True

    def test_refused_query_lets_the_next_one_through(self):
        """The point of keeping the session: whatever is readable still loads."""
        from librouteros.exceptions import TrapError

        refused = MagicMock()
        refused.__iter__ = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        allowed = MagicMock()
        allowed.__iter__ = MagicMock(return_value=iter([{"name": "ether1"}]))
        self.api._connection.path.side_effect = [refused, allowed]

        assert self.api.query("/user") is None
        assert self.api.query("/interface") == [{"name": "ether1"}]

    def test_multi_trap_keeps_the_session(self):
        """A missing path arrives as a MultiTrapError on librouteros 4."""
        from librouteros.exceptions import MultiTrapError, TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=MultiTrapError(TrapError("no such command prefix")))
        self.api._connection.path.return_value = mock_path

        assert self.api.query("/nope") is None
        assert self.api.connected() is True

    def test_fatal_error_still_disconnects(self):
        """A fatal reply means the router is closing the connection."""
        from librouteros.exceptions import FatalError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=FatalError("session closed"))
        self.api._connection.path.return_value = mock_path

        assert self.api.query("/interface") is None
        assert self.api.connected() is False

    def test_connection_closed_still_disconnects(self):
        from librouteros.exceptions import ConnectionClosed

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=ConnectionClosed("gone"))
        self.api._connection.path.return_value = mock_path

        assert self.api.query("/interface") is None
        assert self.api.connected() is False

    def test_refused_query_is_logged_once_per_path(self, caplog):
        """A permanently refused path must not fill the log every cycle."""
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            for _ in range(5):
                self.api.query("/interface")

        refusals = [r for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 1, [r.getMessage() for r in refusals]


class TestSetValue:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_set_value_success(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "eth0"}]))
        mock_path.update = MagicMock()
        self.api._connection.path.return_value = mock_path
        result = self.api.set_value("/interface", "name", "eth0", "disabled", True)
        assert result is True
        mock_path.update.assert_called_once_with(**{".id": "*1", "disabled": True})

    def test_set_value_not_found(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "eth0"}]))
        self.api._connection.path.return_value = mock_path
        result = self.api.set_value("/interface", "name", "eth99", "disabled", True)
        assert result is False

    def test_set_value_disconnected(self):
        self.api._connected = False
        self.api._connection_epoch = time()
        result = self.api.set_value("/interface", "name", "eth0", "disabled", True)
        assert result is False

    def test_set_value_query_returns_none(self):
        """Covers line 264: response is None -> return False."""
        self.api._connection.path.side_effect = Exception("timeout")
        result = self.api.set_value("/interface", "name", "eth0", "disabled", True)
        assert result is False

    def test_set_value_param_not_in_entry(self):
        """Covers line 268: param not in entry -> continue."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(
            return_value=iter(
                [
                    {".id": "*1", "something_else": "x"},  # missing 'name'
                    {".id": "*2", "name": "eth0"},
                ]
            )
        )
        mock_path.update = MagicMock()
        self.api._connection.path.return_value = mock_path
        result = self.api.set_value("/interface", "name", "eth0", "disabled", True)
        assert result is True
        mock_path.update.assert_called_once_with(**{".id": "*2", "disabled": True})

    def test_set_value_update_exception(self):
        """Covers lines 288-290: update raises exception."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "eth0"}]))
        mock_path.update = MagicMock(side_effect=Exception("update failed"))
        self.api._connection.path.return_value = mock_path
        result = self.api.set_value("/interface", "name", "eth0", "disabled", True)
        assert result is False
        assert self.api.connected() is False

    def test_set_value_iteration_exception_disconnects(self):
        """A malformed RouterOS response must invalidate the connection."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=ValueError("not enough values to unpack (expected 3, got 2)"))
        self.api._connection.path.return_value = mock_path

        result = self.api.set_value("/interface", "name", "eth0", "disabled", True)

        assert result is False
        assert self.api.connected() is False

    def test_refused_set_keeps_the_session(self, caplog):
        """A trap on the write is the router saying no, not the link dying.

        Tearing the session down here cost a whole reconnect for one refused
        change and cut short whatever update cycle was running.
        """
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether1"}]))
        mock_path.update = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            result = self.api.set_value("/interface/ethernet", "name", "ether1", "poe-out", "off")

        assert result is False
        assert self.api.connected() is True
        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 1, refusals
        assert "/interface/ethernet" in refusals[0]
        assert "poe-out" in refusals[0]
        assert "not enough permissions" in refusals[0]

    def test_refused_set_multi_trap_keeps_the_session(self):
        """librouteros 4 wraps some refusals in a MultiTrapError."""
        from librouteros.exceptions import MultiTrapError, TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether1"}]))
        mock_path.update = MagicMock(side_effect=MultiTrapError(TrapError("not enough permissions (9)")))
        self.api._connection.path.return_value = mock_path

        assert self.api.set_value("/interface/ethernet", "name", "ether1", "poe-out", "off") is False
        assert self.api.connected() is True

    def test_refused_set_lookup_keeps_the_session(self, caplog):
        """The lookup before the write can be refused too, and that is still a trap.

        The message has to say the listing was refused, not the write,
        because the write never started.
        """
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            assert self.api.set_value("/interface/ethernet", "name", "ether1", "poe-out", "off") is False

        assert self.api.connected() is True
        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 1, refusals
        assert "refused listing /interface/ethernet" in refusals[0]
        assert "set poe-out" not in refusals[0]

    def test_refused_set_is_logged_every_time(self, caplog):
        """A write is one action somebody took, so every refusal is reported.

        The once-per-path silence of a refused read would hide the second
        press of a button that does not work.
        """
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=lambda: iter([{".id": "*1", "name": "ether1"}]))
        mock_path.update = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            for _ in range(3):
                self.api.set_value("/interface/ethernet", "name", "ether1", "poe-out", "off")

        refusals = [r for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 3

    def test_refused_set_lets_the_next_query_through(self):
        """The point of keeping the session: the next read needs no reconnect."""
        from librouteros.exceptions import TrapError

        refused = MagicMock()
        refused.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether1"}]))
        refused.update = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        allowed = MagicMock()
        allowed.__iter__ = MagicMock(return_value=iter([{"name": "ether1"}]))
        self.api._connection.path.side_effect = [refused, allowed]

        self.api._reconnected = False
        with patch.object(self.api, "connect") as reconnect:
            assert self.api.set_value("/interface/ethernet", "name", "ether1", "poe-out", "off") is False
            assert self.api.query("/interface") == [{"name": "ether1"}]

        reconnect.assert_not_called()
        # This is what keeps the slow block from running again on the next poll.
        assert self.api.has_reconnected() is False

    def test_fatal_error_on_set_still_disconnects(self):
        """A fatal reply is the router closing the connection, trap or not.

        All three are ProtocolError subclasses, so a later "simplification"
        to isinstance(error, ProtocolError) would swallow this one too.
        """
        from librouteros.exceptions import FatalError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether1"}]))
        mock_path.update = MagicMock(side_effect=FatalError("session closed"))
        self.api._connection.path.return_value = mock_path

        assert self.api.set_value("/interface/ethernet", "name", "ether1", "poe-out", "off") is False
        assert self.api.connected() is False

    def test_refused_set_spells_a_bool_the_router_way(self, caplog):
        """The switches pass Python bools; the wire and the router say yes and no."""
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether1"}]))
        mock_path.update = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            self.api.set_value("/interface", "name", "ether1", "disabled", False)

        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert "set disabled=no" in refusals[0], refusals
        assert "False" not in refusals[0]

    def test_connection_closed_on_set_still_disconnects(self):
        """A closed connection is not a refusal, the session really is gone."""
        from librouteros.exceptions import ConnectionClosed

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether1"}]))
        mock_path.update = MagicMock(side_effect=ConnectionClosed("gone"))
        self.api._connection.path.return_value = mock_path

        assert self.api.set_value("/interface/ethernet", "name", "ether1", "poe-out", "off") is False
        assert self.api.connected() is False


class TestExecute:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_execute_success(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "script1"}]))
        mock_path.return_value = iter([])
        self.api._connection.path.return_value = mock_path
        result = self.api.execute("/system/script", "run", "name", "script1")
        assert result is True

    def test_execute_not_found(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "script1"}]))
        self.api._connection.path.return_value = mock_path
        result = self.api.execute("/system/script", "run", "name", "nonexistent")
        assert result is False

    def test_execute_no_param(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([]))
        mock_path.return_value = iter([])
        self.api._connection.path.return_value = mock_path
        result = self.api.execute("/system/reboot", "reboot", None, None)
        assert result is True

    def test_execute_disconnected(self):
        """Covers line 303: connection_check fails -> return False."""
        self.api._connected = False
        self.api._connection_epoch = time()
        result = self.api.execute("/x", "y", None, None)
        assert result is False

    def test_execute_query_returns_none(self):
        """Covers line 307: response None -> return False."""
        self.api._connection.path.side_effect = Exception("timeout")
        result = self.api.execute("/x", "y", None, None)
        assert result is False

    def test_execute_param_not_in_entry(self):
        """Covers line 312: param not in tmp -> continue."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(
            return_value=iter(
                [
                    {".id": "*1", "other": "x"},
                    {".id": "*2", "name": "script1"},
                ]
            )
        )
        mock_path.return_value = iter([])
        self.api._connection.path.return_value = mock_path
        result = self.api.execute("/system/script", "run", "name", "script1")
        assert result is True

    def test_execute_with_attributes(self):
        """Covers line 332: attributes passed and merged."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([]))
        mock_path.return_value = iter([])
        self.api._connection.path.return_value = mock_path
        result = self.api.execute("/system/reboot", "reboot", None, None, attributes={"force": True})
        assert result is True

    def test_execute_command_exception(self):
        """Covers lines 337-339: exception during tuple(response(...))."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([]))
        mock_path.side_effect = Exception("exec failed")
        self.api._connection.path.return_value = mock_path
        result = self.api.execute("/x", "y", None, None)
        assert result is False
        assert self.api.connected() is False

    def test_execute_iteration_exception_disconnects(self):
        """A malformed RouterOS response must invalidate the connection."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=ValueError("not enough values to unpack (expected 3, got 2)"))
        self.api._connection.path.return_value = mock_path

        result = self.api.execute("/system/script", "run", "name", "script1")

        assert result is False
        assert self.api.connected() is False

    def test_refused_command_keeps_the_session(self, caplog):
        """The backup button and the shutdown action both end here.

        A router that refuses a backup for lack of a policy, or for lack of
        space, has answered. The session is fine and must stay up.
        """
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([]))
        mock_path.side_effect = TrapError("not enough permissions (9)")
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            result = self.api.execute("/system/backup", "save", None, None, {"name": "homeassistant"})

        assert result is False
        assert self.api.connected() is True
        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 1, refusals
        assert "/system/backup save" in refusals[0]
        assert "not enough permissions" in refusals[0]

    def test_refused_command_multi_trap_keeps_the_session(self):
        """librouteros 4 wraps some refusals in a MultiTrapError."""
        from librouteros.exceptions import MultiTrapError, TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([]))
        mock_path.side_effect = MultiTrapError(TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = mock_path

        assert self.api.execute("/system/backup", "save", None, None) is False
        assert self.api.connected() is True

    def test_refused_command_lookup_keeps_the_session(self, caplog):
        """The lookup before the command can be refused too, and that is still a trap."""
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            assert self.api.execute("/system/script", "run", "name", "script1") is False

        assert self.api.connected() is True
        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 1, refusals
        assert "refused listing /system/script" in refusals[0]
        assert " run" not in refusals[0]

    def test_refused_command_lets_the_next_query_through(self):
        """The point of keeping the session: the next read needs no reconnect."""
        from librouteros.exceptions import TrapError

        refused = MagicMock()
        refused.__iter__ = MagicMock(return_value=iter([]))
        refused.side_effect = TrapError("not enough permissions (9)")
        allowed = MagicMock()
        allowed.__iter__ = MagicMock(return_value=iter([{"name": "ether1"}]))
        self.api._connection.path.side_effect = [refused, allowed]

        self.api._reconnected = False
        with patch.object(self.api, "connect") as reconnect:
            assert self.api.execute("/system/backup", "save", None, None) is False
            assert self.api.query("/interface") == [{"name": "ether1"}]

        reconnect.assert_not_called()
        assert self.api.has_reconnected() is False

    def test_fatal_error_on_command_still_disconnects(self):
        from librouteros.exceptions import FatalError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([]))
        mock_path.side_effect = FatalError("session closed")
        self.api._connection.path.return_value = mock_path

        assert self.api.execute("/system/backup", "save", None, None) is False
        assert self.api.connected() is False

    def test_connection_closed_on_command_still_disconnects(self):
        """A router that powers off on shutdown closes the connection, and that is real."""
        from librouteros.exceptions import ConnectionClosed

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([]))
        mock_path.side_effect = ConnectionClosed("gone")
        self.api._connection.path.return_value = mock_path

        assert self.api.execute("/system", "shutdown", None, None) is False
        assert self.api.connected() is False


class TestWol:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_wol_with_interface(self):
        mock_path = MagicMock()
        mock_path.return_value = iter([])
        self.api._connection.path.return_value = mock_path
        result = self.api.wol("AA:BB:CC:DD:EE:FF", "ether1")
        assert result is True

    def test_wol_without_interface(self):
        mock_path = MagicMock()
        mock_path.return_value = iter([])
        self.api._connection.path.return_value = mock_path
        result = self.api.wol("AA:BB:CC:DD:EE:FF")
        assert result is True

    def test_wol_disconnected(self):
        self.api._connected = False
        self.api._connection_epoch = time()
        result = self.api.wol("AA:BB:CC:DD:EE:FF")
        assert result is False

    def test_wol_unknown_interface_ignored(self):
        mock_path = MagicMock()
        mock_path.return_value = iter([])
        self.api._connection.path.return_value = mock_path
        result = self.api.wol("AA:BB:CC:DD:EE:FF", "unknown")
        assert result is True

    def test_wol_exception(self):
        """Covers lines 364-366: exception -> disconnect."""
        self.api._connection.path.side_effect = Exception("wol failed")
        result = self.api.wol("AA:BB:CC:DD:EE:FF")
        assert result is False
        assert self.api.connected() is False

    def test_refused_wol_keeps_the_session(self, caplog):
        """The magic packet action has no host filter, so one bad interface
        name reaches every router, and each one refusing it must not cost
        each one its session.
        """
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.side_effect = TrapError("input does not match any value of interface")
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            assert self.api.wol("AA:BB:CC:DD:EE:FF", "does-not-exist") is False

        assert self.api.connected() is True
        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 1, refusals
        assert "AA:BB:CC:DD:EE:FF" in refusals[0]

    def test_connection_closed_on_wol_still_disconnects(self):
        from librouteros.exceptions import ConnectionClosed

        mock_path = MagicMock()
        mock_path.side_effect = ConnectionClosed("gone")
        self.api._connection.path.return_value = mock_path

        assert self.api.wol("AA:BB:CC:DD:EE:FF") is False
        assert self.api.connected() is False


class TestRunScript:
    """Covers lines 375-404: run_script."""

    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_run_script_disconnected(self):
        self.api._connected = False
        self.api._connection_epoch = time()
        assert self.api.run_script("myscript") is False

    def test_run_script_query_returns_none(self):
        self.api._connection.path.side_effect = Exception("timeout")
        assert self.api.run_script("myscript") is False

    def test_run_script_not_found(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "other_script"}]))
        self.api._connection.path.return_value = mock_path
        assert self.api.run_script("myscript") is False

    def test_run_script_skips_entry_without_name(self):
        """Covers 'name' not in tmp -> continue."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(
            return_value=iter(
                [
                    {".id": "*1"},  # no name
                    {".id": "*2", "name": "myscript"},
                ]
            )
        )
        mock_path.return_value = iter([])
        self.api._connection.path.return_value = mock_path
        assert self.api.run_script("myscript") is True

    def test_run_script_success(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "myscript"}]))
        mock_path.return_value = iter([])
        self.api._connection.path.return_value = mock_path
        assert self.api.run_script("myscript") is True

    def test_run_script_run_exception(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "myscript"}]))
        mock_path.side_effect = Exception("run failed")
        self.api._connection.path.return_value = mock_path
        assert self.api.run_script("myscript") is False
        assert self.api.connected() is False

    def test_run_script_iteration_exception_disconnects(self):
        """A malformed RouterOS response must invalidate the connection."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=ValueError("not enough values to unpack (expected 3, got 2)"))
        self.api._connection.path.return_value = mock_path

        assert self.api.run_script("myscript") is False
        assert self.api.connected() is False

    def test_refused_run_keeps_the_session(self, caplog):
        """A script that errors out, or one whose policy exceeds the user's, is a trap.

        The router answered, so the session stays. Verified against a router
        with a script that fails on purpose: the run raises TrapError and the
        connection is still usable afterwards.
        """
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "myscript"}]))
        mock_path.side_effect = TrapError("refused on purpose")
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            assert self.api.run_script("myscript") is False

        assert self.api.connected() is True
        kept = [r.getMessage() for r in caplog.records if "The connection stays up" in r.getMessage()]
        assert len(kept) == 1, kept
        # The script ran and failed, which is not the router refusing it.
        # Calling it refused would read as "nothing happened".
        assert "reported an error running script myscript" in kept[0]
        assert "refused on purpose" in kept[0]
        assert not kept[0].startswith("Mikrotik 192.168.88.1 refused")

    def test_refused_run_multi_trap_keeps_the_session(self):
        from librouteros.exceptions import MultiTrapError, TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "myscript"}]))
        mock_path.side_effect = MultiTrapError(TrapError("refused on purpose"))
        self.api._connection.path.return_value = mock_path

        assert self.api.run_script("myscript") is False
        assert self.api.connected() is True

    def test_refused_run_lookup_keeps_the_session(self, caplog):
        """Listing the scripts can be refused too, and that is still a trap."""
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            assert self.api.run_script("myscript") is False

        assert self.api.connected() is True
        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 1, refusals
        assert "refused listing /system/script" in refusals[0]

    def test_connection_closed_on_run_still_disconnects(self):
        from librouteros.exceptions import ConnectionClosed

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "myscript"}]))
        mock_path.side_effect = ConnectionClosed("gone")
        self.api._connection.path.return_value = mock_path

        assert self.api.run_script("myscript") is False
        assert self.api.connected() is False


class TestSetEnvVariable:
    """Covers lines 411-472: set_env_variable."""

    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_set_env_disconnected(self):
        self.api._connected = False
        self.api._connection_epoch = time()
        assert self.api.set_env_variable("myvar", "x") is False

    def test_set_env_update_existing(self):
        """Existing variable -> update directly."""
        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([{".id": "*e1", "name": "myvar", "value": "old"}]))
        env_path.update = MagicMock()
        self.api._connection.path.return_value = env_path
        assert self.api.set_env_variable("myvar", "new_val") is True
        env_path.update.assert_called_once()

    def test_set_env_update_existing_exception(self):
        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([{".id": "*e1", "name": "myvar", "value": "old"}]))
        env_path.update = MagicMock(side_effect=Exception("update error"))
        self.api._connection.path.return_value = env_path
        assert self.api.set_env_variable("myvar", "new_val") is False
        assert self.api.connected() is False

    def test_set_env_list_exception(self):
        """Exception while listing env variables."""
        self.api._connection.path.side_effect = Exception("list failed")
        assert self.api.set_env_variable("myvar", "x") is False
        assert self.api.connected() is False

    @patch("custom_components.mikrotik_extended.mikrotikapi.sleep")
    def test_set_env_create_via_scheduler_success(self, mock_sleep):
        """Create variable via scheduler and verify after sleep."""
        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([]))  # no existing
        sched_path = MagicMock()
        sched_path.return_value = iter([])
        env_path_after = MagicMock()
        env_path_after.__iter__ = MagicMock(return_value=iter([{".id": "*e1", "name": "myvar", "value": "x"}]))
        # path called 3 times: env list, sched add, env verify
        self.api._connection.path.side_effect = [env_path, sched_path, env_path_after]
        assert self.api.set_env_variable("myvar", 'val"with"quotes') is True
        mock_sleep.assert_called_once_with(2)

    @patch("custom_components.mikrotik_extended.mikrotikapi.sleep")
    def test_set_env_scheduler_add_exception(self, mock_sleep):
        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([]))
        sched_path = MagicMock()
        sched_path.side_effect = Exception("sched add failed")
        self.api._connection.path.side_effect = [env_path, sched_path]
        assert self.api.set_env_variable("myvar", "x") is False
        assert self.api.connected() is False

    @patch("custom_components.mikrotik_extended.mikrotikapi.sleep")
    def test_set_env_verify_exception(self, mock_sleep):
        """Scheduler succeeded but verify-read raises."""
        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([]))
        sched_path = MagicMock()
        sched_path.return_value = iter([])
        verify_path = MagicMock()
        verify_path.__iter__ = MagicMock(side_effect=Exception("verify failed"))
        self.api._connection.path.side_effect = [env_path, sched_path, verify_path]
        assert self.api.set_env_variable("myvar", "x") is False
        assert self.api.connected() is False

    @patch("custom_components.mikrotik_extended.mikrotikapi.sleep")
    def test_set_env_verify_not_found_cleans_up_scheduler(self, mock_sleep):
        """Verify doesn't find var, cleanup scheduler step triggered."""
        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([]))
        sched_path = MagicMock()
        sched_path.return_value = iter([])
        verify_path = MagicMock()
        verify_path.__iter__ = MagicMock(return_value=iter([]))  # not created
        cleanup_sched = MagicMock()
        cleanup_sched.__iter__ = MagicMock(return_value=iter([{".id": "*s1", "name": "_ha_env_set"}]))
        cleanup_sched.remove = MagicMock()
        self.api._connection.path.side_effect = [
            env_path,
            sched_path,
            verify_path,
            cleanup_sched,
        ]
        assert self.api.set_env_variable("myvar", "x") is False
        cleanup_sched.remove.assert_called_once_with("*s1")

    @patch("custom_components.mikrotik_extended.mikrotikapi.sleep")
    def test_set_env_verify_not_found_cleanup_swallows_exception(self, mock_sleep):
        """Cleanup branch where iteration raises — exception swallowed."""
        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([]))
        sched_path = MagicMock()
        sched_path.return_value = iter([])
        verify_path = MagicMock()
        verify_path.__iter__ = MagicMock(return_value=iter([]))
        cleanup_sched = MagicMock()
        cleanup_sched.__iter__ = MagicMock(side_effect=Exception("cleanup error"))
        self.api._connection.path.side_effect = [
            env_path,
            sched_path,
            verify_path,
            cleanup_sched,
        ]
        # Should return False but not raise
        assert self.api.set_env_variable("myvar", "x") is False

    def test_refused_env_update_keeps_the_session(self, caplog):
        """The environment action is one somebody called, and a router can refuse it."""
        from librouteros.exceptions import TrapError

        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([{".id": "*e1", "name": "myvar", "value": "old"}]))
        env_path.update = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = env_path

        with caplog.at_level("WARNING"):
            assert self.api.set_env_variable("myvar", "new_val") is False

        assert self.api.connected() is True
        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 1, refusals
        assert "myvar" in refusals[0]

    @patch("custom_components.mikrotik_extended.mikrotikapi.sleep")
    def test_refused_env_scheduler_keeps_the_session(self, mock_sleep):
        """Creating goes through a scheduler entry, which needs policies the user may lack."""
        from librouteros.exceptions import TrapError

        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([]))
        sched_path = MagicMock()
        sched_path.side_effect = TrapError("not enough permissions (9)")
        self.api._connection.path.side_effect = [env_path, sched_path]

        assert self.api.set_env_variable("myvar", "x") is False
        assert self.api.connected() is True


class TestRemoveEnvVariable:
    """Covers lines 479-495: remove_env_variable."""

    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_remove_env_disconnected(self):
        self.api._connected = False
        self.api._connection_epoch = time()
        assert self.api.remove_env_variable("myvar") is False

    def test_remove_env_success(self):
        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([{".id": "*e1", "name": "myvar"}]))
        env_path.remove = MagicMock()
        self.api._connection.path.return_value = env_path
        assert self.api.remove_env_variable("myvar") is True
        env_path.remove.assert_called_once_with("*e1")

    def test_remove_env_not_found(self):
        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([{".id": "*e1", "name": "other"}]))
        self.api._connection.path.return_value = env_path
        assert self.api.remove_env_variable("myvar") is False

    def test_remove_env_exception(self):
        self.api._connection.path.side_effect = Exception("remove failed")
        assert self.api.remove_env_variable("myvar") is False
        assert self.api.connected() is False

    def test_refused_env_removal_keeps_the_session(self):
        from librouteros.exceptions import TrapError

        env_path = MagicMock()
        env_path.__iter__ = MagicMock(return_value=iter([{".id": "*e1", "name": "myvar"}]))
        env_path.remove = MagicMock(side_effect=TrapError("not enough permissions (9)"))
        self.api._connection.path.return_value = env_path

        assert self.api.remove_env_variable("myvar") is False
        assert self.api.connected() is True


class TestArpPing:
    """Covers lines 502-536: arp_ping."""

    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_arp_ping_disconnected(self):
        self.api._connected = False
        self.api._connection_epoch = time()
        assert self.api.arp_ping("1.2.3.4", "ether1") is False

    def test_arp_ping_query_returns_none(self):
        self.api._connection.path.side_effect = Exception("timeout")
        assert self.api.arp_ping("1.2.3.4", "ether1") is False

    def test_arp_ping_success(self):
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{"seq": 1}]))

        ping_gen = MagicMock()
        ping_gen.__iter__ = MagicMock(return_value=iter([{"received": 1}]))
        mock_path.return_value = ping_gen

        self.api._connection.path.return_value = mock_path
        assert self.api.arp_ping("1.2.3.4", "ether1") is True

    def test_arp_ping_no_response(self):
        """received == 0 -> return False."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{"seq": 1}]))
        ping_gen = MagicMock()
        ping_gen.__iter__ = MagicMock(return_value=iter([{"received": 0}]))
        mock_path.return_value = ping_gen
        self.api._connection.path.return_value = mock_path
        assert self.api.arp_ping("1.2.3.4", "ether1") is False

    def test_arp_ping_no_received_key(self):
        """ping results without 'received' key -> return False."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{"seq": 1}]))
        ping_gen = MagicMock()
        ping_gen.__iter__ = MagicMock(return_value=iter([{"sent": 3}]))
        mock_path.return_value = ping_gen
        self.api._connection.path.return_value = mock_path
        assert self.api.arp_ping("1.2.3.4", "ether1") is False

    def test_arp_ping_call_exception(self):
        """response(/ping, **args) raises -> disconnect."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{"seq": 1}]))
        mock_path.side_effect = Exception("ping call failed")
        self.api._connection.path.return_value = mock_path
        assert self.api.arp_ping("1.2.3.4", "ether1") is False
        assert self.api.connected() is False

    def test_arp_ping_list_exception(self):
        """list(ping) raises -> disconnect."""
        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{"seq": 1}]))
        ping_gen = MagicMock()
        ping_gen.__iter__ = MagicMock(side_effect=Exception("list failed"))
        mock_path.return_value = ping_gen
        self.api._connection.path.return_value = mock_path
        assert self.api.arp_ping("1.2.3.4", "ether1") is False
        assert self.api.connected() is False

    def test_refused_ping_keeps_the_session(self):
        """An interface the router does not know is a trap, and the router is still there.

        This runs for every host on every tracker cycle. A teardown here
        meant the tracker session reconnected every ten seconds for as long
        as one host sat on a renamed port.
        """
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{"seq": 1}]))
        ping_gen = MagicMock()
        ping_gen.__iter__ = MagicMock(side_effect=TrapError("input does not match any value of interface"))
        mock_path.return_value = ping_gen
        self.api._connection.path.return_value = mock_path

        assert self.api.arp_ping("1.2.3.4", "does-not-exist") is False
        assert self.api.connected() is True

    def test_refused_ping_is_logged_once_per_interface(self, caplog):
        """Per host per cycle would fill the log in minutes."""
        from librouteros.exceptions import TrapError

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(side_effect=lambda: iter([{"seq": 1}]))
        ping_gen = MagicMock()
        ping_gen.__iter__ = MagicMock(side_effect=TrapError("input does not match any value of interface"))
        mock_path.return_value = ping_gen
        self.api._connection.path.return_value = mock_path

        with caplog.at_level("WARNING"):
            for address in ("1.2.3.4", "1.2.3.5", "1.2.3.6"):
                self.api.arp_ping(address, "does-not-exist")
            self.api.arp_ping("1.2.3.7", "other-missing")

        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert len(refusals) == 2, refusals
        assert "does-not-exist" in refusals[0]
        assert "other-missing" in refusals[1]

    def test_connection_closed_on_ping_still_disconnects(self):
        from librouteros.exceptions import ConnectionClosed

        mock_path = MagicMock()
        mock_path.__iter__ = MagicMock(return_value=iter([{"seq": 1}]))
        ping_gen = MagicMock()
        ping_gen.__iter__ = MagicMock(side_effect=ConnectionClosed("gone"))
        mock_path.return_value = ping_gen
        self.api._connection.path.return_value = mock_path

        assert self.api.arp_ping("1.2.3.4", "ether1") is False
        assert self.api.connected() is False


class TestScheduleEnvCreate:
    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connection = MagicMock()

    def test_rejects_unsafe_name(self):
        """A non-identifier name is refused and never reaches the scheduler."""
        for bad in ("x; /system reset", "a b", "1abc", 'v"; :global y', "na-me"):
            assert self.api._schedule_env_create(bad, "v", "_ha_env_set") is False
        self.api._connection.path.assert_not_called()

    def test_escapes_dollar_in_value(self):
        """The RouterOS command-substitution dollar sign is escaped in the script."""
        sched = MagicMock()
        sched.return_value = iter(())
        self.api._connection.path.return_value = sched

        ok = self.api._schedule_env_create("myVar", "$[/system reset]", "_ha_env_set")

        assert ok is True
        on_event = sched.call_args.kwargs["on-event"]
        # every dollar is escaped, so no live substitution remains
        assert "\\$" in on_event
        assert on_event.count("$") == on_event.count("\\$")

    def test_escapes_quote_and_backslash(self):
        """Backslash and double quote stay escaped alongside the dollar handling."""
        sched = MagicMock()
        sched.return_value = iter(())
        self.api._connection.path.return_value = sched

        assert self.api._schedule_env_create("v", r'a"b\c$d', "_ha_env_set") is True
        on_event = sched.call_args.kwargs["on-event"]
        assert '\\"' in on_event and "\\\\" in on_event and "\\$" in on_event


class TestWriteFailureReason:
    """A write that returns False says why, so the entity's error text can be truthful."""

    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True
        self.api._connection = MagicMock()

    def test_a_trap_is_a_refusal(self):
        from librouteros.exceptions import TrapError

        rows = MagicMock()
        rows.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether1"}]))
        rows.update.side_effect = TrapError("not enough permissions (9)")
        self.api._connection.path.return_value = rows
        assert self.api.set_value("/interface", "name", "ether1", "disabled", True) is False
        assert self.api.last_write_failure == "refused"
        assert self.api.connected() is True

    def test_a_lost_link_is_not_a_refusal(self):
        rows = MagicMock()
        rows.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether1"}]))
        rows.update.side_effect = OSError("connection reset")
        self.api._connection.path.return_value = rows
        assert self.api.set_value("/interface", "name", "ether1", "disabled", True) is False
        assert self.api.last_write_failure == "connection lost"
        assert self.api.connected() is False

    def test_a_missing_entry_is_not_a_refusal(self):
        rows = MagicMock()
        rows.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether2"}]))
        self.api._connection.path.return_value = rows
        assert self.api.set_value("/interface", "name", "ether1", "disabled", True) is False
        assert self.api.last_write_failure == "entry not found"
        assert self.api.execute("/interface", "reset", "name", "ether1") is False
        assert self.api.last_write_failure == "entry not found"

    def test_a_blocked_write_in_the_back_off_is_not_a_refusal(self):
        self.api._connected = False
        self.api._connection = None
        self.api._connection_epoch = time()
        for call in (
            lambda: self.api.set_value("/interface", "name", "ether1", "disabled", True),
            lambda: self.api.execute("/system", "reboot", None, None),
            lambda: self.api.wol("AA:BB:CC:DD:EE:FF"),
            lambda: self.api.run_script("x"),
        ):
            assert call() is False
            assert self.api.last_write_failure == "not connected"

    def test_a_script_that_fails_part_way_is_a_script_error(self):
        from librouteros.exceptions import TrapError

        rows = MagicMock()
        rows.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "x"}]))
        rows.side_effect = TrapError("script error: no such item")
        self.api._connection.path.return_value = rows
        assert self.api.run_script("x") is False
        assert self.api.last_write_failure == "script error"
        rows2 = MagicMock()
        rows2.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "other"}]))
        self.api._connection.path.return_value = rows2
        assert self.api.run_script("x") is False
        assert self.api.last_write_failure == "script not found"

    def test_a_success_clears_the_reason(self):
        self.api.last_write_failure = "refused"
        rows = MagicMock()
        rows.__iter__ = MagicMock(return_value=iter([{".id": "*1", "name": "ether1"}]))
        self.api._connection.path.return_value = rows
        assert self.api.set_value("/interface", "name", "ether1", "disabled", True) is True
        assert self.api.last_write_failure is None


class TestArpPingStaleHandle:
    """A ping handle from a connection the other coordinator has since replaced must not kill the new one."""

    def test_error_on_a_stale_handle_leaves_the_fresh_connection_alone(self):
        api = MikrotikAPI("192.168.88.1", "admin", "pass")
        api._connected = True
        old = MagicMock()
        api._connection = old
        stale_path = MagicMock(side_effect=OSError("stale socket"))
        old.path.return_value = stale_path
        fresh = MagicMock()

        def swap_before_ping(*args, **kwargs):
            api._connection = fresh
            raise OSError("stale socket")

        stale_path.side_effect = swap_before_ping
        assert api.arp_ping("192.168.88.10", "ether1") is False
        assert api._connection is fresh
        assert api.connected() is True

    def test_error_on_the_current_handle_still_disconnects(self):
        api = MikrotikAPI("192.168.88.1", "admin", "pass")
        api._connected = True
        api._connection = MagicMock()
        api._connection.path.return_value = MagicMock(side_effect=OSError("reset"))
        assert api.arp_ping("192.168.88.10", "ether1") is False
        assert api.connected() is False


class _ScriptRouter:
    """A router as run_script_output sees it: scripts, /execute, the environment, the jobs."""

    def __init__(self, prints="", fails=False, ready_after=0, begins=True, value=None):
        self.prints, self.fails, self.ready_after, self.begins, self.value = prints, fails, ready_after, begins, value
        self.sent = []
        self.environment = []
        self.asked = 0
        self.removed = []
        self.raise_on_execute = None
        self.raise_on_environment = None

    def path(self, menu):
        return _ScriptMenu(self, menu)

    def rawCmd(self, command, *words):
        self.sent.append((command, *words))
        if self.raise_on_execute:
            raise self.raise_on_execute
        script = words[0]
        self.variable = script.split(":global ")[1].split(" ")[0]
        begin = script.split('("')[1].split('"')[0]
        mark = script.split(':put \\"')[1].split("\\")[0]
        stored = (begin if self.begins else "") + self.prints + (f"\r\n{mark}" if self.fails else "")
        self.stored = stored if self.value is None else self.value
        return iter([{"ret": "*A1"}])


class _ScriptMenu:
    def __init__(self, router, menu):
        self.router, self.menu = router, menu

    def __bool__(self):
        return True

    def __iter__(self):
        router = self.router
        if self.menu == "/system/script":
            return iter([{".id": "*1"}, {".id": "*5", "name": "my script"}])
        if self.menu == "/system/script/environment":
            if router.raise_on_environment:
                raise router.raise_on_environment
            router.asked += 1
            rows = [{".id": "*E0", "name": "other", "value": "x"}]
            if router.ready_after is not None and router.asked > router.ready_after and ("environment", "*E1") not in router.removed:
                rows.append({".id": "*E1", "name": router.variable, "value": router.stored})
            return iter(rows)
        return iter([])

    def __call__(self, command, **params):
        self.router.removed.append((self.menu.rsplit("/", 1)[1], params[".id"]))
        return iter([])


class TestRunScriptOutput:
    """run_script_output: the script as a job of its own, with its output."""

    def setup_method(self):
        self.api = MikrotikAPI("192.168.88.1", "admin", "pass")
        self.api._connected = True

    def _run(self, router, name="my script", timeout=10):
        self.api._connection = router
        with patch("custom_components.mikrotik_extended.mikrotikapi.sleep"):
            return self.api.run_script_output(name, timeout)

    def test_output_is_returned_with_plain_line_ends(self):
        router = _ScriptRouter("line one\r\nline two")
        assert self._run(router) == (True, "line one\nline two")
        command, script = router.sent[0]
        # the job is started and not waited for inside the command
        assert command == "/execute"
        assert "=as-string=" not in router.sent[0]
        # addressed by id, the name is not part of the command line
        assert "/system script run *5 " in script
        assert "my script" not in script
        # the variable is removed once read, and no job had to be stopped
        assert router.removed == [("environment", "*E1")]

    @pytest.mark.parametrize("printed", ["yes", "no", "true", "007", "1_0", " 12 "])
    def test_output_that_reads_like_a_value_stays_text(self, printed):
        """The API library turns a bare yes or 007 into True or 7; the first mark keeps it text."""
        router = _ScriptRouter(printed)
        assert self._run(router) == (True, printed)
        assert '("script-output-' in router.sent[0][1]

    def test_the_output_is_waited_for(self):
        router = _ScriptRouter("late", ready_after=3)
        assert self._run(router) == (True, "late")
        assert router.asked == 4

    def test_script_that_stops_on_an_error_is_a_failure_with_its_output(self):
        assert self._run(_ScriptRouter("before", fails=True)) == (False, "before")
        assert self.api.last_write_failure == "script error"
        assert self.api.connected() is True

    def test_the_names_differ_between_runs(self):
        first, second = _ScriptRouter(), _ScriptRouter()
        self._run(first)
        self._run(second)
        assert first.sent[0][1] != second.sent[0][1]
        assert first.variable.startswith("haScriptOutput")

    def test_script_without_output(self):
        assert self._run(_ScriptRouter("")) == (True, "")

    def test_script_that_is_not_done_in_time_is_stopped(self):
        router = _ScriptRouter("never", ready_after=None)
        with patch("custom_components.mikrotik_extended.mikrotikapi.time", side_effect=[0, 0, 1, 2, 99, 99]):
            assert self._run(router, timeout=3) == (False, "")
        assert self.api.last_write_failure == "timed out"
        assert ("job", "*A1") in router.removed
        assert self.api.connected() is True

    def test_output_that_arrives_as_the_time_runs_out_is_still_read(self):
        router = _ScriptRouter("just", ready_after=1)
        with patch("custom_components.mikrotik_extended.mikrotikapi.time", side_effect=[0, 0, 99, 99]):
            assert self._run(router, timeout=3) == (True, "just")

    @pytest.mark.parametrize("value", [True, 7, "no mark"])
    def test_a_stored_value_without_the_first_mark_is_not_a_success(self, value):
        assert self._run(_ScriptRouter(value=value)) == (False, "")
        assert self.api.last_write_failure == "timed out"
        assert self.api.connected() is True

    def test_a_refused_question_about_the_running_script_is_not_a_refusal(self):
        """The script is running by then, so the outcome is unconfirmed and the job is stopped."""
        router = _ScriptRouter()
        router.raise_on_environment = TrapError("not enough permissions (9)")
        assert self._run(router) == (False, "")
        assert self.api.last_write_failure == "timed out"
        assert ("job", "*A1") in router.removed
        assert self.api.connected() is True

    def test_script_not_found_sends_nothing(self):
        router = _ScriptRouter()
        assert self._run(router, name="other") == (False, "")
        assert self.api.last_write_failure == "script not found"
        assert router.sent == []

    def test_disconnected(self):
        self.api._connected = False
        self.api._connection_epoch = time()
        assert self._run(_ScriptRouter()) == (False, "")
        assert self.api.last_write_failure == "not connected"

    def test_refused_run_keeps_the_session(self):
        router = _ScriptRouter()
        router.raise_on_execute = TrapError("not enough permissions (9)")
        assert self._run(router) == (False, "")
        assert self.api.last_write_failure == "refused"
        assert self.api.connected() is True

    def test_broken_link_while_waiting_disconnects(self):
        router = _ScriptRouter()
        router.raise_on_environment = OSError("timed out")
        assert self._run(router) == (False, "")
        assert self.api.last_write_failure == "connection lost"
        assert self.api.connected() is False
