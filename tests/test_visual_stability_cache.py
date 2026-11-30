import io

from PIL import Image
import pytest

from phone_automation.errors import PhoneError
from phone_automation.models import Element, Screen
from conftest import native, page, screen


APP_AREA = (0, 30, 100, 180)
TARGET = Element("ocr", (5, 40, 65, 80), text="ORBIT")


def colored_frame(area, color):
    image = Image.new("RGB", (100, 200), "white")
    image.paste(color, area)
    out = io.BytesIO()
    image.save(out, "PNG")
    return Screen.from_png(out.getvalue())


@pytest.mark.parametrize("changing_inside", [True, False])
def test_unscoped_ocr_on_a_page_with_a_progress_indicator(rig, changing_inside):
    rig.state.page = page(native(bounds=APP_AREA, class_name="View"),
                          native(bounds=(0, 150, 100, 170), class_name="android.widget.ProgressBar", ancestors=(0,)))
    rig.ocr.recognize.return_value = [TARGET]
    area = (5, 110, 55, 120) if changing_inside else (2, 0, 65, 20)
    frames = [colored_frame(area, color) for color in ("red", "blue")]
    rig.device.screen.side_effect = lambda: frames[rig.device.screen.call_count % 2]
    if changing_inside:
        with pytest.raises(PhoneError) as err:
            rig.phone.find_element(text="ORBIT")
        assert err.value.code == "PAGE_LOADING"
        rig.ocr.recognize.assert_not_called()
    else:
        assert rig.phone.find_element(text="ORBIT").element == TARGET
        assert rig.ocr.recognize.call_args.args[1] is None
        assert rig.device.screen.call_count == 2


def test_ocr_cache_refreshes_recency_and_protects_results(rig):
    frame = screen()
    a, b, c = (0, 0, 5, 5), (5, 5, 10, 10), (10, 10, 15, 15)
    rig.ocr.recognize.return_value = [TARGET]
    assert rig.sense.recognize(frame, a).pop() == TARGET
    for region in (b, a, c, a, b):
        assert rig.sense.recognize(frame, region) == [TARGET]
    assert [call.args[1] for call in rig.ocr.recognize.call_args_list] == [a, b, c, b]


def test_lone_progress_node_cannot_hide_motion_on_unexposed_canvas(rig):
    rig.state.page = page(native(bounds=(5, 150, 95, 160), class_name="android.widget.ProgressBar"))
    frames = [colored_frame((5, 60, 85, 70), color) for color in ("red", "blue")]
    rig.device.screen.side_effect = lambda: frames[rig.device.screen.call_count % 2]
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(text="ORBIT")
    assert err.value.code == "PAGE_LOADING"
    rig.ocr.recognize.assert_not_called()


def test_unsuccessful_ocr_is_never_cached_or_used_to_evict(rig):
    frame = screen()
    a, b, c = (0, 0, 5, 5), (5, 5, 10, 10), (10, 10, 15, 15)
    rig.ocr.recognize.side_effect = [[], [TARGET], RuntimeError("temporary"), [TARGET]]
    assert rig.sense.recognize(frame, a) == []
    assert rig.sense.recognize(frame, b) == [TARGET]
    with pytest.raises(PhoneError) as err:
        rig.sense.recognize(frame, c)
    assert err.value.code == "OCR_UNAVAILABLE"
    assert rig.sense.recognize(frame, a) == []
    assert rig.sense.recognize(frame, c) == [TARGET]
    assert rig.ocr.recognize.call_count == 4
