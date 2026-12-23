import html, io, os, re, secrets, shutil, tempfile, time, zipfile
from pathlib import Path

import fitz
from flask import Flask, abort, jsonify, request, send_file
from PIL import Image, ImageOps
from pypdf import PdfReader
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

Image.MAX_IMAGE_PIXELS = None
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
OUT_DIR = DATA_DIR / "albums"
TEMPLATE_PATH = DATA_DIR / "template.pdf"
OUT_DIR.mkdir(parents=True, exist_ok=True)
API_KEY = os.environ.get("API_KEY", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "14"))

MM = 72 / 25.4
PAGE_W, PAGE_H = 210 * MM, 300 * MM
DEFAULT_COLLAGE_PAGES = os.environ.get("COLLAGE_PAGES", "5,10,25,60")
DEFAULT_COLLAGE_EVERY = os.environ.get("COLLAGE_EVERY", "")
MAX_DPI = int(os.environ.get("MAX_DPI", "300"))
JPEG_QUALITY = int(os.environ.get("JPEG_QUALITY", "95"))
EXTS = {".jpg", ".jpeg", ".png", ".webp"}

SINGLE_RECT = (0, 0, 210, 300)
COLLAGE_MARGIN, COLLAGE_GAP = 4.0, 1.5
LAND_MARGIN, LAND_GAP = 8.0, 6.0


def default_collage_rects():
    w = (210 - 2 * COLLAGE_MARGIN - COLLAGE_GAP) / 2
    h = (300 - 2 * COLLAGE_MARGIN - COLLAGE_GAP) / 2
    xs = [COLLAGE_MARGIN, COLLAGE_MARGIN + w + COLLAGE_GAP]
    ys = [COLLAGE_MARGIN, COLLAGE_MARGIN + h + COLLAGE_GAP]
    return [(x, y, x + w, y + h) for y in ys for x in xs]


def landscape_pair_rects():
    w = 210 - 2 * LAND_MARGIN
    h = (300 - 2 * LAND_MARGIN - LAND_GAP) / 2
    return [(LAND_MARGIN, LAND_MARGIN, LAND_MARGIN + w, LAND_MARGIN + h),
            (LAND_MARGIN, LAND_MARGIN + h + LAND_GAP, LAND_MARGIN + w, LAND_MARGIN + 2 * h + LAND_GAP)]


def landscape_single_rect():
    return (LAND_MARGIN, LAND_MARGIN, 210 - LAND_MARGIN, 300 - LAND_MARGIN)


def analyze_template(path):
    doc = fitz.open(path)
    pages, single, collage, collage_pages = [], None, None, []
    for i, page in enumerate(doc, start=1):
        r = page.rect
        sx, sy = 210 / r.width, 300 / r.height
        boxes = [tuple(round(v, 2) for v in (b["bbox"][0] * sx, b["bbox"][1] * sy,
                                             b["bbox"][2] * sx, b["bbox"][3] * sy))
                 for b in page.get_image_info()]
        boxes = sorted(set(boxes), key=lambda b: (round(b[1]), b[0]))
        kind = "collage4" if len(boxes) == 4 else "single" if len(boxes) == 1 else "other"
        pages.append({"page": i, "size_pt": [round(r.width, 1), round(r.height, 1)],
                      "type": kind, "frames_mm": boxes})
        if kind == "single" and single is None:
            single = boxes[0]
        if kind == "collage4":
            collage_pages.append(i)
            if collage is None:
                collage = boxes
    return {"pages": pages, "single_rect": single, "collage_rects": collage,
            "collage_pages": collage_pages}


def check_auth():
    if API_KEY and request.headers.get("X-API-Key", "") != API_KEY:
        abort(401)


def body_file(*names):
    for f in names:
        if f in request.files:
            return request.files[f].read()
    return request.get_data()


def parse_int_list(s):
    return sorted({int(x) for x in re.findall(r"\d+", s or "")})


def safe_name(s):
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", (s or "").strip()).strip("_")
    return s or "Klienti"


def cleanup_old():
    cutoff = time.time() - KEEP_DAYS * 86400
    for d in OUT_DIR.iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)


def extract_zip(data, workdir, errors):
    items = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        errors.append("Skedari i ngarkuar nuk eshte ZIP i vlefshem.")
        return items
    total = 0
    for zi in zf.infolist():
        if zi.is_dir():
            continue
        parts = zi.filename.replace("\\", "/").split("/")
        base = parts[-1]
        if not base or base.startswith(".") or "__MACOSX" in parts or ".." in parts:
            continue
        if Path(base).suffix.lower() not in EXTS:
            errors.append(f"Skedar i injoruar (format i pambeshtetur): {zi.filename}")
            continue
        total += zi.file_size
        if total > 3 * 1024 ** 3:
            errors.append("ZIP tejkalon 3 GB te dekompresuara.")
            break
        dest = workdir / f"{len(items):05d}_{safe_name(Path(base).stem)}{Path(base).suffix.lower()}"
        with zf.open(zi) as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out)
        items.append({"name": base, "path": dest, "zip_index": len(items)})
    return items


def sort_items(items, warnings):
    for it in items:
        nums = re.findall(r"\d+", Path(it["name"]).stem)
        it["num"] = int(nums[-1]) if nums else None
    missing = [it["name"] for it in items if it["num"] is None]
    if missing:
        warnings.append("Emra pa numer: u ruajt renditja e ZIP-it per te gjitha skedaret. "
                        "Skedare te paqarte: " + ", ".join(missing))
        return items
    seen = {}
    for it in items:
        seen.setdefault(it["num"], []).append(it["name"])
    for n, names in seen.items():
        if len(names) > 1:
            warnings.append(f"Numer i perseritur {n}: " + ", ".join(names)
                            + " (mes tyre u ruajt renditja e ZIP-it)")
    return sorted(items, key=lambda it: (it["num"], it["zip_index"]))


def analyze_images(items, on_error, errors):
    ok = []
    for it in items:
        try:
            with Image.open(it["path"]) as im:
                im.load()
                w, h = im.size
                orient = im.getexif().get(0x0112, 1)
            if orient in (5, 6, 7, 8):
                w, h = h, w
            it["w"], it["h"], it["exif"] = w, h, orient
            it["orient"] = "landscape" if w > h else "portrait"
            ok.append(it)
        except Exception as e:
            errors.append(f"Foto e demtuar ose e palexueshme: {it['name']} ({type(e).__name__})")
            if on_error == "abort":
                return None
    return ok


def build_layout(photos, collage_set, every, notes):
    pages, i, n, p = [], 0, len(photos), 1
    while i < n:
        is_collage_page = p in collage_set or (every and p % every == 0)
        if is_collage_page:
            if i + 4 <= n and all(photos[i + k]["orient"] == "portrait" for k in range(4)):
                pages.append({"type": "collage", "idx": [i, i + 1, i + 2, i + 3]})
                i += 4
                p += 1
                continue
            notes.append(f"Faqja {p} eshte faqe kolazhi por nuk ka 4 fotografi vertikale radhazi; "
                         "u perdor rregulli normal.")
        o = photos[i]["orient"]
        if o == "landscape" and i + 1 < n and photos[i + 1]["orient"] == "landscape":
            pages.append({"type": "landscape_pair", "idx": [i, i + 1]})
            i += 2
        elif o == "landscape":
            pages.append({"type": "landscape_single", "idx": [i]})
            i += 1
        else:
            pages.append({"type": "portrait", "idx": [i]})
            i += 1
        p += 1
    return pages


def prepared_image(path, box_w_pt, box_h_pt, mode):
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, "white")
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        w, h = im.size
        box_ratio = box_w_pt / box_h_pt
        if mode == "cover":
            if w / h > box_ratio:
                nw = round(h * box_ratio)
                x0 = (w - nw) // 2
                im = im.crop((x0, 0, x0 + nw, h))
            else:
                nh = round(w / box_ratio)
                y0 = (h - nh) // 2
                im = im.crop((0, y0, w, y0 + nh))
            dw, dh = box_w_pt, box_h_pt
        else:
            if w / h > box_ratio:
                dw, dh = box_w_pt, box_w_pt * h / w
            else:
                dw, dh = box_h_pt * w / h, box_h_pt
        if MAX_DPI:
            tw, th = round(dw / 72 * MAX_DPI), round(dh / 72 * MAX_DPI)
            if im.size[0] > tw:
                im = im.resize((tw, th), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=JPEG_QUALITY, subsampling=0, optimize=True)
        buf.seek(0)
        return ImageReader(buf), dw, dh


def draw(c, path, rect_mm, mode):
    x0, y0, x1, y1 = rect_mm
    bw, bh = (x1 - x0) * MM, (y1 - y0) * MM
    reader, dw, dh = prepared_image(path, bw, bh, mode)
    c.drawImage(reader, x0 * MM + (bw - dw) / 2, PAGE_H - y1 * MM + (bh - dh) / 2, dw, dh)


def render_pdf(pages, photos, out_path, geom):
    c = canvas.Canvas(str(out_path), pagesize=(PAGE_W, PAGE_H), pageCompression=1)
    c.setTitle(out_path.stem)
    for pg in pages:
        ph = [photos[i] for i in pg["idx"]]
        if pg["type"] == "portrait":
            draw(c, ph[0]["path"], geom["single"], "cover")
        elif pg["type"] == "collage":
            for it, r in zip(ph, geom["collage"]):
                draw(c, it["path"], r, "cover")
        elif pg["type"] == "landscape_pair":
            for it, r in zip(ph, landscape_pair_rects()):
                draw(c, it["path"], r, "cover")
        else:
            draw(c, ph[0]["path"], landscape_single_rect(), "contain")
        c.showPage()
    c.save()


def quality_check(out_path, pages, photos):
    checks, problems = {}, []
    used = [i for pg in pages for i in pg["idx"]]
    checks["photos_extracted"] = len(photos)
    checks["photos_placed"] = len(used)
    if sorted(used) != list(range(len(photos))):
        problems.append("Fotografi te humbura ose te perseritura ne layout.")
    if used != sorted(used):
        problems.append("Renditja e fotografive nuk eshte ruajtur.")
    if any(len(pg["idx"]) == 0 for pg in pages):
        problems.append("Ka faqe bosh.")
    try:
        rd = PdfReader(str(out_path))
        checks["pdf_pages"] = len(rd.pages)
        if len(rd.pages) != len(pages):
            problems.append("Numri i faqeve ne PDF nuk perputhet me layout-in.")
        for k, (page, pg) in enumerate(zip(rd.pages, pages), start=1):
            if len(re.findall(rb"\bDo\b", page.get_contents().get_data())) != len(pg["idx"]):
                problems.append(f"Faqja {k}: numri i fotografive ne PDF nuk perputhet.")
        checks["pdf_size_mb"] = round(out_path.stat().st_size / 1048576, 1)
    except Exception as e:
        problems.append(f"PDF nuk hapet pa gabime: {e}")
    checks["passed"] = not problems
    return checks, problems


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 ** 3


def message(title, lines, link=None, errors=(), warnings=()):
    e = html.escape
    out = [f"<h3>{e(title)}</h3>"]
    out += [f"<p>{e(x)}</p>" for x in lines]
    if link:
        out.append(f'<p><a href="{e(link)}" target="_blank"><b>Shkarko albumin PDF</b></a></p>')
    if errors:
        out.append("<p><b>Gabime:</b></p><ul>" + "".join(f"<li>{e(x)}</li>" for x in errors) + "</ul>")
    if warnings:
        out.append("<p><b>Verejtje / raste te paqarta:</b></p><ul>"
                   + "".join(f"<li>{e(x)}</li>" for x in warnings) + "</ul>")
    return "".join(out)


@app.get("/health")
def health():
    return {"ok": True, "template": TEMPLATE_PATH.exists()}


@app.post("/template")
def upload_template():
    check_auth()
    data = body_file("template", "file")
    if not data.startswith(b"%PDF"):
        return {"ok": False, "error": "Skedari nuk eshte PDF."}, 400
    TEMPLATE_PATH.write_bytes(data)
    return {"ok": True, "analysis": analyze_template(TEMPLATE_PATH)}


@app.get("/template")
def template_info():
    check_auth()
    if not TEMPLATE_PATH.exists():
        return {"ok": False, "error": "Nuk ka template te ruajtur."}, 404
    return {"ok": True, "analysis": analyze_template(TEMPLATE_PATH)}


@app.get("/download/<token>/<filename>")
def download(token, filename):
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,}", token) or "/" in filename or ".." in filename:
        abort(404)
    f = OUT_DIR / token / filename
    if not f.exists():
        abort(404)
    return send_file(f, mimetype="application/pdf", as_attachment=True, download_name=filename)


@app.post("/build")
def build():
    check_auth()
    cleanup_old()
    client = safe_name(request.args.get("client", ""))
    on_error = request.args.get("on_error", "skip")
    collage_str = request.args.get("collage_pages", "").strip()
    every_str = (request.args.get("collage_every") or DEFAULT_COLLAGE_EVERY).strip()
    errors, warnings, notes = [], [], []
    work = Path(tempfile.mkdtemp(prefix="album_"))

    def fail(lines=()):
        return jsonify(ok=False, errors=errors, warnings=warnings,
                       message_html=message("Albumi nuk u krijua", lines, errors=errors, warnings=warnings))

    try:
        items = extract_zip(body_file("zip", "file"), work, errors)
        if not items:
            errors.append("Nuk u gjet asnje fotografi (JPG, JPEG, PNG, WEBP) ne ZIP.")
            return fail()
        items = sort_items(items, warnings)
        photos = analyze_images(items, on_error, errors)
        if photos is None:
            return fail(["Perpunimi u ndal sipas rregullit on_error=abort."])
        if not photos:
            return fail(["Asnje fotografi e lexueshme."])

        geom = {"single": SINGLE_RECT, "collage": default_collage_rects()}
        tpl_pages = []
        if TEMPLATE_PATH.exists():
            try:
                t = analyze_template(TEMPLATE_PATH)
                if t["single_rect"]:
                    geom["single"] = t["single_rect"]
                if t["collage_rects"]:
                    geom["collage"] = t["collage_rects"]
                tpl_pages = t["collage_pages"]
            except Exception as e:
                warnings.append(f"Template PDF nuk u lexua ({e}); u perdoren pozicionet standarde.")
        else:
            notes.append("Nuk ka template te ruajtur: pozicionet jane te vleresuara.")

        collage_set = set(parse_int_list(collage_str or DEFAULT_COLLAGE_PAGES))
        if not collage_str and tpl_pages:
            collage_set = set(tpl_pages)
        every = int(every_str) if every_str.isdigit() else 0

        pages = build_layout(photos, collage_set, every, notes)
        token = secrets.token_urlsafe(16)
        filename = f"Album_{client}_{len(photos)}_Foto.pdf"
        out_dir = OUT_DIR / token
        out_dir.mkdir()
        out_path = out_dir / filename
        render_pdf(pages, photos, out_path, geom)
        checks, problems = quality_check(out_path, pages, photos)
        base = PUBLIC_URL or request.host_url.rstrip("/")
        link = f"{base}/download/{token}/{filename}"
        ok = checks["passed"]
        counts = {}
        for pg in pages:
            counts[pg["type"]] = counts.get(pg["type"], 0) + 1
        lines = [f"Fotografi te perpunuara: {len(photos)}. Faqe te krijuara: {len(pages)}.",
                 "Llojet e faqeve: " + ", ".join(f"{k}={v}" for k, v in counts.items()),
                 f"Skedari: {filename} ({checks.get('pdf_size_mb', '?')} MB)"] + notes
        all_errors = errors + problems
        title = ("Albumi u krijua me sukses" if ok and not all_errors else
                 "Albumi u krijua, por ka raporte" if ok else "Kontrolli i cilesise deshtoi")
        return jsonify(ok=ok, filename=filename, download_url=link, photos=len(photos),
                       pages=len(pages), page_types=counts, checks=checks, errors=all_errors,
                       warnings=warnings, notes=notes, order=[p["name"] for p in photos],
                       message_html=message(title, lines, link if ok else None, all_errors, warnings))
    except Exception as e:
        errors.append(f"Gabim i papritur: {type(e).__name__}: {e}")
        return fail()
    finally:
        shutil.rmtree(work, ignore_errors=True)
