"""Optional free OCR reader. Uses Tesseract + Poppler; no paid API or X cookie."""
import csv
import io
import ipaddress
import json
import os
import re
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ALLOWED = {"s3.pagegear.co", "pbs.twimg.com", "goo.su", "bit.ly", "drive.google.com", "docs.google.com", "drive.usercontent.google.com", "www.eneeutcd.hn", "eneeutcd.hn"}
MAX_BYTES = 20 * 1024 * 1024


def public_url(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.hostname not in ALLOWED or parsed.port not in (None, 443):
        raise ValueError("host de documento no permitido")
    addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError("destino de red no público")
    return url


class PublicRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, public_url(newurl))


def download(url, depth=0):
    source_url = url
    if depth > 3:
        raise ValueError("demasiados enlaces de documento")
    public_url(url)
    parsed = urllib.parse.urlsplit(url)
    if parsed.hostname == "pbs.twimg.com":
        query = dict(urllib.parse.parse_qsl(parsed.query))
        query["name"] = "orig"
        url = urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(query)))
    if parsed.hostname in {"drive.google.com", "docs.google.com"} and "/file/d/" in parsed.path:
        file_id = parsed.path.split("/file/d/", 1)[1].split("/", 1)[0]
        url = "https://drive.google.com/uc?export=download&id=" + urllib.parse.quote(file_id)
    opener = urllib.request.build_opener(PublicRedirect())
    for attempt in range(3):
        request = urllib.request.Request(url, headers={"User-Agent": "L327-Vigilante-OCR/2.0"})
        try:
            response = opener.open(request, timeout=25)
            break
        except urllib.error.HTTPError as error:
            if attempt == 2:
                raise
            if parsed.hostname == "pbs.twimg.com" and url != source_url and error.code in {400, 403, 404}:
                url = source_url
            elif error.code in {429, 500, 502, 503, 504}:
                time.sleep(2 ** (attempt + 1))
            else:
                raise
            error.close()
    with response:
        data = response.read(MAX_BYTES + 1)
        final_url = response.url
        mime = response.headers.get_content_type()
    if len(data) > MAX_BYTES:
        raise ValueError("documento supera 20 MB")
    if data.startswith(b"%PDF-"):
        return data, "pdf"
    if mime.startswith("image/") and mime != "image/svg+xml":
        return data, "image"
    if mime == "text/html":
        text = data.decode("utf-8", errors="replace")
        links = re.findall(r'(?:href|src)=[\"\']([^\"\']+)[\"\']', text, re.I)
        for link in links:
            target = urllib.parse.urljoin(final_url, link.replace("&amp;", "&"))
            if re.search(r"\.pdf(?:\?|$)|drive\.google\.com/file/d/", target, re.I):
                return download(target, depth + 1)
    raise ValueError("contenido no es imagen/PDF; revisar enlace manualmente")


def recognize(path, mode="11"):
    result = subprocess.run(["tesseract", str(path), "stdout", "-l", "spa+eng", "--psm", mode, "tsv"], capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
    lines = {}
    scores = []
    for row in csv.DictReader(io.StringIO(result.stdout), delimiter="\t", quoting=csv.QUOTE_NONE):
        word = (row.get("text") or "").strip()
        if not word:
            continue
        score = float(row["conf"])
        key = tuple(row[k] for k in ("page_num", "block_num", "par_num", "line_num"))
        lines.setdefault(key, []).append(word)
        if score >= 0:
            scores.append(score)
    text = "\n".join(" ".join(words) for words in lines.values())
    unit = {"text": text, "confidence": round(sum(scores) / len(scores), 1) if scores else 0}
    if mode == "11":
        # Sparse layout can omit whole rows even when its remaining words score highly.
        def location_rows(value):
            return sum(bool(re.search(r"\b(?:colonias? y barrios|aldeas?)\s*\)?:", line, re.I))
                       for line in value["text"].splitlines())

        has_circuit = re.search(r"\b[A-Z]{2,4}\s*[-_]\s*L\s*[-_]?\s*\d{3}\b", text, re.I)
        def sector_context(value):
            return any(re.search(r"\b(?:tocoa|la ceiba)\b.*\b(?:toronjal|potreritos)\b", line, re.I)
                       for line in value["text"].splitlines())

        sector = re.search(r"\b(?:toronjal|potreritos)\b", text, re.I)
        if unit["confidence"] < 55 or (sector and not sector_context(unit)) or (not has_circuit and not location_rows(unit)):
            alternative = recognize(path, "6")
            if alternative["confidence"] >= 55 and (sector_context(alternative) or location_rows(alternative) > location_rows(unit)):
                return alternative
            if unit["confidence"] < 55 and alternative["confidence"] > unit["confidence"]:
                return alternative
    return unit


def extract(data, kind):
    with tempfile.TemporaryDirectory(prefix="l327-ocr-") as temp:
        root = Path(temp)
        if kind == "pdf":
            source = root / "input.pdf"
            source.write_bytes(data)
            info = subprocess.run(["pdfinfo", str(source)], capture_output=True, text=True, timeout=15, check=True).stdout
            count = re.search(r"^Pages:\s*(\d+)", info, re.M)
            if not count or int(count[1]) > 20:
                raise ValueError("PDF supera 20 páginas; dividir o revisar manualmente")
            subprocess.run(["pdftoppm", "-scale-to", "2400", "-png", str(source), str(root / "page")], capture_output=True, timeout=120, check=True)
            pages = sorted(root.glob("page-*.png"))
        else:
            source = root / "image"
            source.write_bytes(data)
            pages = [source]
        units = []
        for page in pages:
            unit = recognize(page)
            if unit["confidence"] < 55 or len(unit["text"].strip()) < 10:
                from PIL import Image, ImageOps
                with Image.open(page) as image:
                    gray = ImageOps.autocontrast(ImageOps.grayscale(ImageOps.exif_transpose(image)))
                    scale = min(2, 2800 / max(gray.size))
                    enhanced = gray.resize(tuple(max(1, round(n * scale)) for n in gray.size), Image.Resampling.LANCZOS)
                    path = root / "enhanced.png"
                    enhanced.save(path)
                alternative = recognize(path)
                if len(alternative["text"].strip()) >= 10 and (len(unit["text"].strip()) < 10 or alternative["confidence"] > unit["confidence"]):
                    unit = alternative
            units.append(unit)
        if sum(len(u["text"]) for u in units) > 60000:
            raise ValueError("texto OCR demasiado extenso")
        return units


def api(base, token, path, payload=None):
    request = urllib.request.Request(base + path, data=json.dumps(payload).encode() if payload is not None else None, headers={"Authorization": "Bearer " + token, "Content-Type": "application/json", "User-Agent": "L327-Vigilante-OCR/2.0", "Accept": "application/json"})
    # No redirect may forward the administration secret to a different host.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(NoRedirect())
    for attempt in range(5):
        try:
            with opener.open(request, timeout=50) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in {409, 429, 500, 502, 503, 504} or attempt == 4:
                raise
            error.close()
            time.sleep(min(10, 2 ** (attempt + 1)))


def probe_image():
    from datetime import datetime, timedelta, timezone
    from PIL import Image, ImageDraw, ImageFont
    tomorrow = datetime.now(timezone(timedelta(hours=-6))) + timedelta(days=1)
    image = Image.new("RGB", (1800, 600), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 54)
    for index, line in enumerate(["PRUEBA EBNMZ", "Mantenimiento programado", "Circuito: L-327", tomorrow.strftime("Fecha: %d/%m/%Y")]):
        draw.text((50, 50 + index * 115), line, font=font, fill="black")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue(), "image"


def main():
    base = os.environ.get("BOT_URL", "").rstrip("/")
    token = os.environ.get("ADMIN_TOKEN", "")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path:
        raise ValueError("BOT_URL debe ser el origen HTTPS del Worker")
    if not token:
        raise ValueError("falta ADMIN_TOKEN")
    items = api(base, token, "/media?limit=48")["items"]
    deadline = time.monotonic() + 360
    processed = 0
    failures = 0
    reviews = 0
    for item in items:
        if time.monotonic() >= deadline:
            break
        processed += 1
        try:
            data, kind = probe_image() if item.get("probe") else download(item["url"])
            units = extract(data, kind)
        except Exception as error:
            failures += 1
            # Never print exception URLs or response bodies: they may contain secrets.
            category = type(error).__name__
            if isinstance(error, urllib.error.HTTPError):
                category = f"descarga HTTP {error.code}"
            print(item["id"][:12], "OCR pendiente:", category)
            try:
                api(base, token, "/ingest", {"id": item["id"], "error": category})
            except (OSError, ValueError) as report_error:
                print(item["id"][:12], "falló el registro del error:", type(report_error).__name__)
        else:
            try:
                result = api(base, token, "/ingest", {"id": item["id"], "units": units})
            except (OSError, ValueError) as ingest_error:
                failures += 1
                print(item["id"][:12], "resultado pendiente:", type(ingest_error).__name__)
                continue
            if result.get("needs_review") or result.get("reason", "").startswith("OCR"):
                reviews += 1
            print(item["id"][:12], json.dumps(result, ensure_ascii=False))
        time.sleep(1.2)
    summary = f"Documentos procesados: {processed} de {len(items)}. Requieren revisión: {reviews}. Fallos de ejecución: {failures}."
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as report:
            report.write("## Resultado del lector OCR\n\n" + summary + "\n\nLas imágenes ilegibles permanecen pendientes; no se aceptan como avisos ni se declaran leídas correctamente.\n")
    if failures:
        raise SystemExit(f"{failures} fallos de ejecución; consultar el estado protegido del bot")


if __name__ == "__main__":
    main()
