"""Exercise the snapshot guard without an Android device or ADB server."""
import os
import shlex
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import screen

from phone_automation.actions import Phone
from phone_automation.adb import Device, WindowGuard
from phone_automation.errors import PhoneError
from phone_automation.models import Display
from phone_automation.perception import Perception
from phone_automation.uiautomator import UIAutomator

DISPLAY = Display("demo", "demo.Main", (100, 200), "demo/demo.Main", 10)
DUMP = """DisplayContent
  mDisplayId=0
  init=100x200 cur=100x200 app=100x190
  ignored status
  mCurrentFocus=Window{a123 u10 demo/demo.Main}
  mFocusedApp=ActivityRecord{b456 u10 demo/.Main t13}"""
XML = ('<hierarchy><node package="demo" resource-id="demo:id/go" text="Go" '
       'bounds="[10,10][80,30]" enabled="true" clickable="true"/></hierarchy>')


@pytest.fixture(autouse=True)
def socket_transport(monkeypatch):
    monkeypatch.delenv("ADB_SERVER_SOCKET", raising=False)
    monkeypatch.delenv("PHONE_AUTOMATION_SHELL_TRANSPORT", raising=False)


def test_guard_compares_relative_and_full_names_and_preserves_whitespace():
    guard = WindowGuard.parse(DISPLAY, DUMP.replace("\n", "\r\n"))
    assert guard.display is DISPLAY
    assert guard.signature == DUMP.removeprefix("DisplayContent\n").replace("  ignored status\n", "")
    other = replace(DISPLAY, focused_window="demo/.Main")
    assert WindowGuard.parse(other, DUMP.replace("demo/demo.Main", "demo/.Main"))


@pytest.mark.parametrize("old,new", [
    ("mDisplayId=0", "mDisplayId=1"), ("mDisplayId=0", "mDisplayId=0\n  mDisplayId=1"),
    ("cur=100x200", "cur=unknown"), ("cur=100x200", "cur=200x100"),
    ("cur=100x200", "cur=100x200 cur=200x100"), ("cur=100x200", ""),
    ("demo/.Main", "demo/.Other"), ("demo/demo.Main", "system/.Dialog"),
    ("a123 u10", "a123 u0"), ("b456 u10", "b456 u0"),
    ("Window{a123 u10 demo/demo.Main}", "null"), ("t13", "x" * 1100),
])
def test_unfamiliar_or_inconsistent_dumps_cannot_supply_a_guard(old, new):
    assert WindowGuard.parse(DISPLAY, DUMP.replace(old, new)) is None


@pytest.mark.parametrize("change", [{"user_id": None}, {"focused_window": "Keyguard"},
                                     {"focused_window": None}, {"activity": "demo.Other"}])
def test_unknown_or_foreign_display_is_ineligible(change):
    assert WindowGuard.parse(replace(DISPLAY, **change), DUMP) is None


def test_conditional_shell_compares_actual_window_user_and_dimensions():
    """Run the generated shell with local stub functions, never Android commands."""
    shell = shutil.which("sh")
    if not shell and os.name == "nt" and (git := shutil.which("git")):
        candidate = Path(git).resolve().parents[1] / "bin" / "sh.exe"
        if candidate.is_file():
            shell = str(candidate)
    if not shell:
        pytest.skip("POSIX shell not available")
    device = Device(Mock(), "offline")
    device.shell = Mock(return_value="TAP_OK")
    device.guarded_tap(WindowGuard.parse(DISPLAY, DUMP), 45, 20)
    _, _, script, *args = device.shell.call_args.args
    script = ('dumpsys() { printf "%s\\n" "$SAMPLE_DUMP"; }\n'
              'input() { printf "%s\\n" "$*" >&2; }\n' + script)
    # Reproduce the POSIX argument quoting in Device.shell, including multiline data.
    command = "set -- " + shlex.join([str(arg) for arg in args[1:]]) + "\n" + script
    for dump, should_tap in [(DUMP, True), (DUMP.replace("ignored status", "clock changed"), True),
                             (DUMP.replace("a123", "a124"), False), (DUMP.replace("b456", "b457"), False),
                             (DUMP.replace(" u10 ", " u11 "), False), (DUMP.replace("cur=100x200", "cur=200x100"), False),
                             (DUMP.replace("demo/.Main", "demo/.Other"), False)]:
        proc = subprocess.run([shell, "-c", command], env={**os.environ, "SAMPLE_DUMP": dump},
                              capture_output=True, text=True, timeout=5, check=True)
        assert proc.stdout.strip() == ("TAP_OK" if should_tap else "WINDOW_CHANGED")
        assert proc.stderr.strip() == ("tap 45 20" if should_tap else "")


@pytest.fixture
def phone(tmp_path):
    device = Device(Mock(), str(tmp_path))
    ui = UIAutomator(device)
    state = SimpleNamespace(device=device, ui=ui, xml=XML, dump=DUMP, receipt="TAP_OK")
    state.phone = Phone(Perception(device, ui, Mock(), tmp_path, poll=.002))
    device.screen = Mock(side_effect=screen)
    device.recover = Mock(side_effect=AssertionError("A write is never a recoverable read"))
    ui._rpc = Mock(side_effect=lambda method, *a, **kw: state.xml if method == "dumpWindowHierarchy" else None)

    def shell(*args, operation):
        if operation == "read_display":
            return state.dump
        if operation == "guarded_tap":
            assert ui.last_page is None  # provisional XML is not a reusable observation
            assert args[:2] == ("sh", "-c") and args[-2:] == (45, 20)
            assert args[-3] not in args[2]  # signature travels as data
            if isinstance(state.receipt, PhoneError):
                raise state.receipt
            if state.receipt == "WINDOW_CHANGED":
                return state.receipt
        else:
            assert operation == "tap"
        state.xml = state.xml.replace('text="Go"', 'text="Done"')
        return state.receipt

    device.shell = Mock(side_effect=shell)
    return state


def operations(state):
    return [c.kwargs["operation"] for c in state.device.shell.call_args_list]


def ref(state):
    current = state.phone.observe()
    return {"snapshot": current["snapshot"], "ref": current["elements"][0]["ref"]}


def test_guarded_tap_refreshes_xml_and_verifies_effect_in_four_calls(phone):
    args = ref(phone)
    phone.device.shell.reset_mock()
    phone.ui._rpc.reset_mock()
    result = phone.phone.tap(**args, expect={"element": {"text": "Done"}})
    assert result["status"] == "verified" and result["steps"][0]["method"] == "window_guard"
    assert operations(phone) == ["guarded_tap", "read_display"]
    assert [c.args for c in phone.ui._rpc.call_args_list] == [("dumpWindowHierarchy", False, 64)] * 2
    assert phone.ui.last_page.elements[0].text == "Done"
    assert phone.phone.runtime.snapshots.latest.guard.display is phone.ui.last_page.display
    phone.device.screen.assert_not_called()


@pytest.mark.parametrize("receipt,code,executed", [
    ("WINDOW_CHANGED", "PAGE_CHANGED", False), ("", "ADB_RECEIPT_LOST", None),
    ("TAP_OK\nother", "ADB_RECEIPT_LOST", None),
    (PhoneError("ADB_TIMEOUT", "No reply", retryable=True), "ADB_TIMEOUT", None),
])
def test_no_plain_tap_or_replay_after_window_rejection_or_lost_receipt(phone, receipt, code, executed):
    args = dict(**ref(phone), operation_id="guarded-once", expect={"element": {"text": "Done"}})
    phone.receipt = receipt
    first = phone.phone.tap(**args)
    again = phone.phone.tap(**args)
    assert first["error"]["code"] == code and first["executed"] is executed
    assert first["steps"][0]["acknowledged"] is executed and not first["success"]
    assert again["replayed"] and again["executed"] is executed
    assert operations(phone).count("guarded_tap") == 1 and "tap" not in operations(phone)
    phone.device.recover.assert_not_called()


def test_shell_acknowledgement_does_not_replace_verification(phone):
    result = phone.phone.tap(**ref(phone), expect={"activity": ".Other"}, timeout=.1)
    assert result["executed"] is True and not result["success"]
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert operations(phone).count("guarded_tap") == 1 and "tap" not in operations(phone)


@pytest.mark.parametrize("change", ["bounds", "overlay", "reconnect", "user_after"])
def test_guarded_read_does_not_trust_stale_targets_or_cross_user_results(phone, change):
    args = ref(phone)
    if change == "bounds":
        phone.xml = XML.replace("[10,10]", "[20,10]")
    elif change == "overlay":
        modal = '<node package="other" bounds="[0,0][90,90]" clickable="true"/>'
        phone.xml = XML.replace("</hierarchy>", modal + "</hierarchy>")
    elif change == "reconnect":
        def reconnected(*_):
            phone.device.reset_transport()
            return XML
        phone.ui._rpc.side_effect = reconnected
    else:
        # The shell accepted the original token, then a different user appeared.
        phone.dump = DUMP.replace(" u10 ", " u11 ")
    result = phone.phone.tap(**args, expect={"element": {"text": "Done"}})
    assert not result["success"] and "tap" not in operations(phone)
    assert operations(phone).count("guarded_tap") == int(change == "user_after")
    assert result["executed"] is (change == "user_after")


def test_capture_retains_conditional_tap_and_both_screenshots(phone):
    args = ref(phone)
    result = phone.phone.tap(**args, capture=True, expect={"element": {"text": "Done"}})
    assert result["success"] and set(result["screenshots"]) == {"before", "after"}
    assert operations(phone).count("guarded_tap") == 1 and "tap" not in operations(phone)


@pytest.mark.parametrize("variant", ["cli", "server", "unknown_dump", "selector"])
def test_ineligible_path_keeps_original_observation_and_tap(phone, variant, monkeypatch):
    if variant == "cli":
        monkeypatch.setenv("PHONE_AUTOMATION_SHELL_TRANSPORT", "cli")
    elif variant == "server":
        monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:localhost:5037")
    elif variant == "unknown_dump":
        phone.dump = DUMP.replace("mDisplayId=0", "Display 0")
    args = {"selector": {"resource_id": "demo:id/go"}} if variant == "selector" else ref(phone)
    result = phone.phone.tap(**args, expect={"element": {"text": "Done"}})
    calls = operations(phone)
    assert result["success"] and calls.count("tap") == 1 and "guarded_tap" not in calls
    assert calls.count("read_display") >= 2 and calls[-1] == "read_display"
