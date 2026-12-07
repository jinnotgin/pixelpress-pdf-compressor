import hashlib
import io
import json
import math
import os
import zlib
import pymupdf
from PIL import Image, ImageChops, ImageFile, ImageFilter, features

ImageFile.MAXBLOCK = max(ImageFile.MAXBLOCK, 4 * 1024 * 1024)

_PP_JOBS = {}
# Keep peak RGB raster allocation comparable to the original 3072-square tiles.
_PP_MAX_FLATTEN_PIXELS = 3072 ** 2
_PP_MAX_RENDER_EDGE = 16384
_PP_MAX_OCR_PIXELS = 24_000_000
# Recognition images are transient and never enter the output PDF. Keep
# JPEG quality high to avoid sacrificing text recognition accuracy.
_PP_OCR_JPEG_QUALITY = 92
_PP_MAX_CODEC_PIXELS = 24_000_000
_PP_MAX_PAGE_POINTS = 14_400
_PP_MAX_SMALL_LOSSLESS_BYTES = 262_144
_PP_DARK_MAP = bytes(1 if i < 128 else 0 for i in range(256))
_PP_IMAGE_SAVE_OPTIONS = dict(garbage=4, deflate=True, deflate_images=True,
                             deflate_fonts=True, use_objstms=True,
                             compression_effort=60, clean=False)
_PP_CANDIDATE_SAVE_OPTIONS = dict(garbage=0, deflate=True, deflate_images=True,
                                 deflate_fonts=True, use_objstms=False,
                                 compression_effort=60, clean=False)


def _pp_encode_pil_jpeg(image, quality, *, subsampling=2, optimize=False):
    """Encode a Pillow L/RGB image as baseline JPEG."""
    buf = io.BytesIO()
    kwargs = {"format": "JPEG", "quality": int(quality), "optimize": optimize}
    if image.mode == "RGB":
        kwargs["subsampling"] = subsampling
    image.save(buf, **kwargs)
    return buf.getvalue()


def _pp_encode_jpeg(pix, quality, *, subsampling=2, optimize=False):
    """Encode a MuPDF Gray/RGB Pixmap via Pillow's fast baseline JPEG encoder."""
    mode = "L" if pix.colorspace and pix.colorspace.n == 1 else "RGB"
    image = Image.frombuffer(
        mode, (pix.width, pix.height), pix.samples_mv, "raw", mode, pix.stride, 1
    )
    try:
        return _pp_encode_pil_jpeg(image, quality, subsampling=subsampling, optimize=optimize)
    finally:
        image.close()
        del image


def _pp_pil_pnm_bytes(image):
    """Wrap a Pillow L/RGB image as uncompressed PGM/PPM for lossless MuPDF import."""
    code = "P5" if image.mode == "L" else "P6"
    header = f"{code}\n{image.width} {image.height}\n255\n".encode("ascii")
    return header + image.tobytes()


def _pp_shrunk_size(width, height, factor):
    """Match MuPDF Pixmap.shrink(factor) dimensions."""
    step = 1 << factor
    return (width + step - 1) // step, (height + step - 1) // step


def _pp_bitonal_png(pix):
    """Pack exact black/white samples in native code, reading samples once."""
    if pix.alpha or not pix.colorspace or pix.colorspace.n != 1:
        return None
    with Image.frombytes("L", (pix.width, pix.height), pix.samples) as image:
        with image.convert("1", dither=Image.Dither.NONE) as packed:
            data = io.BytesIO()
            packed.save(data, format="PNG")
            return data.getvalue()


def _pp_scan_image_kind(height, row_bytes, channels, read_strip, *, collect_gray=False):
    """Classify L/RGB raster strips as bitonal, gray, or color; optionally collect gray bytes."""
    if height <= 0 or row_bytes <= 0:
        return "bitonal", (b"" if collect_gray else None)
    bitonal = True
    gray_chunks = [] if (collect_gray and channels == 3) else None
    probe_rows = max(1, min(height, 4096 // max(1, row_bytes)))
    rows = max(1, 1_048_576 // max(1, row_bytes))
    y = 0
    while y < height:
        end = min(y + (probe_rows if y == 0 else rows), height)
        data = read_strip(y, end)
        if channels == 3:
            red = data[0::3]
            if red != data[1::3] or red != data[2::3]:
                return "color", None
            if gray_chunks is not None:
                gray_chunks.append(red)
            data = red
        elif channels != 1:
            return "color", None
        if bitonal and data.translate(None, b"\x00\xff"):
            bitonal = False
            if channels == 1:
                return "gray", None
        y = end
    kind = "bitonal" if bitonal else "gray"
    return kind, (b"".join(gray_chunks) if gray_chunks is not None else None)


def _pp_classify_strips(height, row_bytes, channels, read_strip):
    """Shared bounded strip scanner classifying L/RGB data as bitonal, gray, or color."""
    return _pp_scan_image_kind(height, row_bytes, channels, read_strip, collect_gray=False)[0]


def _pp_image_kind(pix):
    """Classify exact gray/bitonal content using bounded copies of pixel rows."""
    if pix.n not in (1, 3):
        return "color"
    samples = pix.samples_mv
    return _pp_classify_strips(
        pix.height,
        pix.stride,
        pix.n,
        lambda start, end: bytes(samples[start * pix.stride : end * pix.stride]),
    )


def _pp_pil_image_kind(image):
    """Classify Pillow L/RGB image as bitonal, gray, or color."""
    if image.mode not in ("L", "RGB"):
        return "color"
    channels = 1 if image.mode == "L" else 3
    w, h = image.size
    return _pp_classify_strips(
        h,
        w * channels,
        channels,
        lambda start, end: image.crop((0, start, w, end)).tobytes(),
    )


def _pp_pil_classify_and_gray(image):
    """Classify Pillow L/RGB image and extract L without LCMS2 when R==G==B."""
    if image.mode == "L":
        return _pp_pil_image_kind(image), image
    if image.mode != "RGB":
        return "color", image
    w, h = image.size
    kind, gray_bytes = _pp_scan_image_kind(
        h,
        w * 3,
        3,
        lambda start, end: image.crop((0, start, w, end)).tobytes(),
        collect_gray=True,
    )
    if kind == "color":
        return "color", image
    return kind, Image.frombytes("L", (w, h), gray_bytes)


def _pp_pix_classify_and_gray(pix):
    """Classify MuPDF Gray/RGB Pixmap and extract L without LCMS2 when R==G==B."""
    if pix.n == 1:
        return _pp_image_kind(pix), pix
    if pix.n != 3:
        return "color", pix
    samples = pix.samples_mv
    w, h, stride = pix.width, pix.height, pix.stride
    row_bytes = w * 3

    def read_strip(start, end):
        if stride == row_bytes:
            return bytes(samples[start * row_bytes : end * row_bytes])
        return b"".join(
            bytes(samples[r * stride : r * stride + row_bytes]) for r in range(start, end)
        )

    kind, gray_bytes = _pp_scan_image_kind(h, row_bytes, 3, read_strip, collect_gray=True)
    if kind == "color":
        return "color", pix
    return kind, pymupdf.Pixmap(pymupdf.csGRAY, w, h, gray_bytes, False)


def _pp_lossless_promising(source, width, height, channels, budget_bytes, *, stride=None):
    """Cheap zlib level-1 strip check before building a full Flate candidate PDF."""
    if budget_bytes <= 0:
        return False
    row_bytes = width * channels
    total = height * row_bytes
    if total <= _PP_MAX_SMALL_LOSSLESS_BYTES:
        return True
    is_pil = isinstance(source, Image.Image)
    stride = row_bytes if is_pil else (stride or row_bytes)
    strips = 4
    strip_rows = max(1, min(16, (98_304 // strips) // max(1, row_bytes)))
    if strip_rows * strips >= height:
        if is_pil:
            sample = source.tobytes()
        elif stride == row_bytes:
            sample = bytes(source[: height * stride])
        else:
            sample = b"".join(
                bytes(source[r * stride : r * stride + row_bytes]) for r in range(height)
            )
    else:
        span = height - strip_rows
        ys = sorted({round(span * i / (strips - 1)) for i in range(strips)})
        if is_pil:
            sample = b"".join(source.crop((0, y, width, y + strip_rows)).tobytes() for y in ys)
        elif stride == row_bytes:
            sample = b"".join(
                bytes(source[y * stride : (y + strip_rows) * stride]) for y in ys
            )
        else:
            sample = b"".join(
                bytes(source[r * stride : r * stride + row_bytes])
                for y in ys
                for r in range(y, y + strip_rows)
            )
    if not sample:
        return True
    compressed = zlib.compress(sample, level=1)
    estimated = len(compressed) * (total / len(sample))
    return estimated <= budget_bytes * 3.5


def _pp_image_storage(document, xref, include_mask=True):
    """Stored image bytes, including dictionaries and its optional soft mask."""
    refs = [xref]
    kind, mask = document.xref_get_key(xref, "SMask")
    if include_mask and kind == "xref":
        refs.append(int(mask.split()[0]))
    size = 0
    for ref in refs:
        data = document.xref_stream_raw(ref)
        if document.xref_get_key(ref, "Filter")[0] == "null":
            # save(deflate=True) also compresses pre-existing unfiltered data.
            data = zlib.compress(data)
        size += len(data) + len(document.xref_object(ref).encode("utf-8"))
    return size


def _pp_image_candidate(replacement=None, pdf=None, lossless=True):
    """Let the libraries build and save the candidate before comparing sizes."""
    with pymupdf.open(stream=pdf, filetype="pdf") if pdf else pymupdf.open() as probe:
        if pdf is None:
            page = probe.new_page()
            page.insert_image(page.rect, **replacement)
        encoded = probe.tobytes(**_PP_CANDIDATE_SAVE_OPTIONS)
    with pymupdf.open(stream=encoded, filetype="pdf") as saved:
        xref = saved[0].get_images()[0][0]
        size = _pp_image_storage(saved, xref)
    return {"pdf": encoded, "size": size, "lossless": lossless}


def _pp_apply_image_candidate(document, xref, candidate):
    """Replace a whole library-built image; never hand-edit /Image fields.

    Import the complete image and use the same documented xref_copy primitive
    used inside Page.replace_image, preserving every mask/codec reference.
    Import also avoids insert_image's digest cache returning the original xref
    for identical pixels, which would make replace_image copy an object onto
    itself. The serialized candidate is exactly what was size-checked.
    """
    pages = len(document)
    try:
        with pymupdf.open(stream=candidate["pdf"], filetype="pdf") as probe:
            document.insert_pdf(probe)
        new_xref = document[pages].get_images()[0][0]
        if new_xref != xref:
            document.xref_copy(new_xref, xref)
    finally:
        if len(document) > pages:
            document.delete_pages(from_page=pages, to_page=len(document) - 1)

def pp_open(job_id, input_path, settings_json):
    settings = json.loads(settings_json)
    source = pymupdf.open(input_path)
    output = pymupdf.open()
    try:
        sigflags = source.get_sigflags()
    except Exception:
        sigflags = -1
    try:
        markinfo = source.markinfo or {}
        tagged = bool(markinfo.get("Marked"))
    except Exception:
        tagged = False
    try:
        has_forms = bool(source.is_form_pdf)
    except Exception:
        has_forms = False
    try:
        has_annotations = bool(source.has_annots())
    except Exception:
        has_annotations = False
    try:
        has_links = bool(source.has_links())
    except Exception:
        has_links = False
    preserve_structure = has_forms or has_annotations
    _PP_JOBS[job_id] = {
        "source": source,
        "output": output,
        "settings": settings,
        "pages": len(source),
        "preserve_structure": preserve_structure,
        "rebuilt_pages": set(),
        "page_image_info": {},
        "page_raw_image_info": {},
        "page_text_sizes": {},
        "page_meaningful": {},
        "ocr_pages": {},
    }
    return json.dumps({
        "pages": len(source),
        "forceOriginal": sigflags == 3,
        "preserveStructure": preserve_structure,
        "hasForms": has_forms,
        "hasAnnotations": has_annotations,
        "hasLinks": has_links,
        "tagged": tagged,
        "oversizedPages": _pp_oversized_pages(source),
    })


def pp_open_helper(job_id, input_path, settings_json):
    """Open source read-only in a helper worker without scanning document metadata."""
    settings = json.loads(settings_json)
    source = pymupdf.open(input_path)
    _PP_JOBS[job_id] = {
        "source": source,
        "output": None,
        "settings": settings,
        "pages": len(source),
        "preserve_structure": False,
        "rebuilt_pages": set(),
        "page_image_info": {},
        "page_raw_image_info": {},
        "page_text_sizes": {},
        "page_meaningful": {},
        "ocr_pages": {},
    }
    return True


def _pp_plan_images(document, dpi, *, job=None):
    """
    Inspect supported rasters once, retaining their lowest placement DPI.
    Unsupported encodings, stencil masks and special colour spaces stay intact.
    """
    images = {}
    mask_xrefs = set()
    mask_owners = {}
    embedded = 0
    rebuilt = job.get("rebuilt_pages", set()) if job is not None else set()
    cached_info = job.get("page_image_info", {}) if job is not None else {}
    cached_meaningful = job.get("page_meaningful", {}) if job is not None else {}
    cached_text_sizes = job.setdefault("page_text_sizes", {}) if job is not None else {}
    # Inspect every placement before replacing anything: replacement is global,
    # and a shared image must retain enough pixels for its largest placement.
    for page in document:
        pno = page.number
        if pno in rebuilt:
            continue
        page_images = page.get_images(full=True)
        if not page_images:
            continue
        ts = cached_text_sizes.get(pno)
        meaningful = cached_meaningful.get(pno)
        if ts is None and (meaningful is None or meaningful >= 40):
            try:
                ts = _pp_native_text_sizes(page)
            except Exception:
                ts = None
            else:
                if job is not None:
                    cached_text_sizes[pno] = ts
        page_scale = _pp_page_dpi_scale(
            page,
            text_sizes=ts,
            meaningful=meaningful,
        )
        dpis_by_key = {}
        entries = cached_info.get(pno)
        if entries is None:
            entries = [
                (
                    info["width"],
                    info["height"],
                    info["bpc"],
                    bool(info["has-mask"]),
                    math.hypot(info["transform"][0], info["transform"][1]),
                    math.hypot(info["transform"][2], info["transform"][3]),
                )
                for info in page.get_image_info(xrefs=False)
            ]
        for w_px, h_px, bpc, has_mask, disp_w, disp_h in entries:
            if disp_w > 0 and disp_h > 0:
                key = (w_px, h_px, bpc, has_mask)
                dpis_by_key.setdefault(key, []).append(
                    min(w_px * 72 / disp_w / page_scale, h_px * 72 / disp_h / page_scale)
                )
        for image in page_images:
            embedded += 1
            xref, smask = image[:2]
            if smask:
                mask_xrefs.add(smask)
                mask_owners.setdefault(smask, set()).add(xref)
            # Newly inserted PNGs may be stored as uncompressed PDF samples.
            supported = image[8] in ("", "FlateDecode", "LZWDecode", "RunLengthDecode",
                                    "DCTDecode", "CCITTFaxDecode")
            if xref <= 0 or not supported:
                continue
            if xref not in images:
                if image[5] not in ("DeviceRGB", "DeviceGray", "ICCBased", "DeviceCMYK"):
                    continue
                # Matte requires unblending colours before changing the mask.
                if smask and document.xref_get_key(smask, "Matte")[0] != "null":
                    continue
                # Explicit /Mask and stencil masks need different treatment from
                # /SMask. Preserve those images rather than discard transparency.
                if document.xref_get_key(xref, "Mask")[0] != "null":
                    continue
                if document.xref_get_key(xref, "ImageMask")[1] == "true":
                    continue
                images[xref] = {"xref": xref, "page": pno, "smask": smask,
                                "dpi": math.inf, "pixels": image[2] * image[3]}
            key = (image[2], image[3], image[4], bool(smask))
            dpis = dpis_by_key.get(key)
            if dpis:
                images[xref]["dpi"] = min(images[xref]["dpi"], min(dpis))

    # A soft mask only surfaces on the page that uses it, so eligibility can
    # only be decided once every page has been walked.
    # Resolution gates resizing, not recompression: even low-DPI JPEGs can
    # contain substantial savings without changing their pixel dimensions.
    eligible = [
        info for xref, info in images.items()
        if xref not in mask_xrefs
        and math.isfinite(info["dpi"])
    ]
    for info in eligible:
        info["shared_mask"] = len(mask_owners.get(info["smask"], ())) > 1
    return {"images": eligible, "embedded": embedded}


def _pp_gray_extrema(pix):
    """Return (min, max) grayscale sample values zero-copy via Pillow."""
    if not pix.width or not pix.height:
        return 0, 255
    im = Image.frombuffer(
        "L", (pix.width, pix.height), pix.samples_mv, "raw", "L", pix.stride, 1
    )
    try:
        return im.getextrema()
    finally:
        im.close()
        del im


def _pp_page_dpi_scale(page, text_sizes=None, meaningful=None):
    """Reading-scale factor for pages built in oversized PDF coordinates."""
    if meaningful is not None and meaningful < 40:
        return 1.0
    try:
        dominant, small, count = text_sizes if text_sizes is not None else _pp_native_text_sizes(page)
    except Exception:
        return 1.0
    if dominant is None or count < 40:
        return 1.0
    text_dpi = max(16 / dominant, 14 / small) * 72
    return text_dpi / 96.0 if text_dpi <= 48 else 1.0


def _pp_is_smooth_translucent(pix, mask, factor):
    """Verify via bounded strips that extra shrinking preserves a faint layer."""
    step = 1 << factor
    w, h = mask.width, mask.height
    if w // step < 32 or h // step < 32:
        return False
    strip_h = max(step * 4, (min(h, 64) // step) * step)
    if h <= strip_h * 5:
        ys = [0]
        strip_h = (h // step) * step
    else:
        span = h - strip_h
        ys = sorted({round(span * frac) for frac in (0.0, 0.25, 0.5, 0.75, 1.0)})
    if strip_h < step:
        return False
    m_mv = mask.samples_mv
    c_mv = pix.samples_mv
    c_mode = "L" if pix.n == 1 else "RGB"
    sw = (w // step) * step
    for y0 in ys:
        sh = ((min(h, y0 + strip_h) - y0) // step) * step
        if sh < step:
            continue
        if mask.stride == w:
            m_bytes = bytes(m_mv[y0 * mask.stride : (y0 + sh) * mask.stride])
        else:
            m_bytes = b"".join(
                bytes(m_mv[r * mask.stride : r * mask.stride + w])
                for r in range(y0, y0 + sh)
            )
        if pix.stride == w * pix.n:
            c_bytes = bytes(c_mv[y0 * pix.stride : (y0 + sh) * pix.stride])
        else:
            c_bytes = b"".join(
                bytes(c_mv[r * pix.stride : r * pix.stride + w * pix.n])
                for r in range(y0, y0 + sh)
            )
        with Image.frombytes("L", (w, sh), m_bytes) as mim_raw:
            mim = mim_raw.crop((0, 0, sw, sh)) if sw != w else mim_raw
            up_m = (
                mim.resize((sw // step, sh // step), Image.Resampling.BILINEAR)
                .resize((sw, sh), Image.Resampling.BILINEAR)
            )
            mdiff = ImageChops.difference(mim, up_m)
            if mdiff.getextrema()[1] > 6 or sum(mdiff.histogram()[4:]) / (sw * sh) > 0.005:
                return False
            with Image.frombytes(c_mode, (w, sh), c_bytes) as cim_raw:
                cim = cim_raw.crop((0, 0, sw, sh)) if sw != w else cim_raw
                if c_mode == "L":
                    pre = ImageChops.multiply(cim, mim)
                else:
                    pre = Image.merge("RGB", [ImageChops.multiply(b, mim) for b in cim.split()])
                up_c = (
                    pre.resize((sw // step, sh // step), Image.Resampling.BILINEAR)
                    .resize((sw, sh), Image.Resampling.BILINEAR)
                )
                cdiff = ImageChops.difference(pre, up_c)
                for band in cdiff.split():
                    if band.getextrema()[1] > 4 or sum(band.histogram()[3:]) / (sw * sh) > 0.005:
                        return False
    return True


def _pp_fast_smooth_factor_pil(im, mask_im, base_factor):
    """Find highest smooth translucent factor in [base_factor+1 .. min(base_factor+2, 3)]."""
    w, h = mask_im.size
    candidates = [
        f
        for f in range(min(base_factor + 2, 3), base_factor, -1)
        if (w >> f) >= 32 and (h >> f) >= 32
    ]
    if not candidates:
        return base_factor
    max_step = 1 << candidates[0]
    strip_h = max(max_step * 4, (min(h, 64) // max_step) * max_step)
    if h <= strip_h * 5:
        ys = [0]
        strip_h = (h // max_step) * max_step
    else:
        span = h - strip_h
        ys = sorted({round(span * frac) for frac in (0.0, 0.25, 0.5, 0.75, 1.0)})
    if strip_h < max_step:
        return base_factor
    m_strips = []
    for y0 in ys:
        sh = min(h, y0 + strip_h) - y0
        if sh >= max_step:
            m_strips.append((y0, sh, mask_im.crop((0, y0, w, y0 + sh))))
    c_strips = None
    try:
        for f in candidates:
            step = 1 << f
            sw = (w // step) * step
            ok = True
            for _y0, sh_raw, m_raw in m_strips:
                sh = (sh_raw // step) * step
                mim = m_raw.crop((0, 0, sw, sh)) if (sw != w or sh != sh_raw) else m_raw
                up_m = mim.resize((sw // step, sh // step), Image.Resampling.BILINEAR).resize(
                    (sw, sh), Image.Resampling.BILINEAR
                )
                mdiff = ImageChops.difference(mim, up_m)
                if mdiff.getextrema()[1] > 6 or sum(mdiff.histogram()[4:]) / (sw * sh) > 0.005:
                    ok = False
                    break
            if not ok:
                continue
            if c_strips is None:
                c_strips = [
                    (y0, sh_raw, im.crop((0, y0, w, y0 + sh_raw))) for y0, sh_raw, _ in m_strips
                ]
            for (_y0, sh_raw, m_raw), (_, _, c_raw) in zip(m_strips, c_strips):
                sh = (sh_raw // step) * step
                mim = m_raw.crop((0, 0, sw, sh)) if (sw != w or sh != sh_raw) else m_raw
                cim = c_raw.crop((0, 0, sw, sh)) if (sw != w or sh != sh_raw) else c_raw
                if cim.mode == "L":
                    pre = ImageChops.multiply(cim, mim)
                else:
                    pre = Image.merge("RGB", [ImageChops.multiply(b, mim) for b in cim.split()])
                up_c = pre.resize((sw // step, sh // step), Image.Resampling.BILINEAR).resize(
                    (sw, sh), Image.Resampling.BILINEAR
                )
                cdiff = ImageChops.difference(pre, up_c)
                for band in cdiff.split():
                    if band.getextrema()[1] > 4 or sum(band.histogram()[3:]) / (sw * sh) > 0.005:
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                return f
    finally:
        for _y0, _sh, s in m_strips:
            s.close()
        if c_strips is not None:
            for _y0, _sh, s in c_strips:
                s.close()
    return base_factor


def _pp_icc_profile_stream(document, cs_key):
    """Return (icc_xref, stream_bytes) for an /ICCBased ColorSpace, or None."""
    if not cs_key:
        return None
    try:
        obj = (
            document.xref_object(int(cs_key.split()[0]))
            if cs_key.endswith(" R")
            else cs_key
        )
        parts = obj.replace("[", " ").replace("]", " ").split()
        if len(parts) >= 2 and parts[0] == "/ICCBased":
            icc_xref = int(parts[1])
            return icc_xref, document.xref_stream(icc_xref)
    except Exception:
        return None
    return None


def _pp_is_srgb_colorspace(document, cs_key, cache=None):
    """Return True if cs_key maps RGB/Gray values identically to sRGB."""
    if cs_key in ("/DeviceRGB", "/DeviceGray"):
        return True
    if cache is not None and cs_key in cache:
        return cache[cs_key]
    ok = False
    icc = _pp_icc_profile_stream(document, cs_key)
    if icc is not None:
        icc_xref, icc_bytes = icc
        try:
            if document.xref_get_key(icc_xref, "N")[1] == "3" and len(icc_bytes) >= 128:
                with pymupdf.open() as probe:
                    p_xref = probe.get_new_xref()
                    probe.update_object(p_xref, "<</N 3>>")
                    probe.update_stream(p_xref, icc_bytes)
                    cs_arr = probe.get_new_xref()
                    probe.update_object(cs_arr, f"[/ICCBased {p_xref} 0 R]")
                    rgb = bytes(
                        c
                        for r in (0, 128, 255)
                        for g in (0, 128, 255)
                        for b in (0, 128, 255)
                        for c in (r, g, b)
                    )
                    im_xref = probe.get_new_xref()
                    probe.update_object(
                        im_xref,
                        f"<</Type/XObject/Subtype/Image/Width 27/Height 1/BitsPerComponent 8/ColorSpace {cs_arr} 0 R/Length {len(rgb)}>>",
                    )
                    probe.update_stream(im_xref, rgb)
                    pix = pymupdf.Pixmap(probe, im_xref)
                    conv = pymupdf.Pixmap(pymupdf.csRGB, pix)
                    ok = max(abs(a - b) for a, b in zip(rgb, conv.samples)) <= 1
        except Exception:
            ok = False
    if cache is not None:
        cache[cs_key] = ok
    return ok


def _pp_image_cache_key(document, info, dpi):
    """Content and placement key so duplicate streams reuse rewritten candidates."""
    if info.get("shared_mask"):
        return None
    xref = info["xref"]
    smask = info["smask"]
    effective_dpi = info["dpi"]
    factor = 0
    threshold = max(int(dpi) + 1, round(int(dpi) * 1.15))
    if effective_dpi >= threshold:
        while effective_dpi / (2 ** (factor + 1)) > dpi:
            factor += 1

    def sig(ref):
        cs_key = document.xref_get_key(ref, "ColorSpace")[1]
        icc = _pp_icc_profile_stream(document, cs_key)
        cs_sig = (
            ("ICCBased", hashlib.blake2b(icc[1], digest_size=16).digest())
            if icc is not None
            else cs_key
        )
        return (
            document.xref_get_key(ref, "Width")[1],
            document.xref_get_key(ref, "Height")[1],
            document.xref_get_key(ref, "BitsPerComponent")[1],
            cs_sig,
            document.xref_get_key(ref, "Filter")[1].replace(" ", ""),
            document.xref_get_key(ref, "Decode")[1],
            document.xref_get_key(ref, "DecodeParms")[1],
            hashlib.blake2b(document.xref_stream_raw(ref), digest_size=16).digest(),
        )

    return (factor, sig(xref), sig(smask) if smask else None)


def _pp_try_srgb_jpeg_candidate(
    document, info, factor, original_size, quality, raw_jpeg_passthrough, consider
):
    """Fast Pillow libjpeg-turbo path for opaque and masked sRGB/Gray JPEGs.

    Returns 'done', 'abort' (e.g. mismatched mask), or 'fallback' (bitonal/unsupported mode).
    """
    xref = info["xref"]
    mask_pix = None
    mask_im = None
    mask_bytes = 0
    max_alpha = 255
    dropped_opaque_mask = False
    try:
        if info["smask"]:
            mask_pix = pymupdf.Pixmap(document, info["smask"])
            orig_w = int(document.xref_get_key(xref, "Width")[1])
            orig_h = int(document.xref_get_key(xref, "Height")[1])
            if (mask_pix.width, mask_pix.height) != (orig_w, orig_h) or mask_pix.n != 1:
                return "abort"
            mask_bytes = _pp_stream_length(document, info["smask"])
            mask_im = Image.frombuffer(
                "L", (mask_pix.width, mask_pix.height), mask_pix.samples_mv, "raw", "L", mask_pix.stride, 1
            )
            min_alpha, max_alpha = mask_im.getextrema()
            if min_alpha == 255:
                mask_im.close()
                del mask_im
                mask_im = None
                del mask_pix
                mask_pix = None
                dropped_opaque_mask = True

        raw_stream = document.xref_stream_raw(xref)
        with Image.open(io.BytesIO(raw_stream)) as opened_im:
            if opened_im.mode not in ("RGB", "L"):
                return "fallback"
            orig_w, orig_h = opened_im.size
            orig_pixels = orig_w * orig_h
            im = opened_im
            im_owned = False
            try:
                if mask_im is None:
                    if factor > 0:
                        tw, th = _pp_shrunk_size(orig_w, orig_h, factor)
                        im.draft(im.mode, (max(1, orig_w >> factor), max(1, orig_h >> factor)))
                        im.load()
                        if im.size != (tw, th):
                            next_im = (
                                im.reduce(1 << factor)
                                if im.size == (orig_w, orig_h)
                                else im.resize((tw, th), Image.Resampling.BOX)
                            )
                            im = next_im
                            im_owned = True
                    else:
                        im.load()
                    image_kind, cls_im = _pp_pil_classify_and_gray(im)
                    if cls_im is not im:
                        if im_owned:
                            im.close()
                        im = cls_im
                        im_owned = True
                    if image_kind == "bitonal":
                        return "fallback"
                    preserve_chroma = not factor and dropped_opaque_mask and raw_jpeg_passthrough
                    if preserve_chroma:
                        consider(_pp_image_candidate({"stream": raw_stream}))
                    jpeg_bytes = _pp_encode_pil_jpeg(
                        im, quality, subsampling=0 if preserve_chroma else 2, optimize=False
                    )
                    if len(jpeg_bytes) + 32 < original_size:
                        consider(_pp_image_candidate({"stream": jpeg_bytes}, lossless=False))
                    if im.width * im.height <= _PP_MAX_CODEC_PIXELS:
                        channels = 1 if im.mode == "L" else 3
                        best_cand = consider(None)
                        budget = (
                            min(original_size - 32, best_cand["size"] * 1.10)
                            if best_cand
                            else original_size - 32
                        )
                        if _pp_lossless_promising(im, im.width, im.height, channels, budget):
                            consider(
                                _pp_image_candidate(
                                    {"stream": _pp_pil_pnm_bytes(im)}, lossless=True
                                )
                            )
                    return "done"

                # Masked >24 MP non-smooth cutout: draft-decode JPEG + reduce mask.
                if (
                    orig_pixels > _PP_MAX_CODEC_PIXELS
                    and factor > 0
                    and not (max_alpha <= 48 and mask_bytes >= 65_536)
                ):
                    tw, th = _pp_shrunk_size(orig_w, orig_h, factor)
                    im.draft(im.mode, (max(1, orig_w >> factor), max(1, orig_h >> factor)))
                    im.load()
                    if im.size != (tw, th):
                        im = (
                            im.reduce(1 << factor)
                            if im.size == (orig_w, orig_h)
                            else im.resize((tw, th), Image.Resampling.BOX)
                        )
                        im_owned = True
                    image_kind, cls_im = _pp_pil_classify_and_gray(im)
                    if cls_im is not im:
                        if im_owned:
                            im.close()
                        im = cls_im
                        im_owned = True
                    if image_kind == "bitonal":
                        return "fallback"
                    with mask_im.reduce(1 << factor) as alpha_out:
                        alpha_pgm = (
                            f"P5\n{alpha_out.width} {alpha_out.height}\n255\n".encode("ascii")
                            + alpha_out.tobytes()
                        )
                    jb = _pp_encode_pil_jpeg(im, quality, subsampling=0, optimize=False)
                    consider(_pp_image_candidate({"stream": jb, "mask": alpha_pgm}, lossless=False))
                    if tw * th <= _PP_MAX_CODEC_PIXELS:
                        channels = 1 if im.mode == "L" else 3
                        best_cand = consider(None)
                        budget = (
                            min(original_size - 32, best_cand["size"] * 1.10)
                            if best_cand
                            else original_size - 32
                        )
                        if _pp_lossless_promising(im, tw, th, channels, budget):
                            consider(
                                _pp_image_candidate(
                                    {"stream": _pp_pil_pnm_bytes(im), "mask": alpha_pgm},
                                    lossless=True,
                                )
                            )
                    return "done"

                # Full-resolution masked sRGB JPEG: decode + optional smooth check + reduce/premul.
                im.load()
                image_kind, cls_im = _pp_pil_classify_and_gray(im)
                if cls_im is not im:
                    if im_owned:
                        im.close()
                    im = cls_im
                    im_owned = True
                if image_kind == "bitonal":
                    factor = 0
                elif max_alpha <= 48 and mask_bytes >= 65_536:
                    factor = _pp_fast_smooth_factor_pil(im, mask_im, factor)

                if factor > 0:
                    step = 1 << factor
                    if orig_pixels <= _PP_MAX_CODEC_PIXELS:
                        if im.mode == "L":
                            merged = Image.merge("LA", (im, mask_im))
                            premul = merged.convert("La")
                            merged.close()
                            shrunk = premul.reduce(step)
                            premul.close()
                            straight = shrunk.convert("LA")
                            shrunk.close()
                            color_out = straight.getchannel(0)
                            alpha_out = straight.getchannel(1)
                            straight.close()
                        else:
                            merged = Image.merge("RGBA", (*im.split(), mask_im))
                            premul = merged.convert("RGBa")
                            merged.close()
                            shrunk = premul.reduce(step)
                            premul.close()
                            straight = shrunk.convert("RGBA")
                            shrunk.close()
                            color_out = straight.convert("RGB")
                            alpha_out = straight.getchannel(3)
                            straight.close()
                    else:
                        color_out = im.reduce(step)
                        alpha_out = mask_im.reduce(step)
                    try:
                        tw, th = color_out.size
                        alpha_pgm = (
                            f"P5\n{tw} {th}\n255\n".encode("ascii") + alpha_out.tobytes()
                        )
                        if image_kind != "bitonal" and (
                            orig_pixels > _PP_MAX_CODEC_PIXELS or tw * th <= _PP_MAX_CODEC_PIXELS
                        ):
                            jb = _pp_encode_pil_jpeg(
                                color_out, quality, subsampling=0, optimize=False
                            )
                            consider(
                                _pp_image_candidate(
                                    {"stream": jb, "mask": alpha_pgm}, lossless=False
                                )
                            )
                        if tw * th <= _PP_MAX_CODEC_PIXELS:
                            channels = 1 if color_out.mode == "L" else 3
                            best_cand = consider(None)
                            budget = (
                                min(original_size - 32, best_cand["size"] * 1.10)
                                if best_cand
                                else original_size - 32
                            )
                            if image_kind == "bitonal" or _pp_lossless_promising(
                                color_out, tw, th, channels, budget
                            ):
                                consider(
                                    _pp_image_candidate(
                                        {
                                            "stream": _pp_pil_pnm_bytes(color_out),
                                            "mask": alpha_pgm,
                                        },
                                        lossless=True,
                                    )
                                )
                    finally:
                        color_out.close()
                        alpha_out.close()
                    return "done"

                alpha_pgm = f"P5\n{orig_w} {orig_h}\n255\n".encode("ascii") + mask_im.tobytes()
                if raw_jpeg_passthrough:
                    consider(_pp_image_candidate({"stream": raw_stream, "mask": alpha_pgm}))
                if image_kind != "bitonal":
                    jb = _pp_encode_pil_jpeg(im, quality, subsampling=0, optimize=False)
                    if len(jb) + 32 < original_size:
                        consider(
                            _pp_image_candidate({"stream": jb, "mask": alpha_pgm}, lossless=False)
                        )
                if orig_pixels <= _PP_MAX_CODEC_PIXELS:
                    channels = 1 if im.mode == "L" else 3
                    best_cand = consider(None)
                    budget = (
                        min(original_size - 32, best_cand["size"] * 1.10)
                        if best_cand
                        else original_size - 32
                    )
                    if image_kind == "bitonal" or _pp_lossless_promising(
                        im, orig_w, orig_h, channels, budget
                    ):
                        consider(
                            _pp_image_candidate(
                                {"stream": _pp_pil_pnm_bytes(im), "mask": alpha_pgm},
                                lossless=True,
                            )
                        )
                return "done"
            finally:
                if im_owned:
                    im.close()
    finally:
        if mask_im is not None:
            mask_im.close()
            del mask_im
        if mask_pix is not None:
            del mask_pix
    return "fallback"


def _pp_compute_image_candidate(document, info, dpi, quality, *, srgb_cache=None):
    """Compute the smallest winning candidate PDF for one planned raster, or None."""
    xref = info["xref"]
    effective_dpi = info["dpi"]
    orig_filter = document.xref_get_key(xref, "Filter")[1].replace(" ", "")
    orig_colorspace = document.xref_get_key(xref, "ColorSpace")[1]
    orig_decode = document.xref_get_key(xref, "Decode")[0]
    is_dct = orig_filter in ("/DCTDecode", "[/DCTDecode]") and orig_decode == "null"
    raw_jpeg_passthrough = is_dct and orig_colorspace in ("/DeviceRGB", "/DeviceGray")
    srgb_jpeg = is_dct and _pp_is_srgb_colorspace(document, orig_colorspace, srgb_cache)
    factor = 0
    threshold = max(int(dpi) + 1, round(int(dpi) * 1.15))
    if effective_dpi >= threshold:
        while effective_dpi / (2 ** (factor + 1)) > dpi:
            factor += 1
    original_size = _pp_image_storage(document, xref,
                                      include_mask=not info.get("shared_mask", False))
    # Only retain the best candidate, keeping transient memory bounded.
    best = None

    def consider(candidate):
        nonlocal best
        if candidate is None:
            return best
        # Dictionary/compression bookkeeping differs slightly between saves.
        if candidate["size"] + 32 >= original_size:
            return best
        if best is None:
            best = candidate
        elif candidate["lossless"] == best["lossless"]:
            if candidate["size"] < best["size"]:
                best = candidate
        elif candidate["lossless"]:
            if candidate["size"] <= best["size"] * 1.10:
                best = candidate
        elif candidate["size"] * 1.10 < best["size"]:
            best = candidate
        return best

    if srgb_jpeg:
        try:
            outcome = _pp_try_srgb_jpeg_candidate(
                document, info, factor, original_size, quality, raw_jpeg_passthrough, consider
            )
            if outcome == "abort":
                return None
            if outcome == "done":
                return best
        except Exception:
            best = None

    pix = pymupdf.Pixmap(document, xref)
    if pix.colorspace is None or pix.alpha:
        # Embedded alpha needs separate treatment (e.g. JPEG 2000).
        return None
    # Resolve ICC / CMYK colours before classification, retaining grayscale.
    pix = pymupdf.Pixmap(pymupdf.csGRAY if pix.colorspace.n == 1 else pymupdf.csRGB, pix)
    image_kind, pix = _pp_pix_classify_and_gray(pix)
    mask = None
    mask_bytes = 0
    max_alpha = 255
    dropped_opaque_mask = False
    if info["smask"]:
        mask = pymupdf.Pixmap(document, info["smask"])
        if (mask.width, mask.height) != (pix.width, pix.height) or mask.n != 1:
            return None
        mask_bytes = _pp_stream_length(document, info["smask"])
        min_alpha, max_alpha = _pp_gray_extrema(mask)
        if min_alpha == 255:
            mask = None
            dropped_opaque_mask = True
    # Keep black/white line art at its original resolution and never threshold
    # or dither continuous grayscale into a scan codec.
    if image_kind == "bitonal":
        factor = 0
    # Smooth faint translucent layers (e.g. blurred shadows or glows) can shrink
    # further when bounded strip sampling confirms negligible visible error.
    if mask is not None and image_kind != "bitonal" and max_alpha <= 48 and mask_bytes >= 65_536:
        for candidate_factor in range(factor + 1, min(factor + 3, 4)):
            if _pp_is_smooth_translucent(pix, mask, candidate_factor):
                factor = candidate_factor
            else:
                break

    orig_pixels = pix.width * pix.height
    if mask is not None:
        if factor:
            if orig_pixels <= _PP_MAX_CODEC_PIXELS:
                # Premultiply before shrinking to avoid coloured fringes at alpha
                # edges; Pillow C conversion restores straight colour for JPEG encoding.
                combined = pymupdf.Pixmap(pix, mask)
                combined.shrink(factor)
                cw, ch = combined.width, combined.height
                premul_mode = "La" if pix.colorspace.n == 1 else "RGBa"
                straight_mode = "LA" if pix.colorspace.n == 1 else "RGBA"
                premul = Image.frombuffer(
                    premul_mode, (cw, ch), combined.samples_mv, "raw", premul_mode, combined.stride, 1
                )
                try:
                    rgba = premul.convert(straight_mode)
                finally:
                    premul.close()
                    del premul
                del combined
                try:
                    alpha_pgm = (
                        f"P5\n{cw} {ch}\n255\n".encode("ascii") + rgba.getchannel("A").tobytes()
                    )
                    color_mode = "L" if image_kind == "gray" else "RGB"
                    with rgba.convert(color_mode) as color:
                        if image_kind != "bitonal" and cw * ch <= _PP_MAX_CODEC_PIXELS:
                            # Full chroma is deliberate, unlike the opaque paths that
                            # use 4:2:0. Straight colour is meaningless where alpha is
                            # zero, and a 4:2:0 sample straddling the boundary mixes it
                            # into visible edge pixels, rimming the cut-out.
                            jpeg_bytes = _pp_encode_pil_jpeg(
                                color, quality, subsampling=0, optimize=False
                            )
                            consider(
                                _pp_image_candidate(
                                    {"stream": jpeg_bytes, "mask": alpha_pgm}, lossless=False
                                )
                            )
                        budget = (
                            min(original_size - 32, best["size"] * 1.10)
                            if best
                            else original_size - 32
                        )
                        channels = 1 if color_mode == "L" else 3
                        if image_kind == "bitonal" or _pp_lossless_promising(
                            color, cw, ch, channels, budget
                        ):
                            consider(
                                _pp_image_candidate(
                                    {"stream": _pp_pil_pnm_bytes(color), "mask": alpha_pgm},
                                    lossless=True,
                                )
                            )
                finally:
                    rgba.close()
            else:
                # Avoid allocating a >96 MB RGBA buffer on >24 MP masked layers.
                pix = pymupdf.Pixmap(pix, 0)
                pix.shrink(factor)
                mask = pymupdf.Pixmap(mask, 0)
                mask.shrink(factor)
                alpha = mask.tobytes("pgm")
                if image_kind != "bitonal":
                    color_stream = _pp_encode_jpeg(pix, quality, subsampling=0, optimize=False)
                    consider(
                        _pp_image_candidate({"stream": color_stream, "mask": alpha}, lossless=False)
                    )
                if pix.width * pix.height <= _PP_MAX_CODEC_PIXELS:
                    budget = (
                        min(original_size - 32, best["size"] * 1.10)
                        if best
                        else original_size - 32
                    )
                    if image_kind == "bitonal" or _pp_lossless_promising(
                        pix.samples_mv, pix.width, pix.height, pix.n, budget, stride=pix.stride
                    ):
                        consider(
                            _pp_image_candidate(
                                {
                                    "stream": pix.tobytes("pgm" if pix.n == 1 else "ppm"),
                                    "mask": alpha,
                                }
                            )
                        )
        else:
            # Keeping masks separate preserves exact alpha samples without a
            # premultiply/unpremultiply round trip when no resizing is needed.
            alpha = mask.tobytes("pgm")
            if raw_jpeg_passthrough:
                consider(_pp_image_candidate({"stream": document.xref_stream_raw(xref),
                                               "mask": alpha}))
            if image_kind != "bitonal":
                consider(
                    _pp_image_candidate(
                        {
                            "stream": _pp_encode_jpeg(pix, quality, subsampling=0, optimize=False),
                            "mask": alpha,
                        },
                        lossless=False,
                    )
                )
            if orig_pixels <= _PP_MAX_CODEC_PIXELS:
                budget = (
                    min(original_size - 32, best["size"] * 1.10)
                    if best
                    else original_size - 32
                )
                if image_kind == "bitonal" or _pp_lossless_promising(
                    pix.samples_mv, pix.width, pix.height, pix.n, budget, stride=pix.stride
                ):
                    consider(
                        _pp_image_candidate(
                            {
                                "stream": pix.tobytes("pgm" if pix.n == 1 else "ppm"),
                                "mask": alpha,
                            }
                        )
                    )
    elif image_kind == "bitonal":
        if orig_pixels > _PP_MAX_CODEC_PIXELS:
            return None
        gray = Image.frombuffer(
            "L", (pix.width, pix.height), pix.samples_mv, "raw", "L", pix.stride, 1
        )
        try:
            with gray.convert("1", dither=Image.Dither.NONE) as packed:
                if features.check("libtiff"):
                    # Pillow's PDF writer builds a complete CCITT Group 4 image.
                    # Importing a TIFF instead would decode it back to raw bits.
                    fax = io.BytesIO()
                    packed.save(fax, format="PDF")
                    consider(_pp_image_candidate(pdf=fax.getvalue()))
                    budget = (
                        min(original_size - 32, best["size"])
                        if best
                        else original_size - 32
                    )
                    packed_bytes = packed.tobytes()
                    try_flate = (
                        len(packed_bytes) <= _PP_MAX_SMALL_LOSSLESS_BYTES
                        or len(zlib.compress(packed_bytes, level=1)) <= budget * 1.5
                    )
                else:
                    try_flate = True
                if try_flate:
                    pbm = io.BytesIO()
                    packed.save(pbm, format="PPM")
                    consider(_pp_image_candidate({"stream": pbm.getvalue()}))
        finally:
            gray.close()
            del gray
    else:
        if factor:
            # A fresh pixmap avoids stale samples views in older PyMuPDF.
            pix = pymupdf.Pixmap(pix, 0)
            pix.shrink(factor)
        preserve_chroma = not factor and dropped_opaque_mask and raw_jpeg_passthrough
        if preserve_chroma:
            consider(_pp_image_candidate({"stream": document.xref_stream_raw(xref)}))
        jpeg_bytes = _pp_encode_jpeg(
            pix, quality, subsampling=0 if preserve_chroma else 2, optimize=False
        )
        if len(jpeg_bytes) + 32 < original_size:
            consider(_pp_image_candidate({"stream": jpeg_bytes}, lossless=False))
        if pix.width * pix.height <= _PP_MAX_CODEC_PIXELS:
            budget = (
                min(original_size - 32, best["size"] * 1.10)
                if best
                else original_size - 32
            )
            if _pp_lossless_promising(
                pix.samples_mv, pix.width, pix.height, pix.n, budget, stride=pix.stride
            ):
                consider(_pp_image_candidate({"pixmap": pix}))
    del pix, mask
    return best


def _pp_rewrite_image(document, info, dpi, quality, cache=None, srgb_cache=None):
    """Shrink and recompress one planned raster. False means it was left alone."""
    xref = info["xref"]
    cache_key = None
    if cache is not None:
        cache_key = _pp_image_cache_key(document, info, dpi)
        if cache_key is not None and cache_key in cache:
            cached_xref = cache[cache_key]
            if cached_xref is None:
                return False
            document.xref_copy(cached_xref, xref)
            return True
    best = _pp_compute_image_candidate(document, info, dpi, quality, srgb_cache=srgb_cache)
    if best is None:
        if cache is not None and cache_key is not None:
            cache[cache_key] = None
        return False
    _pp_apply_image_candidate(document, xref, best)
    if cache is not None and cache_key is not None:
        cache[cache_key] = xref
    return True


def _pp_downsample_images(document, dpi, quality):
    """Rewrite supported shared rasters individually, preserving the DPI floor.

    Avoid Document.rewrite_images entirely: MuPDF issue 709168 / PyMuPDF #4918
    can trap the WebAssembly runtime while traversing shared images, including
    JPEGs. Unsupported images remain unchanged; text and vectors stay intact.
    """
    cache = {}
    srgb_cache = {}
    for info in _pp_plan_images(document, dpi)["images"]:
        _pp_rewrite_image(document, info, dpi, quality, cache=cache, srgb_cache=srgb_cache)
        pymupdf.TOOLS.store_shrink(100)


def _pp_copy_page_links(source_page, target_page):
    copied = 0
    skipped = 0
    for link in source_page.get_links():
        try:
            if link.get("kind") == pymupdf.LINK_NAMED:
                skipped += 1
                continue
            target_page.insert_link(link)
            copied += 1
        except Exception:
            skipped += 1
    return copied, skipped

def _pp_flatten_grid(page, zoom):
    width = math.ceil(page.rect.width * zoom)
    height = math.ceil(page.rect.height * zoom)
    columns = max(1, math.ceil(width / _PP_MAX_RENDER_EDGE))
    rows = max(1, math.ceil(height / _PP_MAX_RENDER_EDGE))
    # Divisions are made on integer pixel boundaries, so edge tiles can be
    # shorter without stretching the rest of the image.
    while math.ceil(width / columns) * math.ceil(height / rows) > _PP_MAX_FLATTEN_PIXELS:
        if width / columns >= height / rows:
            columns += 1
        else:
            rows += 1
    return columns, rows


def _pp_flatten_clip(page, zoom, columns, rows, index):
    width = math.ceil(page.rect.width * zoom)
    height = math.ceil(page.rect.height * zoom)
    y, x = divmod(index, columns)
    return pymupdf.Rect((width * x // columns) / zoom, (height * y // rows) / zoom,
                        (width * (x + 1) // columns) / zoom,
                        (height * (y + 1) // rows) / zoom) & page.rect


def _pp_append_printed_page(source_page, target_document, dpi, quality):
    """Render one malformed page as JPEG tiles and restore selectable text."""
    zoom = float(dpi) / 72.0
    tiles_x, tiles_y = _pp_flatten_grid(source_page, zoom)
    target_page = target_document.new_page(
        width=source_page.rect.width,
        height=source_page.rect.height,
    )
    render_source = (
        source_page.get_displaylist()
        if tiles_x * tiles_y > 1 and isinstance(source_page, pymupdf.Page)
        else source_page
    )
    for index in range(tiles_x * tiles_y):
        clip = _pp_flatten_clip(source_page, zoom, tiles_x, tiles_y, index)
        pix = render_source.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
        target_page.insert_image(
            clip,
            stream=_pp_encode_jpeg(pix, quality, subsampling=0, optimize=True),
            keep_proportion=False,
        )
    try:
        _pp_restore_text_layer(source_page, target_page)
    except Exception:
        # Printing the page is still useful when its original text objects are
        # malformed too. The visual page remains available in that case.
        pass
    return target_page

def _pp_recover_bad_patterns(document, dpi, quality):
    """
    Rewrite healthy pages independently and print only pages whose malformed
    pattern resources make MuPDF's document-wide image pass abort.
    """
    recovered = pymupdf.open()
    printed_pages = []
    copied_links = 0
    skipped_links = 0
    try:
        for page_index in range(len(document)):
            candidate = pymupdf.open()
            try:
                candidate.insert_pdf(
                    document,
                    from_page=page_index,
                    to_page=page_index,
                    links=False,
                    annots=True,
                    final=1,
                )
                try:
                    _pp_downsample_images(candidate, dpi, quality)
                except Exception as error:
                    if "Bad PatternType" not in str(error):
                        raise
                    _pp_append_printed_page(
                        document.load_page(page_index),
                        recovered,
                        dpi,
                        quality,
                    )
                    printed_pages.append(page_index + 1)
                else:
                    recovered.insert_pdf(
                        candidate,
                        links=False,
                        annots=True,
                        final=1,
                    )
            finally:
                candidate.close()

        # Links are copied after every page exists so internal destinations keep
        # their original page numbers even though pages were processed singly.
        for page_index in range(len(document)):
            copied, skipped = _pp_copy_page_links(
                document.load_page(page_index),
                recovered.load_page(page_index),
            )
            copied_links += copied
            skipped_links += skipped

        try:
            metadata = document.metadata
            if metadata:
                recovered.set_metadata(metadata)
            toc = document.get_toc()
            if toc:
                recovered.set_toc(toc)
        except Exception:
            pass
    except Exception:
        recovered.close()
        raise
    return recovered, printed_pages, copied_links, skipped_links

def _pp_stream_length(document, xref):
    # Length can be an indirect integer. Reading it avoids copying a whole
    # encoded photograph or transparency mask into the browser heap.
    kind, value = document.xref_get_key(xref, "Length")
    if kind == "xref":
        value = document.xref_object(int(value.split()[0])).strip()
    return int(value) if value.isdecimal() else 0


def pp_analyze_page(job_id, page_index, include_complexity):
    job = _PP_JOBS[job_id]
    idx = int(page_index)
    page = job["source"].load_page(idx)
    textpage = page.get_textpage(
        flags=pymupdf.TEXTFLAGS_TEXT | pymupdf.TEXT_PRESERVE_IMAGES
    )
    text = textpage.extractText() or ""
    meaningful = sum(1 for character in text if character.isalnum())
    replacement = text.count("�")
    words = [
        item[4]
        for item in textpage.extractWORDS()
        if len(item) > 4 and any(character.isalnum() for character in item[4])
    ]
    job.setdefault("page_meaningful", {})[idx] = meaningful

    page_area = max(page.rect.get_area(), 1)
    image_coverage = 0.0
    try:
        try:
            raw_image_info = textpage.extractIMGINFO(hashes=False)
        except Exception:
            raw_image_info = page.get_image_info(xrefs=False)
        compact_info = []
        for info in raw_image_info:
            image_rect = pymupdf.Rect(info.get("bbox", (0, 0, 0, 0))) & page.rect
            image_coverage = max(image_coverage, image_rect.get_area() / page_area)
            a, b, c, d, _, _ = info["transform"]
            compact_info.append((
                info["width"],
                info["height"],
                info["bpc"],
                bool(info["has-mask"]),
                math.hypot(a, b),
                math.hypot(c, d),
            ))
        job.setdefault("page_image_info", {})[idx] = compact_info
        job.setdefault("page_raw_image_info", {})[idx] = raw_image_info
    except Exception:
        pass

    content_bytes = 0
    image_bytes = 0
    if include_complexity:
        try:
            content_xrefs = set(page.get_contents() or [])
            for xobject in page.get_xobjects():
                if xobject and int(xobject[0]) > 0:
                    content_xrefs.add(int(xobject[0]))
            for xref in content_xrefs:
                content_bytes += _pp_stream_length(job["source"], int(xref))
            image_refs = {ref for image in page.get_images() for ref in image[:2] if ref > 0}
            image_bytes = sum(_pp_stream_length(job["source"], ref) for ref in image_refs)
        except Exception:
            pass

    protected = bool(job.get("preserve_structure"))
    if not protected:
        try:
            # Supported links are copied back onto rebuilt pages, so links alone
            # should not force Auto to preserve the page's original structure.
            protected = bool(page.first_annot or page.first_widget)
        except Exception:
            pass

    invalid_ratio = replacement / max(meaningful, 1)
    usable = meaningful >= 1 and invalid_ratio <= 0.12
    has_hidden_text = False
    if usable and image_coverage >= 0.55 and (meaningful < 40 or len(words) < 6):
        try:
            traces = page.get_texttrace()
            has_hidden_text = any(int(span.get("type", 0)) > 1 for span in traces)
            job.setdefault("page_text_sizes", {})[idx] = _pp_native_text_sizes_from_traces(
                page, traces
            )
        except Exception:
            has_hidden_text = False
        if not has_hidden_text:
            usable = False

    return json.dumps({
        "usable": usable,
        "characters": meaningful,
        "words": len(words),
        "hidden": has_hidden_text,
        "imageCoverage": round(image_coverage, 3),
        "contentBytes": content_bytes,
        "imageBytes": image_bytes,
        "protected": protected,
    })

def pp_copy_original_page(job_id, page_index, final_copy):
    job = _PP_JOBS[job_id]
    index = int(page_index)
    job["output"].insert_pdf(
        job["source"],
        from_page=index,
        to_page=index,
        links=True,
        annots=True,
        final=1 if final_copy else 0,
    )
    return True


def pp_preserve_in_place(job_id):
    """Reuse the opened source document as output when no page is flattened.

    Avoids insert_pdf stripping document-level structures such as /MarkInfo
    and /StructTreeRoot (accessibility tags) and avoids duplicating every
    page in WASM memory.
    """
    job = _PP_JOBS[job_id]
    output = job.get("output")
    if output is not None and output is not job["source"] and not output.is_closed:
        output.close()
    job["output"] = job["source"]
    return True

def _pp_extract_restored_words(source_page):
    words = []
    for word in source_page.get_text("words", sort=False):
        if len(word) < 5:
            continue
        text = str(word[4]).replace("\x00", "").strip()
        if not text:
            continue
        rect = pymupdf.Rect(word[:4])
        if rect.is_empty or rect.height <= 0:
            continue
        words.append((rect.x0, rect.y0, rect.x1, rect.y1, text))
    return words


def _pp_write_restored_words(target_page, words):
    if not words:
        return 0
    restored = 0
    writer = pymupdf.TextWriter(target_page.rect)
    font = pymupdf.Font("helv")
    for x0, y0, _x1, y1, text in words:
        height = y1 - y0
        if height <= 0:
            continue
        fontsize = max(1.0, height * 0.72)
        baseline = pymupdf.Point(x0, y1 - max(0.5, height * 0.18))
        try:
            writer.append(baseline, text, fontsize=fontsize, font=font)
            restored += 1
        except Exception:
            safe_text = text.encode("latin-1", "replace").decode("latin-1")
            writer.append(baseline, safe_text, fontsize=fontsize, font=font)
            restored += 1
    if restored:
        writer.write_text(target_page, render_mode=3, overlay=True)
    return restored


def _pp_restore_text_layer(source_page, target_page):
    return _pp_write_restored_words(target_page, _pp_extract_restored_words(source_page))


def _pp_native_text_sizes_from_traces(page, traces):
    """Return dominant and small visible font sizes from a pre-fetched texttrace."""
    sizes = {}
    visible = page.rect * page.derotation_matrix
    for span in traces:
        if span["type"] not in (0, 1) or span.get("opacity", 1) <= 0:
            continue
        if not visible.intersects(pymupdf.Rect(span["bbox"])):
            continue
        size = float(span["size"])
        if not math.isfinite(size) or size <= 0:
            continue
        count = sum(chr(char[0]).isalnum() for char in span["chars"]
                    if 0 <= char[0] <= 0x10FFFF)
        if count:
            bucket = max(0.25, round(size * 4) / 4)
            sizes[bucket] = sizes.get(bucket, 0) + count
    total = sum(sizes.values())
    if not total:
        return None, None, 0

    # Even a short label can need extra detail. Discount isolated glyphs
    # when there is stronger evidence elsewhere on the page.
    seen = 0
    for size, count in sorted(sizes.items()):
        seen += count
        if seen >= min(3, total) or seen >= total * 0.10:
            dominant = max(sizes, key=sizes.get)
            return dominant, size, total


def _pp_native_text_sizes(page):
    """Return dominant and small visible font sizes, weighted by character count."""
    return _pp_native_text_sizes_from_traces(page, page.get_texttrace())


def _pp_probe_fine_detail(page, displaylist=None):
    """Look for repeated short dark strokes in a bounded grayscale preview."""
    # Sample at a fixed physical scale so adding margins or turning a page
    # sideways cannot change the apparent thickness of a stroke. On large
    # canvases these clips limit the work to three modest grayscale buffers.
    rect = page.rect
    width, height = min(rect.width, 512), min(rect.height, 512)
    render_source = displaylist if displaylist is not None else page
    clips = set()
    for fraction in (0.0, 0.5, 1.0):
        x = rect.x0 + (rect.width - width) * fraction
        y = rect.y0 + (rect.height - height) * fraction
        bounds = (x, y, x + width, y + height)
        if bounds in clips:
            continue
        clips.add(bounds)
        pix = render_source.get_pixmap(clip=pymupdf.Rect(bounds), colorspace=pymupdf.csGRAY, alpha=False)
        if _pp_has_short_strokes(pix):
            return True
    return False


def _pp_has_short_strokes(pix):
    if pix.height < 2 or pix.width <= 0:
        return False
    samples = pix.samples_mv
    limit = pix.height * pix.stride
    stride = pix.stride
    columns_with_detail = 0
    for x in range(0, pix.width, 3):
        col = bytes(samples[x:limit:stride]).translate(_PP_DARK_MAP)
        if b"\x01" not in col:
            continue
        # Match run-closure semantics: a run touching the bottom edge is open.
        if col[-1]:
            col = col.rstrip(b"\x01")
        short_runs = sum(1 for run in col.split(b"\x00") if 2 <= len(run) <= 7)
        if short_runs >= 3:
            columns_with_detail += 1
            if columns_with_detail >= 4:
                return True
    return False


def _pp_image_density(page, image_info=None):
    """Maximum displayed sample density across visible images, including tiled scans."""
    visible = page.rect * page.derotation_matrix
    density = 0
    for info in (image_info if image_info is not None else page.get_image_info()):
        if not visible.intersects(pymupdf.Rect(info["bbox"])):
            continue
        a, b, c, d, _, _ = info["transform"]
        # Map a single image pixel to page points. The shortest stretch
        # (smallest singular value) accounts for rotation, skew and scaling.
        a, b = a / info["width"], b / info["width"]
        c, d = c / info["height"], d / info["height"]
        norm = a*a + b*b + c*c + d*d
        det = abs(a*d - b*c)
        if not det:
            return math.inf
        longest = math.sqrt((norm + math.sqrt(max(0, norm*norm - 4*det*det))) / 2)
        density = max(density, 72 * longest / det)
    return density


def _pp_rank_filter_3x3(image, op):
    """Exact separable 3x3 min/max filter via edge-replicated shifts."""
    w, h = image.size
    left = ImageChops.offset(image, 1, 0)
    left.paste(image.crop((0, 0, 1, h)), (0, 0))
    right = ImageChops.offset(image, -1, 0)
    right.paste(image.crop((w - 1, 0, w, h)), (w - 1, 0))
    horiz = op(image, op(left, right))
    up = ImageChops.offset(horiz, 0, 1)
    up.paste(horiz.crop((0, 0, w, 1)), (0, 0))
    down = ImageChops.offset(horiz, 0, -1)
    down.paste(horiz.crop((0, h - 1, w, h)), (0, h - 1))
    return op(horiz, op(up, down))


def _pp_vectors_survive(page, painting, dpi, reference_dpi, displaylist=None):
    """Check local contrast loss at representative vector marks before reducing DPI."""
    page_rect = page.rect
    px0, py0, px1, py1 = page_rect.x0, page_rect.y0, page_rect.x1, page_rect.y1
    rot = page.rotation_matrix
    a, b, c, d, e, f = rot.a, rot.b, rot.c, rot.d, rot.e, rot.f
    identity = a == 1 and b == 0 and c == 0 and d == 1 and e == 0 and f == 0
    paths = []
    for kind, bounds in painting:
        if kind in ("fill-path", "stroke-path"):
            bx0, by0, bx1, by1 = bounds
            if not identity:
                tx0 = bx0 * a + by0 * c + e
                ty0 = bx0 * b + by0 * d + f
                tx1 = bx1 * a + by1 * c + e
                ty1 = bx1 * b + by1 * d + f
                if tx0 > tx1:
                    tx0, tx1 = tx1, tx0
                if ty0 > ty1:
                    ty0, ty1 = ty1, ty0
                bx0, by0, bx1, by1 = tx0, ty0, tx1, ty1
            rx0 = bx0 if bx0 > px0 else px0
            ry0 = by0 if by0 > py0 else py0
            rx1 = bx1 if bx1 < px1 else px1
            ry1 = by1 if by1 < py1 else py1
            if rx1 > rx0 and ry1 > ry0:
                w = rx1 - rx0
                h = ry1 - ry0
                paths.append((w * h, w if w < h else h, rx0, ry0, rx1, ry1))
    if not paths:
        return False
    paths.sort(key=lambda item: item[0])
    thinnest = min(range(len(paths)), key=lambda index: paths[index][1])
    render_source = displaylist if displaylist is not None else page
    zoom = reference_dpi / 72
    matrix = pymupdf.Matrix(zoom, zoom)
    radius = 96 * 72 / reference_dpi
    # Include edges as well as centres: a large hollow shape has no ink in its middle.
    for index in sorted({0, len(paths) // 2, len(paths) - 1, thinnest}):
        _, _, rx0, ry0, rx1, ry1 = paths[index]
        for pt_x, pt_y in ((rx0, ry0), ((rx0 + rx1) / 2, (ry0 + ry1) / 2)):
            clip = pymupdf.Rect(pt_x - radius, pt_y - radius,
                                pt_x + radius, pt_y + radius) & page_rect
            pix = render_source.get_pixmap(matrix=matrix, clip=clip, alpha=False)
            if not pix.width or not pix.height:
                continue
            original = Image.frombuffer(
                "RGB", (pix.width, pix.height), pix.samples_mv, "raw", "RGB", pix.stride, 1
            )
            try:
                size = tuple(max(1, round(n * dpi / reference_dpi)) for n in original.size)
                reduced = original.resize(size, Image.Resampling.LANCZOS)
                low = _pp_rank_filter_3x3(reduced, ImageChops.darker).resize(
                    original.size, Image.Resampling.NEAREST)
                high = _pp_rank_filter_3x3(reduced, ImageChops.lighter).resize(
                    original.size, Image.Resampling.NEAREST)
                loss = ImageChops.lighter(
                    ImageChops.subtract(low, original),
                    ImageChops.subtract(original, high),
                )
                # Reject strokes or details whose contrast washes out beyond a 1-pixel shift.
                if any(sum(band.histogram()[64:]) >= 24 for band in loss.split()):
                    return False
            finally:
                original.close()
                del original
    return True


def _pp_adaptive_dpi(
    page, baseline, *, ocr=False, displaylist=None, text_sizes=None, image_info=None,
    stop_on_multitile=False,
):
    try:
        dominant, small, count = text_sizes if text_sizes is not None else _pp_native_text_sizes(page)
        target = 0
        if dominant is not None:
            target = max((30 if ocr else 16) / dominant, (26 if ocr else 14) / small) * 72
            if target > baseline:
                return min(math.ceil(target / 12) * 12, baseline * (1.5 if ocr else 2))

        def get_dl():
            nonlocal displaylist
            if displaylist is None and isinstance(page, pymupdf.Page):
                displaylist = page.get_displaylist()
            return displaylist

        if not page.first_annot and not page.first_widget:
            painting = page.get_bboxlog()
            kinds = {kind for kind, _ in painting if kind != "ignore-text"}
            measured = {"fill-text", "stroke-text", "fill-image"}
            vectors = {"fill-path", "stroke-path"}
            if kinds and kinds <= measured | vectors and (count >= 40 or "fill-image" in kinds):
                if "fill-image" in kinds:
                    density = _pp_image_density(page, image_info=image_info)
                    if not density:
                        return baseline
                    if dominant is None and ocr and _pp_probe_fine_detail(page, displaylist=get_dl()):
                        return math.ceil(baseline * 1.25)
                    target = max(target, density * (2 if ocr else 1))
                if target:
                    dpi = max(1, min(baseline, math.ceil(target - 1e-8)))
                    if not kinds & vectors or dpi >= baseline:
                        return dpi
                    if stop_on_multitile:
                        tx, ty = _pp_flatten_grid(page, dpi / 72.0)
                        if tx * ty > 1:
                            return dpi
                    if count >= 40 and _pp_vectors_survive(
                        page, painting, dpi, baseline, displaylist=get_dl()
                    ):
                        return dpi
                    return baseline
        if _pp_probe_fine_detail(page, displaylist=get_dl()):
            return math.ceil(baseline * 1.25)
    except Exception:
        # The original render settings remain usable if analysis fails.
        pass
    return baseline


def _pp_flatten_plan(job, page, *, page_index=None, stop_on_multitile=False):
    settings = job["settings"]
    idx = page.number if page_index is None else int(page_index)
    if settings.get("preset") in ("auto", "figma"):
        text_sizes_cache = job.setdefault("page_text_sizes", {})
        ts = text_sizes_cache.get(idx)
        if ts is None:
            try:
                ts = _pp_native_text_sizes(page)
                text_sizes_cache[idx] = ts
            except Exception:
                ts = None
        dpi = _pp_adaptive_dpi(
            page,
            int(settings["flattenDpi"]),
            text_sizes=ts,
            image_info=job.get("page_raw_image_info", {}).get(idx),
            stop_on_multitile=stop_on_multitile,
        )
    else:
        dpi = int(settings["flattenDpi"])
    zoom = dpi / 72.0
    tiles_x, tiles_y = _pp_flatten_grid(page, zoom)
    return {"dpi": zoom * 72, "width": math.ceil(page.rect.width * zoom),
            "height": math.ceil(page.rect.height * zoom), "columns": tiles_x,
            "rows": tiles_y, "tiles": tiles_x * tiles_y}


def pp_plan_flatten_page(job_id, page_index, auto_gate=False):
    job = _PP_JOBS[job_id]
    idx = int(page_index)
    page = job["source"].load_page(idx)
    plan = _pp_flatten_plan(job, page, page_index=idx, stop_on_multitile=bool(auto_gate))
    job.setdefault("flatten_plans", {})[idx] = plan
    return json.dumps(plan)


def pp_begin_flatten_page(job_id, page_index):
    job = _PP_JOBS[job_id]
    idx = int(page_index)
    page = job["source"].load_page(idx)
    settings = job["settings"]
    plan = job.get("flatten_plans", {}).pop(idx, None) or _pp_flatten_plan(job, page, page_index=idx)
    zoom = plan["dpi"] / 72
    tiles_x, tiles_y = plan["columns"], plan["rows"]
    displaylist = (
        page.get_displaylist()
        if tiles_x * tiles_y > 1 and isinstance(page, pymupdf.Page)
        else None
    )
    job["flatten"] = {
        "page_index": idx,
        "page": page,
        "displaylist": displaylist,
        "target": job["output"].new_page(width=page.rect.width, height=page.rect.height),
        "zoom": zoom,
        "quality": int(settings["jpegQuality"]),
        "tiles_x": tiles_x,
        "tiles_y": tiles_y,
    }
    return json.dumps(plan)

def pp_flatten_tile(job_id, tile_index):
    state = _PP_JOBS[job_id]["flatten"]
    zoom = state["zoom"]
    page = state["page"]
    clip = _pp_flatten_clip(page, zoom, state["tiles_x"], state["tiles_y"], int(tile_index))
    if clip.is_empty:
        return False
    render_source = state.get("displaylist") or page
    pix = render_source.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    state["target"].insert_image(
        clip,
        stream=_pp_encode_jpeg(pix, state["quality"], subsampling=0, optimize=True),
        keep_proportion=False,
    )
    return True

def pp_finish_flatten_page(job_id, restore_text):
    job = _PP_JOBS[job_id]
    state = job.pop("flatten")
    state.pop("displaylist", None)
    if restore_text:
        _pp_restore_text_layer(state["page"], state["target"])
    job["rebuilt_pages"].add(state["page_index"])
    return True


def pp_flatten_page_standalone(job_id, page_index, restore_text, plan_json=None):
    """Render one page into JPEG tiles and optional text words without mutating output."""
    job = _PP_JOBS[job_id]
    idx = int(page_index)
    page = job["source"].load_page(idx)
    settings = job["settings"]
    plan = (
        json.loads(plan_json)
        if plan_json
        else (job.get("flatten_plans", {}).pop(idx, None) or _pp_flatten_plan(job, page, page_index=idx))
    )
    zoom = plan["dpi"] / 72.0
    tiles_x, tiles_y = plan["columns"], plan["rows"]
    quality = int(settings["jpegQuality"])
    render_source = (
        page.get_displaylist()
        if tiles_x * tiles_y > 1 and isinstance(page, pymupdf.Page)
        else page
    )
    tiles = []
    jpegs = []
    total_pixels = 0
    for tile_index in range(tiles_x * tiles_y):
        clip = _pp_flatten_clip(page, zoom, tiles_x, tiles_y, tile_index)
        if clip.is_empty:
            continue
        pix = render_source.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
        total_pixels += pix.width * pix.height
        jpegs.append(_pp_encode_jpeg(pix, quality, subsampling=0, optimize=True))
        tiles.append((clip.x0, clip.y0, clip.x1, clip.y1))
        del pix
    words = _pp_extract_restored_words(page) if restore_text else []
    render_source = None
    if total_pixels >= 500_000:
        pymupdf.TOOLS.store_shrink(100)
    meta = {
        "width": page.rect.width,
        "height": page.rect.height,
        "tiles": tiles,
        "words": words,
        "dpi": plan["dpi"],
    }
    return json.dumps(meta), jpegs


def pp_insert_flattened_page(job_id, page_index, meta_json, jpeg_list):
    """Insert pre-rendered JPEG tiles and restored text words onto output."""
    job = _PP_JOBS[job_id]
    meta = json.loads(meta_json)
    target = job["output"].new_page(width=meta["width"], height=meta["height"])
    for coords, jpeg_buf in zip(meta["tiles"], jpeg_list):
        target.insert_image(
            pymupdf.Rect(coords),
            stream=bytes(jpeg_buf),
            keep_proportion=False,
        )
    if meta.get("words"):
        _pp_write_restored_words(target, meta["words"])
    job["rebuilt_pages"].add(int(page_index))
    return True


def _pp_get_ocr_state(job, page_index=None, *, pop=False):
    ocr_pages = job.setdefault("ocr_pages", {})
    if page_index is None:
        state = job.pop("ocr") if pop else job["ocr"]
        if pop:
            ocr_pages.pop(state["page_index"], None)
        return state
    idx = int(page_index)
    state = ocr_pages.pop(idx) if pop else ocr_pages[idx]
    if pop and job.get("ocr") is state:
        job.pop("ocr", None)
    return state


def pp_begin_ocr(job_id, page_index, dpi):
    """Plan large recognition tiles, independent of the output image settings.

    A 256-pixel margin on either side supplies context. Word candidates from
    overlapping tiles are merged before any selectable text is written.
    """
    job = _PP_JOBS[job_id]
    idx = int(page_index)
    page = job["source"].load_page(idx)
    text_sizes_cache = job.setdefault("page_text_sizes", {})
    ts = text_sizes_cache.get(idx)
    if ts is None:
        try:
            ts = _pp_native_text_sizes(page)
            text_sizes_cache[idx] = ts
        except Exception:
            ts = None
    dpi = _pp_adaptive_dpi(
        page,
        float(dpi),
        ocr=True,
        text_sizes=ts,
        image_info=job.get("page_raw_image_info", {}).get(idx),
    )
    zoom = dpi / 72.0
    width = math.ceil(page.rect.width * zoom)
    height = math.ceil(page.rect.height * zoom)
    # Keep an ordinary page whole; large pages use ~21 MP tiles at most.
    whole = width * height <= _PP_MAX_OCR_PIXELS and max(width, height) <= _PP_MAX_RENDER_EDGE
    core_px = 4096
    nx = 1 if whole else max(1, math.ceil(width / core_px))
    ny = 1 if whole else max(1, math.ceil(height / core_px))
    tiles = []
    for y in range(ny):
        for x in range(nx):
            core = pymupdf.Rect(
                page.rect.width * x / nx, page.rect.height * y / ny,
                page.rect.width * (x + 1) / nx, page.rect.height * (y + 1) / ny,
            )
            margin = 256 / zoom
            clip = pymupdf.Rect(core.x0 - margin, core.y0 - margin,
                                core.x1 + margin, core.y1 + margin) & page.rect
            tiles.append({"core": core, "clip": clip})
    state = {"page": page, "page_index": idx,
             "zoom": zoom, "tiles": tiles, "layers": []}
    job["ocr"] = state
    job.setdefault("ocr_pages", {})[idx] = state
    return json.dumps({"tiles": len(tiles), "dpi": dpi})


def pp_render_ocr_tile(job_id, tile_index, target_path=None, page_index=None):
    state = _pp_get_ocr_state(_PP_JOBS[job_id], page_index)
    tile = state["tiles"][int(tile_index)]
    zoom = state["zoom"]
    pix = state["page"].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom),
                                    clip=tile["clip"], alpha=False)
    # MuPDF rounds clips to pixel boundaries; use the actual pixmap origin
    # and extent when mapping recognition coordinates back into PDF points.
    tile["render_rect"] = pymupdf.Rect(pix.x / zoom, pix.y / zoom,
                                       (pix.x + pix.width) / zoom,
                                       (pix.y + pix.height) / zoom)
    jpeg_bytes = _pp_encode_jpeg(pix, _PP_OCR_JPEG_QUALITY, subsampling=2, optimize=False)
    if target_path is None:
        return jpeg_bytes
    with open(target_path, "wb") as output:
        output.write(jpeg_bytes)
    return True


def pp_append_ocr_tile(job_id, tile_index, pdf_source, page_index=None):
    """Keep only the small text PDF while the next recognition image is read."""
    state = _pp_get_ocr_state(_PP_JOBS[job_id], page_index)
    if isinstance(pdf_source, str):
        with open(pdf_source, "rb") as source:
            text_pdf = pymupdf.open(stream=source.read(), filetype="pdf")
    else:
        text_pdf = pymupdf.open(stream=bytes(pdf_source), filetype="pdf")
    try:
        text_page = text_pdf[0]
        if text_page.get_images():
            raise ValueError("OCR must return a text-only PDF, without a page image.")
        state["layers"].append({"pdf": text_pdf, "tile": int(tile_index)})
    except Exception:
        text_pdf.close()
        raise
    return True


def pp_finish_ocr(job_id, page_index=None):
    """Merge overlap candidates by geometry, then overlay whole words.

    Comparing across tiles handles inconsistent segmentation (one word versus
    two). Prefer complete, longer candidates and suppress duplicate boxes, not
    glyphs at an arbitrary seam. Fonts and invisible rendering stay intact.
    """
    job = _PP_JOBS[job_id]
    state = _pp_get_ocr_state(job, page_index, pop=True)
    try:
        candidates = []
        for layer_index, layer in enumerate(state["layers"]):
            tile = state["tiles"][layer["tile"]]
            rendered = tile["render_rect"]
            page = layer["pdf"][0]
            transform = page.rect.torect(rendered)
            layer["words"] = page.get_text("words")
            layer["keep"] = set()
            for index, word in enumerate(layer["words"]):
                bounds = pymupdf.Rect(word[:4]) * transform
                # Words touching an internal image edge may be truncated.
                edges = []
                source_rect = state["page"].rect
                if rendered.x0 > source_rect.x0: edges.append(bounds.x0-rendered.x0)
                if rendered.y0 > source_rect.y0: edges.append(bounds.y0-rendered.y0)
                if rendered.x1 < source_rect.x1: edges.append(rendered.x1-bounds.x1)
                if rendered.y1 < source_rect.y1: edges.append(rendered.y1-bounds.y1)
                complete = not edges or min(edges) > 2 / state["zoom"]
                candidates.append((complete, len(word[4].strip()), layer_index, index, bounds))
        # Most complete words first; stable tie-breaking retains tile reading order.
        candidates.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
        accepted = []
        # A spatial grid keeps ordinary dense documents from quadratic scans.
        cells = {}
        def keys(rect):
            for y in range(math.floor(rect.y0/72), math.floor(rect.y1/72)+1):
                for x in range(math.floor(rect.x0/72), math.floor(rect.x1/72)+1):
                    yield (x, y)
        for _, _, layer_index, index, bounds in candidates:
            nearby = set()
            for key in keys(bounds):
                nearby.update(cells.get(key, ()))
            duplicate = False
            for other_index in nearby:
                other_layer, other = accepted[other_index]
                if other_layer == layer_index:
                    continue
                intersection = (bounds & other).get_area()
                if intersection > 0.45 * min(bounds.get_area(), other.get_area()):
                    duplicate = True
                    break
            if not duplicate:
                state["layers"][layer_index]["keep"].add(index)
                accepted_index = len(accepted)
                accepted.append((layer_index, bounds))
                for key in keys(bounds):
                    cells.setdefault(key, []).append(accepted_index)
        target = job["output"].load_page(state["page_index"])
        rotation = target.rotation
        derotation = target.derotation_matrix
        # Calculate placement with /Rotate=0 so crop-box offsets remain correct.
        target.set_rotation(0)
        try:
            for layer in state["layers"]:
                if not layer["keep"]:
                    continue
                page = layer["pdf"][0]
                for index, word in enumerate(layer["words"]):
                    if index not in layer["keep"]:
                        page.add_redact_annot(pymupdf.Rect(word[:4]), fill=False, cross_out=False)
                if len(layer["keep"]) != len(layer["words"]):
                    page.apply_redactions(images=0, graphics=0)
                rendered = state["tiles"][layer["tile"]]["render_rect"]
                target.show_pdf_page(rendered * derotation, layer["pdf"], 0,
                                     rotate=rotation, keep_proportion=False)
        finally:
            target.set_rotation(rotation)
        return len(accepted)
    finally:
        for layer in state["layers"]:
            layer["pdf"].close()


def pp_copy_rebuilt_links(job_id):
    job = _PP_JOBS[job_id]
    copied = 0
    skipped = 0
    for page_index in sorted(job["rebuilt_pages"]):
        source_page = job["source"].load_page(page_index)
        target_page = job["output"].load_page(page_index)
        page_copied, page_skipped = _pp_copy_page_links(source_page, target_page)
        copied += page_copied
        skipped += page_skipped
    warning = None
    if skipped:
        skipped_label = "link" if skipped == 1 else "links"
        if copied:
            copied_label = "link" if copied == 1 else "links"
            verb = "was" if skipped == 1 else "were"
            warning = (
                f"Kept {copied} {copied_label} on rebuilt pages; "
                f"{skipped} unsupported {skipped_label} {verb} skipped."
            )
        else:
            warning = f"Skipped {skipped} unsupported {skipped_label} on rebuilt pages."
    return json.dumps({"copied": copied, "skipped": skipped, "warning": warning})

def _pp_note_finalize_warning(job, message):
    job.setdefault("finalize_warnings", []).append(message)


def _pp_abandon_image_pass(job):
    """Void whatever image work is still pending, so no later stage resumes it."""
    dpi = job.get("image_dpi") or 0
    job["image_plan"] = []
    job["image_cache"] = {}
    job["image_dpi"] = 0
    return dpi


def _pp_handle_finalize_error(job, error):
    """
    Shared handler for a failed image pass, whichever stage raised it.

    A "Bad PatternType" abort is recoverable: the document is rebuilt a page at
    a time, which re-optimises every image on its own. Anything else abandons
    image rewriting with a warning. Either way the pending plan is void, so the
    caller stops stepping through it and moves on to saving.
    """
    dpi = _pp_abandon_image_pass(job)
    if "Bad PatternType" not in str(error) or not dpi:
        _pp_note_finalize_warning(job, f"Image rewriting was skipped: {error}")
        return
    output = job["output"]
    try:
        recovered, pages, _, skipped_links = _pp_recover_bad_patterns(
            output,
            int(dpi),
            int(job["settings"]["jpegQuality"]),
        )
    except Exception as recovery_error:
        _pp_note_finalize_warning(
            job,
            f"Image rewriting was skipped: {error}. "
            f"Automatic print recovery also failed: {recovery_error}"
        )
        return
    if output is job.get("source"):
        job["source"] = None
    output.close()
    job["output"] = recovered
    job["recovered_pages"] = [page - 1 for page in pages]
    if pages:
        if len(pages) == 1:
            _pp_note_finalize_warning(
                job,
                f"Page {pages[0]} had a damaged graphic and was flattened to recover it; "
                "selectable text was restored where possible."
            )
        else:
            page_list = ", ".join(str(page) for page in pages[:-1]) + f" and {pages[-1]}"
            _pp_note_finalize_warning(
                job,
                f"Pages {page_list} had damaged graphics and were flattened to recover them; "
                "selectable text was restored where possible."
            )
    else:
        _pp_note_finalize_warning(
            job,
            "A damaged shared graphic was recovered by rebuilding and "
            "optimising pages independently."
        )
    if skipped_links:
        link_label = "link" if skipped_links == 1 else "links"
        verb = "was" if skipped_links == 1 else "were"
        _pp_note_finalize_warning(
            job,
            f"{skipped_links} unsupported {link_label} on the recovered PDF {verb} skipped."
        )


def pp_begin_finalize(job_id, image_dpi):
    """
    Carry the source metadata across and work out how much image rewriting is
    ahead, without doing any of it. The counts let the caller show real progress
    over the images it is about to step through, and estimate the opaque stages.
    """
    job = _PP_JOBS[job_id]
    output = job["output"]
    source = job["source"]
    job["finalize_warnings"] = []
    job["recovered_pages"] = []
    job["image_plan"] = []
    job["image_cache"] = {}
    job["image_dpi"] = int(image_dpi or 0)
    job["acrobat_checked"] = False
    job["resized_pages"] = []
    if output is not source:
        try:
            metadata = source.metadata
            if metadata:
                output.set_metadata(metadata)
            toc = source.get_toc()
            if toc:
                output.set_toc(toc)
        except Exception:
            pass
    embedded = 0
    if job["image_dpi"]:
        try:
            plan = _pp_plan_images(output, job["image_dpi"], job=job)
        except Exception as error:
            _pp_handle_finalize_error(job, error)
        else:
            job["image_plan"] = plan["images"]
            embedded = plan["embedded"]
    return json.dumps({
        "images": len(job["image_plan"]),
        "embedded": embedded,
        "pages": job["pages"],
        "imagePixels": [info["pixels"] for info in job["image_plan"]],
    })


def pp_prepare_parallel_images(job_id):
    """Deduplicate planned images by content/placement signature for parallel workers."""
    job = _PP_JOBS[job_id]
    plan = job.get("image_plan") or []
    dpi = job["image_dpi"]
    output = job["output"]
    source = job["source"]
    source_map = {}
    if output is source:
        for info in plan:
            source_map[info["xref"]] = (info["xref"], info["smask"])
    else:
        rebuilt = job.get("rebuilt_pages", set())
        for pno in {info["page"] for info in plan}:
            if pno in rebuilt:
                return "[]"
            out_imgs = output[pno].get_images(full=True)
            src_imgs = source[pno].get_images(full=True)
            if len(out_imgs) != len(src_imgs):
                return "[]"
            for o_img, s_img in zip(out_imgs, src_imgs):
                if (o_img[2], o_img[3], o_img[4], o_img[5], o_img[7], bool(o_img[1])) != (
                    s_img[2], s_img[3], s_img[4], s_img[5], s_img[7], bool(s_img[1])
                ):
                    return "[]"
                o_xref = o_img[0]
                mapping = (s_img[0], s_img[1])
                if o_xref in source_map and source_map[o_xref] != mapping:
                    return "[]"
                source_map[o_xref] = mapping
        for info in plan:
            if info["xref"] not in source_map:
                return "[]"

    groups = []
    by_key = {}
    for info in plan:
        key = _pp_image_cache_key(output, info, dpi)
        if key is not None and key in by_key:
            groups[by_key[key]]["duplicateXrefs"].append(info["xref"])
        else:
            group_index = len(groups)
            if key is not None:
                by_key[key] = group_index
            src_xref, src_smask = source_map[info["xref"]]
            group_info = dict(info)
            group_info["sourceXref"] = src_xref
            group_info["sourceSmask"] = src_smask
            groups.append({
                "groupIndex": group_index,
                "info": group_info,
                "duplicateXrefs": [],
            })
    return json.dumps(groups)


def pp_build_image_candidate(job_id, info_json, dpi, quality):
    """Build candidate PDF bytes for one raster on a read-only helper document."""
    job = _PP_JOBS[job_id]
    info = json.loads(info_json)
    src_info = dict(info)
    if "sourceXref" in src_info:
        src_info["xref"] = src_info["sourceXref"]
    if "sourceSmask" in src_info:
        src_info["smask"] = src_info["sourceSmask"]
    best = _pp_compute_image_candidate(
        job["source"],
        src_info,
        int(dpi),
        int(quality),
        srgb_cache=job.setdefault("srgb_cache", {}),
    )
    if info.get("pixels", 0) >= 500_000:
        pymupdf.TOOLS.store_shrink(100)
    return best["pdf"] if best is not None else None


def pp_apply_built_image(job_id, xref, duplicate_xrefs_json, pdf_bytes):
    """Apply a pre-built candidate PDF onto coordinator output and copy duplicates."""
    job = _PP_JOBS[job_id]
    output = job["output"]
    primary_xref = int(xref)
    duplicates = json.loads(duplicate_xrefs_json)
    if pdf_bytes is None:
        return False
    _pp_apply_image_candidate(output, primary_xref, {"pdf": bytes(pdf_bytes)})
    for dup in duplicates:
        dup_xref = int(dup)
        if dup_xref != primary_xref:
            output.xref_copy(primary_xref, dup_xref)
    return True


def pp_handle_image_error(job_id, message):
    """Route a parallel image-pass exception through the shared finalize error handler."""
    _pp_handle_finalize_error(_PP_JOBS[job_id], RuntimeError(message))
    return True


def pp_optimize_image(job_id, index):
    """
    Rewrite one planned raster. `stopped` means the plan is void — either it ran
    out or a failure discarded it — and the caller should stop stepping.
    """
    job = _PP_JOBS[job_id]
    plan = job.get("image_plan") or []
    index = int(index)
    if index >= len(plan):
        return json.dumps({"stopped": True, "changed": False})
    info = plan[index]
    try:
        changed = _pp_rewrite_image(
            job["output"],
            info,
            job["image_dpi"],
            int(job["settings"]["jpegQuality"]),
            cache=job.get("image_cache"),
            srgb_cache=job.setdefault("srgb_cache", {}),
        )
    except Exception as error:
        _pp_handle_finalize_error(job, error)
        return json.dumps({"stopped": True, "changed": False})
    finally:
        if info.get("pixels", 0) >= 500_000 or (index & 7) == 7:
            pymupdf.TOOLS.store_shrink(100)
    return json.dumps({"stopped": False, "changed": bool(changed)})


def _pp_oversized_pages(document):
    """Check both raw PDF coordinates and physical size (including UserUnit)."""
    oversized = []
    for page in document:
        unit_type, unit_value = document.xref_get_key(page.xref, "UserUnit")
        unit = float(unit_value) if unit_type in ("int", "float") else 1
        extent = max(page.mediabox.width, page.mediabox.height,
                     page.rect.width, page.rect.height,
                     page.mediabox.width * unit, page.mediabox.height * unit)
        if not math.isfinite(extent) or extent <= 0:
            raise ValueError("The PDF contains invalid page dimensions.")
        if extent > _PP_MAX_PAGE_POINTS:
            oversized.append(page.number)
    return oversized


def _pp_fit_acrobat_pages(job, scratch_path=None):
    """Fit oversized visible pages without rasterizing their text or graphics."""
    oversized = _pp_oversized_pages(job["output"])
    if not oversized:
        return []
    for index in oversized:
        page = job["output"][index]
        if page.first_annot or page.first_widget:
            raise ValueError("Cannot resize a page with interactive annotations safely.")
    source = None
    rebuilt = pymupdf.open()
    try:
        # Reopen to flush cached link coordinates after earlier page rebuilding.
        if scratch_path:
            job["output"].save(scratch_path, garbage=0, deflate=False)
            if job["output"] is job.get("source"):
                job["source"] = None
            job["output"].close()
            job["output"] = None
            pymupdf.TOOLS.store_shrink(100)
            source = pymupdf.open(scratch_path)
        else:
            source = pymupdf.open(stream=job["output"].tobytes(), filetype="pdf")
        rotations = [page.rotation for page in source]
        scales = []
        for index, page in enumerate(source):
            page.set_rotation(0)
            if index not in oversized:
                rebuilt.insert_pdf(source, from_page=index, to_page=index,
                                   links=False, final=0)
                scales.append(1)
                continue
            scale = min(1, _PP_MAX_PAGE_POINTS / max(page.rect.width, page.rect.height))
            scales.append(scale)
            target = rebuilt.new_page(width=page.rect.width * scale,
                                      height=page.rect.height * scale)
            if page.get_contents():
                target.show_pdf_page(target.rect, source, index)
        # All destination pages must exist before internal links are inserted.
        for index, page in enumerate(source):
            for original in page.get_links():
                link = dict(original)
                link.pop("xref", None)
                link.pop("id", None)
                link["from"] = link["from"] * pymupdf.Matrix(scales[index], scales[index])
                if link["kind"] == pymupdf.LINK_GOTO:
                    destination = link.get("page", -1)
                    if destination >= 0 and isinstance(link.get("to"), pymupdf.Point):
                        link["to"] = link["to"] * scales[destination]
                rebuilt[index].insert_link(link)
        for index, rotation in enumerate(rotations):
            rebuilt[index].set_rotation(rotation)
        rebuilt.set_metadata(source.metadata)
        rebuilt.set_toc(source.get_toc())
        rebuilt.set_page_labels(source.get_page_labels())
        if _pp_oversized_pages(rebuilt):
            raise RuntimeError("Page resizing did not satisfy the Acrobat size limit.")
    except Exception:
        if not rebuilt.is_closed:
            rebuilt.close()
        raise
    finally:
        if source is not None and not source.is_closed:
            source.close()
        if scratch_path:
            try:
                os.unlink(scratch_path)
            except OSError:
                pass
    if job["output"] is not None:
        if job["output"] is job.get("source"):
            job["source"] = None
        if not job["output"].is_closed:
            job["output"].close()
    job["output"] = rebuilt
    page_label = "page" if len(oversized) == 1 else "pages"
    _pp_note_finalize_warning(
        job,
        f"Scaled {len(oversized)} oversized {page_label} proportionally to fit Adobe Acrobat's 200-inch limit.",
    )
    return oversized


def pp_fit_acrobat_pages(job_id, scratch_path):
    """Fit any oversized pages within Adobe Acrobat's 200-inch coordinate limit."""
    job = _PP_JOBS[job_id]
    pymupdf.TOOLS.store_shrink(100)
    resized = _pp_fit_acrobat_pages(job, scratch_path)
    pymupdf.TOOLS.store_shrink(100)
    job["resized_pages"] = resized
    job["acrobat_checked"] = True
    return json.dumps({"resizedPages": resized})


def pp_write_output(job_id, output_path):
    """Write the compressed PDF to `output_path`, fitting oversized pages if needed."""
    job = _PP_JOBS[job_id]
    if not job.get("acrobat_checked"):
        pp_fit_acrobat_pages(job_id, f"{output_path}.acrobat-src.pdf")
    save_options = _PP_IMAGE_SAVE_OPTIONS
    if job.get("image_dpi"):
        output = job["output"]
        seen_refs = set()
        has_uncompressed_image = False
        for page in output:
            for img in page.get_images(full=False):
                for ref in img[:2]:
                    if ref > 0 and ref not in seen_refs:
                        seen_refs.add(ref)
                        if output.xref_get_key(ref, "Filter")[0] == "null":
                            has_uncompressed_image = True
                            break
                if has_uncompressed_image:
                    break
            if has_uncompressed_image:
                break
        if not has_uncompressed_image:
            save_options = {**_PP_IMAGE_SAVE_OPTIONS, "deflate_images": False}
    job["output"].save(output_path, **save_options)
    pymupdf.TOOLS.store_shrink(100)
    return json.dumps({"size": os.path.getsize(output_path)})


def pp_verify_output(job_id, output_path):
    """Re-open `output_path` to verify page count and Acrobat size limits."""
    job = _PP_JOBS[job_id]
    with pymupdf.open(output_path) as verification:
        if len(verification) != job["pages"]:
            raise RuntimeError("The output page count did not match the source PDF.")
        if _pp_oversized_pages(verification):
            raise RuntimeError("The saved PDF exceeds the Acrobat page-size limit.")
    warnings = job.get("finalize_warnings") or []
    return json.dumps({
        "size": os.path.getsize(output_path),
        "warning": " ".join(warnings) if warnings else None,
        "recoveredPages": job.get("recovered_pages") or [],
        "resizedPages": job.get("resized_pages") or [],
    })


def pp_save_output(job_id, output_path):
    """Write and verify the PDF, reporting every warning finalisation collected."""
    pp_fit_acrobat_pages(job_id, f"{output_path}.acrobat-src.pdf")
    pp_write_output(job_id, output_path)
    return pp_verify_output(job_id, output_path)


def pp_close(job_id):
    job = _PP_JOBS.pop(job_id, None)
    if not job:
        return
    seen_ocr = set()
    for state in [job.get("ocr"), *job.get("ocr_pages", {}).values()]:
        if not state or id(state) in seen_ocr:
            continue
        seen_ocr.add(id(state))
        for layer in state.get("layers", []):
            if not layer["pdf"].is_closed:
                layer["pdf"].close()
    output = job.get("output")
    source = job.get("source")
    if output is not None and not output.is_closed:
        output.close()
    if source is not None and source is not output and not source.is_closed:
        source.close()
