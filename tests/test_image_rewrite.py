"""Shared-image rewriting and transparency regression tests."""
import importlib.util
from pathlib import Path
import unittest
import random
import io
from unittest.mock import patch

import pymupdf
from PIL import Image, ImageDraw, features

spec = importlib.util.spec_from_file_location(
    "pixelpress", Path(__file__).parents[1] / "src/features/compression/workers/pixelpress.py")
pp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pp)


class ImageRewriteTests(unittest.TestCase):
    def make_document(self, alpha=False, sizes=(144, 288)):
        doc = pymupdf.open()
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 600, 600), alpha)
        pix.clear_with(100)
        if alpha:
            pix.set_alpha(bytes([128]) * (600 * 600))
        xref = 0
        for size in sizes:
            page = doc.new_page(width=320, height=320)
            page.draw_rect(page.rect, fill=(0.1, 0.3, 0.8))
            rect = pymupdf.Rect(10, 10, 10 + size, 10 + size)
            if xref:
                page.insert_image(rect, xref=xref)
            else:
                xref = page.insert_image(rect, stream=pix.tobytes("png"))
        return doc, xref

    def test_shared_image_replaced_once_at_lowest_placement_dpi(self):
        doc, xref = self.make_document()
        with doc:
            original = pymupdf.Document.xref_copy
            with patch.object(pymupdf.Document, "xref_copy", autospec=True,
                              side_effect=original) as replace:
                pp._pp_downsample_images(doc, 72, 80)
                self.assertEqual(replace.call_count, 1)
            # Largest placement is 150 DPI: halve once to 75, not twice to 37.5.
            self.assertEqual(pymupdf.Pixmap(doc, xref).width, 300)
            for page in doc:
                self.assertIn(xref, [image[0] for image in page.get_images()])

    def test_soft_mask_survives_shrinking_and_save(self):
        doc, xref = self.make_document(alpha=True)
        with doc:
            before = [page.get_pixmap().samples for page in doc]
            pp._pp_downsample_images(doc, 72, 80)
            with pymupdf.open(stream=doc.tobytes(garbage=4, deflate=True), filetype="pdf") as saved:
                for index, page in enumerate(saved):
                    image = page.get_images()[0]
                    self.assertEqual(image[2:4], (300, 300))
                    self.assertGreater(image[1], 0)
                    mask = pymupdf.Pixmap(saved, image[1])
                    self.assertEqual((mask.width, mask.height), (300, 300))
                    after = page.get_pixmap().samples
                    self.assertEqual(len(before[index]), len(after))
                    self.assertLessEqual(max(abs(a-b) for a, b in zip(before[index], after)), 2)

    def test_explicit_masks_are_untouched(self):
        doc, xref = self.make_document(sizes=(288,))
        with doc:
            doc.xref_set_key(xref, "Mask", "[0 0 0 0 0 0]")
            original = doc.xref_stream_raw(xref)
            pp._pp_downsample_images(doc, 72, 80)
            self.assertEqual(doc.xref_stream_raw(xref), original)

    def test_low_dpi_jpeg_recompresses_without_resizing(self):
        rng = random.Random(7)
        pix = pymupdf.Pixmap(pymupdf.csRGB, 300, 300, rng.randbytes(300 * 300 * 3), False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=320, height=320)
            # Same 108 DPI as the large eligibility screenshot PDF.
            xref = page.insert_image(pymupdf.Rect(0, 0, 200, 200),
                                     stream=pix.tobytes("jpeg", jpg_quality=100))
            original_size = len(doc.xref_stream_raw(xref))
            plan = pp._pp_plan_images(doc, 120)["images"]
            self.assertEqual(len(plan), 1)
            self.assertAlmostEqual(plan[0]["dpi"], 108)
            self.assertTrue(pp._pp_rewrite_image(doc, plan[0], 120, 78))
            self.assertEqual((pymupdf.Pixmap(doc, xref).width,
                              pymupdf.Pixmap(doc, xref).height), (300, 300))
            self.assertLess(len(doc.xref_stream_raw(xref)), original_size * 0.6)

    def make_masked_jpeg(self, width=601, height=599):
        # Vary alpha from transparent through partial to opaque over bright
        # colour: catches dropped masks and accidental premultiplied JPEGs.
        color = pymupdf.Pixmap(pymupdf.csRGB, width, height,
                              bytes([220, 80, 40]) * width * height, False)
        samples = bytes(round(x * 255 / (width - 1)) for x in range(width)) * height
        mask = pymupdf.Pixmap(pymupdf.csGRAY, width, height, samples, False)
        doc = pymupdf.open()
        page = doc.new_page(width=320, height=320)
        page.draw_rect(page.rect, fill=(0.1, 0.3, 0.8))
        xref = page.insert_image(pymupdf.Rect(10, 10, 298, 298),
                                 stream=color.tobytes("jpeg"), mask=mask.tobytes("png"))
        return doc, xref

    def test_shared_jpeg_with_gradient_mask_retains_appearance(self):
        doc, xref = self.make_masked_jpeg()
        with doc:
            for _ in range(65):
                page = doc.new_page(width=320, height=320)
                page.draw_rect(page.rect, fill=(0.1, 0.3, 0.8))
                page.insert_image(pymupdf.Rect(10, 10, 298, 298), xref=xref)
            before = doc[0].get_pixmap().samples
            plan = pp._pp_plan_images(doc, 72)["images"]
            self.assertEqual(len(plan), 1)
            with patch.object(pymupdf.Document, "rewrite_images",
                              side_effect=AssertionError("unsafe native pass")):
                pp._pp_downsample_images(doc, 72, 80)
            with pymupdf.open(stream=doc.tobytes(garbage=4, deflate=True), filetype="pdf") as saved:
                for page in saved:
                    image = page.get_images()[0]
                    self.assertEqual(image[2:4], (301, 300))
                    self.assertEqual(image[8], "FlateDecode")
                    mask = pymupdf.Pixmap(saved, image[1])
                    self.assertEqual((mask.width, mask.height), image[2:4])
                    self.assertLessEqual(min(mask.samples), 1)
                    self.assertGreaterEqual(max(mask.samples), 254)
                after = saved[0].get_pixmap().samples
                self.assertLess(sum(abs(a-b) for a, b in zip(before, after)) / len(before), 1.5)
                self.assertLessEqual(max(abs(a-b) for a, b in zip(before, after)), 8)

    def test_resizing_does_not_mutate_a_mask_shared_by_an_unmodified_image(self):
        doc, xref = self.make_masked_jpeg()
        with doc:
            smask = doc[0].get_images()[0][1]
            original = doc.xref_stream(smask)
            # A distinct image uses the same mask but appears at a lower DPI.
            other = doc.get_new_xref()
            doc.update_object(other, "<<>>")
            doc.xref_copy(xref, other)
            page = doc.new_page(width=720, height=720)
            page.insert_image(page.rect, xref=other)
            plan = pp._pp_plan_images(doc, 72)["images"]
            pp._pp_rewrite_image(doc, next(info for info in plan if info["xref"] == xref), 72, 80)
            self.assertEqual(doc.xref_stream(smask), original)
            self.assertEqual(doc.xref_get_key(other, "SMask")[1], f"{smask} 0 R")
            self.assertEqual(pymupdf.Pixmap(doc, other).width, 601)
            self.assertNotEqual(doc.xref_get_key(xref, "SMask")[1], f"{smask} 0 R")

    def test_matte_and_mismatched_masks_are_preserved(self):
        for matte in (False, True):
            with self.subTest(matte=matte):
                doc, xref = self.make_masked_jpeg()
                with doc:
                    smask = doc[0].get_images()[0][1]
                    if matte:
                        doc.xref_set_key(smask, "Matte", "[1 1 1]")
                    else:
                        doc.xref_set_key(smask, "Width", "1")
                    original = doc.xref_object(xref), doc.xref_stream_raw(xref)
                    pp._pp_downsample_images(doc, 72, 80)
                    self.assertEqual((doc.xref_object(xref), doc.xref_stream_raw(xref)), original)

    def test_larger_jpeg_candidate_keeps_original_bytes(self):
        rng = random.Random(0)
        pix = pymupdf.Pixmap(pymupdf.csRGB, 64, 64, rng.randbytes(64 * 64 * 3), False)
        with pymupdf.open() as doc:
            page = doc.new_page()
            xref = page.insert_image(pymupdf.Rect(0, 0, 16, 16),
                                     stream=pix.tobytes("jpeg", jpg_quality=10))
            original = doc.xref_object(xref), doc.xref_stream_raw(xref)
            plan = pp._pp_plan_images(doc, 300)["images"]
            self.assertEqual(len(plan), 1)
            self.assertFalse(pp._pp_rewrite_image(doc, plan[0], 300, 100))
            self.assertEqual((doc.xref_object(xref), doc.xref_stream_raw(xref)), original)

    def test_identical_colour_with_different_masks_stays_distinct(self):
        doc, xref = self.make_masked_jpeg()
        with doc:
            first_mask = doc[0].get_images()[0][1]
            other = doc.get_new_xref()
            doc.update_object(other, "<<>>")
            doc.xref_copy(xref, other)
            inverse = doc.get_new_xref()
            doc.update_object(inverse, "<<>>")
            doc.xref_copy(first_mask, inverse)
            doc.xref_set_key(inverse, "Decode", "[1 0]")
            doc.xref_set_key(other, "SMask", f"{inverse} 0 R")
            page = doc.new_page(width=320, height=320)
            page.insert_image(pymupdf.Rect(10, 10, 298, 298), xref=other)
            pp._pp_downsample_images(doc, 72, 80)
            masks = [pymupdf.Pixmap(doc, int(doc.xref_get_key(x, "SMask")[1].split()[0]))
                     for x in (xref, other)]
            self.assertLess(masks[0].samples[0], 2)
            self.assertGreater(masks[1].samples[0], 253)
            self.assertEqual(doc[0].get_images()[0][0], xref)
            self.assertEqual(len(doc[0].get_images()), 1)
            self.assertEqual(len(doc[1].get_images()), 1)

    def test_eight_bit_black_white_images_are_not_jpeg_encoded(self):
        for cs in (pymupdf.csGRAY, pymupdf.csRGB):
            with self.subTest(colorspace=cs), pymupdf.open() as doc:
                samples = (bytes([0]) * cs.n + bytes([255]) * cs.n) * (64 * 32)
                pix = pymupdf.Pixmap(cs, 64, 64, samples, False)
                page = doc.new_page()
                xref = page.insert_image(pymupdf.Rect(0, 0, 16, 16), pixmap=pix)
                before = page.get_pixmap().samples
                pp._pp_downsample_images(doc, 72, 20)
                self.assertNotEqual(doc.xref_get_key(xref, "Filter")[1], "/DCTDecode")
                self.assertEqual(doc[0].get_pixmap().samples, before)

    def test_bitonal_image_can_use_compact_one_bit_png(self):
        with pymupdf.open() as doc:
            # A large, sparse line-art image benefits substantially from packed
            # 1-bit rows compared with its original 8-bit Flate representation.
            samples = bytearray(1200 * 900)
            for y in range(900):
                for x in range(1200):
                    if x == y or x == 1199 - y or x % 97 == 0:
                        samples[y * 1200 + x] = 255
            pix = pymupdf.Pixmap(pymupdf.csGRAY, 1200, 900, bytes(samples), False)
            page = doc.new_page(width=600, height=450)
            xref = page.insert_image(page.rect, stream=pix.tobytes("png"))
            original = len(doc.xref_stream_raw(xref))
            plan = pp._pp_plan_images(doc, 72)["images"]
            self.assertEqual(len(plan), 1)
            encoded = pp._pp_bitonal_png(pix)
            self.assertLess(len(encoded), original)
            # The original PDF already packs these pixels to one bit. PNG file
            # size vs raw stream size falsely claimed savings before the fix.
            self.assertFalse(pp._pp_rewrite_image(doc, plan[0], 72, 78))
            self.assertNotEqual(doc.xref_get_key(xref, "Filter")[1], "/DCTDecode")
            self.assertEqual(doc.xref_get_key(xref, "BitsPerComponent")[1], "1")

    def test_continuous_grayscale_stays_grayscale(self):
        with pymupdf.open() as doc:
            pix = pymupdf.Pixmap(pymupdf.csGRAY, 256, 256, bytes(range(256)) * 256, False)
            page = doc.new_page()
            xref = page.insert_image(pymupdf.Rect(0, 0, 64, 64), pixmap=pix)
            pp._pp_downsample_images(doc, 72, 80)
            self.assertEqual(pymupdf.Pixmap(doc, xref).colorspace.n, 1)
            self.assertEqual(pymupdf.Pixmap(doc, xref).width, 128)

    def test_bitonal_packing_reads_samples_once_and_preserves_odd_rows(self):
        width, height = 13, 31
        data = bytes(255 if (x + y) % 3 else 0 for y in range(height) for x in range(width))
        pix = pymupdf.Pixmap(pymupdf.csGRAY, width, height, data, False)
        calls = []
        original = pymupdf.Pixmap.samples.fget
        def samples(value):
            calls.append(value)
            return original(value)
        with patch.object(pymupdf.Pixmap, "samples", property(samples)):
            png = pp._pp_bitonal_png(pix)
        self.assertEqual(len(calls), 1)
        with Image.open(io.BytesIO(png)) as image:
            self.assertEqual(image.mode, "1")
            self.assertEqual(image.convert("L").tobytes(), data)

    def test_bitonal_colour_with_soft_mask_keeps_exact_transparency(self):
        width, height = 257, 255
        rng = random.Random(13)
        values = bytes(rng.choice((0, 255)) for _ in range(width * height))
        color = pymupdf.Pixmap(pymupdf.csRGB, width, height,
                              b"".join(bytes([v]) * 3 for v in values), False)
        alpha = bytes(round(x * 255 / (width - 1)) for x in range(width)) * height
        mask = pymupdf.Pixmap(pymupdf.csGRAY, width, height, alpha, False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=width, height=height)
            page.draw_rect(page.rect, fill=(1, 0, 0))
            xref = page.insert_image(page.rect, stream=color.tobytes("png"),
                                     mask=mask.tobytes("png"))
            before = page.get_pixmap().samples
            pp._pp_downsample_images(doc, 72, 78)
            with pymupdf.open(stream=doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS), filetype="pdf") as saved:
                image = saved[0].get_images()[0]
                self.assertGreater(image[1], 0)
                self.assertEqual(pymupdf.Pixmap(saved, image[1]).samples, alpha)
                self.assertEqual(image[2:4], (width, height))
                self.assertEqual(saved[0].get_pixmap().samples, before)

    @unittest.skipUnless(features.check("libtiff"), "CCITT encoder unavailable")
    def test_scan_can_select_group4_without_changing_pixels(self):
        width, height = 1021, 800
        with Image.new("L", (width, height), 255) as image:
            draw = ImageDraw.Draw(image)
            rng = random.Random(4)
            # Curved line art benefits from Group 4's two-dimensional coding;
            # regular repeated rows often favour Flate instead.
            for _ in range(90):
                x, y = rng.randrange(950), rng.randrange(730)
                draw.ellipse((x, y, x + rng.randrange(15, 65), y + rng.randrange(15, 65)),
                             outline=0, width=2)
            samples = image.tobytes()
        pix = pymupdf.Pixmap(pymupdf.csGRAY, width, height, samples, False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=width, height=height)
            xref = page.insert_image(page.rect, pixmap=pix)
            baseline = doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS)
            pp._pp_downsample_images(doc, 72, 78)
            output = doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS)
            with pymupdf.open(stream=output, filetype="pdf") as saved:
                image = saved[0].get_images()[0]
                self.assertEqual(image[8], "CCITTFaxDecode")
                self.assertEqual(image[4], 1)
                self.assertEqual(pymupdf.Pixmap(saved, image[0]).samples, samples)
                self.assertLess(len(output), len(baseline))

    def test_flat_artwork_uses_lossless_storage(self):
        width, height = 400, 300
        with Image.new("RGB", (width, height), (240, 230, 220)) as image:
            draw = ImageDraw.Draw(image)
            draw.rectangle((10, 20, 190, 290), fill=(0, 120, 220))
            draw.line((0, 0, width - 1, height - 1), fill=(255, 0, 0), width=2)
            samples = image.tobytes()
        pix = pymupdf.Pixmap(pymupdf.csRGB, width, height, samples, False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=width, height=height)
            xref = page.insert_image(page.rect, pixmap=pix)
            pp._pp_downsample_images(doc, 120, 30)
            with pymupdf.open(stream=doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS), filetype="pdf") as saved:
                image = saved[0].get_images()[0]
                self.assertEqual(image[8], "FlateDecode")
                self.assertEqual(pymupdf.Pixmap(saved, image[0]).samples, samples)

    def test_transparent_photo_uses_jpeg_with_lossless_mask(self):
        width, height = 401, 299
        rng = random.Random(22)
        pix = pymupdf.Pixmap(pymupdf.csRGB, width, height,
                            rng.randbytes(width * height * 3), False)
        alpha = bytes(round(x * 255 / (width - 1)) for x in range(width)) * height
        mask = pymupdf.Pixmap(pymupdf.csGRAY, width, height, alpha, False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=width, height=height)
            xref = page.insert_image(page.rect, stream=pix.tobytes("png"), mask=mask.tobytes("png"))
            before = doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS)
            pp._pp_downsample_images(doc, 120, 78)
            encoded = doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS)
            with pymupdf.open(stream=encoded, filetype="pdf") as saved:
                image = saved[0].get_images()[0]
                self.assertEqual(image[8], "DCTDecode")
                self.assertGreater(image[1], 0)
                self.assertEqual(pymupdf.Pixmap(saved, image[1]).samples, alpha)
                self.assertEqual(image[2:4], (width, height))
                self.assertLess(len(encoded), len(before) * 0.6)

    def test_resized_transparent_photo_keeps_mask_dimensions_and_range(self):
        width, height = 401, 299
        rng = random.Random(22)
        pix = pymupdf.Pixmap(pymupdf.csRGB, width, height,
                            rng.randbytes(width * height * 3), False)
        alpha = bytes(round(x * 255 / (width - 1)) for x in range(width)) * height
        mask = pymupdf.Pixmap(pymupdf.csGRAY, width, height, alpha, False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=200, height=150)
            page.insert_image(page.rect, stream=pix.tobytes("png"), mask=mask.tobytes("png"))
            pp._pp_downsample_images(doc, 72, 78)
            with pymupdf.open(stream=doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS), filetype="pdf") as saved:
                image = saved[0].get_images()[0]
                self.assertEqual(image[8], "DCTDecode")
                self.assertEqual(image[2:4], (201, 150))
                mask = pymupdf.Pixmap(saved, image[1])
                self.assertEqual((mask.width, mask.height), image[2:4])
                self.assertEqual(mask.samples[0], 0)
                self.assertEqual(mask.samples[100], 128)
                # MuPDF versions differ by one level when averaging the last
                # odd-width column. Encoding must preserve the resampled alpha.
                reference = pymupdf.Pixmap(pymupdf.csGRAY, width, height, alpha, False)
                reference.shrink(1)
                self.assertEqual(mask.samples, reference.samples)
                self.assertGreaterEqual(mask.samples[200], 254)

    def test_group4_unavailable_falls_back_to_lossless(self):
        pix = pymupdf.Pixmap(pymupdf.csGRAY, 129, 97, bytes([255]) * (129 * 97), False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=129, height=97)
            page.insert_image(page.rect, pixmap=pix)
            with patch.object(pp.features, "check", return_value=False):
                pp._pp_downsample_images(doc, 72, 78)
            self.assertEqual(doc[0].get_pixmap().samples, bytes([255]) * (129 * 97 * 3))

    def test_extra_codec_memory_limit_keeps_large_opaque_jpeg_path(self):
        rng = random.Random(7)
        pix = pymupdf.Pixmap(pymupdf.csRGB, 128, 128, rng.randbytes(128 * 128 * 3), False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=128, height=128)
            page.insert_image(page.rect, stream=pix.tobytes("jpeg", jpg_quality=100))
            with patch.object(pp, "_PP_MAX_CODEC_PIXELS", 100):
                pp._pp_downsample_images(doc, 120, 78)
            image = doc[0].get_images()[0]
            self.assertEqual(image[8], "DCTDecode")
            self.assertEqual(image[2:4], (128, 128))

    def test_native_pass_is_never_called(self):
        doc, _ = self.make_document()
        with doc, patch.object(pymupdf.Document, "rewrite_images") as rewrite:
            pp._pp_downsample_images(doc, 72, 80)
            rewrite.assert_not_called()

    def test_opaque_soft_mask_is_dropped_losslessly(self):
        width, height = 256, 256
        rng = random.Random(31)
        photo = pymupdf.Pixmap(pymupdf.csRGB, width, height,
                               rng.randbytes(width * height * 3), False)
        with Image.new("RGB", (width, height), (240, 230, 220)) as artwork:
            ImageDraw.Draw(artwork).rectangle((20, 20, 180, 220), fill=(0, 120, 220))
            flat = pymupdf.Pixmap(pymupdf.csRGB, width, height, artwork.tobytes(), False)
        opaque = pymupdf.Pixmap(pymupdf.csGRAY, width, height, bytes([255]) * (width * height), False)
        for use_jpeg in (False, True):
            with self.subTest(use_jpeg=use_jpeg), pymupdf.open() as doc:
                page = doc.new_page(width=width, height=height)
                stream = photo.tobytes("jpeg", jpg_quality=75) if use_jpeg else flat.tobytes("png")
                xref = page.insert_image(page.rect, stream=stream, mask=opaque.tobytes("png"))
                if use_jpeg:
                    doc.xref_set_key(xref, "ColorSpace", "/DeviceRGB")
                before = page.get_pixmap().samples
                pp._pp_downsample_images(doc, 120, 90)
                with pymupdf.open(stream=doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS), filetype="pdf") as saved:
                    image = saved[0].get_images(full=True)[0]
                    self.assertEqual(image[1], 0)
                    self.assertEqual(saved[0].get_pixmap().samples, before)

    def test_large_masked_image_above_codec_limit_still_optimizes(self):
        width, height = 128, 128
        with Image.new("RGB", (width, height)) as image:
            image.putdata([
                ((x * 2) % 256, (y * 2) % 256, ((x + y) * 2) % 256)
                for y in range(height) for x in range(width)
            ])
            color = pymupdf.Pixmap(pymupdf.csRGB, width, height, image.tobytes(), False)
        alpha = bytes(round(x * 255 / (width - 1)) for x in range(width)) * height
        mask = pymupdf.Pixmap(pymupdf.csGRAY, width, height, alpha, False)
        for placement, target_dpi, expected_size in ((128, 120, (128, 128)), (60, 72, (64, 64))):
            with self.subTest(placement=placement), pymupdf.open() as doc:
                page = doc.new_page(width=128, height=128)
                page.draw_rect(page.rect, fill=(0.2, 0.4, 0.7))
                page.insert_image(pymupdf.Rect(0, 0, placement, placement),
                                  stream=color.tobytes("jpeg", jpg_quality=100),
                                  mask=mask.tobytes("png"))
                before = page.get_pixmap().samples
                with patch.object(pp, "_PP_MAX_CODEC_PIXELS", 100):
                    pp._pp_downsample_images(doc, target_dpi, 78)
                with pymupdf.open(stream=doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS), filetype="pdf") as saved:
                    image = saved[0].get_images(full=True)[0]
                    self.assertEqual(image[8], "DCTDecode")
                    self.assertEqual(image[2:4], expected_size)
                    self.assertGreater(image[1], 0)
                    saved_mask = pymupdf.Pixmap(saved, image[1])
                    self.assertEqual((saved_mask.width, saved_mask.height), expected_size)
                    after = saved[0].get_pixmap().samples
                    self.assertLess(sum(abs(a - b) for a, b in zip(before, after)) / len(before), 3.0)

    def test_smooth_faint_translucent_layer_shrinks_while_sharp_watermark_stays_crisp(self):
        width, height = 640, 512
        rng = random.Random(55)
        # Smooth faint drop shadow: low alpha with 1-level dither exceeding 64 KB.
        shadow_color = pymupdf.Pixmap(
            pymupdf.csGRAY, width, height,
            bytes(8 + rng.randint(0, 4) for _ in range(width * height)), False,
        )
        shadow_alpha = bytes(
            min(24, max(0, round(22 * min(x, width - 1 - x, y, height - 1 - y) / 160) + rng.randint(0, 1)))
            for y in range(height) for x in range(width)
        )
        shadow_mask = pymupdf.Pixmap(pymupdf.csGRAY, width, height, shadow_alpha, False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=width, height=height)
            page.draw_rect(page.rect, fill=(0.95, 0.95, 0.95))
            xref = page.insert_image(page.rect, stream=shadow_color.tobytes("jpeg", jpg_quality=95),
                                     mask=shadow_mask.tobytes("png"))
            before = page.get_pixmap().samples
            before_size = pp._pp_image_storage(doc, xref)
            pp._pp_downsample_images(doc, 120, 85)
            with pymupdf.open(stream=doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS), filetype="pdf") as saved:
                image = saved[0].get_images(full=True)[0]
                self.assertLessEqual(image[2], width // 2)
                self.assertLess(pp._pp_image_storage(saved, image[0]), before_size * 0.5)
                after = saved[0].get_pixmap().samples
                self.assertLessEqual(max(abs(a - b) for a, b in zip(before, after)), 3)

        # Sharp 15%-opacity watermark bars with >64 KB mask must stay full resolution.
        with Image.new("L", (width, height), 255) as bars:
            draw = ImageDraw.Draw(bars)
            for y in range(40, height - 40, 64):
                draw.rectangle((40, y, width - 40, y + 8), fill=0)
            mark_color = pymupdf.Pixmap(pymupdf.csGRAY, width, height, bars.tobytes(), False)
        mark_alpha = bytes(37 + rng.randint(0, 1) for _ in range(width * height))
        mark_mask = pymupdf.Pixmap(pymupdf.csGRAY, width, height, mark_alpha, False)
        with pymupdf.open() as doc:
            page = doc.new_page(width=width, height=height)
            page.insert_image(page.rect, stream=mark_color.tobytes("png"),
                              mask=mark_mask.tobytes("png"))
            pp._pp_downsample_images(doc, 120, 85)
            image = doc[0].get_images(full=True)[0]
            self.assertEqual(image[2:4], (width, height))

    def test_fourfold_scaled_page_downsamples_embedded_photo_identically(self):
        rng = random.Random(77)
        photo = pymupdf.Pixmap(pymupdf.csRGB, 600, 600, rng.randbytes(600 * 600 * 3), False)
        photo_stream = photo.tobytes("jpeg", jpg_quality=95)

        with pymupdf.open() as standard, pymupdf.open() as scaled, pymupdf.open() as slide:
            p1 = standard.new_page(width=600, height=800)
            p1.insert_text((30, 60), "Standard document paragraph with plenty of native words.", fontsize=12)
            x1 = p1.insert_image(pymupdf.Rect(30, 120, 174, 264), stream=photo_stream)

            p2 = scaled.new_page(width=2400, height=3200)
            p2.insert_text((120, 240), "Standard document paragraph with plenty of native words.", fontsize=48)
            x2 = p2.insert_image(pymupdf.Rect(120, 480, 696, 1056), stream=photo_stream)

            p3 = slide.new_page(width=960, height=540)
            p3.insert_text((40, 60), "Normal slide heading and clear readable caption text.", fontsize=24)
            p3.insert_text((40, 100), "Detailed UI screenshot notes that must stay crisp.", fontsize=18)
            x3 = p3.insert_image(pymupdf.Rect(40, 140, 340, 440), stream=photo_stream)

            pp._pp_downsample_images(standard, 120, 80)
            pp._pp_downsample_images(scaled, 120, 80)
            pp._pp_downsample_images(slide, 120, 80)

            self.assertEqual(pymupdf.Pixmap(standard, x1).width, 300)
            self.assertEqual(pymupdf.Pixmap(scaled, x2).width, 300)
            self.assertEqual(pymupdf.Pixmap(slide, x3).width, 600)

    def test_duplicate_image_streams_reuse_optimized_result(self):
        doc, xref = self.make_masked_jpeg()
        with doc:
            first_mask = doc[0].get_images()[0][1]
            other = doc.get_new_xref()
            doc.update_object(other, "<<>>")
            doc.xref_copy(xref, other)
            other_mask = doc.get_new_xref()
            doc.update_object(other_mask, "<<>>")
            doc.xref_copy(first_mask, other_mask)
            doc.xref_set_key(other, "SMask", f"{other_mask} 0 R")
            page1 = doc.new_page(width=320, height=320)
            page1.draw_rect(page1.rect, fill=(0.1, 0.3, 0.8))
            page1.insert_image(pymupdf.Rect(10, 10, 298, 298), xref=other)

            inverted = doc.get_new_xref()
            doc.update_object(inverted, "<<>>")
            doc.xref_copy(xref, inverted)
            inverted_mask = doc.get_new_xref()
            doc.update_object(inverted_mask, "<<>>")
            doc.xref_copy(first_mask, inverted_mask)
            doc.xref_set_key(inverted_mask, "Decode", "[1 0]")
            doc.xref_set_key(inverted, "SMask", f"{inverted_mask} 0 R")
            page2 = doc.new_page(width=320, height=320)
            page2.draw_rect(page2.rect, fill=(0.1, 0.3, 0.8))
            page2.insert_image(pymupdf.Rect(10, 10, 298, 298), xref=inverted)

            with patch.object(pp, "_pp_image_candidate",
                              wraps=pp._pp_image_candidate) as build_candidate:
                pp._pp_downsample_images(doc, 72, 80)
                # Two distinct images (normal and inverted mask); duplicate reuses the first.
                self.assertEqual(build_candidate.call_count, 4)

            for pno in range(3):
                self.assertEqual(doc[pno].get_images()[0][2:4], (301, 300))
            masks = [pymupdf.Pixmap(doc, int(doc.xref_get_key(x, "SMask")[1].split()[0]))
                     for x in (xref, other, inverted)]
            self.assertLess(masks[0].samples[0], 2)
            self.assertLess(masks[1].samples[0], 2)
            self.assertGreater(masks[2].samples[0], 253)
            self.assertEqual(doc[0].get_pixmap().samples, doc[1].get_pixmap().samples)

    def test_plan_images_avoids_pixel_decoding_get_image_rects(self):
        rng = random.Random(19)
        img1 = pymupdf.Pixmap(pymupdf.csRGB, 600, 600, rng.randbytes(600 * 600 * 3), False)
        img2 = pymupdf.Pixmap(pymupdf.csRGB, 400, 200, rng.randbytes(400 * 200 * 3), False)
        img3 = pymupdf.Pixmap(pymupdf.csRGB, 200, 200, rng.randbytes(200 * 200 * 3), False)
        with pymupdf.open() as doc, pymupdf.open() as sub:
            p0 = doc.new_page(width=400, height=400)
            x0 = p0.insert_image(pymupdf.Rect(10, 10, 154, 154), stream=img1.tobytes("png"))

            p1 = doc.new_page(width=400, height=400)
            x1 = p1.insert_image(pymupdf.Rect(0, 0, 200, 100), stream=img2.tobytes("png"))
            p1.set_rotation(90)

            sp = sub.new_page(width=100, height=100)
            x2_sub = sp.insert_image(sp.rect, stream=img3.tobytes("png"))
            self.assertGreater(x2_sub, 0)
            p2 = doc.new_page(width=400, height=400)
            p2.show_pdf_page(pymupdf.Rect(0, 0, 100, 100), sub, 0)

            with patch.object(pymupdf.Page, "get_image_rects",
                              side_effect=AssertionError("should not decode pixels")):
                plan = pp._pp_plan_images(doc, 120)["images"]

            self.assertEqual(len(plan), 3)
            by_dims = {tuple(pymupdf.Pixmap(doc, info["xref"]).irect[2:4]): info["dpi"]
                       for info in plan}
            self.assertAlmostEqual(by_dims[(600, 600)], 300.0, places=1)
            self.assertAlmostEqual(by_dims[(400, 200)], 144.0, places=1)
            self.assertAlmostEqual(by_dims[(200, 200)], 144.0, places=1)
            self.assertIn(x0, {info["xref"] for info in plan})
            self.assertIn(x1, {info["xref"] for info in plan})


class ParallelImageAndEncodingTests(unittest.TestCase):
    def test_lossless_promising_thresholds_and_layouts(self):
        import random
        from PIL import Image

        self.assertFalse(pp._pp_lossless_promising(b"\x00" * 300, 10, 10, 3, 0))
        self.assertTrue(pp._pp_lossless_promising(b"\x00" * 30_000, 100, 100, 3, 1))

        w, h, ch = 400, 400, 3
        total = w * h * ch
        self.assertTrue(pp._pp_lossless_promising(memoryview(bytearray(total)), w, h, ch, 5_000))

        noisy = random.Random(123).randbytes(total)
        self.assertFalse(pp._pp_lossless_promising(memoryview(noisy), w, h, ch, 5_000))

        noisy_img = Image.frombytes("RGB", (w, h), noisy)
        try:
            self.assertFalse(pp._pp_lossless_promising(noisy_img, w, h, ch, 5_000))
        finally:
            noisy_img.close()

        row_bytes = w * ch
        stride = row_bytes + 17
        padded_noisy = b"".join(
            noisy[r * row_bytes : (r + 1) * row_bytes] + (b"\x00" * 17) for r in range(h)
        )
        self.assertFalse(
            pp._pp_lossless_promising(memoryview(padded_noisy), w, h, ch, 5_000, stride=stride)
        )

    def test_encode_jpeg_subsampling_grayscale_and_no_buffer_leak(self):
        import contextlib
        import gc
        import io
        from PIL import Image, JpegImagePlugin

        rgb = bytearray(64 * 64 * 3)
        for y in range(64):
            for x in range(64):
                idx = (y * 64 + x) * 3
                rgb[idx] = (x * 4) % 256
                rgb[idx + 1] = 240 if (x // 4) % 2 else 16
                rgb[idx + 2] = (y * 4) % 256
        pix_rgb = pymupdf.Pixmap(pymupdf.csRGB, 64, 64, bytes(rgb), False)

        gray = bytes(((x + y) * 3) % 256 for y in range(64) for x in range(64))
        pix_gray = pymupdf.Pixmap(pymupdf.csGRAY, 64, 64, gray, False)

        j420 = pp._pp_encode_jpeg(pix_rgb, 75, subsampling=2)
        j444 = pp._pp_encode_jpeg(pix_rgb, 75, subsampling=0)
        jgray = pp._pp_encode_jpeg(pix_gray, 75)

        for data, mode, expected_sampling in [
            (j420, "RGB", 2),
            (j444, "RGB", 0),
            (jgray, "L", None),
        ]:
            self.assertTrue(data.startswith(b"\xff\xd8"))
            self.assertTrue(data.endswith(b"\xff\xd9"))
            with Image.open(io.BytesIO(data)) as decoded:
                self.assertEqual(decoded.mode, mode)
                self.assertEqual(decoded.size, (64, 64))
                if expected_sampling is not None:
                    self.assertEqual(JpegImagePlugin.get_sampling(decoded), expected_sampling)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            del pix_rgb, pix_gray
            gc.collect()
        self.assertEqual(stderr.getvalue(), "")

    def test_parallel_image_prepare_build_apply_deduplicates_like_sequential(self):
        import json
        import os
        import random
        import tempfile

        def make_single_image_doc(seed):
            import io
            from PIL import Image

            rng = random.Random(seed)
            pixels = rng.randbytes(400 * 400 * 3)
            buf = io.BytesIO()
            with Image.frombytes("RGB", (400, 400), pixels) as img:
                img.save(buf, format="JPEG", quality=95)
            doc = pymupdf.open()
            page = doc.new_page(width=200, height=200)
            page.insert_image(pymupdf.Rect(0, 0, 100, 100), stream=buf.getvalue())
            return doc

        with tempfile.TemporaryDirectory() as workspace:
            src_path = os.path.join(workspace, "source.pdf")
            src = pymupdf.open()
            with make_single_image_doc(11) as d1, make_single_image_doc(22) as d2, make_single_image_doc(11) as d3:
                src.insert_pdf(d1)
                src.insert_pdf(d2)
                src.insert_pdf(d3)
            for page in src:
                for img in page.get_images():
                    src.xref_set_key(img[0], "ColorSpace", "/DeviceRGB")
            src.save(src_path, deflate=True)
            src.close()

            with pymupdf.open(src_path) as seq_doc:
                pp._pp_downsample_images(seq_doc, dpi=100, quality=65)
                seq_dims = [
                    (img[2], img[3])
                    for p in seq_doc
                    for img in p.get_images(full=True)
                ]

            settings = json.dumps({"jpegQuality": 65, "imageDpi": 100})
            self.addCleanup(pp.pp_close, "par_img")
            self.addCleanup(pp.pp_close, "par_helper")
            pp.pp_open("par_img", src_path, settings)
            pp.pp_preserve_in_place("par_img")
            pp.pp_begin_finalize("par_img", 100)
            pp.pp_open_helper("par_helper", src_path, settings)

            groups = json.loads(pp.pp_prepare_parallel_images("par_img"))
            self.assertEqual(len(groups), 2)
            self.assertEqual(sum(len(g["duplicateXrefs"]) for g in groups), 1)

            for group in groups:
                cand = pp.pp_build_image_candidate(
                    "par_helper", json.dumps(group["info"]), 100, 65
                )
                self.assertIsNotNone(cand)
                self.assertTrue(
                    pp.pp_apply_built_image(
                        "par_img",
                        group["info"]["xref"],
                        json.dumps(group["duplicateXrefs"]),
                        cand,
                    )
                )

            par_doc = pp._PP_JOBS["par_img"]["output"]
            par_dims = [
                (img[2], img[3])
                for p in par_doc
                for img in p.get_images(full=True)
            ]
            self.assertEqual(par_dims, seq_dims)

            dup_group = next(g for g in groups if g["duplicateXrefs"])
            primary_xref = dup_group["info"]["xref"]
            dup_xref = dup_group["duplicateXrefs"][0]
            self.assertEqual(
                par_doc.xref_stream_raw(dup_xref),
                par_doc.xref_stream_raw(primary_xref),
            )

    def test_srgb_icc_detection_and_cross_xref_deduplication(self):
        import io
        import json
        import os
        import random
        import tempfile
        from PIL import Image

        rng = random.Random(99)
        pixels = rng.randbytes(400 * 400 * 3)
        jpeg_buf = io.BytesIO()
        with Image.frombytes("RGB", (400, 400), pixels) as im:
            im.save(jpeg_buf, format="JPEG", quality=95)
        raw_jpeg = jpeg_buf.getvalue()

        with tempfile.TemporaryDirectory() as workspace:
            probe_doc = pymupdf.open()
            p0 = probe_doc.new_page(width=200, height=200)
            xref = p0.insert_image(pymupdf.Rect(0, 0, 100, 100), stream=raw_jpeg)
            cs_key = probe_doc.xref_get_key(xref, "ColorSpace")[1]
            self.assertTrue(pp._pp_is_srgb_colorspace(probe_doc, "/DeviceRGB"))
            self.assertTrue(pp._pp_is_srgb_colorspace(probe_doc, "/DeviceGray"))
            self.assertFalse(pp._pp_is_srgb_colorspace(probe_doc, "bogus"))

            srgb_cache = {}
            self.assertTrue(pp._pp_is_srgb_colorspace(probe_doc, cs_key, srgb_cache))
            self.assertTrue(srgb_cache[cs_key])

            icc_xref, icc_bytes = pp._pp_icc_profile_stream(probe_doc, cs_key)
            swapped = (
                icc_bytes.replace(b"rXYZ", b"TMPX")
                .replace(b"bXYZ", b"rXYZ")
                .replace(b"TMPX", b"bXYZ")
            )
            probe_doc.update_stream(icc_xref, swapped)
            self.assertFalse(pp._pp_is_srgb_colorspace(probe_doc, cs_key, {}))
            probe_doc.close()

            src_path = os.path.join(workspace, "icc_dup.pdf")
            src = pymupdf.open()
            for _ in range(2):
                d = pymupdf.open()
                d.new_page(width=200, height=200).insert_image(
                    pymupdf.Rect(0, 0, 100, 100), stream=raw_jpeg
                )
                src.insert_pdf(d)
                d.close()
            src.save(src_path, garbage=0, deflate=True)
            src.close()

            settings = json.dumps({"jpegQuality": 65, "imageDpi": 100})
            self.addCleanup(pp.pp_close, "icc_par")
            pp.pp_open("icc_par", src_path, settings)
            pp.pp_preserve_in_place("icc_par")
            pp.pp_begin_finalize("icc_par", 100)
            groups = json.loads(pp.pp_prepare_parallel_images("icc_par"))
            self.assertEqual(len(groups), 1)
            self.assertEqual(len(groups[0]["duplicateXrefs"]), 1)

    def test_masked_srgb_icc_jpeg_fast_path_preserves_appearance_and_gc(self):
        import contextlib
        import gc
        import io
        from unittest.mock import patch
        from PIL import Image

        w, h = 256, 256
        gray_rgb = bytes(
            c
            for y in range(h)
            for x in range(w)
            for v in (((x + y) // 2) % 256,)
            for c in (v, v, v)
        )
        color_rgb = bytes(
            c
            for y in range(h)
            for x in range(w)
            for c in ((x * 3) % 256, (y * 2) % 256, ((x ^ y) * 2) % 256)
        )
        alpha_bytes = bytes((x + y) // 2 for y in range(h) for x in range(w))
        mask_png = pymupdf.Pixmap(pymupdf.csGRAY, w, h, alpha_bytes, False).tobytes("png")

        for label, rgb_bytes, codec_limit in [
            ("gray_shadow_normal", gray_rgb, None),
            ("color_cutout_normal", color_rgb, None),
            ("color_cutout_draft_gt_limit", color_rgb, 100),
        ]:
            buf = io.BytesIO()
            with Image.frombytes("RGB", (w, h), rgb_bytes) as im:
                im.save(buf, format="JPEG", quality=98)
            with self.subTest(label=label), pymupdf.open() as doc:
                page = doc.new_page(width=100, height=100)
                page.draw_rect(page.rect, fill=(0.9, 0.9, 0.9))
                page.insert_image(page.rect, stream=buf.getvalue(), mask=mask_png)
                before = page.get_pixmap().samples
                if codec_limit is not None:
                    with patch.object(pp, "_PP_MAX_CODEC_PIXELS", codec_limit):
                        pp._pp_downsample_images(doc, 80, 78)
                else:
                    pp._pp_downsample_images(doc, 80, 78)
                with pymupdf.open(
                    stream=doc.tobytes(**pp._PP_IMAGE_SAVE_OPTIONS), filetype="pdf"
                ) as saved:
                    img = saved[0].get_images(full=True)[0]
                    self.assertEqual(img[2:4], (128, 128))
                    self.assertGreater(img[1], 0)
                    saved_mask = pymupdf.Pixmap(saved, img[1])
                    self.assertEqual((saved_mask.width, saved_mask.height), (128, 128))
                    del saved_mask
                    after = saved[0].get_pixmap().samples
                    mean_diff = sum(abs(a - b) for a, b in zip(before, after)) / len(before)
                    self.assertLess(mean_diff, 4.0)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            gc.collect()
        self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
