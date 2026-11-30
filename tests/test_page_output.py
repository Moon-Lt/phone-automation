import io
import json
from unittest.mock import Mock, call

import pytest

from phone_automation import cli
from phone_automation.errors import PhoneError
from phone_automation.uiautomator import UIAutomator
from conftest import native, page


APP_ROOT = '<node package="demo" bounds="[0,0][100,200]"><node package="demo" text="应用" bounds="[2,4][38,20]"/></node>'
OTHER_ROOT = '<node package="system" text="其他窗口的通知" bounds="[0,0][100,3]"/>'
FULL_XML = "<hierarchy>" + APP_ROOT + OTHER_ROOT + "</hierarchy>"
ACTIVE_XML = "<hierarchy>" + APP_ROOT + "</hierarchy>"


def adapter(rig):
    ui = UIAutomator(rig.device)
    ui._client = Mock()
    rig.sense.ui = ui
    return ui, ui._client.jsonrpc.dumpWindowHierarchy


def test_scoped_request_preserves_default_and_keeps_cache_full_window_only(rig):
    ui, dump = adapter(rig)
    dump.side_effect = [FULL_XML, ACTIVE_XML, FULL_XML]
    full = rig.phone.get_page_state()
    assert ui.last_page is not None
    active = rig.phone.get_page_state(window="active")
    assert ui.last_page is None
    assert full == rig.phone.get_page_state(window="all", format="full")
    assert (full["node_count"], active["node_count"]) == (3, 2)
    assert active["fingerprint"] == full["fingerprint"]
    assert [e["text"] for e in active["elements"]] == ["应用"]
    assert "element_defaults" not in full
    assert dump.call_args_list == [call(False, 64, http_timeout=8),
                                   call(False, 64, True, http_timeout=8),
                                   call(False, 64, http_timeout=8)]


@pytest.mark.parametrize("bad_reply", ["-32601 Method not found", "-32602 Invalid method parameters"])
def test_missing_active_overload_never_falls_back_and_two_arg_method_still_works(rig, bad_reply):
    ui, dump = adapter(rig)
    dump.side_effect = [RuntimeError(bad_reply), FULL_XML]
    session = cli.Session()
    session.current = rig.phone
    for _ in range(2):
        reply = session.handle('{"action":"get_page_state","params":{"window":"active","format":"shared"}}')
        assert reply["error"]["code"] == "ACTIVE_WINDOW_UNSUPPORTED"
        assert reply["result"] is None and "其他窗口的通知" not in str(reply)
    assert ui.last_page is None
    assert rig.phone.get_page_state()["node_count"] == 3
    assert dump.call_args_list == [call(False, 64, True, http_timeout=8), call(False, 64, http_timeout=8)]


def test_active_rejects_a_server_that_ignores_its_argument(rig):
    ui, dump = adapter(rig)
    dump.return_value = FULL_XML
    with pytest.raises(PhoneError) as err:
        rig.phone.get_page_state(window="active")
    assert err.value.code == "ACTIVE_WINDOW_UNSUPPORTED" and ui.last_page is None
    dump.assert_called_once_with(False, 64, True, http_timeout=8)


def test_active_transport_failure_keeps_its_original_error(rig):
    _, dump = adapter(rig)
    dump.side_effect = TimeoutError()
    rig.device.check_online.side_effect = PhoneError("DEVICE_DISCONNECTED", "disconnected")
    with pytest.raises(PhoneError) as err:
        rig.phone.get_page_state(window="active")
    assert err.value.code == "DEVICE_DISCONNECTED"
    dump.assert_called_once_with(False, 64, True, http_timeout=8)


def test_shared_retains_masking_order_and_typed_fields(rig):
    rig.state.page = page(native("普通", clickable=False), native("敏感字段", password=True, clickable=None),
                          native("选中", checked=True, clickable=True))
    session = cli.Session()
    session.current = rig.phone
    def read(**params):
        reply = session.handle(json.dumps({"action": "get_page_state", "params": params}))
        assert reply["ok"]
        return reply["result"]
    full = read()
    packed = read(format="shared")
    defaults = packed.pop("element_defaults")
    assert "text" not in defaults and "clickable" not in defaults
    assert defaults["visible"] is True and defaults["enabled"] is None
    assert all(set(row).isdisjoint(defaults) for row in packed["elements"])
    assert "敏感字段" not in str(packed)
    packed["elements"] = [{**defaults, **row} for row in packed["elements"]]
    assert packed == full
    assert packed["elements"][1]["password"] is True and packed["elements"][1]["text"] == ""


@pytest.mark.parametrize("nodes", [[], [native("一")]])
def test_shared_small_pages_keep_full_rows(rig, nodes):
    rig.state.page = page(*nodes)
    assert rig.phone.get_page_state(format="shared") == rig.phone.get_page_state()


@pytest.mark.parametrize("params", [{"window": "foreground"}, {"format": "compact"}, {"window": True}])
def test_invalid_page_options_fail_without_touching_phone(rig, params):
    with pytest.raises(PhoneError) as err:
        rig.phone.get_page_state(**params)
    assert err.value.code == "INVALID_ARGUMENT"
    session = cli.Session()
    reply = session.handle(json.dumps({"action": "get_page_state", "params": params}))
    assert reply["error"]["code"] == "INVALID_ARGUMENT" and session.current is None
    rig.ui.read.assert_not_called()
    rig.ui.read_active.assert_not_called()


@pytest.mark.parametrize("serve", [False, True])
def test_cli_emits_compact_json_and_preserves_utf8_whitespace(monkeypatch, serve):
    stdin, stdout = io.StringIO('{"action":"list_devices"}\n'), io.StringIO()
    monkeypatch.setattr(cli.sys, "stdin", stdin)
    monkeypatch.setattr(cli.sys, "stdout", stdout)
    monkeypatch.setattr(cli, "list_devices", lambda: [{"label": "测试: a, b"}])
    assert cli.main(["--serve"] if serve else []) == 0
    reply = json.loads(stdout.getvalue())
    assert reply["result"] == [{"label": "测试: a, b"}]
    assert stdout.getvalue() == json.dumps(reply, separators=(",", ":"), ensure_ascii=False) + "\n"
