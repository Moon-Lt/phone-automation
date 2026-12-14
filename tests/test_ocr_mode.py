import io
import sys
from types import SimpleNamespace

from conftest import screen

from phone_automation.cli import Session, main
from phone_automation.ocr import RapidOcr


def test_fast_regions_reuses_model_and_restores_full_screen_resolution(monkeypatch):
    calls = []
    models = []

    class Model:
        def __init__(self, **options):
            self.text_det = SimpleNamespace(limit_side_len=736)
            models.append(self)

        def __call__(self, image):
            calls.append((self.text_det.limit_side_len, image.size))
            return [], []

    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", SimpleNamespace(RapidOCR=Model))
    frame = screen()
    box = (5, 10, 25, 40)
    fast = RapidOcr(fast_regions=True)
    for region in (box, None, box):
        fast.recognize(frame, region)
    assert len(models) == 1
    RapidOcr().recognize(frame, box)
    assert calls == [(384, (20, 30)), (736, frame.size), (384, (20, 30)), (736, (20, 30))]


def test_cli_fast_mode_reaches_connected_phone(monkeypatch):
    seen = []

    def connect(*args, **options):
        seen.append(options.get("ocr"))
        return SimpleNamespace(serial="fixture", close=lambda: None)

    monkeypatch.setattr("phone_automation.cli.connect_device", connect)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"action":"connect_device"}'))
    assert main(["--fast-region-ocr"]) == 0
    assert seen[0].fast_regions
    assert Session().handle('{"action":"connect_device"}')["ok"]
    assert seen[1] is None
