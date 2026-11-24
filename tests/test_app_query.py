from base64 import b64decode
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from phone_automation.cli import Session
from phone_automation.contract import schema
from phone_automation.errors import PhoneError


SETTINGS = {"name": "设置", "package": "com.android.settings", "launchable": True, "launcher_names": ["设置"]}


@pytest.mark.parametrize(("params", "mode", "value"), [
    ({}, "launchable", None),
    ({"name": " 设置 '🧪 "}, "name", "设置 '🧪"),
    ({"package": SETTINGS["package"]}, "package", SETTINGS["package"]),
])
def test_query_apps_uses_the_bundled_dex_and_selected_user(rig, params, mode, value):
    rig.device.shell.side_effect = ["10", "", json.dumps([SETTINGS]), ""]
    assert rig.phone.query_apps(**params) == {"mode": mode, "user_id": 10, "count": 1, "apps": [SETTINGS]}
    command, _ = rig.device.run.call_args.args
    push, source, remote = command
    assert push == "push"
    assert Path(source).read_bytes().startswith(b"dex\n")
    assert remote.startswith("/data/local/tmp/phone-automation-packages-")
    user, chmod, execute, cleanup = [call.args for call in rig.device.shell.call_args_list]
    assert user == ("am", "get-current-user")
    assert chmod == ("chmod", "0444", remote)
    assert execute[:5] == ("env", f"CLASSPATH={remote}", "app_process", "/system/bin", "dev.phoneautomation.tools.PackageQuery")
    assert execute[5:7] == ("10", mode)
    assert (b64decode(execute[7]).decode("utf-8") if len(execute) == 8 else None) == value
    assert cleanup == ("rm", "-f", remote)
    rig.ui.read.assert_not_called()


@pytest.mark.parametrize(("response", "code"), [
    (PhoneError("ADB_ERROR", "app_process failed"), "APP_QUERY_FAILED"),
    (PhoneError("DEVICE_DISCONNECTED", "Cable removed"), "DEVICE_DISCONNECTED"),
    ("unexpected output", "APP_QUERY_INVALID_RESPONSE"),
])
def test_app_query_errors_still_clean_up_the_remote_dex(rig, response, code):
    rig.device.shell.side_effect = ["0", "", response, ""]
    with pytest.raises(PhoneError) as err:
        rig.phone.query_apps(package=SETTINGS["package"])
    assert err.value.code == code
    assert rig.device.shell.call_args.args == ("rm", "-f", rig.device.run.call_args.args[0][-1])


def test_query_apps_contract_and_no_match_in_session(rig):
    validator = Draft202012Validator(schema())
    session = Session()
    session.current = rig.phone
    request = {"action": "query_apps", "params": {"name": "设置", "package": SETTINGS["package"]}}
    assert not validator.is_valid(request)
    assert session.handle(json.dumps(request))["error"]["code"] == "INVALID_ARGUMENT"
    rig.device.run.assert_not_called()
    rig.device.shell.side_effect = ["0", "", "[]", ""]
    request["params"].pop("name")
    assert validator.is_valid(request)
    reply = session.handle(json.dumps(request))
    assert reply["ok"] and reply["result"]["count"] == 0 and reply["result"]["apps"] == []
