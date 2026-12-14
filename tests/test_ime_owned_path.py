"""The per-user APK path is reused only within one verified warm operation."""

import pytest
from test_bound_input import APK, EDITOR
from test_ime_reconciliation import _native_account_device

from phone_automation.bound_input import expected_ime_user
from phone_automation.errors import PhoneError


@pytest.mark.parametrize("change", ["absent", "relative", "split", "changed_path", "stamp", "bytes", "user"])
def test_warm_path_never_authorizes_ambiguous_or_changed_install(tmp_path, monkeypatch, change):
    device, state = _native_account_device(tmp_path, monkeypatch)
    with expected_ime_user(0), device.bound_editor(EDITOR):
        pass
    state.ops.clear()
    if change == "absent":
        state.paths = []
    elif change == "relative":
        state.paths = ["package:relative.apk"]
    elif change == "split":
        state.paths.append("package:/data/app/demo/split.apk")
    elif change == "changed_path":
        state.paths = ["package:/data/app/other/base.apk"]
    elif change == "stamp":
        state.stamp = b"1:24:456"
    elif change == "bytes":
        state.apk = b"different"
    else:
        state.account = "10"

    # If cleanup independently asks PackageManager, it sees the same change.
    original = device.shell.side_effect

    def shell(*args, operation):
        if operation == "bound_ime_path":
            return "\n".join(state.paths)
        return original(*args, operation=operation)

    device.shell.side_effect = shell
    with pytest.raises(PhoneError) as failure, expected_ime_user(0), device.bound_editor(EDITOR):
        pytest.fail("The warm installation must be verified before activation")
    assert failure.value.details["dispatched"] is False
    if change == "user":
        assert failure.value.code == "USER_CHANGED"
    else:
        assert failure.value.details["original_error"]["code"] == "IME_PACKAGE_CONFLICT"
        assert "remove_bound_ime" not in state.ops
    assert not {"enable_bound_ime", "select_bound_ime", "bound_input_prepare", "bound_input_commit"}.intersection(state.ops)


@pytest.mark.parametrize("borrowed", [True, False])
def test_reconnect_or_borrowed_install_still_uses_normal_lookup(tmp_path, monkeypatch, borrowed):
    device, _ = _native_account_device(tmp_path, monkeypatch, existing=APK if borrowed else None)
    with expected_ime_user(0), device.bound_editor(EDITOR):
        pass
    if not borrowed:
        device.reset_transport()
    device.shell.reset_mock()
    with expected_ime_user(0), device.bound_editor(EDITOR):
        pass
    calls = device.shell.call_args_list
    assert sum(c.kwargs["operation"] == "bound_ime_path" for c in calls) == 1
    assert not any("pm path" in c.args[2] for c in calls if c.kwargs["operation"] == "bound_ime_state")
    device.ime_session.close()
