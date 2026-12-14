import base64
import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from conftest import native, page
from PIL import Image

from phone_automation import PhoneError
from phone_automation.actions import default_artifacts
from phone_automation.adb import IME, Device
from phone_automation.cli import Session
from phone_automation.contract import validate_request
from phone_automation.models import Page, Screen, Selector
from phone_automation.uiautomator import UIAutomator, parse_hierarchy


def test_id_guard_rechecks_live_native_candidate_and_preserves_both_snapshots(rig):
    button = native("Go", resource_id="demo:id/go", class_name="Button", focused=False, enabled=True)
    rig.state.page = page(button)
    rig.ui.candidates.return_value = [{"visibleBounds": {"left": 5, "top": 10, "right": 75, "bottom": 40},
        "packageName": "demo", "className": "Button", "enabled": True, "focused": False, "text": "Go"}]
    rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", page(native("Done")))
    result = rig.phone.tap(selector={"resource_id": button.resource_id}, expect={"element": {"text": "Done"}})
    assert result["success"] and rig.ui.read.call_count == 3  # before, fresh touch guard, after
    assert result["before"]["elements"][0]["text"] == "Go" and result["after"]["elements"][0]["text"] == "Done"


def test_native_wait_absence_never_captures_or_invokes_ocr(rig):
    rig.ui.wait_native.return_value = False
    with pytest.raises(PhoneError) as err:
        rig.phone.wait_for_element(resource_id="demo:id/absent", timeout=1)
    assert err.value.code == "WAIT_TIMEOUT"
    rig.ui.read.assert_not_called()
    rig.device.screen.assert_not_called()
    rig.ocr.recognize.assert_not_called()
    rig.ui.wait_native.return_value = True
    assert rig.phone.wait_until_gone(selector={"resource_id": "demo:id/absent"})["gone"]


def test_native_wait_rpc_receives_budget_and_falls_back_for_scoped_queries(rig):
    ui = UIAutomator(rig.device)
    client = ui._client = Mock()
    client.jsonrpc.waitForExists.return_value = True
    assert ui.wait_native(Selector(resource_id="a"), .35)
    assert client.jsonrpc.waitForExists.call_args.args[1] == 350
    assert ui.wait_native(Selector(text="Shared", within={"class_name": "Row"}), 1) is None
    client.jsonrpc.waitForExists.assert_called_once()


def test_tap_waits_for_new_native_id_before_reading_full_after_page(rig):
    button = native("Go", resource_id="button", enabled=True)
    rig.state.page = page(button)
    def await_target(query, seconds):
        assert query.resource_id == "editor" and seconds > 0
        assert rig.ui.read.call_count == 2
        rig.device.tap.assert_called_once()
        rig.state.page = page(native("Ready", resource_id="editor"))
        return True
    rig.ui.wait_native.side_effect = await_target
    assert rig.phone.tap(selector={"resource_id":"button"}, expect={"element":{"resource_id":"editor"}})["success"]
    assert rig.ui.read.call_count == 3


def test_scope_returns_only_the_button_in_the_named_card(rig):
    def card(label, y):
        return (f'<node resource-id="card" bounds="[0,{y}][90,{y+80}]">'
                f'<node text="{label}" bounds="[0,{y}][30,{y+20}]"/>'
                f'<node text="More" bounds="[40,{y}][80,{y+40}]"/></node>')
    xml = '<hierarchy>' + card("A", 0) + card("B", 90) + '</hierarchy>'
    rig.state.page = Page(page().display, parse_hierarchy(xml, (100, 200)), xml)
    result = rig.phone.find_element(text="More", within={"resource_id": "card", "contains_text": "B"})
    assert result.element.bounds == (40, 90, 80, 130)
    assert "ancestors" not in result.as_dict()


def test_identical_region_reuses_ocr_when_other_pixels_change(rig):
    def frame(color):
        im = Image.new("RGB", (100, 200), color)
        im.paste("white", (0, 0, 20, 20))
        out = io.BytesIO()
        im.save(out, format="PNG")
        return Screen.from_png(out.getvalue())
    for color in ("red", "blue"):
        rig.sense.recognize(frame(color), (0, 0, 20, 20))
    rig.ocr.recognize.assert_called_once()


def test_gone_postcondition_is_joint_with_other_expectations(rig):
    modal = native("dialog", resource_id="modal")
    old, final = page(modal), page(native("Ready"), package="elsewhere")
    rig.ui.read.side_effect = [old, old, final] + [final]*100
    rig.ui.wait_native.return_value = True
    result = rig.phone.tap(4, 5, expect={"package": "demo", "gone": {"resource_id": "modal"}}, timeout=.1)
    assert not result["success"] and result["error"]["code"] == "POSTCONDITION_TIMEOUT"
    rig.device.tap.assert_called_once()


def test_native_scroll_stops_on_target_without_an_extra_swipe(rig):
    container = native(bounds=(0, 0, 95, 170), resource_id="list", scrollable=True, enabled=True)
    target = native("Later", bounds=(0, 50, 70, 100))
    rig.state.page = page(container)
    def rpc(method, args):
        if method == "count":
            return 1
        assert method == "scrollForward"
        rig.state.page = page(container, target)
        return False  # target appeared in the final viewport
    rig.device.rpc_once.side_effect = rpc
    result = rig.phone.scroll_to({"text": "Later"}, container={"resource_id": "list"}, max_swipes=1)
    assert result["success"] and result["postcondition"]["swipes"] == 1
    assert result["target"]["text"] == "Later"
    again = rig.phone.scroll_to({"text": "Later"}, max_swipes=0)
    assert again["success"] and again["executed"] is False and not again["steps"]
    rig.device.swipe.assert_not_called()


def test_scroll_limit_and_uncertain_native_scroll_do_not_replay(rig):
    rig.state.page = page(native(resource_id="list", enabled=True, scrollable=True), native("Other"))
    limit = rig.phone.scroll_to({"text":"missing"}, max_swipes=0)
    assert limit["error"]["code"] == "SCROLL_LIMIT" and limit["executed"] is False
    rig.device.rpc_once.side_effect = [1, PhoneError("UI_RPC_ERROR", "lost")]
    lost = rig.phone.scroll_to({"text":"missing"})
    assert lost["status"] == "unverified" and lost["executed"] is None
    assert rig.device.rpc_once.call_count == 2
    rig.device.swipe.assert_not_called()


def test_preview_frame_coordinates_work_across_requests_and_expire(rig):
    out = io.BytesIO()
    Image.new("RGB", (50, 100), "red").save(out, "JPEG")
    rig.ui.preview.return_value = base64.b64encode(out.getvalue()).decode()
    session = Session()
    session.current = rig.phone
    def request(name, **params):
        return session.handle(json.dumps({"action": name, "params": params}))
    frame = request("get_screen")["result"]
    assert frame["size"] == (50, 100) and frame["screen_size"] == (100, 200)
    assert Path(frame["path"]).suffix == ".jpg"
    original = request("get_screen", preview=False)["result"]
    assert original["format"] == "png" and original["size"] == (100, 200)
    assert request("get_screen", preview=False, scale=0.5)["error"]["code"] == "INVALID_ARGUMENT"
    result = request("tap", x=12, y=20, frame=frame["frame"], expect={"package":"demo"})
    assert result["ok"]
    rig.device.tap.assert_called_once_with(24, 40)
    out = io.BytesIO()
    Image.new("RGB", (50, 100), "blue").save(out, "JPEG")
    rig.ui.preview.return_value = base64.b64encode(out.getvalue()).decode()
    assert request("tap", x=12, y=20, frame=frame["frame"])["error"]["code"] == "PAGE_CHANGED"
    rig.device.tap.assert_called_once()


def test_append_requires_field_evidence_even_with_package_expect(rig):
    rig.state.page = page(native("old", class_name="EditText", editable=True, focused=True))
    result = rig.phone.input_text("X", expect={"package":"demo"}, timeout=.1)
    assert result["success"] is not True and result["text_verification"]["matched"] is False


def test_editor_action_json_entrypoint_and_same_editor(rig):
    editor = native("abc", class_name="EditText", editable=True, enabled=True, focused=True)
    rig.state.page = page(editor)
    rig.device.editor_action.side_effect = lambda *_: setattr(rig.state, "page", page(native("Searched")))
    session = Session()
    session.current = rig.phone
    result = session.handle(json.dumps({"action":"editor_action", "params":{
        "action":"search", "expect":{"element":{"text":"Searched"}}}}))
    assert result["ok"] and result["result"]["steps"][0]["editor_action"] == "search"
    rig.device.editor_action.assert_called_once_with("search", editor, page().display)


def test_editor_ime_restoration_after_one_lost_broadcast():
    device = Device(Mock(), "selected")
    display = page().display
    device.display = Mock(return_value=display)
    device._editor_selector = Mock()
    def shell(*args, operation):
        if operation == "editor_action":
            assert args[-3:] == ("--ei", "code", "3")
            raise PhoneError("ADB_TIMEOUT", "lost")
        return {"read_ime": "old/.Keyboard", "list_imes": IME,
                "ime_ready": f"mCurId={IME} mBoundToMethod=true"}.get(operation, "")
    device.shell = Mock(side_effect=shell)
    with pytest.raises(PhoneError, match="lost"):
        device.editor_action("search", native(editable=True, focused=True), display)
    operations = [c.kwargs["operation"] for c in device.shell.call_args_list]
    assert operations.count("editor_action") == 1 and operations[-2:] == ["restore_ime", "disable_temporary_ime"]


def test_links_are_resolved_for_user_and_dispatched_once(rig):
    dev = Device(Mock(), "selected")
    dev.shell = Mock(side_effect=["10", "demo/.Details"])
    command, component = dev.link_intent("demo://details?q=a&b=c", None, "demo")
    assert command == ["am","start","--user","10","-a","android.intent.action.VIEW","-d",
                       "demo://details?q=a&b=c","-p","demo","-n","demo/.Details"]
    rig.device.link_intent.return_value = command, component
    rig.device.shell.side_effect = lambda *_args, **_kw: setattr(rig.state, "page", page(activity="demo.Details"))
    assert rig.phone.open_link("demo://details?q=a&b=c", package="demo")["success"]
    rig.device.shell.assert_called_once()
    for params in ({"uri":"bad uri"}, {"uri":"http://x\n"}, {"uri":"app:x","settings_action":"android.settings.SETTINGS"}):
        with pytest.raises(PhoneError):
            validate_request({"action":"open_link","params":params})


def test_force_stop_and_stopped_state_use_the_same_android_user():
    dev = Device(Mock(), "selected")
    dev.shell = Mock(side_effect=["package:demo", "", "  User 0: stopped=false\n  User 10: stopped=true"])
    dev.stop("demo", "10")
    assert dev.shell.call_args_list[0].args == ("pm", "list", "packages", "--user", "10", "demo")
    assert dev.shell.call_args_list[1].args == ("am", "force-stop", "--user", "10", "demo")
    assert dev.is_stopped("demo", "10")


def test_close_recovers_once_from_a_new_background_process(rig):
    rig.device.current_user.return_value = "10"
    rig.device.main_pids.side_effect = [{123}, {456}]
    rig.device.is_stopped.side_effect = [False, True]
    rig.device.stop.side_effect = lambda *_: setattr(rig.state, "page", page(package="launcher"))
    result = rig.phone.close_app("demo")
    assert result["success"] and result["steps"][1]["reason"] == "new_background_process"
    assert [call.args for call in rig.device.stop.call_args_list] == [("demo", "10"), ("demo", "10")]


def test_shell_socket_reuses_transport_and_keeps_exit_status(monkeypatch):
    monkeypatch.delenv("PHONE_AUTOMATION_SHELL_TRANSPORT", raising=False)
    monkeypatch.delenv("ADB_SERVER_SOCKET", raising=False)
    dev = Device(Mock(timeout=5), "selected")
    dev.transport = Mock()
    dev.transport.shell2.side_effect = [Mock(returncode=0, stdout="ok\n", stderr="warning", output="ok\nwarning"),
                                       Mock(returncode=1, stderr="permission denied", output="")]
    assert dev.shell("echo","two words") == "ok"
    dev.transport.shell2.assert_called_once_with("echo 'two words'", v2=True, timeout=5)
    with pytest.raises(PhoneError) as err:
        dev.shell("false")
    assert err.value.code == "DEVICE_PERMISSION"
    dev.adb.run.assert_not_called()


def test_dex_is_deployed_once_and_results_stay_per_user(rig):
    calls = []
    users = iter(("0", "10"))
    def shell(*args, operation):
        calls.append(operation)
        if operation == "current_user":
            return next(users)
        return "[]" if operation == "query_apps" else ""
    rig.device.shell.side_effect = shell
    with rig.phone as phone:
        assert phone.query_apps()["user_id"] == 0
        assert phone.query_apps()["user_id"] == 10
        assert "remove_package_query" not in calls
    rig.device.run.assert_called_once()
    assert calls.count("query_apps") == 2 and calls.count("protect_package_query") == 1
    assert calls[-1] == "remove_package_query"


def test_run_artifacts_use_task_or_external_manual_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("PHONE_AUTOMATION_ARTIFACTS", raising=False)
    skill = tmp_path / "phone-automation"
    skill.mkdir()
    (skill / "SKILL.md").touch()
    monkeypatch.chdir(skill)
    assert not default_artifacts().is_relative_to(skill)
    task = tmp_path / "my-task"
    task.mkdir()
    monkeypatch.chdir(task)
    assert default_artifacts() == task/"artifacts"
