"""The following helper is executed only in the task container via Context.exec."""

READER = r'''
import json, os, shutil, subprocess, sys
from pathlib import Path

def stop(code, **extra):
    payload = {"error": code}
    payload.update(extra)
    print(json.dumps(payload))
    raise SystemExit(0)

def prepare_pdf(path):
    # Prefer PDFium. Keep the original text layer even on pages requiring vision.
    try:
        import pypdfium2 as pdfium
    except ImportError:
        pdfium = None
    if pdfium:
        doc = pdfium.PdfDocument(path)
        def read(n, out):
            page = doc[n-1]
            w, h = page.get_size()
            text = page.get_textpage().get_text_bounded().strip()
            # A tiny selectable header/footer can coexist with a scanned document.
            def large(image):
                x, y, r, b = image.get_bounds()
                return abs((r-x)*(b-y)) >= w*h*0.15
            if not text or any(large(img) for img in page.get_objects(
                    filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE])):
                page.render(scale=min(3, 1800/max(w,h))).to_pil().save(out)
            return text
        return len(doc), read

    try:
        import fitz
    except ImportError:
        fitz = None
    if fitz is not None and hasattr(fitz, "open"):
        doc = fitz.open(path)
        def read(n, out):
            page = doc[n-1]
            text = page.get_text("text", sort=True).strip()
            if not text or any(fitz.Rect(i["bbox"]).get_area() >= page.rect.get_area()*0.15
                               for i in page.get_image_info()):
                zoom = min(3, 1800/max(page.rect.width, page.rect.height))
                page.get_pixmap(matrix=fitz.Matrix(zoom, zoom)).save(str(out))
            return text
        return len(doc), read

    def poppler(*args):
        if not shutil.which(args[0]):
            stop("backend")
        return subprocess.check_output(args, text=True, encoding="utf8", timeout=10,
                                       stderr=subprocess.DEVNULL)
    try:
        from pypdf import PdfReader
    except ImportError:
        info = poppler("pdfinfo", path)
        count = int(next(s.partition(":")[2] for s in info.splitlines() if s.startswith("Pages:")))
        doc = None
    else:
        doc = PdfReader(path)
        count = len(doc.pages)
    def read(n, out):
        limits = ["-f",str(n),"-l",str(n)]
        if doc is None:
            text = poppler("pdftotext","-layout",*limits,path,"-").strip()
        else:
            text = (doc.pages[n-1].extract_text() or "").strip()
        if not text or (len(text)<100 and shutil.which("pdftoppm")):
            poppler("pdftoppm", *limits, "-scale-to","1800","-singlefile",
                    "-png",path,out.with_suffix(""))
        return text
    return count, read

def main():
    path, requested, folder = json.loads(sys.argv[1])
    path = Path(path)
    if path.resolve(strict=True) != path or not path.is_file():
        stop("path")
    if not 0 < path.stat().st_size <= 24*1024*1024:
        stop("size")
    with path.open("rb") as f:
        magic = f.read(8)
    if path.suffix.lower() != ".pdf":
        if not (magic == b"\x89PNG\r\n\x1a\n" or magic.startswith(b"\xff\xd8\xff")):
            stop("format")
        if path.stat().st_size > 4*1024*1024:
            stop("size")
        try:
            from PIL import Image
        except ImportError:
            pass
        else:
            with Image.open(path) as image:
                if image.width * image.height > 16000000:
                    stop("size")
                image.verify()
        print(json.dumps({"pages":[[1, "", True]]}))
        return
    if not magic.startswith(b"%PDF-"):
        stop("format")
    count, read = prepare_pdf(path)
    if not requested and count > 6:
        stop("range", count=count)
    pages = requested or list(range(1,count+1))
    if not pages or max(pages) > count:
        stop("page", count=count)
    os.mkdir(folder, mode=0o700)
    result = []
    try:
        total = 0
        for n in pages:
            out = Path(folder) / (str(n)+".png")
            text = read(n, out)
            total += len(text.encode("utf8"))
            if total > 20000 or (out.exists() and out.stat().st_size > 4194304):
                stop("size")
            result.append([n,text,out.exists()])
        print(json.dumps({"pages":result, "count":count}, ensure_ascii=False))
    finally:
        if not any(img for _,_,img in result) or sys.exc_info()[0] is not None:
            shutil.rmtree(folder, ignore_errors=True)

try:
    main()
except FileNotFoundError:
    stop("missing")
except ImportError:
    stop("backend")
except Exception:
    stop("document")
'''
