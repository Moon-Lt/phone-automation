import io
from itertools import chain, cycle
from unittest.mock import Mock

from PIL import Image
import pytest

from phone_automation.errors import PhoneError
from phone_automation.models import Element, Page, Screen, Selector
from phone_automation.uiautomator import parse_hierarchy
from phone_automation.vision import VisionTarget

from conftest import page, screen


def layout(*panels):
    cards = "".join(
        f'<node resource-id="card" package="demo" bounds="[0,{y}][90,{y+75}]">'
        f'<node class="android.widget.TextView" text="{title}" bounds="[0,{y}][20,{y+12}]"/>'
        f'<node resource-id="board" class="android.view.View" bounds="[0,{y+12}][80,{y+70}]"/>'
        '</node>' for title, y in panels
    )
    xml = (
        '<hierarchy><node resource-id="list" class="android.widget.ScrollView" package="demo" '
        'scrollable="true" enabled="true" bounds="[5,30][85,140]">' + cards + '</node></hierarchy>'
    )
    return Page(page().display, parse_hierarchy(xml, (100, 200)), xml)


def word(bounds):
    return Element("ocr", bounds, text="ORBIT", confidence=.98)


@pytest.mark.parametrize("label", ["text", "hint"])
def test_visual_text_uses_named_card_and_rechecks_container_at_dispatch(rig, label):
    query = Selector(**{label: "ORBIT"}, within={"resource_id": "card", "contains_text": "A"})
    rig.state.page = layout(("A", 10), ("B", 100))
    wanted = word((12, 35, 55, 50))
    rig.ocr.recognize.return_value = [wanted, word((12, 123, 55, 138))]
    hit = rig.sense.find(query)
    assert hit.element == wanted and hit.route == ["uiautomator2", "ocr_region"]
    assert rig.ocr.recognize.call_args.args[1] == (0, 10, 90, 85)
    assert rig.sense.guard(hit, query).element == wanted
    # Pixels are identical; the requested card no longer owns the region.
    rig.state.page = layout(("B", 10))
    with pytest.raises(PhoneError) as err:
        rig.sense.guard(hit, query)
    assert err.value.code == "PAGE_CHANGED"


def test_two_visual_candidates_and_two_indistinguishable_cards_require_disambiguation(rig):
    rig.state.page = layout(("A", 10))
    rig.ocr.recognize.return_value = [word((12, 35, 40, 48)), word((42, 35, 70, 48))]
    with pytest.raises(PhoneError) as both:
        rig.phone.find_element(text="ORBIT", within={"resource_id": "card"})
    assert both.value.code == "AMBIGUOUS_TARGET" and both.value.details["total"] == 2
    rig.state.page = layout(("A", 10), ("B", 100))
    with pytest.raises(PhoneError) as cards:
        rig.phone.find_element(text="ORBIT", within={"resource_id": "card"})
    assert cards.value.code == "AMBIGUOUS_TARGET" and cards.value.details["total"] == 2
    assert rig.ocr.recognize.call_count == 1


def test_scoped_visual_preserves_explicit_identity_and_limits_vision_provider(rig):
    rig.state.page = layout(("A", 10))
    target = word((12, 35, 55, 50))
    rig.ocr.recognize.return_value = [target]
    with pytest.raises(PhoneError) as absent:
        rig.phone.find_element(text="ORBIT", resource_id="absent", within={"resource_id": "card"})
    assert absent.value.code == "ELEMENT_NOT_FOUND"
    rig.ocr.recognize.assert_not_called()
    hit = rig.phone.find_element(text="ORBIT", resource_id="board", within={"resource_id": "card"})
    assert hit.element.resource_id == "board" and hit.element.native_bounds == (0, 22, 80, 80)
    rig.sense.vision = Mock()
    rig.sense.vision.locate.return_value = VisionTarget("icon", (12, 95, 55, 107), .97)
    with pytest.raises(PhoneError) as outside:
        rig.phone.find_element(hint="icon", within={"resource_id": "card"})
    assert outside.value.code == "VISION_REQUIRED"


def test_scroll_intersects_native_scope_and_scroll_viewport(rig):
    rig.state.page = layout(("A", 10), ("B", 100))
    # Both the enclosing scroll viewport and the narrower card constrain OCR.
    target = word((12, 37, 49, 52))
    rig.ocr.recognize.return_value = [word((12, 17, 49, 27)), target, word((12, 123, 49, 139))]
    r = rig.phone.scroll_to({"text": "ORBIT", "within": {"resource_id": "card", "contains_text": "A"}},
                            container={"resource_id": "list"}, max_swipes=0)
    assert r["success"] and r["target"]["bounds"] == target.bounds
    assert rig.ocr.recognize.call_args.args[1] == (5, 30, 85, 85)
    assert r["postcondition"]["swipes"] == 0 and not r["steps"]


def test_scroll_plain_native_rows_without_missing_visual_labels_skip_ocr(rig):
    xml = ('<hierarchy><node resource-id="list" package="demo" class="android.widget.ScrollView" '
           'enabled="true" scrollable="true" bounds="[0,0][95,180]">'
           '<node class="android.widget.TextView" text="Visible row" bounds="[5,20][80,40]"/>'
           '</node></hierarchy>')
    rig.state.page = Page(page().display, parse_hierarchy(xml, (100, 200)), xml)
    rig.device.rpc_once.side_effect = [1, False]
    r = rig.phone.scroll_to({"text": "Absent"}, container={"resource_id": "list"}, max_swipes=3)
    assert r["error"]["code"] == "SCROLL_END" and len(r["steps"]) == 1
    rig.ocr.recognize.assert_not_called()


@pytest.mark.parametrize(("anchored", "duplicate", "ocr_calls"), [(True, False, 1), (False, False, 2), (False, True, 2)])
def test_unrelated_animation_in_visual_scope_rechecks_only_unanchored_text(rig, anchored, duplicate, ocr_calls):
    rig.state.page = layout(("A", 10))
    selector = Selector(text="ORBIT", resource_id="board" if anchored else "", within={"resource_id": "card"})
    target = word((12, 35, 49, 52))
    rig.ocr.recognize.return_value = [target]
    hit = rig.sense.find(selector)
    fresh = Image.new("RGB", (100, 200), "white")
    fresh.putpixel((83, 77), (0, 0, 0))
    out = io.BytesIO()
    fresh.save(out, "PNG")
    rig.device.screen.side_effect = lambda: Screen.from_png(out.getvalue())
    if duplicate:
        rig.ocr.recognize.return_value = [target, word((12, 55, 49, 69))]
        with pytest.raises(PhoneError) as err:
            rig.sense.guard(hit, selector)
        assert err.value.code == "AMBIGUOUS_TARGET"
    else:
        assert rig.sense.guard(hit, selector).element == hit.element
    assert rig.ocr.recognize.call_count == ocr_calls


def test_scroll_requires_visual_target_and_postcondition_in_same_observation(rig):
    a, b = layout(("A", 10)), layout(("B", 10))
    rig.ui.read.side_effect = chain((a, a), cycle((b, a)))
    rig.ocr.recognize.return_value = [word((12, 37, 49, 52))]
    r = rig.phone.scroll_to({"text": "ORBIT", "within": {"resource_id": "card", "contains_text": "A"}},
                            container={"resource_id": "list"}, max_swipes=0, timeout=.12,
                            expect={"gone": {"text": "A"}})
    assert not r["success"] and r["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert not r["steps"]


def test_visual_scroll_and_visual_postcondition_require_the_same_pixels(rig):
    rig.state.page = layout(("A", 10))
    rig.device.screen.side_effect = cycle((screen("white"), screen("black")))
    start = word((12, 37, 49, 52))
    later = Element("ocr", (15, 110, 48, 125), text="GREEN", confidence=.97)
    def recognize(frame, _region):
        return [start] if frame.image().getpixel((0, 0)) == (255, 255, 255) else [later]
    rig.ocr.recognize.side_effect = recognize
    r = rig.phone.scroll_to({"text": "ORBIT"}, container={"resource_id": "list"},
                            max_swipes=0, timeout=.15, expect={"element": {"text": "GREEN"}})
    assert not r["success"] and r["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert not r["steps"]


@pytest.mark.parametrize("disappears", ["while_settling", "during_ocr"])
def test_visual_scroll_never_swipes_after_container_disappears(rig, disappears):
    initial = layout(("A", 10))
    rig.state.page = initial
    if disappears == "while_settling":
        rig.ui.read.side_effect = chain((initial,), cycle((page(),)))
    else:
        def lose_container(*_):
            rig.state.page = page()
            return []
        rig.ocr.recognize.side_effect = lose_container
    r = rig.phone.scroll_to({"text": "ORBIT"}, container={"resource_id": "list"}, max_swipes=2)
    assert r["error"]["code"] == "PAGE_CHANGED" and r["executed"] is False and not r["steps"]
    rig.device.rpc_once.assert_not_called()
    rig.device.swipe.assert_not_called()
