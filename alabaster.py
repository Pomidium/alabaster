#!/usr/bin/env python3
"""Alabaster: a second brain for AI agents.

One SQLite file holds every file you give it: its text (or, for files that are
not text, a summary made automatically), its tags, and its links to other
files. Everything is found again by keyword.

This file is the shell: it keeps the database, runs the other programs a
machine may have for reading files, and talks to whoever uses it. Everything
that is worked out from bytes (what a file is, its text, its summary, the names
it mentions, where a searched word stands) is the core, written in Truss
(core/), which this file asks by running it.
"""
import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import zlib

__version__ = "0.2.0"

HERE = os.path.dirname(os.path.realpath(__file__))
TARGETS = {("Darwin", "arm64"): "aarch64-apple-darwin", ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
           ("Linux", "arm64"): "aarch64-unknown-linux-gnu", ("Linux", "x86_64"): "x86_64-unknown-linux-gnu"}
SKIP_DIRS = {"node_modules", "__pycache__"}
# What the core may ask other programs about (core/read.truss).
NEED_PDF, NEED_IMAGE, NEED_MEDIA, NEED_FILE, NEED_DOC, NEED_SQLITE = 1, 2, 4, 8, 16, 32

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


class CoreStopped(Problem):
    """The core gave up on what it was asked."""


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


# ------------------------------------------------------------ asking the core

def core_path():
    system = (platform.system(), platform.machine())
    path = os.path.join(HERE, "programs", TARGETS.get(system, "none"), "alabaster-core")
    if not os.path.exists(path):
        raise Problem("Alabaster's core runs on Apple Silicon Macs and on Linux (arm64, x86-64); "
                      "there is none for %s %s" % system)
    return path


def ask(*fields):
    """Ask the core: fields out, fields back (core/wire.truss is the other side)."""
    sent = b"".join(b"%d\n%s" % (len(f), f) for f in (f if isinstance(f, bytes) else str(f).encode() for f in fields))
    done = subprocess.run([core_path()], input=b"%d\n%s" % (len(sent), sent), stdout=subprocess.PIPE)
    if done.returncode:
        raise CoreStopped("the core could not answer (%d)" % done.returncode)
    got, at = [], 0
    while at < len(done.stdout):
        end = done.stdout.index(b"\n", at)
        size = int(done.stdout[at:end])
        got.append(done.stdout[end + 1:end + 1 + size])
        at = end + 1 + size
    return got


# ------------------------------------- the other programs that can read a file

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


# Swift, not Truss: it is calls into Apple's own readers from end to end.
MAC_HELPER = r"""
import Foundation
import Vision
import PDFKit
import AppKit
let a = CommandLine.arguments
let url = URL(fileURLWithPath: a[2])
if a[1] == "pdf" {
    guard let d = PDFDocument(url: url) else { exit(1) }
    print("pages: \(d.pageCount)\n")
    print(d.string ?? "")
} else {
    guard let img = NSImage(contentsOf: url),
          let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { exit(1) }
    print("\(cg.width)x\(cg.height)")
    let ocr = VNRecognizeTextRequest()
    ocr.recognitionLevel = .accurate
    let cls = VNClassifyImageRequest()
    try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([ocr, cls])
    let labels = (cls.results ?? []).filter { $0.confidence > 0.3 }.prefix(8).map { $0.identifier }
    if !labels.isEmpty { print("shows: " + labels.joined(separator: ", ")) }
    print("")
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


def sqlite_tables(path):
    try:
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        rows = db.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        db.close()
    except sqlite3.Error:
        return "", ""
    return "SQLite database: %s" % ", ".join("%s %s" % r[:2] for r in rows), "\n".join(r[2] or "" for r in rows)


def tools(need, path):
    """What the programs the core named say of a file: (details, text, what `file` calls it)."""
    details = body = says = ""
    if need & NEED_PDF:
        body = run(["pdftotext", "-layout", path, "-"]) if shutil.which("pdftotext") else ""
        if not body.strip() and mac_helper():
            details, _, body = run([mac_helper(), "pdf", path]).partition("\n\n")
    if need & NEED_IMAGE:
        if mac_helper():
            details, _, body = run([mac_helper(), "img", path]).partition("\n\n")
        if not details and shutil.which("tesseract"):
            body = run(["tesseract", path, "-"])
    if need & NEED_MEDIA and shutil.which("ffprobe"):
        details = run(["ffprobe", "-v", "quiet", "-of", "compact=nokey=0", "-show_entries",
                       "format=duration:format_tags:stream=codec_type,codec_name,width,height,sample_rate", path])
    if need & NEED_DOC and shutil.which("textutil"):
        body = run(["textutil", "-convert", "txt", "-stdout", path])
    if need & NEED_SQLITE:
        details, body = sqlite_tables(path)
    if need & NEED_FILE and shutil.which("file"):
        says = run(["file", "-b", path])
    return details, body[:4000000], says


def read_files(files):
    """What each of some files is, by the core: for each (name, path, bytes), with a path or
    with bytes, a dict of kind, stem, summary, body and refs; None for one that cannot be read."""
    sent = ["read"]
    for name, path, data in files:
        sent += [name, os.fsencode(path) + b"\0" if path else b"", data or b""]
    got, at, out, unsettled = ask(*sent), 0, [], []
    hook = os.environ.get("ALABASTER_SUMMARIZER")
    for name, path, data in files:
        if got[at] != b"1":
            out.append(None)
            at += 1
            continue
        kind, need, stem, details, body, summary, refs = got[at + 1:at + 8]
        at += 8
        out.append({"kind": kind.decode(), "stem": stem.decode("utf-8", "replace"), "summary": summary, "body": body,
                    "refs": refs.decode("utf-8", "replace").split()})
        need = int(need)
        said = hook and path and kind != b"text" and run(shlex.split(hook) + [path], timeout=300)
        if (need or said) and path:
            unsettled.append((len(out) - 1, [name, kind, details, body] + list(tools(need, path)) + [said or ""]))
        elif need:
            unsettled.append((len(out) - 1, [name, kind, details, body, "", "", "", ""]))
    if unsettled:
        got = ask("settle", *[f for _, fields in unsettled for f in fields])
        for n, (index, _) in enumerate(unsettled):
            out[index].update(kind=got[3 * n].decode(), summary=got[3 * n + 1], body=got[3 * n + 2])
    for reading in out:
        if reading:
            reading["summary"] = reading["summary"].decode("utf-8", "replace")
            reading["body"] = reading["body"].decode("utf-8", "replace")
    return out


def read_each(files):
    """read_files, with one file the core gives up on costing that file alone."""
    try:
        return read_files(files)
    except CoreStopped:
        if len(files) == 1:
            return [None]
        return read_each(files[:len(files) // 2]) + read_each(files[len(files) // 2:])


def add(con, sources, tags=(), summary=None, embed=False):
    """Put files in the store, or bring them up to date. A source is a path, or a (name, bytes)
    pair for what has no file. Returns (id, what happened) for each, in order."""
    results, fresh = [None] * len(sources), []
    for n, source in enumerate(sources):
        try:
            if isinstance(source, tuple):
                name, data = source
                key, path, size, mtime, sha = "stdin:" + name, None, len(data), time.time(), hashlib.sha256(data).hexdigest()
            else:
                key = path = os.path.abspath(source)
                name, data, st = os.path.basename(path), None, os.stat(path)
                size, mtime = st.st_size, st.st_mtime
                old = con.execute("SELECT id, size, mtime FROM items WHERE path=?", (key,)).fetchone()
                if old and old["size"] == size and old["mtime"] == mtime and not (tags or summary or embed):
                    results[n] = (old["id"], "unchanged")
                    continue
                digest = hashlib.sha256()
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        digest.update(chunk)
                sha = digest.hexdigest()
        except OSError as e:
            results[n] = (None, "failed: %s" % e.strerror)
            continue
        old = con.execute("SELECT id, sha, described FROM items WHERE path=?", (key,)).fetchone()
        if old and old["sha"] == sha:
            con.execute("UPDATE items SET mtime=?, size=? WHERE id=?", (mtime, size, old["id"]))
            results[n] = (old["id"], "unchanged")
        else:
            fresh.append((n, key, name, path, data, size, mtime, sha, old))
    while fresh:    # asked a batch at a time, so that no answer is larger than memory likes
        batch, weight = [], 0
        while fresh and len(batch) < 256 and weight < (64 << 20):
            batch.append(fresh.pop(0))
            weight += min(batch[-1][5], 2 << 20)
        readings = read_each([(b[2], b[3], b[4]) for b in batch])
        for (n, key, name, path, data, size, mtime, sha, old), reading in zip(batch, readings):
            if reading is None:
                results[n] = (None, "failed: could not be read")
            elif old:
                keep = con.execute("SELECT summary FROM items WHERE id=?", (old["id"],)).fetchone()[0] \
                    if old["described"] else reading["summary"]
                con.execute("UPDATE items SET name=?, stem=?, kind=?, size=?, sha=?, mtime=?, summary=?, body=? WHERE id=?",
                            (name, reading["stem"], reading["kind"], size, sha, mtime, keep, reading["body"], old["id"]))
                con.execute("DELETE FROM refs WHERE src=?", (old["id"],))
                results[n] = (old["id"], "updated")
            else:
                results[n] = (con.execute(
                    "INSERT INTO items(path, name, stem, kind, size, sha, mtime, added, summary, body) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (key, name, reading["stem"], reading["kind"], size, sha, mtime, time.time(), reading["summary"],
                     reading["body"])).lastrowid, "added")
            if reading:
                for target in reading["refs"]:
                    con.execute("INSERT OR IGNORE INTO refs VALUES(?,?)", (results[n][0], target))
                note(con, results[n][1], results[n][0], key)
    for source, (item_id, _) in zip(sources, results):
        if item_id is None:
            continue
        if summary:
            con.execute("UPDATE items SET summary=?, described=1 WHERE id=?", (summary, item_id))
        if tags:
            set_tags(con, item_id, add=tags)
        if embed:
            data = source[1] if isinstance(source, tuple) else open(source, "rb").read()
            con.execute("INSERT OR REPLACE INTO blobs VALUES(?,?)", (item_id, zlib.compress(data, 6)))
    return results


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


def search(con, terms=(), tag=None, kind=None, limit=20, only=None):
    """Items holding every one of the terms (any part of a word counts), best first."""
    terms = terms.split() if isinstance(terms, str) else [t for t in terms if t]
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
    return con.execute(sql, args + order + [limit]).fetchall()


def matches(rows, terms, most=3):
    """Where the terms stand in each item, by the core: for each a list of
    (summary or body, line number, the line cut around the term)."""
    if not rows or not terms:
        return [[] for _ in rows]
    sent = ["match", most, len(terms)] + list(terms)
    for r in rows:
        sent += [r["summary"] or "", r["body"] or ""]
    got, out, at = ask(*sent), [[]], 0
    while at < len(got):
        if got[at]:
            out[-1].append((got[at].decode(), int(got[at + 1]), got[at + 2].decode("utf-8", "replace")))
            at += 3
        else:                       # an empty field closes one item's list
            out.append([])
            at += 1
    return out[:len(rows)]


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
    p.add_argument("query", nargs="*", help="words that must all be present; any part of a word matches; quote a phrase")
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
            skip = {os.path.abspath(db_path) + end for end in ("", "-journal", "-wal", "-shm")}
            paths = list(walk(args.paths, skip))
            sources = [(args.name or "note-%d.txt" % time.time(), sys.stdin.buffer.read()) if p == "-" else p
                       for p in paths]
            data, counts = [], {}
            for path, (item_id, status) in zip(paths, add(con, sources, split_tags(args.tag), args.summary, args.embed)):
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
            rows = search(con, args.query, args.tag, args.kind, args.limit, only)
            data = []
            for r, found in zip(rows, matches(rows, args.query, most)):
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
                rows = body.split("\n")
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
