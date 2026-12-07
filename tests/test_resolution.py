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

    def test_same_detail_on_a4_and_wide_canvas(self):
        with Image.new("RGB", (120, 80), "gray") as photo:
            data = io.BytesIO()
            photo.save(data, format="PNG")
        for width, height in ((595, 842), (842, 595), (4000, 800)):
            page = self.source.new_page(width=width, height=height)
            page.insert_text((20, 50), "The same body text and image on three different paper sizes.", fontsize=16)
            page.insert_image((20, 100, 140, 180), stream=data.getvalue())
            self.assertEqual(pp._pp_adaptive_dpi(page, 96), 72)
            page.insert_text((20, 300), "Small label", fontsize=7)
            self.assertGreater(pp._pp_adaptive_dpi(page, 96), 96)

    def test_vector_background_and_fine_lines(self):
        self.page.draw_rect(self.page.rect, color=None, fill=(0.9, 0.9, 0.9))
        self.page.insert_text((20, 180), "Enough native text to estimate a comfortable reading size.", fontsize=18)
        self.assertEqual(pp._pp_adaptive_dpi(self.page, 96), 64)
        for x in range(100, 180, 2):
            self.page.draw_line((x, 250), (x, 310), color=(0, 0, 0), width=0.7)
        self.assertEqual(pp._pp_adaptive_dpi(self.page, 96), 96)

    def test_multi_image_scan_uses_finest_placement(self):
        with Image.new("L", (100, 100), 240) as image:
            data = io.BytesIO()
            image.save(data, format="PNG")
        self.page.insert_image((0, 0, 200, 200), stream=data.getvalue())
        self.page.insert_image((200, 0, 300, 100), stream=data.getvalue())
        self.assertEqual(pp._pp_adaptive_dpi(self.page, 96), 72)

    def test_solid_vector_cards_survive_while_hairline_vetoes(self):
        cards = self.source.new_page(width=2400, height=1350)
        cards.draw_rect(cards.rect, color=None, fill=(0.95, 0.96, 0.98))
        cards.draw_rect((100, 100, 1100, 1200), color=(0.1, 0.2, 0.4), fill=(1, 1, 1), width=4)
        cards.draw_rect((1200, 100, 2300, 1200), color=None, fill=(0.05, 0.05, 0.05))
        cards.insert_text((150, 300), "Large heading text on a clean presentation slide", fontsize=48)
        self.assertEqual(pp._pp_adaptive_dpi(cards, 96), 24)
        plan = json.loads(pp.pp_plan_flatten_page("resolution", 1))
        self.assertEqual((plan["dpi"], plan["tiles"]), (24.0, 1))

        hairline = self.source.new_page(width=600, height=800)
        hairline.insert_text((30, 60), "Enough body text to allow scaling down when graphics survive.", fontsize=24)
        hairline.draw_rect((50, 50, 60, 60), color=None, fill=(0, 0, 0))
        hairline.draw_line((50, 200), (550, 200), color=(0, 0, 0), width=0.5)
        hairline.draw_rect((100, 300, 500, 700), color=None, fill=(0.9, 0.9, 0.9))
        self.assertEqual(pp._pp_adaptive_dpi(hairline, 96), 96)

    def test_blank_oversized_and_failed_probe_keep_baseline(self):
        self.assertEqual(pp._pp_adaptive_dpi(self.page, 96), 96)
        oversized = self.source.new_page(width=14_000, height=14_000)
        self.assertEqual(pp._pp_adaptive_dpi(oversized, 200, ocr=True), 200)
        page = Mock(rect=pymupdf.Rect(0, 0, 600, 800), derotation_matrix=pymupdf.Matrix(1, 1))
        page.get_bboxlog.return_value = []
        page.get_texttrace.return_value = []
        page.get_pixmap.side_effect = RuntimeError("render failed")
        self.assertEqual(pp._pp_adaptive_dpi(page, 96), 96)
        page.get_pixmap.assert_called_once()



class ResolutionHelperParityTests(unittest.TestCase):
    def test_has_short_strokes_parity(self):
        # Blank white pixmap -> no strokes.
        blank = pymupdf.Pixmap(pymupdf.csGRAY, (0, 0, 48, 48), False)
        blank.clear_with(255)
        self.assertFalse(pp._pp_has_short_strokes(blank))

        # Wide stripes (10px tall dark bands -> run length > 7) -> False.
        wide = bytearray([255] * (48 * 48))
        for start in (2, 16, 30):
            for y in range(start, start + 10):
                wide[y * 48 : (y + 1) * 48] = b"\x00" * 48
        pix_wide = pymupdf.Pixmap(pymupdf.csGRAY, 48, 48, bytes(wide), False)
        self.assertFalse(pp._pp_has_short_strokes(pix_wide))

        # 2 closed short runs + 1 open dark run touching bottom edge -> stripped -> False.
        bottom_open = bytearray([255] * (48 * 48))
        for start in (4, 14, 44):
            for y in range(start, start + 4):
                bottom_open[y * 48 : (y + 1) * 48] = b"\x00" * 48
        pix_bottom = pymupdf.Pixmap(pymupdf.csGRAY, 48, 48, bytes(bottom_open), False)
        self.assertFalse(pp._pp_has_short_strokes(pix_bottom))

        # 3 closed short runs (4px tall) -> True.
        fine = bytearray([255] * (48 * 48))
        for start in (4, 14, 24):
            for y in range(start, start + 4):
                fine[y * 48 : (y + 1) * 48] = b"\x00" * 48
        pix_fine = pymupdf.Pixmap(pymupdf.csGRAY, 48, 48, bytes(fine), False)
        self.assertTrue(pp._pp_has_short_strokes(pix_fine))

    def test_rank_filter_3x3_pixel_exact_parity(self):
        import random
        from PIL import Image, ImageChops, ImageFilter

        rng = random.Random(7)
        pixels = rng.randbytes(19 * 15)
        img = Image.frombytes("L", (19, 15), pixels)
        try:
            self.assertEqual(
                pp._pp_rank_filter_3x3(img, ImageChops.darker).tobytes(),
                img.filter(ImageFilter.MinFilter(3)).tobytes(),
            )
            self.assertEqual(
                pp._pp_rank_filter_3x3(img, ImageChops.lighter).tobytes(),
                img.filter(ImageFilter.MaxFilter(3)).tobytes(),
            )
        finally:
            img.close()
