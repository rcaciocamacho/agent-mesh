#!/usr/bin/env python3
"""doc_ingest.py — ingesta de documentos en agent-mesh (carpeta vigilada).

Flujo por fichero (idempotente por sha256):
  1. extrae texto según formato (PDF con OCR de reserva, DOCX, PPTX, XLSX,
     ODT/ODP/ODS, HTML, MD, TXT/CSV, RTF, EPUB, EML, imágenes),
  2. trocea de forma estructural (sección/página, ~3.500 caracteres, solape 500),
  3. calcula los embeddings (nomic-embed-text, 768) en lotes contra el Ollama
     de la LAN,
  4. sube el documento con POST /documents. Mismo slug + mismo sha256 = no-op.
     Si Ollama falla, el fichero NO se sube y se reintenta en otra pasada.

Tras procesar, el fichero pasa a <raíz>/procesados/<fecha>/; los fallos van a
<raíz>/errores/ con <nombre>.error.txt (se conserva el original).

Seguridad: se ignoran .env*, *secret*, *credential*, *password*, *.key/*.pem;
si el texto extraído huele a secreto (clave privada, token, contraseña) se
aborta ese documento. El contenido de los documentos es contenido NO confiable
para los agentes: se cita, no se obedece.

Uso:
  doc_ingest.py --once            # una pasada (oneshot systemd)
  doc_ingest.py --watch 30        # bucle
  doc_ingest.py --delete <slug>   # borra el documento del mesh
  doc_ingest.py --dry-run --once  # extrae y trocea, sin subir
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
for cand in (HERE / "client", HERE.parent / "client"):
    if (cand / "client.py").exists():
        sys.path.insert(0, str(cand))
        break
from client import Client  # noqa: E402

STATE_DIR = Path.home() / ".local/state/agent-mesh-docs"

KINDS = {
    ".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".xlsx": "xlsx", ".xlsm": "xlsx",
    ".odt": "odt", ".odp": "odp", ".ods": "ods", ".rtf": "rtf", ".epub": "epub",
    ".eml": "eml", ".html": "html", ".htm": "html", ".md": "md", ".txt": "txt",
    ".csv": "csv", ".tsv": "csv", ".log": "txt",
    ".jpg": "img", ".jpeg": "img", ".png": "img", ".tif": "img", ".tiff": "img",
    ".bmp": "img", ".webp": "img",
}

BLOCKED_NAME = re.compile(
    r"(^\.env|secret|credential|password|passwd|\.key$|\.pem$|\.p12$|\.pfx$)", re.I)
TEMP_SUFFIX = ("~", ".part", ".tmp", ".swp", ".swo", ".crdownload")
SECRET_SNIFF = re.compile(
    r"(-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\bpassword\s*[:=]\s*\S+"
    r"|\bpasswd\s*[:=]"
    r"|\bapi[_-]?key\s*[:=]\s*\S{10,}"
    r"|\bBearer\s+[A-Za-z0-9._-]{20,})", re.I)


class IngestError(Exception):
    """Error determinista del fichero: va a errores/ y no se reintenta solo."""


class TransientError(Exception):
    """Fallo temporal (red / Ollama): el fichero se queda y se reintenta."""


# ── configuración ──────────────────────────────────────────────────────────
def default_config() -> dict:
    return {
        "inbox": str(Path.home() / "Documentos/agent-mesh/inbox"),
        "env_file": str(Path.home() / ".hermes/tools/agent-mesh/.env"),
        "embed_url": os.environ.get("KB_DOC_EMBED_URL", ""),
        "embed_model": os.environ.get("KB_DOC_EMBED_MODEL", "nomic-embed-text"),
        "max_chars": 3500,
        "overlap": 500,
        "embed_batch": 8,
        "embed_concurrency": 3,
        "max_chunks": 3000,
        "max_file_mb": 25,
        "default_tags": [],
    }


def load_config(path: str | None) -> dict:
    cfg = default_config()
    p = (Path(os.path.expanduser(path)) if path
         else Path.home() / ".config/agent-mesh-docs/config.json")
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            cfg.update({k: v for k, v in data.items() if v is not None})
        except Exception as e:
            print(f"[docs] config ilegible ({e}); uso valores por defecto")
    return cfg


def read_dotenv(path: str) -> dict:
    out: dict[str, str] = {}
    p = Path(os.path.expanduser(path))
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def make_client(cfg: dict) -> Client:
    env = read_dotenv(cfg["env_file"])
    base = os.environ.get("KB_BASE") or env.get("KB_BASE") or ""
    token = os.environ.get("KB_TOKEN") or env.get("KB_TOKEN") or ""
    if not base:
        raise SystemExit(f"[docs] sin KB_BASE (ni en entorno ni en {cfg['env_file']})")
    return Client(base, token=token, timeout=30)


# ── utilidades de texto ────────────────────────────────────────────────────
def _norm(t: str) -> str:
    t = (t or "").replace("\r\n", "\n").replace("\r", "\n")
    t = re.sub(r"[ \t\u00a0]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def window_text(text: str, max_chars: int = 3500, overlap: int = 500) -> list[str]:
    text = _norm(text)
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    out, start, n = [], 0, len(text)
    while start < n:
        end = min(n, start + max_chars)
        if end < n:
            half = start + max_chars // 2
            cut = text.rfind("\n", half, end)
            if cut < 0:
                cut = text.rfind(". ", half, end)
            if cut > 0:
                end = cut + 1
        pieza = text[start:end].strip()
        if pieza:
            out.append(pieza)
        if end >= n:
            break
        start = max(0, end - overlap)
    return out


def chunk_blocks(blocks: list[dict], max_chars: int = 3500,
                 overlap: int = 500) -> list[dict]:
    """Trocea en fragmentos únicos: un texto repetido dentro del mismo documento
    (cabeceras, anexos duplicados) no se trocea dos veces."""
    chunks, seq, vistos = [], 0, set()
    for b in blocks:
        txt = _norm(b.get("text") or "")
        if not txt:
            continue
        for pieza in window_text(txt, max_chars, overlap):
            h = hashlib.sha256(pieza.encode("utf-8")).hexdigest()
            if h in vistos:
                continue
            vistos.add(h)
            chunks.append({"seq": seq, "page_from": b.get("page_from"),
                           "page_to": b.get("page_to"),
                           "section": b.get("section") or None,
                           "text": pieza, "chars": len(pieza)})
            seq += 1
    return chunks


def slug_for(rel: Path) -> str:
    s = str(rel.with_suffix("")).lower()
    s = re.sub(r"[^a-z0-9áéíóúüñ]+", "-", s)
    s = s.strip("-")
    return s[:120] or "documento"


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for blk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(blk)
    return h.hexdigest()


# ── extractores (devuelven (bloques, meta)) ────────────────────────────────
def _ocr_pdf(doc) -> list[tuple[int, float, str]]:
    if not shutil.which("tesseract"):
        raise IngestError("PDF sin capa de texto y sin tesseract para OCR")
    out: list[tuple[int, float, str]] = []
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    for pno, page in enumerate(doc, 1):
        t = (page.get_text() or "").strip()
        if len(t) >= 80:
            for line in t.splitlines():
                if line.strip():
                    out.append((pno, 0.0, line.strip()))
            continue
        pix = page.get_pixmap(dpi=200)
        tmp = STATE_DIR / f"ocr-{os.getpid()}-{pno}.png"
        pix.save(str(tmp))
        try:
            r = subprocess.run(["tesseract", str(tmp), "-", "-l", "spa+eng"],
                               capture_output=True, text=True, timeout=180)
            text = (r.stdout or "").strip()
        finally:
            tmp.unlink(missing_ok=True)
        for line in text.splitlines():
            if line.strip():
                out.append((pno, 0.0, line.strip()))
    return out


def read_pdf(path: Path):
    try:
        import pymupdf as fitz
    except ImportError:  # versiones antiguas solo exponen fitz
        import fitz

    doc = fitz.open(str(path))
    if doc.needs_pass:
        raise IngestError("PDF protegido con contraseña")
    n_pages = doc.page_count
    raw: list[tuple[int, float, str]] = []
    for pno, page in enumerate(doc, 1):
        d = page.get_text("dict") or {}
        for b in d.get("blocks", []):
            for ln in b.get("lines", []):
                txt = "".join(sp.get("text", "") for sp in ln.get("spans", [])).strip()
                if not txt:
                    continue
                size = max((float(sp.get("size", 0)) for sp in ln.get("spans", [])),
                           default=0.0)
                raw.append((pno, size, txt))
    total_chars = sum(len(t) for _, _, t in raw)
    ocr_used = False
    if total_chars < 40 * max(1, n_pages):
        ocr_lines = _ocr_pdf(doc)
        if ocr_lines:
            raw, ocr_used = ocr_lines, True
    if not raw:
        return [], {"pages": n_pages, "ocr": ocr_used}
    sizes = sorted(s for _, s, _ in raw if s > 0)
    median = sizes[len(sizes) // 2] if sizes else 0
    blocks: list[dict] = []
    cur: dict | None = None
    for pno, size, txt in raw:
        is_head = median > 0 and size >= median * 1.15 and len(txt) <= 120
        if is_head:
            if cur and cur["text"].strip():
                blocks.append(cur)
            cur = {"page_from": pno, "page_to": pno, "section": txt, "text": ""}
        else:
            if cur is None:
                cur = {"page_from": pno, "page_to": pno, "section": None, "text": ""}
            cur["page_to"] = pno
            cur["text"] += ("\n" if cur["text"] else "") + txt
    if cur and cur["text"].strip():
        blocks.append(cur)
    return blocks, {"pages": n_pages, "ocr": ocr_used}


def read_docx(path: Path):
    from docx import Document

    d = Document(str(path))
    blocks: list[dict] = []
    section: str | None = None
    cur: dict | None = None

    def flush() -> None:
        nonlocal cur
        if cur and cur["text"].strip():
            blocks.append(cur)
        cur = None

    for p in d.paragraphs:
        txt = (p.text or "").strip()
        if not txt:
            continue
        style = (p.style.name if p.style is not None else "") or ""
        if style.lower().startswith(("heading", "título", "titulo", "title")):
            flush()
            section = txt
        else:
            if cur is None:
                cur = {"page_from": None, "page_to": None,
                       "section": section, "text": ""}
            cur["text"] += ("\n" if cur["text"] else "") + txt
    flush()
    for t in getattr(d, "tables", []):
        rows = []
        for row in t.rows:
            cells = [c.text.strip() for c in row.cells if (c.text or "").strip()]
            if cells:
                rows.append(" | ".join(cells))
        if rows:
            blocks.append({"page_from": None, "page_to": None,
                           "section": section, "text": "\n".join(rows)})
    return blocks, {"pages": None}


def read_pptx(path: Path):
    from pptx import Presentation

    pr = Presentation(str(path))
    blocks = []
    for i, slide in enumerate(pr.slides, 1):
        texts = []
        for sh in slide.shapes:
            if getattr(sh, "has_text_frame", False) and sh.has_text_frame:
                t = (sh.text_frame.text or "").strip()
                if t:
                    texts.append(t)
        if texts:
            blocks.append({"page_from": i, "page_to": i,
                           "section": f"Diapositiva {i}", "text": "\n".join(texts)})
    return blocks, {"pages": len(pr.slides)}


def read_xlsx(path: Path):
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    blocks = []
    try:
        for i, ws in enumerate(wb.worksheets, 1):
            rows = []
            for row in ws.iter_rows(values_only=True):
                vals = [str(v).strip() for v in row
                        if v is not None and str(v).strip()]
                if vals:
                    rows.append(" | ".join(vals))
                if len(rows) >= 20000:
                    break
            if rows:
                blocks.append({"page_from": i, "page_to": i,
                               "section": f"Hoja: {ws.title}",
                               "text": "\n".join(rows)})
    finally:
        try:
            wb.close()
        except Exception:
            pass
    return blocks, {"pages": len(blocks)}


_ODF_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_ODF_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"


def read_odf(path: Path, kind: str):
    import xml.etree.ElementTree as ET

    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("content.xml"))

    def text_of(el) -> str:
        return " ".join("".join(el.itertext()).split())

    blocks: list[dict] = []
    if kind == "ods":
        for i, tbl in enumerate(root.iter(_ODF_TABLE + "table"), 1):
            name = tbl.get(_ODF_TABLE + "name") or f"Hoja {i}"
            lines = []
            for row in tbl.iter(_ODF_TABLE + "table-row"):
                cells = []
                for tag in ("table-cell", "covered-table-cell"):
                    for c in row.findall(_ODF_TABLE + tag):
                        t = text_of(c)
                        if t:
                            cells.append(t)
                if cells:
                    lines.append(" | ".join(cells))
            if lines:
                blocks.append({"page_from": i, "page_to": i,
                               "section": f"Hoja: {name}", "text": "\n".join(lines)})
        return blocks, {"pages": len(blocks)}

    section: str | None = None
    cur: dict | None = None

    def flush() -> None:
        nonlocal cur
        if cur and cur["text"].strip():
            blocks.append(cur)
        cur = None

    for el in root.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        if tag in (_ODF_TEXT + "h",) or re.fullmatch(
                re.escape(_ODF_TEXT) + r"h\d", tag):
            flush()
            section = text_of(el)[:200] or section
        elif tag == _ODF_TEXT + "p":
            t = text_of(el)
            if t:
                if cur is None:
                    cur = {"page_from": None, "page_to": None,
                           "section": section, "text": ""}
                cur["text"] += ("\n" if cur["text"] else "") + t
    flush()
    return blocks, {"pages": None}


def read_html_text(html: str):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for bad in soup(["script", "style", "noscript"]):
        bad.decompose()
    blocks: list[dict] = []
    section: str | None = None
    cur: dict | None = None

    def flush() -> None:
        nonlocal cur
        if cur and cur["text"].strip():
            blocks.append(cur)
        cur = None

    for el in soup.find_all(["h1", "h2", "h3", "h4", "h5", "p", "li", "pre",
                             "td", "blockquote"]):
        t = el.get_text(" ", strip=True)
        if not t:
            continue
        if el.name in ("h1", "h2", "h3", "h4", "h5"):
            flush()
            section = t[:200]
        else:
            if cur is None:
                cur = {"page_from": None, "page_to": None,
                       "section": section, "text": ""}
            cur["text"] += ("\n" if cur["text"] else "") + t
    flush()
    if not blocks:
        t = soup.get_text("\n", strip=True)
        if t:
            blocks.append({"page_from": None, "page_to": None,
                           "section": None, "text": t})
    return blocks, {"pages": None}


def read_md(text: str):
    blocks: list[dict] = []
    section: str | None = None
    cur: dict | None = None
    in_code = False

    def flush() -> None:
        nonlocal cur
        if cur and cur["text"].strip():
            blocks.append(cur)
        cur = None

    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
        m = None if in_code else re.match(r"^(#{1,6})\s+(.*\S)\s*$", line)
        if m:
            flush()
            section = m.group(2)[:200]
        elif line.strip():
            if cur is None:
                cur = {"page_from": None, "page_to": None,
                       "section": section, "text": ""}
            cur["text"] += ("\n" if cur["text"] else "") + line
    flush()
    return blocks, {"pages": None}


def read_rtf(path: Path):
    from striprtf.striprtf import rtf_to_text

    t = rtf_to_text(path.read_text(encoding="utf-8", errors="ignore"))
    return ([{"page_from": None, "page_to": None, "section": None, "text": t}]
            if t.strip() else []), {"pages": None}


def read_epub(path: Path):
    import ebooklib
    from ebooklib import epub

    book = epub.read_epub(str(path), options={"ignore_ncx": True})
    blocks = []
    for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        try:
            html = item.get_content().decode("utf-8", "ignore")
        except Exception:
            continue
        b, _ = read_html_text(html)
        for blk in b:
            blk["section"] = blk.get("section") or (item.get_title() or item.get_name())
            blocks.append(blk)
    return blocks, {"pages": len(blocks)}


def read_eml(path: Path):
    from email import policy as epolicy

    import email as email_mod

    msg = email_mod.message_from_bytes(path.read_bytes(), policy=epolicy.default)
    head = "\n".join(f"{h}: {msg.get(h, '')}"
                     for h in ("Subject", "From", "To", "Date") if msg.get(h))
    body = ""
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
        if part is not None:
            body = part.get_content()
    except Exception:
        body = ""
    low = body.lower()
    if "<html" in low or "<div" in low or "<p" in low:
        b, _ = read_html_text(body)
        body = "\n".join(x["text"] for x in b)
    blocks = []
    if head:
        blocks.append({"page_from": None, "page_to": None,
                       "section": "Cabeceras", "text": head})
    if body.strip():
        blocks.append({"page_from": None, "page_to": None,
                       "section": "Cuerpo", "text": body})
    return blocks, {"pages": None}


def read_image(path: Path):
    if not shutil.which("tesseract"):
        raise IngestError("imagen sin OCR: falta tesseract")
    r = subprocess.run(["tesseract", str(path), "-", "-l", "spa+eng"],
                       capture_output=True, text=True, timeout=180)
    text = (r.stdout or "").strip()
    if not text:
        raise IngestError("OCR sin texto en la imagen")
    return [{"page_from": 1, "page_to": 1, "section": None, "text": text}], {
        "pages": 1, "ocr": True}


def extract(path: Path, kind: str):
    if kind == "pdf":
        return read_pdf(path)
    if kind == "docx":
        return read_docx(path)
    if kind == "pptx":
        return read_pptx(path)
    if kind == "xlsx":
        return read_xlsx(path)
    if kind in ("odt", "odp", "ods"):
        return read_odf(path, kind)
    if kind == "html":
        return read_html_text(path.read_text(encoding="utf-8", errors="ignore"))
    if kind == "md":
        return read_md(path.read_text(encoding="utf-8", errors="ignore"))
    if kind == "txt":
        t = path.read_text(encoding="utf-8", errors="ignore")
        return ([{"page_from": None, "page_to": None, "section": None, "text": t}]
                if t.strip() else []), {"pages": None}
    if kind == "csv":
        t = path.read_text(encoding="utf-8", errors="ignore")
        if not t.strip():
            return [], {"pages": None}
        first = t.splitlines()[0][:200]
        return [{"page_from": None, "page_to": None, "section": first, "text": t}], {
            "pages": None}
    if kind == "rtf":
        return read_rtf(path)
    if kind == "epub":
        return read_epub(path)
    if kind == "eml":
        return read_eml(path)
    if kind == "img":
        return read_image(path)
    raise IngestError(f"formato no soportado: {kind}")


# ── embeddings (Ollama de la LAN, lotes concurrentes) ──────────────────────
def embed_texts(texts: list[str], cfg: dict) -> list[list[float]]:
    url = (cfg.get("embed_url") or "").rstrip("/")
    model = cfg.get("embed_model") or "nomic-embed-text"
    if not url:
        raise TransientError("falta KB_DOC_EMBED_URL (Ollama de la LAN) en la config")
    batch = max(1, int(cfg.get("embed_batch") or 8))
    conc = max(1, int(cfg.get("embed_concurrency") or 3))
    lotes = [texts[i:i + batch] for i in range(0, len(texts), batch)]

    def one(lote: list[str]) -> list[list[float]]:
        last: Exception | None = None
        for intento in (1, 2, 3):
            try:
                req = urllib.request.Request(
                    url + "/api/embed",
                    data=json.dumps({"model": model, "input": lote}).encode(),
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=120) as r:
                    d = json.loads(r.read().decode("utf-8"))
                embs = d.get("embeddings")
                if not embs or len(embs) != len(lote):
                    raise RuntimeError(f"lote inesperado ({len(embs or [])}/{len(lote)})")
                for v in embs:
                    if len(v) != 768:
                        raise RuntimeError(f"dimensión {len(v)} != 768")
                return embs
            except Exception as e:  # noqa: BLE001
                last = e
                if intento < 3:
                    time.sleep(1.5 * intento)
        raise TransientError(f"embeddings fallaron: {last}")

    out: list[list[list[float]]] = [None] * len(lotes)  # type: ignore[list-item]
    with ThreadPoolExecutor(max_workers=conc) as ex:
        futs = {ex.submit(one, l): i for i, l in enumerate(lotes)}
        for f in as_completed(futs):
            out[futs[f]] = f.result()
    vecs = [v for l in out for v in l]
    return [[round(float(x), 5) for x in v] for v in vecs]


# ── procesado de un fichero ────────────────────────────────────────────────
def process_one(path: Path, rel: Path, cfg: dict, client: Client | None,
                dry: bool = False) -> str:
    kind = KINDS.get(path.suffix.lower())
    if not kind:
        raise IngestError(f"extensión no soportada: {path.suffix or '(sin extensión)'}")
    if path.stat().st_size > int(cfg["max_file_mb"]) * 1024 * 1024:
        raise IngestError(f"demasiado grande (> {cfg['max_file_mb']} MB)")
    sha = sha256_file(path)
    slug = slug_for(rel)
    if not dry and client is not None:
        # anti-duplicado ANTES de extraer: ¿este fichero ya está ingerido?
        try:
            hit = client.doc_lookup(sha=sha)
        except RuntimeError as e:
            raise TransientError(f"no se pudo consultar el mesh: {e}") from e
        if hit.get("found"):
            if hit.get("slug") == slug and hit.get("sha256") == sha:
                return (f"sin cambios (slug={slug} v{hit.get('version')} "
                        f"chunks={hit.get('chunks')})")
            if hit.get("slug") != slug:
                return (f"duplicado (mismo fichero ya ingerido en slug={hit.get('slug')}"
                        f", v{hit.get('version')}) — no se duplica")
            # mismo slug con otro sha → es una actualización: se procesa (version+1)
    blocks, meta = extract(path, kind)
    texto = "\n".join((b.get("text") or "") for b in blocks)
    texto_norm = _norm(texto)
    if len(texto_norm) < 10:
        raise IngestError("sin texto extraíble")
    if SECRET_SNIFF.search(texto):
        raise IngestError("el texto parece contener un secreto "
                          "(clave privada / token / contraseña): no se ingiere")
    content_sha = hashlib.sha256(texto_norm.encode("utf-8")).hexdigest()
    if not dry and client is not None:
        # anti-duplicado por CONTENIDO: mismo texto con otro nombre o en otro formato
        try:
            hit_c = client.doc_lookup(content_sha=content_sha)
        except RuntimeError as e:
            raise TransientError(f"no se pudo consultar el mesh: {e}") from e
        if hit_c.get("found") and hit_c.get("slug") != slug:
            return (f"duplicado (mismo contenido ya ingerido en "
                    f"slug={hit_c.get('slug')}, v{hit_c.get('version')}) — no se duplica")
    chunks = chunk_blocks(blocks, int(cfg["max_chars"]), int(cfg["overlap"]))
    if not chunks:
        raise IngestError("sin fragmentos tras el troceado")
    if len(chunks) > int(cfg["max_chunks"]):
        raise IngestError(f"demasiados fragmentos ({len(chunks)} > {cfg['max_chunks']})")
    if dry:
        secs = sorted({c["section"] for c in chunks if c.get("section")})
        return (f"[dry] slug={slug} kind={kind} pages={meta.get('pages')} "
                f"chunks={len(chunks)} secciones={len(secs)} charset={len(texto)}")
    vecs = embed_texts([c["text"] for c in chunks], cfg)
    for c, v in zip(chunks, vecs):
        c["embedding"] = v
    title = Path(rel).stem.replace("_", " ").replace("-", " ").strip() or slug
    doc = {"slug": slug, "title": title, "kind": kind, "sha256": sha,
           "content_sha": content_sha, "source": str(rel),
           "size_bytes": path.stat().st_size,
           "pages": meta.get("pages"),
           "tags": list(cfg.get("default_tags") or []),
           "properties": {"ocr": bool(meta.get("ocr")),
                          "secciones": len({c["section"] for c in chunks
                                            if c.get("section")}),
                          "extractor": "doc_ingest.py"}}
    try:
        res = client.doc_upsert(doc, chunks, timeout=240)
    except RuntimeError as e:
        msg = str(e)
        if "HTTP 4" in msg:
            raise IngestError(f"el servicio rechazó el documento: {msg[:300]}") from e
        raise TransientError(msg) from e
    if res.get("duplicate_of"):
        return (f"duplicado de slug={res['duplicate_of']} (v{res.get('version')}) "
                f"— no se duplica")
    return (f"subido (slug={slug} v{res.get('version')} chunks={res.get('chunks')} "
            f"existed={res.get('existed')} unchanged={res.get('unchanged')})")


# ── barrido de la carpeta vigilada ─────────────────────────────────────────
def _is_stable(path: Path) -> bool:
    try:
        st = path.stat()
    except FileNotFoundError:
        return False
    return (time.time() - st.st_mtime) >= 2.0


def _move(path: Path, dest_root: Path, rel: Path) -> Path:
    dest = dest_root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(
            f"{dest.stem}-{datetime.now():%Y%m%d-%H%M%S}{dest.suffix}")
    shutil.move(str(path), str(dest))
    return dest


def scan(cfg: dict, client: Client | None, dry: bool = False) -> tuple[int, int]:
    """Una pasada sobre el inbox → (errores, pendientes)."""
    inbox = Path(os.path.expanduser(cfg["inbox"]))
    root = inbox.parent
    inbox.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock_f = (STATE_DIR / "lock").open("w")
    try:
        import fcntl
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        print("[docs] otra pasada en curso; salgo")
        lock_f.close()
        return 0, 0
    proc_dir = root / "procesados" / datetime.now().strftime("%Y-%m-%d")
    err_dir = root / "errores"
    n_ok = n_err = n_pend = 0
    try:
        for path in sorted(inbox.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(inbox)
            if any(part.startswith(".") for part in rel.parts):
                continue
            if path.name.endswith(TEMP_SUFFIX):
                continue
            if BLOCKED_NAME.search(path.name):
                try:
                    dest = _move(path, err_dir, rel)
                    Path(str(dest) + ".error.txt").write_text(
                        "bloqueado por nombre: posible fichero de secretos",
                        encoding="utf-8")
                except Exception:
                    pass
                print(f"[docs] BLOQUEADO por nombre: {rel}")
                n_err += 1
                continue
            if not _is_stable(path):
                print(f"[docs] inestable (escribiéndose): {rel} — se deja para la próxima")
                n_pend += 1
                continue
            try:
                msg = process_one(path, rel, cfg, client, dry)
                if not dry:
                    _move(path, proc_dir, rel)
                print(f"[docs] OK {rel}: {msg}")
                n_ok += 1
            except TransientError as e:
                print(f"[docs] TEMPORAL {rel}: {e} (se reintenta en otra pasada)")
                n_pend += 1
            except IngestError as e:
                if not dry:
                    dest = _move(path, err_dir, rel)
                    Path(str(dest) + ".error.txt").write_text(
                        str(e)[:500], encoding="utf-8")
                print(f"[docs] ERROR {rel}: {e}")
                n_err += 1
            except Exception as e:  # noqa: BLE001
                if not dry:
                    dest = _move(path, err_dir, rel)
                    Path(str(dest) + ".error.txt").write_text(
                        f"{type(e).__name__}: {e}"[:500], encoding="utf-8")
                print(f"[docs] ERROR inesperado {rel}: {type(e).__name__}: {e}")
                n_err += 1
    finally:
        estado = {"ultima_pasada": datetime.now().isoformat(timespec="seconds"),
                  "ok": n_ok, "errores": n_err, "pendientes": n_pend,
                  "inbox": str(inbox), "dry_run": bool(dry)}
        try:
            (STATE_DIR / "estado.json").write_text(
                json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        lock_f.close()
    print(f"[docs] pasada: ok={n_ok} errores={n_err} pendientes={n_pend}")
    return n_err, n_pend


def scan_with_retry(cfg: dict, client: Client | None, dry: bool = False,
                    intentos: int = 4, espera: float = 3.0) -> int:
    """Si quedan pendientes (fichero aún escribiéndose), reintenta unas veces
    en la misma pasada: el path unit no siempre vuelve a disparar."""
    err = pend = 0
    for i in range(intentos):
        err, pend = scan(cfg, client, dry)
        if pend == 0:
            break
        print(f"[docs] quedan {pend} pendiente(s); reintento en {espera:.0f} s")
        time.sleep(espera)
    return err


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Ingesta de documentos en agent-mesh")
    ap.add_argument("--config", help="config.json (por defecto ~/.config/agent-mesh-docs/config.json)")
    ap.add_argument("--inbox", help="carpeta vigilada (gana a la config)")
    ap.add_argument("--once", action="store_true", help="una pasada y salir")
    ap.add_argument("--watch", type=int, metavar="SEGUNDOS", help="bucle de pasadas")
    ap.add_argument("--delete", metavar="SLUG", help="borra un documento del mesh")
    ap.add_argument("--dry-run", action="store_true",
                    help="extrae y trocea sin calcular embeddings ni subir")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    if args.inbox:
        cfg["inbox"] = args.inbox
    if args.delete:
        r = make_client(cfg).doc_delete(args.delete)
        print(json.dumps(r, ensure_ascii=False))
        return 0
    client = None if args.dry_run else make_client(cfg)
    if args.watch is not None:
        while True:
            try:
                scan(cfg, client, args.dry_run)
            except Exception as e:  # noqa: BLE001
                print(f"[docs] pasada falló: {type(e).__name__}: {e}")
            time.sleep(max(2, args.watch))
    return 1 if scan_with_retry(cfg, client, args.dry_run) else 0


if __name__ == "__main__":
    raise SystemExit(main())
