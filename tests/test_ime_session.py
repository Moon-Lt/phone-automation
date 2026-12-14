from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_bound_input import APK, EDITOR, fake_device

from phone_automation.adb import IME, Device
from phone_automation.bound_input import (
    COMPONENT,
    PACKAGE,
    ImeSession,
    bound_editor,
    expected_ime_user,
)
from phone_automation.errors import PhoneError
from phone_automation.models import Display


def session_device(tmp_path, monkeypatch, *, existing=None):
    """Exercise the real Device's batched read, with no Android transport."""
    monkeypatch.setattr("phone_automation.bound_input.gettempdir", lambda: str(tmp_path))
    fake, state = fake_device(existing=existing)
    state.stamp = b"1:23:456"
    state.profiles = ""
    device = Device(Mock(), "usb")
    device.current_user = fake.current_user
    device.ime_session = ImeSession(device)

    def shell(*args, operation):
        if operation == "bound_ime_state":
            assert args[:2] == ("sh", "-c") and args[2].count("--user 0") == 3
            packages = ["package:" + PACKAGE] if state.apk is not None else []
            return "\n".join([state.selected, "--enabled--", *state.enabled, "--packages--", *packages, "--end--"])
        if operation == "bound_ime_profiles":
            return state.profiles
        if operation == "bound_input_prepare":
            state.ops.append(operation)
            return f'Broadcast completed: result=-1, data="{uuid4()}"'
        return fake.shell(*args, operation=operation)

    def run(args, operation, **kwargs):
        data = fake.run(args, operation, **kwargs)
        if operation == "bound_ime_digest":
            assert "stat -c" in args[-1] and "head -c" in args[-1]
            return state.stamp + b"\n" + data
        return data

    device.shell, device.run = Mock(side_effect=shell), Mock(side_effect=run)
    return device, state


def test_session_reuses_only_the_apk_and_restores_each_keyboard(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    tickets = set()
    for keyboard in ("demo/.OldIme", "other/.AnotherIme"):
        state.selected = keyboard
        with expected_ime_user(0), device.bound_editor(EDITOR) as binding:
            tickets.add(binding.ticket)
            binding.commit(text="字")
            with pytest.raises(PhoneError, match="already been used"):
                binding.commit(text="不重复")
        assert state.selected == keyboard and not state.enabled and state.apk == APK
    assert len(tickets) == 2
    assert state.ops.count("install_bound_ime") == 1
    assert state.ops.count("bound_ime_sdk") == state.ops.count("discover_bound_ime") == 1
    for operation in ("bound_input_prepare", "bound_input_commit", "restore_ime", "disable_bound_ime"):
        assert state.ops.count(operation) == 2
    device.ime_session.close()
    device.ime_session.close()
    assert state.apk is None and state.ops.count("remove_bound_ime") == 1
    assert not list(tmp_path.glob("*.owner"))


@pytest.mark.parametrize("stage", ["before_install", "before_enable", "before_commit"])
def test_account_switch_blocks_each_write_boundary(stage):
    device, state = fake_device()
    if stage != "before_commit":
        device.current_user.side_effect = ["0", "10"] if stage == "before_install" else ["0", "0", "10"]
    with pytest.raises(PhoneError) as error, expected_ime_user(0), bound_editor(device, EDITOR) as binding:
        device.current_user.return_value = "10"
        binding.commit(action="send")
    assert error.value.code == "USER_CHANGED" and error.value.details["dispatched"] is False
    assert "bound_input_commit" not in state.ops
    if stage != "before_commit":
        assert "enable_bound_ime" not in state.ops and "select_bound_ime" not in state.ops
    if stage == "before_install":
        assert "install_bound_ime" not in state.ops
    assert not state.enabled and state.apk is None and state.selected == "demo/.OldIme"


def test_reconnect_while_checking_user_invalidates_ticket(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    with pytest.raises(PhoneError) as error, device.bound_editor(EDITOR) as binding:
        device.current_user.side_effect = lambda: (device.reset_transport(), "0")[1]
        binding.commit(text="a")
    assert error.value.code == "PAGE_CHANGED" and error.value.details["dispatched"] is False
    assert "bound_input_commit" not in state.ops and state.apk is None


@pytest.mark.parametrize("change", ["digest", "reinstalled", "enabled", "selected"])
def test_close_does_not_remove_replaced_or_in_use_helper(tmp_path, monkeypatch, change):
    device, state = session_device(tmp_path, monkeypatch)
    with device.bound_editor(EDITOR):
        pass
    if change == "digest":
        state.apk = b"someone else's app"
    elif change == "reinstalled":
        state.stamp = b"1:25:457"
    elif change == "enabled":
        state.enabled.add(COMPONENT)
    else:
        state.selected = COMPONENT
    with pytest.raises(PhoneError) as error:
        device.ime_session.close()
    assert error.value.code == "IME_RESTORE_FAILED"
    assert error.value.details["cause"] == "IME_PACKAGE_CONFLICT"
    assert "remove_bound_ime" not in state.ops


def test_no_claim_to_matching_preexisting_helper_or_another_profile(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch, existing=APK)
    with device.bound_editor(EDITOR) as binding:
        binding.commit(text="a")
    device.ime_session.close()
    assert state.apk == APK
    state.apk, state.profiles = None, "package:" + PACKAGE
    with pytest.raises(PhoneError, match="profile"), device.bound_editor(EDITOR):
        pytest.fail("Must not overwrite another user's installation")
    assert not {"install_bound_ime", "remove_bound_ime"}.intersection(state.ops)


def test_second_session_cannot_claim_live_installation_but_can_recover_after_crash(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    with device.bound_editor(EDITOR):
        pass
    first = device.ime_session
    device.ime_session = ImeSession(device)
    with pytest.raises(PhoneError) as busy, device.bound_editor(EDITOR):
        pytest.fail("A live process owns the APK")
    assert busy.value.code == "DEVICE_BUSY"
    first._lock.release()  # Simulate OS cleanup after process termination.
    with device.bound_editor(EDITOR) as binding:
        binding.commit(action="done")
    device.ime_session.close()
    assert state.ops.count("install_bound_ime") == 1 and state.apk is None


@pytest.mark.parametrize("status", ["installed", "enabled", "selected"])
def test_two_sessions_borrow_preexisting_keyboard_without_owning_it(tmp_path, monkeypatch, status):
    device, state = session_device(tmp_path, monkeypatch, existing=APK)
    if status != "installed":
        state.enabled.add(COMPONENT)
    if status == "selected":
        state.selected = COMPONENT
    previous, enabled = state.selected, state.enabled.copy()
    sessions = device.ime_session, ImeSession(device)
    for session in sessions:
        device.ime_session = session
        with device.bound_editor(EDITOR) as binding:
            binding.commit(action="send")
        assert state.selected == previous and state.enabled == enabled
    for session in sessions:
        session.close()
    assert state.apk == APK and not list(tmp_path.glob("*.owner"))
    assert not {"install_bound_ime", "remove_bound_ime"}.intersection(state.ops)


def test_lost_commit_drops_temporary_installation_before_session_end(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    normal = device.shell.side_effect

    def lost(*args, operation):
        result = normal(*args, operation=operation)
        if operation == "bound_input_commit":
            raise PhoneError("ADB_RECEIPT_LOST", "commit")
        return result

    device.shell.side_effect = lost
    with pytest.raises(PhoneError, match="commit"), device.bound_editor(EDITOR) as binding:
        binding.commit(text="a")
    assert state.ops.count("bound_input_commit") == 1
    assert state.selected == "demo/.OldIme" and not state.enabled and state.apk is None
    assert not list(tmp_path.glob("*.owner"))


def test_failed_restore_leaves_active_ime_intact_and_releases_host_lock(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    normal = device.shell.side_effect

    def disconnect(*args, operation):
        if operation == "restore_ime":
            raise PhoneError("DEVICE_DISCONNECTED", "restore")
        return normal(*args, operation=operation)

    device.shell.side_effect = disconnect
    with pytest.raises(PhoneError) as error, device.bound_editor(EDITOR) as binding:
        binding.commit(action="send")
    assert error.value.details["cause"] == "DEVICE_DISCONNECTED"
    device.shell.side_effect = normal
    device.ime_session = ImeSession(device)
    with pytest.raises(PhoneError) as conflict, device.bound_editor(EDITOR):
        pytest.fail("An active keyboard needs inspection before it can be reclaimed")
    assert conflict.value.details["cause"] == "IME_PACKAGE_CONFLICT"
    assert state.selected == COMPONENT and state.enabled == {COMPONENT} and state.apk == APK
    assert "remove_bound_ime" not in state.ops and state.ops.count("bound_input_prepare") == 1
    state.selected, state.enabled = "demo/.OldIme", set()
    with device.bound_editor(EDITOR):
        pass
    device.ime_session.close()
    assert state.apk is None and state.ops.count("install_bound_ime") == 1


def test_crash_marker_does_not_claim_an_identical_reinstallation(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    with device.bound_editor(EDITOR):
        pass
    device.ime_session._lock.release()
    state.stamp = b"1:24:900"
    device.ime_session = ImeSession(device)
    with pytest.raises(PhoneError) as error, device.bound_editor(EDITOR):
        pytest.fail("A replacement is not owned by the old session")
    assert error.value.code == "IME_PACKAGE_CONFLICT"
    assert state.apk == APK and "remove_bound_ime" not in state.ops


def test_explicit_install_failure_never_claims_a_racing_installation():
    device, state = fake_device()
    original = device.run.side_effect

    def refused(args, operation, **kwargs):
        if operation == "install_bound_ime":
            state.apk = APK
            raise PhoneError("ADB_ERROR", "INSTALL_FAILED_ALREADY_EXISTS")
        return original(args, operation, **kwargs)

    device.run.side_effect = refused
    with pytest.raises(PhoneError, match="ALREADY_EXISTS"), bound_editor(device, EDITOR):
        pytest.fail("Install was explicitly rejected")
    assert state.apk == APK and "remove_bound_ime" not in state.ops


@pytest.mark.parametrize("accepted", [False, True])
def test_unscoped_restore_error_preserves_only_confirmed_broadcast(accepted):
    device = Device(Mock(), "usb")
    display = Display("demo", "demo.Main", (100, 200), user_id=10)
    device.display = Mock(return_value=display)
    device.current_user = Mock(return_value="10")

    def shell(*args, operation):
        if operation == "restore_ime":
            raise PhoneError("ADB_TIMEOUT", "restore")
        if operation == "commit_text":
            assert args[2:4] == ("--user", "10")
            if not accepted:
                raise PhoneError("ADB_TIMEOUT", "lost")
            return "Broadcast completed: result=-1"
        return {"bound_ime_sdk": "32", "read_ime": "old/.Keyboard", "list_imes": IME,
                "ime_ready": f"mCurId={IME} mBoundToMethod=true"}.get(operation, "")

    device.shell = Mock(side_effect=shell)
    with pytest.raises(PhoneError) as error:
        device.input_text("字", expected_display=display)
    assert error.value.code == "IME_RESTORE_FAILED"
    assert error.value.details.get("acknowledged") is (True if accepted else None)
