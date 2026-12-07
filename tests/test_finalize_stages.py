"""Tests for the staged finalisation bridge that reports per-image progress."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pymupdf

spec = importlib.util.spec_from_file_location(
    "pixelpress", Path(__file__).parents[1] / "src/features/compression/workers/pixelpress.py")
pp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pp)


class FinalizeStageTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.job_id = "job"
        self.addCleanup(lambda: pp.pp_close(self.job_id))

    def make_source(self, images=2):
        """A PDF whose pages each carry one oversized lossless raster."""
        document = pymupdf.open()
        for index in range(images):
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 600, 600), False)
            pix.clear_with(40 + index * 30)
            page = document.new_page(width=320, height=320)
            page.draw_rect(page.rect, fill=(0.1, 0.3, 0.8))
            page.insert_image(pymupdf.Rect(10, 10, 154, 154), stream=pix.tobytes("png"))
        path = str(Path(self.workspace.name) / "source.pdf")
        document.save(path)
        document.close()
        return path

    def open_job(self, images=2):
        pp.pp_open(self.job_id, self.make_source(images),
                   json.dumps({"jpegQuality": 80, "flattenDpi": 150}))
        for page in range(images):
            pp.pp_copy_original_page(self.job_id, page, page == images - 1)
        return pp._PP_JOBS[self.job_id]

    def output_path(self):
        return str(Path(self.workspace.name) / "output.pdf")

    def step_through_images(self, planned):
        """Drive the loop the worker runs, returning how many steps it took."""
        steps = 0
        for index in range(planned):
            steps += 1
            if json.loads(pp.pp_optimize_image(self.job_id, index))["stopped"]:
                break
        return steps

    def test_plan_counts_images_and_each_step_rewrites_one(self):
        self.open_job()
        plan = json.loads(pp.pp_begin_finalize(self.job_id, 72))
        self.assertEqual(plan["images"], 2)
        self.assertEqual(plan["pages"], 2)
        self.assertGreaterEqual(plan["embedded"], 2)

        original = pymupdf.Document.xref_copy
        with patch.object(pymupdf.Document, "xref_copy", autospec=True,
                          side_effect=original) as replace:
            for index in range(plan["images"]):
                step = json.loads(pp.pp_optimize_image(self.job_id, index))
                self.assertFalse(step["stopped"])
                self.assertEqual(replace.call_count, index + 1)

    def test_stepping_past_the_plan_stops_instead_of_raising(self):
        self.open_job()
        plan = json.loads(pp.pp_begin_finalize(self.job_id, 72))
        self.step_through_images(plan["images"])
        self.assertTrue(json.loads(pp.pp_optimize_image(self.job_id, plan["images"]))["stopped"])

    def image_sizes(self, document):
        return [sorted((image[2], image[3]) for image in page.get_images(full=True))
                for page in document]

    def test_staged_run_matches_the_single_shot_pass(self):
        """Stepping image by image must land where the old one-shot pass did."""
        source = self.make_source()
        reference = pymupdf.open()
        with pymupdf.open(source) as original:
            reference.insert_pdf(original, final=1)
        self.addCleanup(reference.close)
        pp._pp_downsample_images(reference, 72, 80)

        pp.pp_open(self.job_id, source, json.dumps({"jpegQuality": 80, "flattenDpi": 150}))
        for page in range(2):
            pp.pp_copy_original_page(self.job_id, page, page == 1)
        plan = json.loads(pp.pp_begin_finalize(self.job_id, 72))
        self.step_through_images(plan["images"])
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))

        self.assertIsNone(saved["warning"])
        self.assertEqual(saved["recoveredPages"], [])
        self.assertEqual(self.image_sizes(pp._PP_JOBS[self.job_id]["output"]),
                         self.image_sizes(reference))

    def test_bad_pattern_midway_recovers_and_voids_the_rest_of_the_plan(self):
        job = self.open_job()
        plan = json.loads(pp.pp_begin_finalize(self.job_id, 72))
        self.assertEqual(plan["images"], 2)
        before = job["output"]

        with patch.object(pp, "_pp_rewrite_image",
                          side_effect=RuntimeError("Bad PatternType")):
            self.assertEqual(self.step_through_images(plan["images"]), 1)

        self.assertIsNot(job["output"], before)
        self.assertEqual(job["image_plan"], [])
        self.assertEqual(job["image_dpi"], 0)
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertIn("had damaged graphics and were flattened to recover them", saved["warning"])
        with pymupdf.open(self.output_path()) as output:
            self.assertEqual(len(output), 2)

    def test_other_failures_abandon_images_but_still_save(self):
        job = self.open_job()
        plan = json.loads(pp.pp_begin_finalize(self.job_id, 72))
        with patch.object(pp, "_pp_rewrite_image",
                          side_effect=RuntimeError("something else broke")):
            self.assertEqual(self.step_through_images(plan["images"]), 1)
        self.assertEqual(job["image_plan"], [])
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertEqual(saved["warning"],
                         "Image rewriting was skipped: something else broke")
        self.assertEqual(saved["recoveredPages"], [])
        with pymupdf.open(self.output_path()) as output:
            self.assertEqual(len(output), 2)

    def test_failed_recovery_reports_both_errors(self):
        self.open_job()
        plan = json.loads(pp.pp_begin_finalize(self.job_id, 72))
        with patch.object(pp, "_pp_rewrite_image",
                          side_effect=RuntimeError("Bad PatternType")), \
             patch.object(pp, "_pp_recover_bad_patterns",
                          side_effect=RuntimeError("recovery failed")):
            self.step_through_images(plan["images"])
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertIn("Automatic print recovery also failed", saved["warning"])

    def test_no_image_pass_still_copies_metadata_and_saves(self):
        job = self.open_job()
        job["source"].set_metadata({"title": "Carried across"})
        plan = json.loads(pp.pp_begin_finalize(self.job_id, 0))
        self.assertEqual(plan["images"], 0)
        self.assertEqual(plan["embedded"], 0)
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertIsNone(saved["warning"])
        with pymupdf.open(self.output_path()) as output:
            self.assertEqual(output.metadata["title"], "Carried across")

    def test_oversized_pages_fit_without_losing_text_or_links(self):
        job = self.open_job()
        job["output"].close()
        output = job["output"] = pymupdf.open()
        for width, height in [(17024, 7440), (21909, 5360)]:
            page = output.new_page(width=width, height=height)
            page.insert_text((width - 1000, height - 100), "Far edge", fontsize=100)
        output[0].insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(100, 100, 500, 500),
                               "page": 1, "to": pymupdf.Point(1000, 1000)})
        output[1].insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(100, 100, 500, 500),
                               "uri": "https://example.com"})
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertEqual(saved["resizedPages"], [0, 1])
        self.assertEqual(
            saved["warning"],
            "Scaled 2 oversized pages proportionally to fit Adobe Acrobat's 200-inch limit.",
        )
        with pymupdf.open(self.output_path()) as result:
            for index, (width, height) in enumerate([(17024, 7440), (21909, 5360)]):
                page = result[index]
                self.assertAlmostEqual(page.rect.width, 14400, places=2)
                self.assertAlmostEqual(page.rect.height, height * 14400 / width, places=2)
                self.assertIn("Far edge", page.get_text())
                self.assertAlmostEqual(page.get_links()[0]["from"].x0, 100 * 14400 / width, places=2)
            self.assertAlmostEqual(result[0].get_links()[0]["to"].x, 1000 * 14400 / 21909, places=2)

    def test_rotation_userunit_and_rendered_appearance_are_preserved(self):
        job = self.open_job(1)
        output = job["output"]
        page = output[0]
        page.set_mediabox(pymupdf.Rect(0, 0, 16000, 6000))
        page.draw_rect(pymupdf.Rect(12000, 1000, 15000, 5000), fill=(1, 0, 0))
        output.xref_set_key(page.xref, "UserUnit", "2")
        page.set_rotation(90)
        page = output.reload_page(page)
        before = page.get_pixmap(matrix=pymupdf.Matrix(400 / page.rect.width, 400 / page.rect.width))
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertEqual(saved["resizedPages"], [0])
        with pymupdf.open(self.output_path()) as result:
            page = result[0]
            self.assertEqual(page.rotation, 90)
            self.assertLessEqual(max(page.rect.width, page.rect.height), 14400)
            after = page.get_pixmap(matrix=pymupdf.Matrix(400 / page.rect.width, 400 / page.rect.width))
            self.assertEqual((before.width, before.height), (after.width, after.height))
            difference = sum(abs(a - b) for a, b in zip(before.samples, after.samples)) / len(before.samples)
            self.assertLess(difference, 1)

    def test_normal_and_exact_limit_pages_are_unchanged(self):
        job = self.open_job()
        job["output"][1].set_mediabox(pymupdf.Rect(0, 0, 14400, 1000))
        original = job["output"]
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertEqual(saved["resizedPages"], [])
        self.assertIs(job["output"], original)

    def test_cropped_oversized_page_and_normal_page_in_same_document(self):
        job = self.open_job()
        output = job["output"]
        output[0].set_mediabox(pymupdf.Rect(0, 0, 20000, 10000))
        # A cropped page still needs repair when its raw MediaBox is too large.
        output[0].set_cropbox(pymupdf.Rect(100, 100, 1100, 600))
        normal_text = output[1].get_text()
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertEqual(saved["resizedPages"], [0])
        with pymupdf.open(self.output_path()) as result:
            self.assertEqual(result[0].rect, pymupdf.Rect(0, 0, 1000, 500))
            self.assertEqual(result[1].rect, pymupdf.Rect(0, 0, 320, 320))
            self.assertEqual(result[1].get_text(), normal_text)

    def test_saved_dimensions_are_verified(self):
        job = self.open_job()
        job["output"][0].set_mediabox(pymupdf.Rect(0, 0, 20000, 10000))
        with patch.object(pp, "_pp_fit_acrobat_pages", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "saved PDF exceeds"):
                pp.pp_save_output(self.job_id, self.output_path())

    def test_in_place_preserve_retains_tag_tree_toc_labels_and_links(self):
        source_path = self.make_source(2)
        with pymupdf.open(source_path) as doc:
            doc.set_toc([[1, "Section One", 1], [1, "Section Two", 2]])
            doc.set_page_labels([{"startpage": 0, "style": "D", "prefix": "P-"}])
            doc[0].insert_link({"kind": pymupdf.LINK_GOTO,
                                "from": pymupdf.Rect(10, 10, 50, 50), "page": 1})
            elem = doc.get_new_xref()
            doc.update_object(elem, f"<< /Type /StructElem /S /P /Pg {doc[0].xref} 0 R >>")
            root = doc.get_new_xref()
            doc.update_object(root, f"<< /Type /StructTreeRoot /K [ {elem} 0 R ] >>")
            doc.xref_set_key(elem, "P", f"{root} 0 R")
            doc.xref_set_key(doc.pdf_catalog(), "StructTreeRoot", f"{root} 0 R")
            doc.xref_set_key(doc.pdf_catalog(), "MarkInfo", "<< /Marked true >>")
            tagged_path = str(Path(self.workspace.name) / "tagged.pdf")
            doc.save(tagged_path)

        opened = json.loads(pp.pp_open(
            self.job_id, tagged_path, json.dumps({"jpegQuality": 80, "flattenDpi": 150})))
        self.assertTrue(opened["tagged"])
        pp.pp_preserve_in_place(self.job_id)
        self.assertIs(pp._PP_JOBS[self.job_id]["output"], pp._PP_JOBS[self.job_id]["source"])

        plan = json.loads(pp.pp_begin_finalize(self.job_id, 72))
        self.assertEqual(plan["images"], 2)
        self.step_through_images(plan["images"])
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertIsNone(saved["warning"])
        pp.pp_close(self.job_id)

        with pymupdf.open(self.output_path()) as result:
            self.assertEqual(self.image_sizes(result), [[(150, 150)], [(150, 150)]])
            self.assertTrue(result.markinfo.get("Marked"))
            self.assertEqual(result.xref_get_key(result.pdf_catalog(), "StructTreeRoot")[0], "xref")
            struct_pages = [
                int(result.xref_get_key(x, "Pg")[1].split()[0])
                for x in range(1, result.xref_length())
                if result.xref_get_key(x, "Type")[1] == "/StructElem"
            ]
            self.assertEqual(struct_pages, [result[0].xref])
            self.assertEqual(result.get_toc(), [[1, "Section One", 1], [1, "Section Two", 2]])
            self.assertEqual(result.get_page_labels()[0]["prefix"], "P-")
            self.assertEqual(result[0].get_links()[0]["page"], 1)

    def test_in_place_preserve_closes_cleanly_after_acrobat_resize(self):
        pp.pp_open(self.job_id, self.make_source(1),
                   json.dumps({"jpegQuality": 80, "flattenDpi": 150}))
        pp._PP_JOBS[self.job_id]["source"][0].set_mediabox(pymupdf.Rect(0, 0, 20000, 10000))
        pp.pp_preserve_in_place(self.job_id)
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertEqual(saved["resizedPages"], [0])
        self.assertEqual(
            saved["warning"],
            "Scaled 1 oversized page proportionally to fit Adobe Acrobat's 200-inch limit.",
        )
        pp.pp_close(self.job_id)

    def test_in_place_preserve_closes_cleanly_after_bad_pattern_recovery(self):
        pp.pp_open(self.job_id, self.make_source(2),
                   json.dumps({"jpegQuality": 80, "flattenDpi": 150}))
        pp.pp_preserve_in_place(self.job_id)
        plan = json.loads(pp.pp_begin_finalize(self.job_id, 72))
        with patch.object(pp, "_pp_rewrite_image", side_effect=RuntimeError("Bad PatternType")):
            self.assertEqual(self.step_through_images(plan["images"]), 1)
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertIn("had damaged graphics and were flattened to recover them", saved["warning"])
        pp.pp_close(self.job_id)

    def test_acrobat_resize_cleans_up_scratch_file(self):
        job = self.open_job(1)
        job["output"][0].set_mediabox(pymupdf.Rect(0, 0, 20000, 10000))
        saved = json.loads(pp.pp_save_output(self.job_id, self.output_path()))
        self.assertEqual(saved["resizedPages"], [0])
        self.assertEqual(list(Path(self.workspace.name).glob("*.acrobat-src.pdf")), [])
        pp.pp_close(self.job_id)

        job = self.open_job(1)
        job["output"][0].set_mediabox(pymupdf.Rect(0, 0, 20000, 10000))
        job["output"][0].add_text_annot((100, 100), "note")
        with self.assertRaisesRegex(ValueError, "interactive annotations"):
            pp.pp_save_output(self.job_id, self.output_path())
        self.assertEqual(list(Path(self.workspace.name).glob("*.acrobat-src.pdf")), [])
        pp.pp_close(self.job_id)

        job = self.open_job(1)
        job["output"][0].set_mediabox(pymupdf.Rect(0, 0, 20000, 10000))
        with patch.object(pp, "_pp_oversized_pages", side_effect=[[0], RuntimeError("post-check")]):
            with self.assertRaisesRegex(RuntimeError, "post-check"):
                pp.pp_save_output(self.job_id, self.output_path())
        self.assertEqual(list(Path(self.workspace.name).glob("*.acrobat-src.pdf")), [])
        pp.pp_close(self.job_id)

    def test_begin_finalize_reports_image_pixels_and_split_save_matches_save_output(self):
        self.open_job(2)
        plan = json.loads(pp.pp_begin_finalize(self.job_id, 72))
        self.assertEqual(plan["images"], 2)
        self.assertEqual(plan["imagePixels"], [600 * 600, 600 * 600])
        self.step_through_images(plan["images"])

        fit_res = json.loads(pp.pp_fit_acrobat_pages(self.job_id, f"{self.output_path()}.acrobat-src.pdf"))
        self.assertEqual(fit_res["resizedPages"], [])
        write_res = json.loads(pp.pp_write_output(self.job_id, self.output_path()))
        self.assertGreater(write_res["size"], 0)
        verify_res = json.loads(pp.pp_verify_output(self.job_id, self.output_path()))

        self.assertEqual(verify_res["size"], write_res["size"])
        self.assertIsNone(verify_res["warning"])
        self.assertEqual(verify_res["recoveredPages"], [])
        self.assertEqual(verify_res["resizedPages"], [])
        with pymupdf.open(self.output_path()) as result:
            self.assertEqual(len(result), 2)


class ParallelFlattenStageTests(unittest.TestCase):
    def test_standalone_flatten_and_insert_matches_sequential_with_links(self):
        import json
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as workspace:
            src_path = os.path.join(workspace, "source.pdf")
            src = pymupdf.open()
            p0 = src.new_page(width=200, height=200)
            p0.draw_rect(pymupdf.Rect(10, 10, 180, 40), color=(0.1, 0.2, 0.8), width=2)
            p0.insert_text((20, 70), "Hello page zero", fontsize=14)
            p0.insert_link(
                {
                    "kind": pymupdf.LINK_URI,
                    "from": pymupdf.Rect(20, 50, 140, 80),
                    "uri": "https://example.com/p0",
                }
            )
            p1 = src.new_page(width=240, height=180)
            p1.draw_circle((120, 90), 40, color=(0.8, 0.1, 0.1), width=2)
            p1.insert_text((20, 40), "Hello page one", fontsize=14)
            src.save(src_path, deflate=True)
            src.close()

            settings = json.dumps(
                {"preset": "auto", "flattenDpi": 100, "jpegQuality": 65, "restoreText": True}
            )
            self.addCleanup(pp.pp_close, "seq_flat")
            self.addCleanup(pp.pp_close, "par_flat")
            self.addCleanup(pp.pp_close, "flat_helper")

            pp.pp_open("seq_flat", src_path, settings)
            for idx in range(2):
                plan = json.loads(pp.pp_begin_flatten_page("seq_flat", idx))
                for t in range(plan["tiles"]):
                    pp.pp_flatten_tile("seq_flat", t)
                pp.pp_finish_flatten_page("seq_flat", True)
            seq_links = json.loads(pp.pp_copy_rebuilt_links("seq_flat"))

            pp.pp_open("par_flat", src_path, settings)
            pp.pp_open_helper("flat_helper", src_path, settings)
            for idx in range(2):
                plan_json = pp.pp_plan_flatten_page("par_flat", idx)
                meta_json, jpeg_list = pp.pp_flatten_page_standalone(
                    "flat_helper", idx, True, plan_json
                )
                self.assertTrue(pp.pp_insert_flattened_page("par_flat", idx, meta_json, jpeg_list))
            par_links = json.loads(pp.pp_copy_rebuilt_links("par_flat"))

            self.assertEqual(par_links, seq_links)
            self.assertEqual(par_links["copied"], 1)
            self.assertEqual(par_links["skipped"], 0)

            seq_out = pp._PP_JOBS["seq_flat"]["output"]
            par_out = pp._PP_JOBS["par_flat"]["output"]
            self.assertEqual(len(par_out), len(seq_out))
            for idx in range(2):
                self.assertEqual(par_out[idx].rect, seq_out[idx].rect)
                self.assertEqual(len(par_out[idx].get_images()), len(seq_out[idx].get_images()))
                self.assertEqual(par_out[idx].get_text("words"), seq_out[idx].get_text("words"))
            self.assertEqual(
                [lnk.get("uri") for lnk in par_out[0].get_links()],
                ["https://example.com/p0"],
            )

    def test_mixed_document_skips_rebuilt_pages_and_maps_parallel_sources(self):
        import io
        import json
        import os
        import random
        import tempfile
        from PIL import Image

        with tempfile.TemporaryDirectory() as workspace:
            src_path = os.path.join(workspace, "mixed.pdf")
            rng = random.Random(5)
            buf = io.BytesIO()
            with Image.frombytes("RGB", (300, 300), rng.randbytes(300 * 300 * 3)) as im:
                im.save(buf, format="JPEG", quality=95)

            src = pymupdf.open()
            p0 = src.new_page(width=200, height=200)
            p0.draw_rect(pymupdf.Rect(10, 10, 180, 120), color=(0.2, 0.3, 0.8), width=2)
            p0.insert_text((20, 40), "Vector page zero", fontsize=14)
            p1 = src.new_page(width=200, height=200)
            p1.insert_text((20, 40), "Native page one", fontsize=14)
            p1.insert_image(pymupdf.Rect(20, 60, 120, 160), stream=buf.getvalue())
            src.save(src_path, deflate=True)
            src.close()

            settings = json.dumps(
                {"preset": "auto", "flattenDpi": 100, "jpegQuality": 65, "restoreText": True}
            )
            self.addCleanup(pp.pp_close, "mix_par")
            self.addCleanup(pp.pp_close, "mix_helper")
            pp.pp_open("mix_par", src_path, settings)
            pp.pp_open_helper("mix_helper", src_path, settings)

            plan_json = pp.pp_plan_flatten_page("mix_par", 0)
            meta_json, jpegs = pp.pp_flatten_page_standalone("mix_helper", 0, True, plan_json)
            self.assertTrue(pp.pp_insert_flattened_page("mix_par", 0, meta_json, jpegs))
            pp.pp_copy_original_page("mix_par", 1, True)

            fin = json.loads(pp.pp_begin_finalize("mix_par", 90))
            self.assertEqual(fin["images"], 1)
            self.assertEqual(pp._PP_JOBS["mix_par"]["image_plan"][0]["page"], 1)

            groups = json.loads(pp.pp_prepare_parallel_images("mix_par"))
            self.assertEqual(len(groups), 1)
            info = groups[0]["info"]
            self.assertIn("sourceXref", info)
            self.assertIn("sourceSmask", info)
            self.assertNotEqual(info["sourceXref"], info["xref"])

            cand = pp.pp_build_image_candidate("mix_helper", json.dumps(info), 90, 65)
            self.assertIsNotNone(cand)
            self.assertTrue(
                pp.pp_apply_built_image(
                    "mix_par", info["xref"], json.dumps(groups[0]["duplicateXrefs"]), cand
                )
            )
            out_path = os.path.join(workspace, "out.pdf")
            pp.pp_save_output("mix_par", out_path)
            with pymupdf.open(out_path) as out_doc:
                self.assertEqual(len(out_doc[0].get_images()), 1)
                p1_img = out_doc[1].get_images(full=True)[0]
                self.assertEqual(p1_img[2:4], (150, 150))


if __name__ == "__main__":
    unittest.main()
