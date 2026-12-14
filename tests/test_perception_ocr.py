"""The optional fast detector may fall back only on the same observed pixels."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import native, page, screen

from phone_automation.errors import PhoneError
from phone_automation.models import Element, Selector
from phone_automation.ocr import RapidOcr


@pytest.mark.parametrize(("quick", "confidence", "sizes"), [
    ("ORBIT", .95, [384]),
    ("ORBIT", .75, [384, 736]),
    ("OTHER", .95, [384, 736]),
    ("", .99, [384, 736]),
])
def test_region_retry_uses_one_frame_model_and_decode(rig, quick, confidence, sizes):
    calls = []

    class Detector:
        text_det = SimpleNamespace(limit_side_len=736)

        def __call__(self, image):
            size = self.text_det.limit_side_len
            calls.append(size)
            assert image.size == (70, 30)
            label, score = (quick, confidence) if size == 384 else ("ORBIT", .98)
            return [([[1, 2], [10, 2], [10, 9], [1, 9]], label, score)], []

    rig.sense.ocr = RapidOcr(fast_regions=True)
    rig.sense.ocr._model = Detector()
    rig.state.page = page(native(resource_id="board"))
    frame = screen()
    frame.image = Mock(wraps=frame.image)
    rig.device.screen.side_effect = lambda: frame
    query = Selector(text="ORBIT", within={"resource_id": "board"})
    match = rig.sense.find(query)
    assert match.route == ["uiautomator2", "ocr_region"]
    assert match.element.bounds == (6, 12, 15, 19)
    assert match.element.confidence == (.98 if len(sizes) > 1 else confidence)
    assert rig.sense.recognize(frame, (5, 10, 75, 40), label="ORBIT") == [match.element]
    assert calls == sizes
    frame.image.assert_called_once_with()
    rig.device.screen.assert_called_once_with()


def test_fast_cache_can_be_refined_for_a_new_label_without_hiding_ambiguity(rig):
    frame, box = screen(), (0, 0, 75, 40)
    one = Element("ocr", (5, 10, 10, 20), text="A", confidence=.98)
    two = Element("ocr", (15, 10, 20, 20), text="B", confidence=.95)
    rig.ocr.fast_regions = True
    rig.ocr.recognize.return_value = [one]
    rig.ocr.recognize_precise.return_value = [one, two]
    assert rig.sense.recognize(frame, box, label="A") == [one]
    assert rig.sense.recognize(frame, box, label="B") == [one, two]
    assert rig.sense.recognize(frame, box, label="C") == [one, two]
    rig.ocr.recognize.assert_called_once_with(frame, box)
    rig.ocr.recognize_precise.assert_called_once_with(frame, box)


def test_ambiguous_quick_result_never_retries_to_make_a_unique_target(rig):
    rig.state.page = page(native(resource_id="board"))
    rig.ocr.fast_regions = True
    word = Element("ocr", (10, 15, 22, 20), text="A", confidence=.88)
    rig.ocr.recognize.return_value = [word, word]
    rig.ocr.recognize_precise.return_value = [word]
    with pytest.raises(PhoneError) as err:
        rig.sense.find(Selector(text="A", within={"resource_id": "board"}))
    assert err.value.code == "AMBIGUOUS_TARGET"
    rig.ocr.recognize_precise.assert_not_called()


def test_regions_are_copies_and_do_not_mutate_cached_pixels():
    frame = screen()
    crop = frame.crop((0, 0, 8, 8))
    crop.putpixel((2, 2), (1, 2, 3))
    assert frame.crop((0, 0, 8, 8)).getpixel((2, 2)) == (255, 255, 255)


def test_visual_postcondition_rejects_a_window_switch_during_inference(rig):
    def recognize(*_):
        rig.state.page = page(activity="demo.Other")
        return [Element("ocr", (5, 10, 20, 40), text="Done", confidence=.99)]

    rig.ocr.recognize.side_effect = recognize
    with pytest.raises(PhoneError) as err:
        rig.sense.find(Selector(text="Done"))
    assert err.value.code == "PAGE_CHANGED"
