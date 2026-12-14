from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from phone_automation.models import Display, Element, Page

bench = SimpleNamespace(**run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "benchmark_device.py")))


def fixture_device():
    device = Mock()
    device.current_user.return_value = "0"
    device.display.return_value = Display(bench.PKG, bench.PKG + ".Main", (100, 200))
    return device


def test_benchmark_never_overwrites_existing_installation():
    device = fixture_device()
    device.shell.return_value = "package:" + bench.PKG
    with pytest.raises(RuntimeError, match="already exists"), bench.fixture(device):
        pytest.fail("Benchmark must not start")
    device.run.assert_not_called()
    device.shell.assert_called_once()


def test_benchmark_removes_only_its_fixture_and_restores_sleep_on_failure():
    device = fixture_device()
    device.shell.side_effect = ["", "mWakefulness=Asleep", "showing=false", "Launched", "Success", "", ""]
    device.run.return_value = b"Success"
    with pytest.raises(RuntimeError, match="interrupted"), bench.fixture(device):
        raise RuntimeError("interrupted")
    device.key.assert_called_once_with("WAKEUP")
    assert call("pm", "uninstall", "--user", "0", bench.PKG) in device.shell.call_args_list
    assert device.shell.call_args == call("input", "keyevent", "223")


@pytest.mark.parametrize("mode", ["legacy", "refs"])
def test_benchmark_alternates_fresh_and_reused_snapshots(rig, mode):
    status, toggles = "Idle", 0

    def element(text, name, y, **props):
        return Element("uiautomator2", (5, y, 95, y + 30), text=text, package=bench.PKG,
                       resource_id=bench.PKG + ":id/" + name, enabled=True, **props)

    def read():
        rig.ui._rpc("dumpWindowHierarchy")
        return Page(rig.device.display(), [
            element(status, "status", 0), element("Start", "advance", 40, clickable=True),
            element("Enable option", "toggle", 80, clickable=True, checkable=True, checked=bool(toggles % 2)),
            element(f"Changes: {toggles}", "toggle_count", 130),
        ], "<hierarchy/>")

    def tap(x, y):
        nonlocal status, toggles
        if (x, y) == (50, 55):
            status = "Ready"
        else:
            assert (x, y) == (50, 95)
            toggles += 1
        rig.device.shell("input", "tap")

    rig.device.display.side_effect = lambda: Display(bench.PKG, bench.PKG + ".Main", (100, 200))
    rig.device.tap.side_effect = tap
    rig.ui.read.side_effect = read
    report = bench.measure(rig.phone, mode, 3)
    assert report["verified_transitions"] == toggles == 6
    assert rig.device.tap.call_count == 7 and status == "Ready"
    summary = report["summary"]
    for path in ("fresh", "reuse_after"):
        assert len(report["samples"][path]) == 3
        assert summary[path]["shell"] == {"p50": 1, "p95": 1}
    for metric in ("ui_rpc", "display", "dumpWindowHierarchy"):
        assert summary["fresh"][metric]["p50"] == 1 + summary["reuse_after"][metric]["p50"]
    assert summary["fresh"]["json_bytes"]["p50"] > summary["reuse_after"]["json_bytes"]["p50"]
