"""ADB endpoint and timeout checks using injected connections only."""
from subprocess import CompletedProcess, TimeoutExpired
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from adbutils import AdbClient, AdbError, Sync

from phone_automation import recovery
from phone_automation.adb import Adb, Device, adb_cli_env, device_identity, device_key
from phone_automation.errors import PhoneError
from phone_automation.models import Selector
from phone_automation.uiautomator import UIAutomator


@pytest.fixture(autouse=True)
def local(monkeypatch):
    for key in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_HOST", "ANDROID_ADB_SERVER_PORT",
                "PHONE_AUTOMATION_SHELL_TRANSPORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("phone_automation.adb.shutil.which", lambda _: "adb")
    monkeypatch.setattr("phone_automation.adb.subprocess.run", Mock(side_effect=AssertionError("unexpected adb")))
    monkeypatch.setattr("adbutils.AdbConnection._safe_connect", Mock(side_effect=AssertionError("unexpected socket")))


@pytest.mark.parametrize("settings", [
    {"ADB_SERVER_SOCKET": "tcp:Lab.Example:5038"},
    {"ANDROID_ADB_SERVER_HOST": "lab.example", "ANDROID_ADB_SERVER_PORT": "5038"},
])
def test_reset_and_subprocess_retain_initial_server(settings, monkeypatch):
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    device = Device(Adb(), "emulator-5554")
    original_key = device_key(device.serial)
    assert device_identity(device) == original_key != device.serial
    for key in settings:
        monkeypatch.delenv(key)
    assert device_key(device.serial) == device.serial
    assert device_identity(device) == original_key
    run = Mock(return_value=CompletedProcess([], 0, b"device", b""))
    monkeypatch.setattr("phone_automation.adb.subprocess.run", run)
    device.reset_transport()
    device.check_online()
    env = run.call_args.kwargs["env"]
    assert env["ADB_SERVER_SOCKET"] == "tcp:lab.example:5038"
    assert "ANDROID_ADB_SERVER_HOST" not in env and "ANDROID_ADB_SERVER_PORT" not in env
    client = device.transport._client
    assert (client.host, client.port) == ("lab.example", 5038)
    connect = Mock(return_value=MagicMock())
    monkeypatch.setattr("phone_automation.adb.socket.create_connection", connect)
    client.make_connection(timeout=.5).close()
    assert connect.call_args.args == (("lab.example", 5038),)
    assert 0 < connect.call_args.kwargs["timeout"] <= .5


@pytest.mark.parametrize("server", ["tcp:5037", "tcp:localhost:5037", "tcp:127.0.0.1:5037"])
def test_local_aliases_share_local_journal(server, monkeypatch):
    monkeypatch.setenv("ADB_SERVER_SOCKET", server)
    assert device_key("same") == "same"
    assert adb_cli_env(Adb())["ADB_SERVER_SOCKET"] == "tcp:127.0.0.1:5037"


@pytest.mark.parametrize("server", ["localfilesystem:/tmp/adb", "", "tcp:a:0", "tcp:b:65536", "tcp::5037"])
def test_unrepresentable_server_never_reaches_adb(server, monkeypatch):
    monkeypatch.setenv("ADB_SERVER_SOCKET", server)
    with pytest.raises(PhoneError, match="server"):
        Adb()


def test_conflicting_server_or_forged_key_rejected(monkeypatch):
    with pytest.raises(PhoneError, match="serial"):
        Adb().select("tcp:server:1234\0phone")
    monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:lab:5037")
    monkeypatch.setenv("ANDROID_ADB_SERVER_HOST", "other")
    with pytest.raises(PhoneError, match="server"):
        device_key("same")


def test_nested_version_negotiation_consumes_remaining_time(monkeypatch):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(recovery, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    connections, limits = [], []

    def connect(timeout):
        limits.append(timeout)
        clock.now += .25
        wire = MagicMock()
        wire.__enter__.return_value = wire
        wire.read_string_block.return_value = "0029"
        connections.append(wire)
        return wire

    monkeypatch.setattr(AdbClient, "make_connection", Mock(side_effect=connect))
    with recovery.transport_budget(1):
        device = Device(Adb(), "offline")
        device.transport.open_transport().close()
        clock.now = 1
        with pytest.raises(PhoneError, match="deadline"):
            device.transport.open_transport()
    assert limits == [1, .75]
    assert [c.conn.settimeout.call_args.args[0] for c in connections] == [.75, .5]
    connections[1].send_command.assert_called_once_with("host:version")


def test_timed_out_connect_closes_late_socket_without_dispatch(monkeypatch):
    release, closed = Event(), Event()
    wire = MagicMock()
    wire.close.side_effect = closed.set

    def connect(timeout):
        release.wait(2)
        return wire

    monkeypatch.setattr(AdbClient, "make_connection", Mock(side_effect=connect))
    device = Device(Adb(timeout=.05), "offline")
    try:
        with pytest.raises(PhoneError) as error:
            device.tap(1, 2)
        assert error.value.code == "ADB_TIMEOUT"
    finally:
        release.set()
    assert closed.wait(2)
    wire.send_command.assert_not_called()
    assert "transport" not in vars(device)


def test_u2_start_failure_never_falls_back_to_global_server(monkeypatch):
    monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:lab:5038")
    device = Device(Adb(), "offline")
    device.check_online = Mock()
    reconnect = Mock(side_effect=AssertionError("Unexpected global ADB lookup"))
    monkeypatch.setattr("uiautomator2.core.reconnect_device", reconnect, raising=False)
    monkeypatch.setattr(Sync, "stat", Mock(side_effect=AdbError("offline")))
    with pytest.raises(PhoneError) as exc:
        UIAutomator(device)._rpc("count", {})
    assert exc.value.code == "UI_UNAVAILABLE"
    reconnect.assert_not_called()


def test_ui_http_timeout_cannot_enlarge_short_command_budget(monkeypatch):
    device = Device(Adb(timeout=.3), "offline")
    client = Mock()
    monkeypatch.setattr("uiautomator2.connect", Mock(return_value=client))
    UIAutomator(device)._rpc("count", {})
    client.jsonrpc.count.assert_called_once_with({}, http_timeout=.3)


def test_recovery_cannot_start_next_probe_after_expiry(monkeypatch):
    clock = SimpleNamespace(now=0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now, perf_counter=lambda: clock.now)
    monkeypatch.setattr(recovery, "time", fake_time)
    monkeypatch.setattr("phone_automation.adb.time", fake_time)
    device = Device(Adb(timeout=.25), "offline")

    def offline(*args, timeout):
        assert 0 < timeout <= .25
        clock.now += .25
        return b"offline"

    device.run = Mock(side_effect=offline)
    with pytest.raises(PhoneError) as error:
        device.recover()
    assert error.value.code == "ADB_TIMEOUT"
    device.run.assert_called_once()


def test_rpc_cannot_dispatch_after_expired_connect(monkeypatch):
    clock = SimpleNamespace(now=0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now, perf_counter=lambda: clock.now)
    monkeypatch.setattr(recovery, "time", fake_time)
    monkeypatch.setattr("phone_automation.adb.time", fake_time)
    device = Device(Adb(timeout=.25), "offline")
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.connect.side_effect = lambda: setattr(clock, "now", .25)
    monkeypatch.setattr("uiautomator2.core.AdbHTTPConnection", Mock(return_value=connection))
    with pytest.raises(PhoneError) as error:
        device.rpc_once("click", [{}])
    assert error.value.code == "ADB_TIMEOUT" and error.value.details["dispatched"] is False
    connection.request.assert_not_called()


def test_slow_stream_is_interrupted_even_if_library_resets_timeout():
    stopped = Event()
    wire = MagicMock()
    wire.conn.shutdown.side_effect = lambda _: stopped.set()
    with recovery.transport_budget(.15):
        recovery.open_connection(Mock(return_value=wire), 600)
        wire.conn.settimeout(600)
        assert stopped.wait(2)
    wire.conn.shutdown.assert_called_once()


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=0)
    fake_time = SimpleNamespace(monotonic=lambda: state.now, perf_counter=lambda: state.now)
    for module in ("recovery", "adb", "uiautomator"):
        monkeypatch.setattr(f"phone_automation.{module}.time", fake_time)
    return state


def test_nested_observation_budget_is_composable_and_resets(clock):
    with recovery.observation_budget(2):
        clock.now = .5
        with recovery.observation_budget(30), recovery.transport_budget(10) as timeout:
            assert timeout() == 1.5
        with recovery.observation_budget(.25):
            clock.now = .75
            with pytest.raises(PhoneError) as expired:
                recovery.observation_timeout()
            assert expired.value.code == "OBSERVATION_TIMEOUT" and expired.value.retryable
        assert recovery.observation_timeout() == 1.25
    assert recovery.observation_timeout(5) == 5


def test_bounded_cli_timeout_never_gets_a_second_read(clock, monkeypatch):
    device = Device(Adb(), "offline")
    device.recover = Mock()

    def timeout(args, **kwargs):
        assert kwargs["timeout"] == .25
        clock.now += .25
        raise TimeoutExpired("adb", kwargs["timeout"])

    run = Mock(side_effect=timeout)
    monkeypatch.setattr("phone_automation.adb.subprocess.run", run)
    with recovery.observation_budget(.5):
        clock.now = .25
        with pytest.raises(PhoneError) as expired:
            device.screen()
        assert expired.value.code == "OBSERVATION_TIMEOUT"
        with pytest.raises(PhoneError) as blocked:
            device.adb.run(["devices"], "list_devices")
        assert blocked.value.code == "OBSERVATION_TIMEOUT" and blocked.value.details["dispatched"] is False
    run.assert_called_once()
    device.recover.assert_not_called()


def test_recovery_and_retry_share_the_original_observation_deadline(clock, monkeypatch):
    device = Device(Adb(), "offline")
    probes = []

    def run(args, **kwargs):
        probes.append((args[-1], kwargs["timeout"]))
        clock.now += .25
        if len(probes) == 1:
            raise TimeoutExpired("adb", kwargs["timeout"])
        return CompletedProcess([], 0, b"device", b"")

    monkeypatch.setattr("phone_automation.adb.subprocess.run", run)
    with recovery.observation_budget(.5), pytest.raises(PhoneError) as expired:
        device.screen()
    assert expired.value.code == "OBSERVATION_TIMEOUT"
    assert probes == [("-p", .5), ("get-state", .25)]


@pytest.mark.parametrize("code", ["DEVICE_UNAUTHORIZED", "DEVICE_DISCONNECTED", "DEVICE_PERMISSION"])
def test_expired_observation_preserves_device_error(clock, code):
    device = Mock()

    def fail():
        clock.now = .5
        raise PhoneError(code, "device", retryable=True)

    with recovery.observation_budget(.5), pytest.raises(PhoneError) as failure:
        recovery.observe(device, "screen", fail)
    assert failure.value.code == code
    device.recover.assert_not_called()


def test_ui_startup_consumes_native_wait_budget(clock, monkeypatch):
    device = Device(Adb(), "offline")
    client = Mock()
    client.jsonrpc.waitForExists.return_value = True

    def connect(_):
        clock.now = .25
        return client

    monkeypatch.setattr("uiautomator2.connect", connect)
    with recovery.observation_budget(.5):
        assert UIAutomator(device).wait_native(Selector(text="Ready"), 10)
    request = client.jsonrpc.waitForExists.call_args
    assert request.args[1] == 250 and request.kwargs["http_timeout"] == .25


@pytest.mark.parametrize("result", ["timeout", "late", "offline"])
def test_bounded_real_ui_wrapper_does_not_restart_on_wait_expiry(clock, monkeypatch, result):
    import uiautomator2 as u2

    device = Device(Adb(), "offline")
    client = Mock(spec=u2.Device)
    client._device_server_port = 9008
    monkeypatch.setattr(u2, "connect", Mock(return_value=client))
    device.recover = Mock()
    ui = UIAutomator(device)

    def reply(transport, port, method, args, timeout, debug):
        assert transport is device.transport and port == 9008 and method == "waitForExists"
        assert args[1] == 500 and timeout == .5
        clock.now = .5
        if result == "late":
            return True
        raise ConnectionError("device offline" if result == "offline" else "request timeout")

    rpc = Mock(side_effect=reply)
    monkeypatch.setattr("uiautomator2.core._jsonrpc_call", rpc)
    with recovery.observation_budget(.5), pytest.raises(PhoneError) as error:
        ui.wait_native(Selector(resource_id="missing"), 1)
    offline = result == "offline"
    assert error.value.code == ("DEVICE_DISCONNECTED" if offline else "OBSERVATION_TIMEOUT")
    assert device.connection_epoch == int(offline)
    assert ui._client is (None if offline else client)
    rpc.assert_called_once()
    device.recover.assert_not_called()


def test_wait_socket_closed_by_watchdog_is_not_a_reconnect(clock):
    device = Device(Adb(), "offline")
    transport = device.transport = Mock()

    def expired(*args, **kwargs):
        clock.now = .5
        raise EOFError

    transport.shell2.side_effect = expired
    with recovery.observation_budget(.5), pytest.raises(PhoneError) as error:
        device.shell("getprop")
    assert error.value.code == "OBSERVATION_TIMEOUT"
    assert device.connection_epoch == 0 and device.transport is transport
    transport.shell2.assert_called_once()


@pytest.mark.parametrize("late_reply", [True, False])
def test_native_field_read_uses_precise_observation_clock(clock, monkeypatch, late_reply):
    device = Device(Adb(), "offline")
    connection = MagicMock()
    connection.__enter__.return_value = connection
    # Simulate Windows' coarse system clock lagging the I/O watchdog.
    monkeypatch.setattr(recovery.time, "monotonic", lambda: 0)

    def read():
        clock.now = .5
        if late_reply:
            return b'{"id":1,"result":"value"}'
        raise EOFError

    connection.getresponse.return_value.status = 200
    connection.getresponse.return_value.read.side_effect = read
    monkeypatch.setattr("uiautomator2.core.AdbHTTPConnection", Mock(return_value=connection))
    with recovery.observation_budget(.5), pytest.raises(PhoneError) as error:
        device.rpc_once("getText", [{}])
    assert error.value.code == "OBSERVATION_TIMEOUT"
    assert device.connection_epoch == 0
    connection.request.assert_called_once()


def test_expired_shell_budget_cannot_dispatch_or_replay(clock):
    device = Device(Adb(), "offline")
    transport = device.transport = Mock()
    device.recover = Mock()
    with recovery.observation_budget(.25):
        clock.now = .25
        with pytest.raises(PhoneError) as failure:
            device.tap(3, 4)
        assert failure.value.code == "OBSERVATION_TIMEOUT" and failure.value.details["dispatched"] is False
    transport.shell2.assert_not_called()
    device.recover.assert_not_called()
