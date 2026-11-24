from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

from phone_automation.actions import Phone
from phone_automation.models import Display, Element, Page, Screen
from phone_automation.perception import Perception


def page(*elements, package="demo", activity="demo.Main"):
    return Page(Display(package, activity, (100, 200)), list(elements), "<hierarchy/>")


def native(text="", bounds=(5, 10, 75, 40), **kwargs):
    return Element("uiautomator2", bounds, text=text, package="demo", **kwargs)


def screen(color="white"):
    png = io.BytesIO()
    Image.new("RGB", (100, 200), color).save(png, "PNG")
    return Screen.from_png(png.getvalue())


@pytest.fixture
def rig(tmp_path):
    device, ui, ocr = Mock(), Mock(), Mock()
    ui.candidates.return_value = None
    ui.wait_native.return_value = None
    ui.last_page = None
    device.serial = str(tmp_path)
    state = SimpleNamespace(page=page())
    ui.read.side_effect = lambda: state.page
    device.display.side_effect = lambda: state.page.display
    device.screen.side_effect = lambda: screen()
    ocr.recognize.return_value = []
    sense = Perception(device, ui, ocr, tmp_path, poll=0.003, settle_timeout=0.06)
    return SimpleNamespace(device=device, ui=ui, ocr=ocr, state=state, sense=sense,
                           phone=Phone(sense), artifacts=tmp_path)
