#!/usr/bin/env python3
"""Alabaster: a second brain for AI agents.

One SQLite file holds every file you give it: its text (or, for files that are
not text, a summary made automatically), its tags, and its links to other
files. Everything is found again by keyword. Python standard library only.
"""
import argparse
import gzip
import hashlib
import html
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import time
import zipfile
import zlib

__version__ = "0.1.0"

HEAD = 64 << 20          # bytes of a file read for extraction
MAX_BODY = 2_000_000     # characters of text kept per file
SKIP_DIRS = {"node_modules", "__pycache__"}

SCHEMA = """
CREATE TABLE items(
  id INTEGER PRIMARY KEY, path TEXT UNIQUE, name TEXT, stem TEXT, kind TEXT,
  size INTEGER, sha TEXT, mtime REAL, added REAL,
  summary TEXT, body TEXT, tags TEXT DEFAULT '', described INTEGER DEFAULT 0);
CREATE INDEX items_stem ON items(stem);
CREATE TABLE tags(item INTEGER REFERENCES items(id) ON DELETE CASCADE, tag TEXT,
  PRIMARY KEY(item, tag)) WITHOUT ROWID;
CREATE INDEX tags_tag ON tags(tag);
CREATE TABLE links(src INTEGER REFERENCES items(id) ON DELETE CASCADE,
  dst INTEGER REFERENCES items(id) ON DELETE CASCADE, rel TEXT DEFAULT '',
  PRIMARY KEY(src, dst, rel)) WITHOUT ROWID;
CREATE INDEX links_dst ON links(dst);
CREATE TABLE refs(src INTEGER REFERENCES items(id) ON DELETE CASCADE, target TEXT,
  PRIMARY KEY(src, target)) WITHOUT ROWID;
CREATE INDEX refs_target ON refs(target);
CREATE TABLE blobs(item INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE, data BLOB);
CREATE TABLE log(at REAL, action TEXT, item TEXT, detail TEXT);
CREATE VIEW doc AS SELECT id,
  name || char(10) || tags || char(10) || summary || char(10) || body AS text FROM items;
"""

# The index holds no word positions (detail=none): it only narrows a search to
# the few items worth reading, which keeps the store close to the size of its text.
FTS = """
CREATE VIRTUAL TABLE fts USING fts5(text, content='doc', content_rowid='id',
  tokenize='trigram', detail=none);
CREATE TRIGGER items_ai AFTER INSERT ON items BEGIN
  INSERT INTO fts(rowid, text) SELECT id, text FROM doc WHERE id = new.id; END;
CREATE TRIGGER items_bd BEFORE DELETE ON items BEGIN
  INSERT INTO fts(fts, rowid, text) SELECT 'delete', id, text FROM doc WHERE id = old.id; END;
CREATE TRIGGER items_bu BEFORE UPDATE OF name, summary, body, tags ON items BEGIN
  INSERT INTO fts(fts, rowid, text) SELECT 'delete', id, text FROM doc WHERE id = old.id; END;
CREATE TRIGGER items_au AFTER UPDATE OF name, summary, body, tags ON items BEGIN
  INSERT INTO fts(rowid, text) SELECT id, text FROM doc WHERE id = new.id; END;
"""


class Problem(Exception):
    """Something the caller can fix; printed without a traceback."""


# ---------------------------------------------------------------- the store

def default_db():
    if os.environ.get("ALABASTER_DB"):
        return os.environ["ALABASTER_DB"]
    if os.path.exists("alabaster.db"):
        return "alabaster.db"
    return os.path.join(os.path.expanduser("~"), ".alabaster", "brain.db")


def connect(path=None):
    path = path or default_db()
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    if con.execute("PRAGMA user_version").fetchone()[0] == 0:
        con.executescript(SCHEMA)
        try:
            con.executescript(FTS)
        except sqlite3.OperationalError:
            con.rollback()  # SQLite older than 3.34: search reads every item instead
        con.execute("PRAGMA user_version=1")
        con.commit()
    return con


def has_fts(con):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE name='fts'").fetchone())


def note(con, action, item, detail=""):
    con.execute("INSERT INTO log VALUES(?,?,?,?)", (time.time(), action, str(item), detail))


def find_item(con, ref):
    """An item by id, path, name, or an unambiguous part of its name."""
    ref = str(ref).lstrip("#") if str(ref).lstrip("#").isdigit() else str(ref)
    if ref.isdigit():
        row = con.execute("SELECT * FROM items WHERE id=?", (int(ref),)).fetchone()
        if row:
            return row
    rows = con.execute("SELECT * FROM items WHERE path=? OR path=?",
                       (ref, os.path.abspath(ref))).fetchall()
    if not rows:
        rows = con.execute("SELECT * FROM items WHERE lower(name)=? OR stem=?",
                           (ref.lower(), ref.lower())).fetchall()
    if not rows:
        rows = con.execute("SELECT * FROM items WHERE instr(lower(name), ?)",
                           (ref.lower(),)).fetchall()
    if not rows:
        raise Problem("no item matches %r" % ref)
    if len(rows) > 1:
        raise Problem("%r matches several items: %s" % (
            ref, ", ".join("#%d %s" % (r["id"], r["name"]) for r in rows[:8])))
    return rows[0]


def clean_tag(tag):
    return re.sub(r"\s+", "-", tag.strip().lstrip("#").lower())


def split_tags(values):
    out = []
    for v in values or []:
        out += [clean_tag(t) for t in v.split(",") if clean_tag(t)]
    return out


def set_tags(con, item_id, add=(), drop=()):
    for t in add:
        con.execute("INSERT OR IGNORE INTO tags VALUES(?,?)", (item_id, t))
    for t in drop:
        con.execute("DELETE FROM tags WHERE item=? AND tag=?", (item_id, t))
    tags = [r[0] for r in con.execute("SELECT tag FROM tags WHERE item=? ORDER BY tag", (item_id,))]
    con.execute("UPDATE items SET tags=? WHERE id=?", (" ".join(tags), item_id))
    return tags


# ------------------------------------------------- turning a file into text

def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d%s" % (n, unit)) if unit == "B" else ("%.1f%s" % (n, unit))
        n /= 1024.0


def run(cmd, timeout=60):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
        return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def as_text(data):
    """The bytes as a string if they are text, else None."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        if e.start >= len(data) - 4 and len(data) >= HEAD:   # cut mid-character
            return data[:e.start].decode("utf-8-sig", "replace")
    sample = data[:8192]
    odd = sum(1 for b in sample if b < 9 or 13 < b < 32)
    return data.decode("latin-1") if sample and odd * 50 < len(sample) else None


def strip_tags(markup, breaks=()):
    for tag in breaks:
        markup = re.sub(r"</%s\s*>" % tag, "\n", markup)
    markup = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", markup)
    markup = re.sub(r"(?s)<[^>]*>", " " if not breaks else "", markup)
    text = html.unescape(markup)
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", text)).strip()


def zip_text(z, names):
    def member(n):
        return z.read(n).decode("utf-8", "replace")
    if "word/document.xml" in names:
        return "Word document", strip_tags(member("word/document.xml"), ["w:p"])
    slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                    key=lambda n: int(re.findall(r"\d+", n)[-1]))
    if slides:
        parts = ["[slide %d]\n%s" % (i, strip_tags(member(n), ["a:p"])) for i, n in enumerate(slides, 1)]
        return "PowerPoint, %d slides" % len(slides), "\n".join(parts)
    if "xl/workbook.xml" in names:
        sheets = re.findall(r'<sheet\b[^>]*\bname="([^"]*)"', member("xl/workbook.xml"))
        cells = strip_tags(member("xl/sharedStrings.xml"), ["si"]) if "xl/sharedStrings.xml" in names else ""
        return "Excel workbook, sheets: %s" % ", ".join(html.unescape(s) for s in sheets), cells
    if "content.xml" in names and "mimetype" in names:
        return "OpenDocument file", strip_tags(member("content.xml"), ["text:p", "text:h"])
    pages = [n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))]
    if "META-INF/container.xml" in names and pages:
        return "EPUB book, %d sections" % len(pages), "\n".join(
            strip_tags(member(n), ["p", "h1", "h2", "h3", "div", "li"]) for n in pages)
    return "zip archive, %d entries" % len(names), "\n".join(names)


def pdf_crude(data):
    """Text of a simple PDF with nothing but zlib: good enough to search."""
    out = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        raw = m.group(1)
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
        for block in re.findall(rb"BT(.*?)ET", raw, re.S):
            words = re.findall(rb"\(((?:\\.|[^\\()])*)\)", block)
            line = b"".join(re.sub(rb"\\([()\\])", rb"\1", w) for w in words)
            if line:
                out.append(line.decode("latin-1"))
    text = "\n".join(out)
    good = sum(1 for c in text if c.isalnum() or c.isspace())
    return text if text and good * 10 >= len(text) * 7 else ""


MAC_HELPER = r"""
import Foundation
import Vision
import PDFKit
import AppKit
let a = CommandLine.arguments
let url = URL(fileURLWithPath: a[2])
if a[1] == "pdf" {
    guard let d = PDFDocument(url: url) else { exit(1) }
    print("pages: \(d.pageCount)")
    print(d.string ?? "")
} else {
    guard let img = NSImage(contentsOf: url),
          let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { exit(1) }
    print("size: \(cg.width)x\(cg.height)")
    let ocr = VNRecognizeTextRequest()
    ocr.recognitionLevel = .accurate
    let cls = VNClassifyImageRequest()
    try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([ocr, cls])
    let labels = (cls.results ?? []).filter { $0.confidence > 0.3 }.prefix(8).map { $0.identifier }
    print("shows: " + labels.joined(separator: ", "))
    for o in ocr.results ?? [] { if let c = o.topCandidates(1).first { print(c.string) } }
}
"""


def mac_helper():
    """On macOS, a small program that reads images and PDFs; built once."""
    if sys.platform != "darwin" or not shutil.which("swiftc"):
        return None
    cache = os.path.join(os.path.expanduser("~"), ".cache", "alabaster")
    exe = os.path.join(cache, "machelper-" + hashlib.sha1(MAC_HELPER.encode()).hexdigest()[:10])
    if os.path.exists(exe):
        return exe
    if os.path.exists(exe + ".failed"):
        return None
    os.makedirs(cache, exist_ok=True)
    with open(exe + ".swift", "w") as f:
        f.write(MAC_HELPER)
    try:
        ok = subprocess.run(["swiftc", "-O", exe + ".swift", "-o", exe], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=300).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    os.remove(exe + ".swift")
    if not ok:
        open(exe + ".failed", "w").close()
    return exe if ok else None


def image_size(data):
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", data[16:24])
        if data[:4] == b"GIF8":
            return struct.unpack("<HH", data[6:10])
        if data[:2] == b"BM":
            w, h = struct.unpack("<ii", data[18:26])
            return w, abs(h)
        if data[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(data) and data[i] == 0xFF:
                marker, length = data[i + 1], struct.unpack(">H", data[i + 2:i + 4])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return w, h
                i += 2 + length
    except struct.error:
        pass
    return None


IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".heic", ".heif", ".tif", ".tiff", ".ico", ".avif"}
MEDIA_EXT = {".mp3", ".wav", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".aiff", ".wma",
             ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".wmv", ".flv", ".mpg", ".mpeg", ".3gp"}


def image(path, data):
    lines, helper = [], path and mac_helper()
    seen = helper and run([helper, "img", path])
    if seen:
        rows = seen.splitlines()
        lines.append(rows[0].replace("size: ", ""))
        if rows[1].strip() != "shows:":
            lines.append(rows[1])
        words = "\n".join(rows[2:]).strip()
    else:
        size = image_size(data)
        if size:
            lines.append("%dx%d" % size)
        words = run(["tesseract", path, "-"]).strip() if path and shutil.which("tesseract") else ""
    if words:
        lines.append("text in the image:")
    return "image", "\n".join(lines), words


def media(path):
    out = run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path])
    if not out:
        return ""
    try:
        info = json.loads(out)
    except ValueError:
        return ""
    lines, fmt = [], info.get("format", {})
    if fmt.get("duration"):
        secs = int(float(fmt["duration"]))
        lines.append("duration %d:%02d" % (secs // 60, secs % 60))
    for s in info.get("streams", []):
        bits = [s.get("codec_type", "?"), s.get("codec_name", "?")]
        if s.get("width"):
            bits.append("%sx%s" % (s["width"], s["height"]))
        if s.get("sample_rate"):
            bits.append("%s Hz" % s["sample_rate"])
        lines.append(" ".join(bits))
    for k, v in sorted((fmt.get("tags") or {}).items()):
        lines.append("%s: %s" % (k, v))
    return "\n".join(lines)


def strings(data, limit=20000):
    found, total = [], 0
    for m in re.finditer(rb"[\x20-\x7e]{6,}", data):
        found.append(m.group().decode("ascii"))
        total += len(found[-1])
        if total > limit:
            break
    return "\n".join(found)


def extract(name, data, path=None):
    """(kind, details for the summary, searchable text) for any file at all."""
    ext = os.path.splitext(name)[1].lower()
    if not data:
        return "empty", "an empty file: nothing in it (or not downloaded yet, if it sits in a cloud folder)", ""
    if data[:4] == b"%PDF":
        text = run(["pdftotext", "-layout", path, "-"]) if path and shutil.which("pdftotext") else ""
        pages = ""
        if not text and path and mac_helper():
            got = run([mac_helper(), "pdf", path])
            pages, _, text = got.partition("\n")
        return "pdf", pages, text.strip() or pdf_crude(data)
    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(path or io.BytesIO(data)) as z:
                what, text = zip_text(z, z.namelist())
            return ("archive" if what.startswith("zip") else "document"), what, text
        except (zipfile.BadZipFile, KeyError, OSError):
            pass
    if data[:16] == b"SQLite format 3\x00" and path:
        try:
            db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
            rows = db.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
            db.close()
            return "database", "SQLite database: %s" % ", ".join("%s %s" % r[:2] for r in rows), \
                "\n".join(r[2] or "" for r in rows)
        except sqlite3.Error:
            pass
    if data[:2] == b"\x1f\x8b" or data[257:262] == b"ustar":
        try:
            with tarfile.open(path, "r:*") if path else tarfile.open(fileobj=io.BytesIO(data)) as t:
                names = t.getnames()
            return "archive", "tar archive, %d entries" % len(names), "\n".join(names)
        except (tarfile.TarError, OSError, EOFError):
            pass
        try:
            inner = gzip.GzipFile(fileobj=io.BytesIO(data)).read(HEAD)
            kind, what, text = extract(name[:-3] if ext == ".gz" else name, inner)
            return kind, ("gzip of: " + what).strip(), text
        except (OSError, EOFError, zlib.error):
            pass
    if ext in IMAGE_EXT or image_size(data):
        if ext != ".svg":
            return image(path, data)
    if (ext in MEDIA_EXT or data[4:8] == b"ftyp" or data[:4] in (b"RIFF", b"OggS", b"fLaC", b"ID3\x03", b"ID3\x04")) \
            and path and shutil.which("ffprobe"):
        got = media(path)
        if got:
            return "media", got, ""
    text = as_text(data)
    if text is not None:
        if ext in (".html", ".htm", ".xhtml") or text.lstrip()[:15].lower().startswith(("<!doctype html", "<html")):
            title = re.search(r"(?is)<title[^>]*>(.*?)</title>", text)
            return "web page", ("title: " + html.unescape(title.group(1)).strip()) if title else "", \
                strip_tags(text, ["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "br"])
        if text.startswith("{\\rtf"):
            plain = run(["textutil", "-convert", "txt", "-stdout", path]) if path and shutil.which("textutil") else ""
            return "document", "RTF document", plain or re.sub(r"\\[a-z]+-?\d* ?|[{}]", "", text)
        return "text", "", text
    if ext in (".doc", ".pages", ".wordml", ".webarchive") and path and shutil.which("textutil"):
        plain = run(["textutil", "-convert", "txt", "-stdout", path])
        if plain.strip():
            return "document", "", plain
    what = run(["file", "-b", path]).strip() if path and shutil.which("file") else ""
    return "binary", what, strings(data)


def summarize(name, kind, size, details, body):
    head = "%s: %s, %s" % (name, kind, human(size))
    lines = [head] + ([details] if details else [])
    words = body.split()
    if kind == "text":
        lines[0] += ", %d lines, %d words" % (body.count("\n") + 1 if body else 0, len(words))
        heads = re.findall(r"(?m)^#{1,3} +(.+)$", body)[:12] if name.lower().endswith((".md", ".markdown")) else []
        if heads:
            lines.append("headings: " + "; ".join(h.strip() for h in heads))
    if words:
        start = " ".join(words[:60])
        lines.append("begins: " + (start[:400] + ("…" if len(words) > 60 or len(start) > 400 else "")))
    elif kind not in ("text", "empty"):
        lines.append("no readable text inside; describe it with: alabaster describe")
    return "\n".join(lines)


WIKILINK = re.compile(r"\[\[([^\[\]\n|#]+)(?:[#|][^\[\]\n]*)?\]\]")


def store(con, key, name, data, size, mtime, sha, path=None, tags=(), summary=None, embed=False):
    """Put one file in the store, or bring it up to date. Returns (id, what happened)."""
    old = con.execute("SELECT * FROM items WHERE path=?", (key,)).fetchone()
    if old and old["sha"] == sha:
        item_id, status = old["id"], "unchanged"
        con.execute("UPDATE items SET mtime=?, size=? WHERE id=?", (mtime, size, item_id))
    else:
        kind, details, body = extract(name, data, path)
        hook = os.environ.get("ALABASTER_SUMMARIZER")
        if hook and kind != "text" and path:
            said = run(shlex.split(hook) + [path], timeout=300).strip()
            details = (details + "\n" + said).strip() if said else details
        body = body[:MAX_BODY]
        made = summarize(name, kind, size, details, body)
        stem = os.path.splitext(name)[0].lower()
        if old:
            item_id, status = old["id"], "updated"
            keep = old["summary"] if old["described"] else made
            con.execute("UPDATE items SET name=?, stem=?, kind=?, size=?, sha=?, mtime=?, summary=?, body=? WHERE id=?",
                        (name, stem, kind, size, sha, mtime, keep, body, item_id))
            con.execute("DELETE FROM refs WHERE src=?", (item_id,))
        else:
            status = "added"
            item_id = con.execute(
                "INSERT INTO items(path, name, stem, kind, size, sha, mtime, added, summary, body) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (key, name, stem, kind, size, sha, mtime, time.time(), made, body)).lastrowid
        if kind in ("text", "web page"):
            for target in set(WIKILINK.findall(body)):
                target = os.path.basename(target.strip()).lower()
                con.execute("INSERT OR IGNORE INTO refs VALUES(?,?)", (item_id, target))
        note(con, status, item_id, key)
    if summary:
        con.execute("UPDATE items SET summary=?, described=1 WHERE id=?", (summary, item_id))
    if tags:
        set_tags(con, item_id, add=tags)
    if embed:
        if path:
            with open(path, "rb") as f:
                data = f.read()
        con.execute("INSERT OR REPLACE INTO blobs VALUES(?,?)", (item_id, zlib.compress(data, 6)))
    return item_id, status


def add_path(con, path, **opts):
    full = os.path.abspath(path)
    st = os.stat(full)
    old = con.execute("SELECT id, size, mtime FROM items WHERE path=?", (full,)).fetchone()
    if old and old["size"] == st.st_size and old["mtime"] == st.st_mtime \
            and not (opts.get("tags") or opts.get("summary") or opts.get("embed")):
        return old["id"], "unchanged"
    digest = hashlib.sha256()
    with open(full, "rb") as f:
        data = f.read(HEAD)
        digest.update(data)
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return store(con, full, os.path.basename(full), data, st.st_size, st.st_mtime, digest.hexdigest(), full, **opts)


def walk(paths, skip):
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS)
                for f in sorted(files):
                    full = os.path.join(root, f)
                    if not f.startswith(".") and os.path.isfile(full) and os.path.abspath(full) not in skip:
                        yield full
        else:
            yield p


# ------------------------------------------------------------------ finding

def like(term):
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search(con, query="", tag=None, kind=None, limit=20, only=None):
    """Items holding every word of the query (any part of a word counts), best first."""
    try:
        terms = shlex.split(query)
    except ValueError:
        terms = query.split()
    source = "fts d JOIN items i ON i.id = d.rowid" if has_fts(con) else "doc d JOIN items i ON i.id = d.id"
    where, args, order = [], [], []
    for t in terms:
        plain = not re.search(r"[%_\\]", t)      # ESCAPE would keep the index from being used
        where.append("d.text LIKE ?" + ("" if plain else " ESCAPE '\\'"))
        args.append("%" + t + "%" if plain else like(t))
    if terms:   # a word in the name counts most, then in the summary, then the newest
        order = [like(terms[0])] * 2
    for t in split_tags([tag] if tag else []):
        where.append("i.id IN (SELECT item FROM tags WHERE tag=?)")
        args.append(t)
    if kind:
        where.append("i.kind=?")
        args.append(kind)
    if only is not None:
        where.append("i.id=?")
        args.append(only)
    sql = "SELECT i.* FROM %s %s ORDER BY %s i.added DESC, i.id DESC LIMIT ?" % (
        source, ("WHERE " + " AND ".join(where)) if where else "",
        "i.name LIKE ? ESCAPE '\\' DESC, i.summary LIKE ? ESCAPE '\\' DESC," if order else "")
    return terms, con.execute(sql, args + order + [limit]).fetchall()


def matches(row, terms, most=3):
    """Where the words sit: (place, line number, the line cut around the word)."""
    low, out = [t.lower() for t in terms], []
    for place in ("summary", "body"):
        for n, line in enumerate((row[place] or "").splitlines(), 1):
            folded = line.lower()
            at = min([p for p in (folded.find(t) for t in low) if p >= 0] or [-1])
            if at >= 0:
                a, b = max(0, at - 70), min(len(line), at + 110)
                out.append((place, n, ("…" if a else "") + line[a:b].strip() + ("…" if b < len(line) else "")))
                if most and len(out) >= most:
                    return out
    return out


def related(con, item_id):
    """Every item tied to this one, and how: {id: [reasons]}."""
    ties = {}

    def tie(other, why):
        if other != item_id:
            ties.setdefault(other, []).append(why)
    for r in con.execute("SELECT dst, rel FROM links WHERE src=?", (item_id,)):
        tie(r[0], "links to it" + (" (%s)" % r[1] if r[1] else ""))
    for r in con.execute("SELECT src, rel FROM links WHERE dst=?", (item_id,)):
        tie(r[0], "linked from it" + (" (%s)" % r[1] if r[1] else ""))
    for r in con.execute("SELECT i.id FROM refs r JOIN items i ON r.target IN (i.stem, lower(i.name)) WHERE r.src=?",
                         (item_id,)):
        tie(r[0], "mentions it as [[…]]")
    for r in con.execute("SELECT r.src FROM items i JOIN refs r ON r.target IN (i.stem, lower(i.name)) WHERE i.id=?",
                         (item_id,)):
        tie(r[0], "mentioned by it as [[…]]")
    for r in con.execute("SELECT b.item, group_concat(b.tag, ', ') FROM tags a JOIN tags b ON a.tag = b.tag "
                         "WHERE a.item=? AND b.item<>? GROUP BY b.item ORDER BY count(*) DESC", (item_id, item_id)):
        tie(r[0], "shares tags: " + r[1])
    return ties


def graph(con):
    nodes = [{"id": r["id"], "name": r["name"], "kind": r["kind"], "tags": r["tags"].split()}
             for r in con.execute("SELECT id, name, kind, tags FROM items ORDER BY id")]
    edges = [{"from": r[0], "to": r[1], "type": "link", "label": r[2]}
             for r in con.execute("SELECT src, dst, rel FROM links")]
    edges += [{"from": r[0], "to": r[1], "type": "mention", "label": ""} for r in con.execute(
        "SELECT r.src, i.id FROM refs r JOIN items i ON r.target IN (i.stem, lower(i.name)) WHERE r.src<>i.id")]
    edges += [{"from": r[0], "to": r[1], "type": "tag", "label": r[2]} for r in con.execute(
        "SELECT a.item, b.item, a.tag FROM tags a JOIN tags b ON a.tag=b.tag AND a.item<b.item")]
    return {"nodes": nodes, "edges": edges}


# ------------------------------------------------------------- command line

def brief(row):
    return dict({k: row[k] for k in ("id", "name", "kind", "size", "path")}, tags=row["tags"].split())


def line(row):
    tags = ("  #" + " #".join(row["tags"].split())) if row["tags"] else ""
    return "#%d  %s  [%s, %s]%s" % (row["id"], row["name"], row["kind"], human(row["size"]), tags)


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="the store file (default: $ALABASTER_DB, ./alabaster.db, ~/.alabaster/brain.db)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="answer in JSON")
    ap = argparse.ArgumentParser(prog="alabaster", parents=[common], description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", metavar="command")

    def command(name, text, **kw):
        return sub.add_parser(name, parents=[common], help=text, description=text, **kw)

    p = command("add", "put files or folders in (or bring them up to date); '-' reads standard input")
    p.add_argument("paths", nargs="+")
    p.add_argument("-t", "--tag", action="append", help="tag to give them (repeat, or separate with commas)")
    p.add_argument("-s", "--summary", help="your own summary, kept in place of the automatic one")
    p.add_argument("-n", "--name", help="name for what comes from standard input")
    p.add_argument("-e", "--embed", action="store_true", help="keep the file itself inside the store too")
    p = command("search", "find by keyword in names, summaries, text and tags", aliases=["find", "list"])
    p.add_argument("query", nargs="*", help="words that must all be present; any part of a word matches")
    p.add_argument("-t", "--tag")
    p.add_argument("-k", "--kind", help="text, document, pdf, image, media, archive, database, web page, binary, empty")
    p.add_argument("-l", "--limit", type=int, default=20)
    p.add_argument("-m", "--matches", type=int, default=3, help="matching lines shown per item (0: all)")
    p.add_argument("-i", "--in", dest="only", metavar="ITEM", help="look inside one item only, showing every match")
    p = command("show", "one item: summary, tags, ties; its text with --body")
    p.add_argument("item")
    p.add_argument("-b", "--body", action="store_true", help="print the text")
    p.add_argument("-L", "--lines", metavar="A-B", help="print only these lines of the text")
    p = command("describe", "replace an item's summary with your own words")
    p.add_argument("item")
    p.add_argument("summary")
    p = command("tag", "give an item tags; items sharing a tag are tied")
    p.add_argument("item")
    p.add_argument("tags", nargs="+")
    p = command("untag", "take tags off an item")
    p.add_argument("item")
    p.add_argument("tags", nargs="+")
    p = command("link", "tie one item to another, optionally saying how")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("-a", "--as", dest="rel", default="", help="what the tie means, e.g. 'cites'")
    p = command("unlink", "remove the ties from one item to another")
    p.add_argument("src")
    p.add_argument("dst")
    p = command("related", "everything tied to an item, and how")
    p.add_argument("item")
    command("tags", "every tag and how many items carry it")
    command("graph", "all items and ties, as JSON")
    p = command("remove", "take items out of the store (the files themselves are untouched)")
    p.add_argument("items", nargs="+")
    p = command("export", "write an item back out as a file")
    p.add_argument("item")
    p.add_argument("to", nargs="?")
    p = command("log", "what changed in the store, newest first")
    p.add_argument("-l", "--limit", type=int, default=30)
    command("stats", "where the store is and what is in it")

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 0
    as_json = getattr(args, "json", False)
    out = []            # plain lines
    data = None         # the same, as JSON

    try:
        db_path = getattr(args, "db", None) or default_db()
        con = connect(db_path)
        cmd = {"find": "search", "list": "search"}.get(args.cmd, args.cmd)

        if cmd == "add":
            opts = dict(tags=split_tags(args.tag), summary=args.summary, embed=args.embed)
            skip = {os.path.abspath(db_path) + end for end in ("", "-journal", "-wal", "-shm")}
            data, counts = [], {}
            for path in walk(args.paths, skip):
                try:
                    if path == "-":
                        raw = sys.stdin.buffer.read()
                        name = args.name or "note-%d.txt" % time.time()
                        item_id, status = store(con, "stdin:" + name, name, raw, len(raw), time.time(),
                                                hashlib.sha256(raw).hexdigest(), **opts)
                    else:
                        item_id, status = add_path(con, path, **opts)
                except OSError as e:
                    item_id, status = None, "failed: %s" % e.strerror
                counts[status] = counts.get(status, 0) + 1
                data.append({"id": item_id, "path": path, "status": status})
                if len(data) <= 50:
                    out.append("%s  %s  %s" % ("#%d" % item_id if item_id else "-", status, path))
            if len(data) > 50:
                out.append("… and %d more" % (len(data) - 50))
            out.append(", ".join("%d %s" % (n, s) for s, n in sorted(counts.items())) or "nothing to add")

        elif cmd == "search":
            only = find_item(con, args.only)["id"] if args.only else None
            most = 0 if args.only else args.matches
            terms, rows = search(con, " ".join(args.query), args.tag, args.kind, args.limit, only)
            data = []
            for r in rows:
                found = matches(r, terms, most) if terms else []
                data.append(dict(brief(r), matches=[{"in": m[0], "line": m[1], "text": m[2]} for m in found]))
                out.append(line(r))
                out += ["    %s:%d  %s" % m for m in found]
            if not rows:
                out.append("nothing found")

        elif cmd == "show":
            r = find_item(con, args.item)
            ties = related(con, r["id"])
            body = r["body"] or ""
            if args.lines:
                a, _, b = args.lines.partition("-")
                rows = body.splitlines()
                a, b = max(1, int(a or 1)), int(b or a or len(rows))
                body = "\n".join("%d  %s" % (n, t) for n, t in enumerate(rows[a - 1:b], a))
            data = dict(brief(r), sha256=r["sha"], summary=r["summary"], related=sorted(ties),
                        embedded=bool(con.execute("SELECT 1 FROM blobs WHERE item=?", (r["id"],)).fetchone()))
            if args.body or args.lines:
                data["body"] = body
                out.append(body)
            else:
                out += [line(r), r["path"], "", r["summary"], ""]
                out.append("%d characters of text (see it with --body); tied to %d items (see: related)"
                           % (len(body), len(ties)))

        elif cmd == "describe":
            r = find_item(con, args.item)
            con.execute("UPDATE items SET summary=?, described=1 WHERE id=?", (args.summary, r["id"]))
            note(con, "described", r["id"], args.summary[:200])
            data = brief(r)
            out.append("described " + line(r))

        elif cmd in ("tag", "untag"):
            r = find_item(con, args.item)
            tags = split_tags(args.tags)
            now = set_tags(con, r["id"], **{"add" if cmd == "tag" else "drop": tags})
            note(con, cmd, r["id"], " ".join(tags))
            data = dict(brief(r), tags=now)
            out.append("#%d  %s  %s" % (r["id"], r["name"], " ".join("#" + t for t in now) or "(no tags)"))

        elif cmd in ("link", "unlink"):
            a, b = find_item(con, args.src), find_item(con, args.dst)
            if a["id"] == b["id"]:
                raise Problem("an item cannot be linked to itself")
            if cmd == "link":
                con.execute("INSERT OR IGNORE INTO links VALUES(?,?,?)", (a["id"], b["id"], args.rel))
            else:
                con.execute("DELETE FROM links WHERE src=? AND dst=?", (a["id"], b["id"]))
            note(con, cmd, a["id"], "%d %s" % (b["id"], getattr(args, "rel", "")))
            data = {"from": a["id"], "to": b["id"], "label": getattr(args, "rel", "")}
            out.append("%s #%d %s -> #%d %s" % ("linked" if cmd == "link" else "unlinked",
                                                a["id"], a["name"], b["id"], b["name"]))

        elif cmd == "related":
            r = find_item(con, args.item)
            data = []
            for other, why in related(con, r["id"]).items():
                o = con.execute("SELECT * FROM items WHERE id=?", (other,)).fetchone()
                data.append(dict(brief(o), why=why))
                out.append(line(o))
                out += ["    " + w for w in why]
            if not data:
                out.append("nothing is tied to #%d %s yet" % (r["id"], r["name"]))

        elif cmd == "tags":
            rows = con.execute("SELECT tag, count(*) FROM tags GROUP BY tag ORDER BY 2 DESC, 1").fetchall()
            data = [{"tag": t, "items": n} for t, n in rows]
            out += ["#%s  %d" % (t, n) for t, n in rows] or ["no tags yet"]

        elif cmd == "graph":
            data = graph(con)
            as_json = True

        elif cmd == "remove":
            data = []
            for ref in args.items:
                r = find_item(con, ref)
                con.execute("DELETE FROM items WHERE id=?", (r["id"],))
                note(con, "removed", r["id"], r["path"])
                data.append(brief(r))
                out.append("removed " + line(r))

        elif cmd == "export":
            r = find_item(con, args.item)
            to = args.to or r["name"]
            if os.path.isdir(to):
                to = os.path.join(to, r["name"])
            blob = con.execute("SELECT data FROM blobs WHERE item=?", (r["id"],)).fetchone()
            if blob:
                content, how = zlib.decompress(blob[0]), "the file kept in the store"
            elif os.path.isfile(r["path"]):
                with open(r["path"], "rb") as f:
                    content, how = f.read(), "the file where it still lives"
            else:
                content, how = (r["body"] or "").encode("utf-8"), "its text only: the file itself was not kept (add --embed)"
            with open(to, "wb") as f:
                f.write(content)
            data = {"id": r["id"], "to": os.path.abspath(to), "bytes": len(content), "from": how}
            out.append("wrote %s (%s) from %s" % (to, human(len(content)), how))

        elif cmd == "log":
            rows = con.execute("SELECT * FROM log ORDER BY rowid DESC LIMIT ?", (args.limit,)).fetchall()
            data = [dict(r) for r in rows]
            out += ["%s  %-9s #%s  %s" % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["at"])),
                                          r["action"], r["item"], r["detail"]) for r in rows] or ["nothing yet"]

        elif cmd == "stats":
            kinds = con.execute("SELECT kind, count(*) FROM items GROUP BY kind ORDER BY 2 DESC").fetchall()
            data = {"store": os.path.abspath(db_path), "bytes": os.path.getsize(db_path),
                    "items": sum(n for _, n in kinds), "kinds": dict(kinds),
                    "tags": con.execute("SELECT count(DISTINCT tag) FROM tags").fetchone()[0],
                    "links": con.execute("SELECT count(*) FROM links").fetchone()[0],
                    "indexed": has_fts(con)}
            out.append("%s (%s)" % (data["store"], human(data["bytes"])))
            out.append("%d items (%s), %d tags, %d links" % (
                data["items"], ", ".join("%d %s" % (n, k) for k, n in kinds) or "empty", data["tags"], data["links"]))

        con.commit()
        con.close()
    except (Problem, sqlite3.Error, ValueError) as e:
        print("alabaster: %s" % e, file=sys.stderr)
        return 1
    try:
        print(json.dumps(data, ensure_ascii=False, indent=1) if as_json else "\n".join(out))
    except BrokenPipeError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
