import json
import xml.etree.ElementTree as ET
from dataclasses import replace

import pytest
from conftest import native, page

from phone_automation.cli import Session
from phone_automation.errors import PhoneError
from phone_automation.models import Page
from phone_automation.uiautomator import parse_hierarchy


def from_xml(xml, display=None):
    display = display or page().display
    return Page(display, parse_hierarchy(xml, display.size), xml)


def test_complete_hierarchy_masks_only_requested_password_text(rig):
    xml = ('<?xml version="1.0"?><hierarchy rotation="0"><node password="true" text="fixture" content-desc="label">'
           '<node password="false" text="ordinary"/><node password="true" text="••••"/></node></hierarchy>')
    rig.state.page = from_xml(xml)
    session = Session()
    session.current = rig.phone
    def read(**params):
        return session.handle(json.dumps({"action": "get_ui_hierarchy", "params": params}))
    for raw in (read(), read(redact_passwords=False)):
        assert raw["ok"] and raw["result"]["xml"] == xml
    masked = read(redact_passwords=True)["result"]
    root = ET.fromstring(masked["xml"])
    assert root.get("rotation") == "0" and root.find("node").get("content-desc") == "label"
    assert [e.get("text") for e in root.iter("node")] == [e["text"] for e in masked["elements"]] == ["", "ordinary", ""]
    assert read()["result"]["xml"] == xml
    assert read(redact_passwords="true")["error"]["code"] == "INVALID_ARGUMENT"


def test_fingerprint_uses_relative_parents_of_visible_foreground_nodes():
    outer = '<node package="demo" resource-id="a" bounds="[0,0][50,100]">'
    inner = '<node package="demo" resource-id="b" bounds="[0,0][50,90]">'
    child = '<node package="demo" text="Go" bounds="[0,10][30,50]"/>'
    system = '<node package="other" text="clock" bounds="[0,0][100,10]"/>'
    left = outer + inner + '</node>' + child + '</node>'
    right = outer + '</node>' + inner + child + '</node>'
    def observe(body):
        return from_xml('<hierarchy>' + body + '</hierarchy>')
    base, moved = observe(left), observe(right)
    assert [e.public() for e in base.elements] == [e.public() for e in moved.elements]
    assert moved.changed_from(base)
    assert not observe(system + left).changed_from(base)
    assert observe(system + left).fingerprint == base.fingerprint
    assert base.summary()["fingerprint_version"] == 2
    # A focused component may belong to another package (e.g. a permission dialog).
    overlay = replace(base.display, focused_window="other/.Dialog")
    behind, reparented = replace(observe(system + left), display=overlay), replace(observe(system + right), display=overlay)
    assert behind.has_foreground_tree and behind.fingerprint == reparented.fingerprint


@pytest.mark.parametrize("situation", ["empty_after", "empty_before", "foreign_after"])
def test_missing_observations_cannot_establish_changed(rig, situation):
    real = page(native("Ready"))
    partial = page(replace(native("Other", class_name="Panel"), package="other"))
    before, after = {
        "empty_after": (real, page()), "empty_before": (page(), real), "foreign_after": (real, partial),
    }[situation]
    for expectation in ({}, {"changed": True}):
        rig.state.page = before
        rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", after)
        feedback = {"expect": expectation} if expectation else {}
        result = rig.phone.tap(1, 1, timeout=.1, **feedback)
        assert result["status"] in {"failed", "unverified"}
        assert result["error"]["code"] == ("POSTCONDITION_TIMEOUT" if expectation else "NO_CONFIRMATION")


@pytest.mark.parametrize(("package", "activity"), [("demo", "demo.Second"), ("other", "other.Main")])
def test_switching_identified_foreground_activity_is_an_independent_change(rig, package, activity):
    rig.state.page = page()
    destination = page(package=package, activity=activity)
    rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", destination)
    r = rig.phone.tap(2, 2, expect={"package": package, "changed": True}, timeout=.1)
    assert r["success"] and r["after"]["activity"] == activity


def test_gone_still_holds_on_the_final_page_for_compound_expectations(rig):
    target = {"resource_id": "dialog", "within": {"resource_id": "panel"}}
    valid = page(native("Page"))
    rig.state.page = valid
    # The required visual label is observed on a frame for which the foreground tree is unavailable.
    def changes_during_find(selector, *_args, **_kwargs):
        from phone_automation.perception import Match
        return Match(native("Done"), page(), ["uiautomator2", "ocr"])
    rig.sense.find = changes_during_find
    r = rig.phone.tap(2, 2, expect={"gone": target, "element": {"text": "Done"}}, timeout=.1)
    assert not r["success"] and r["error"]["code"] == "POSTCONDITION_TIMEOUT"


def test_scoped_gone_retries_partial_page_and_still_accepts_a_real_removal(rig):
    target = {"resource_id": "dialog", "within": {"resource_id": "panel"}}
    rig.ui.read.side_effect = [page(), page(native("Ready"))]
    assert rig.phone.wait_until_gone(selector=target, timeout=.1)["gone"]
    assert rig.ui.read.call_count == 2
    rig.ui.read.side_effect = lambda: page()
    with pytest.raises(PhoneError) as timeout:
        rig.phone.wait_until_gone(selector=target, timeout=.1)
    assert timeout.value.code == "WAIT_TIMEOUT"
