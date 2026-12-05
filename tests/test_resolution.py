import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

import pymupdf
from PIL import Image, ImageDraw

spec = importlib.util.spec_from_file_location(
    "pixelpress", Path(__file__).parents[1] / "src/features/compression/workers/pixelpress.py")
pp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pp)


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.source = pymupdf.open()
        self.output = pymupdf.open()
        self.addCleanup(self.source.close)
        self.addCleanup(self.output.close)
        self.page = self.source.new_page(width=600, height=800)
        self.settings = {"preset": "auto", "flattenDpi": 96, "jpegQuality": 85}
        pp._PP_JOBS["resolution"] = {
            "source": self.source, "output": self.output, "settings": self.settings,
        }
        self.addCleanup(pp._PP_JOBS.pop, "resolution")

    def test_native_small_label_controls_flattening_and_ocr(self):
        self.page.insert_text((30, 40), "A substantial line of large body text for this test", fontsize=20)
        self.page.insert_text((30, 60), "ID 7", fontsize=7)
        for preset in ("auto", "figma", "custom"):
            with self.subTest(preset=preset):
                self.settings["preset"] = preset
                self.assertEqual(json.loads(pp.pp_begin_flatten_page("resolution", 0))["tiles"], 1)
                zoom = pp._PP_JOBS["resolution"]["flatten"]["zoom"]
                self.assertEqual(zoom * 72, 96 if preset == "custom" else 144)
        self.assertEqual(json.loads(pp.pp_begin_ocr("resolution", 0, 200)),
                         {"tiles": 1, "dpi": 276})

    def test_fourfold_page_scaling_preserves_raster_dimensions(self):
        for y in (70, 110):
            self.page.insert_text((30, y), "A full line of native text on this page", fontsize=12)
        scaled = self.source.new_page(width=2400, height=3200)
        for y in (280, 440):
            scaled.insert_text((120, y), "A full line of native text on this page", fontsize=48)
        original = self.source[0]
        for baseline, ocr in ((96, False), (200, True)):
            with self.subTest(ocr=ocr):
                original_dpi = pp._pp_adaptive_dpi(original, baseline, ocr=ocr)
                scaled_dpi = pp._pp_adaptive_dpi(scaled, baseline, ocr=ocr)
                self.assertEqual(original_dpi, 180 if ocr else 96)
                self.assertEqual(scaled_dpi * 4, original_dpi)
                original_pix = original.get_pixmap(matrix=pymupdf.Matrix(original_dpi / 72, original_dpi / 72))
                scaled_pix = scaled.get_pixmap(matrix=pymupdf.Matrix(scaled_dpi / 72, scaled_dpi / 72))
                self.assertEqual((scaled_pix.width, scaled_pix.height),
                                 (original_pix.width, original_pix.height))
                self.assertEqual(scaled_pix.samples, original_pix.samples)

    def test_fine_outlines_and_scan_with_invisible_text(self):
        for y in (30, 42, 54, 66):
            for x in range(30, 90, 8):
                self.page.draw_rect((x, y, x + 4, y + 4), color=None, fill=(0, 0, 0))
        self.assertEqual(pp._pp_adaptive_dpi(self.page, 96), 120)

        with Image.new("L", (600, 800), 255) as image:
            draw = ImageDraw.Draw(image)
            for y in (30, 42, 54, 66):
                for x in range(30, 90, 8):
                    draw.rectangle((x, y, x + 3, y + 3), fill=0)
            stream = io.BytesIO()
            image.save(stream, format="PNG")
        scan = self.source.new_page(width=600, height=800)
        scan.insert_image(scan.rect, stream=stream.getvalue())
        scan.insert_text((30, 40), "Invisible text", fontsize=30, render_mode=3)
        self.assertEqual(pp._pp_adaptive_dpi(scan, 200, ocr=True), 250)

    def test_low_density_scan_on_large_canvas(self):
        with Image.new("L", (800, 1000), 240) as image:
            stream = io.BytesIO()
            image.save(stream, format="PNG")
        scan = self.source.new_page(width=3200, height=4000)
        scan.insert_image(scan.rect, stream=stream.getvalue())
        plan = json.loads(pp.pp_plan_flatten_page("resolution", 1))
        self.assertEqual((plan["width"], plan["height"], plan["tiles"]), (800, 1000, 1))
        ocr = json.loads(pp.pp_begin_ocr("resolution", 1, 200))
        self.assertEqual(ocr, {"dpi": 36, "tiles": 1})
        scan.insert_text((20, 50), "Fine label", fontsize=8)
        self.assertGreater(pp._pp_adaptive_dpi(scan, 96), 96)

    def test_blank_oversized_and_failed_probe_keep_baseline(self):
        self.assertEqual(pp._pp_adaptive_dpi(self.page, 96), 96)
        oversized = self.source.new_page(width=14_000, height=14_000)
        self.assertEqual(pp._pp_adaptive_dpi(oversized, 200, ocr=True), 200)
        page = Mock(rect=pymupdf.Rect(0, 0, 600, 800), derotation_matrix=pymupdf.Matrix(1, 1))
        page.get_texttrace.return_value = []
        page.get_pixmap.side_effect = RuntimeError("render failed")
        self.assertEqual(pp._pp_adaptive_dpi(page, 96), 96)
        page.get_pixmap.assert_called_once()
