import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import alabaster  # noqa: E402


def png(w, h):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    rows = b"".join(b"\x00" + b"\xff\xff\xff" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def pdf(words):
    stream = zlib.compress(("BT /F1 12 Tf 72 720 Td (%s) Tj ET" % words).encode())
    return (b"%PDF-1.4\n1 0 obj\n<< /Length " + str(len(stream)).encode()
            + b" /Filter /FlateDecode >>\nstream\n" + stream + b"\nendstream\nendobj\n%%EOF\n")


class Brain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.db = os.path.join(self.dir, "store", "brain.db")
        self.addCleanup(self.tmp.cleanup)

    def path(self, name, content):
        full = os.path.join(self.dir, name)
        with open(full, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode())
        return full

    def run_cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            got = alabaster.main(["--db", self.db, "--json"] + list(args))
        self.assertEqual(got, code, err.getvalue())
        return json.loads(out.getvalue()) if code == 0 else err.getvalue()

    def names(self, *query, **kw):
        extra = [x for k, v in kw.items() for x in ("--" + k, v)]
        return sorted(r["name"] for r in self.run_cli("search", *query, *extra))

    def test_text_is_found_by_any_part_of_a_word(self):
        self.path("plan.md", "# Roadmap\nShip the quarterly photosynthesis report\nsecond line: ok\n")
        self.path("other.txt", "nothing relevant here")
        self.run_cli("add", self.dir)
        self.assertEqual(self.names("synthes"), ["plan.md"])          # middle of a word
        self.assertEqual(self.names("QUARTERLY", "ship"), ["plan.md"])  # every word, any case
        self.assertEqual(self.names("ok"), ["plan.md"])                # shorter than the index unit
        self.assertEqual(self.names("quarterly", "absent"), [])
        self.path("odd.txt", "growth of 100% in file_name")
        self.run_cli("add", self.dir)
        self.assertEqual(self.names("100%"), ["odd.txt"])              # signs mean themselves
        self.assertEqual(self.names("file_n"), ["odd.txt"])
        self.assertEqual(self.names("fileXn"), [])
        self.path("old.txt", "first line\r\nthe second line here\rthird")
        self.run_cli("add", self.dir)
        self.assertEqual(self.names("second line here"), ["old.txt"])        # a quoted phrase is one term
        self.assertEqual(self.names("here second"), [])
        where = self.run_cli("search", "SECOND")[0]["matches"][-1]       # lines count the same however they end
        self.assertEqual((where["line"], where["text"]), (2, "the second line here"))
        self.assertEqual(self.run_cli("show", "old.txt", "--lines", "2-3")["body"], "2  the second line here\n3  third")
        hit = self.run_cli("search", "photosynthesis")[0]
        self.assertIn({"in": "body", "line": 2}, [{"in": m["in"], "line": m["line"]} for m in hit["matches"]])

    def test_files_that_are_not_text_get_a_summary_that_is_found(self):
        doc = os.path.join(self.dir, "memo.docx")
        with zipfile.ZipFile(doc, "w") as z:
            z.writestr("word/document.xml", "<w:document><w:p><w:t>Budget for the</w:t></w:p>"
                       "<w:p><w:t>zeppelin hangar</w:t></w:p></w:document>")
        self.path("pic.png", png(40, 30))
        self.path("blob.bin", b"\x00\x01\x02" * 50 + b"EMBEDDED_MARKER_STRING" + b"\x00\xff" * 50)
        self.path("paper.pdf", pdf("Thermodynamics of sourdough"))
        self.path("empty.dat", b"")
        self.run_cli("add", self.dir)
        self.path("page.html", "<html><body><script>var hidden = 1</script><p>Visible &amp; plain</p></body></html>")
        self.run_cli("add", self.dir)
        self.assertEqual(self.names("Visible & plain"), ["page.html"])
        self.assertEqual(self.names("hidden"), [])
        self.assertEqual(self.names("zeppelin"), ["memo.docx"])
        self.assertEqual(self.names("EMBEDDED_MARKER"), ["blob.bin"])
        self.assertEqual(self.names("sourdough"), ["paper.pdf"])
        self.assertEqual(self.names("40x30"), ["pic.png"])
        self.assertEqual(self.names(kind="image"), ["pic.png"])
        for name in ("memo.docx", "pic.png", "blob.bin", "paper.pdf", "empty.dat"):
            self.assertTrue(self.run_cli("show", name)["summary"].startswith(name), name)
        self.run_cli("describe", "pic.png", "whiteboard photo of the launch checklist")
        self.assertEqual(self.names("checklist"), ["pic.png"])

    def test_tags_links_and_mentions_tie_items_together(self):
        a = self.path("alpha.md", "see [[beta]] and [[gamma.png|the chart]]")
        self.path("beta.md", "plain")
        self.path("gamma.png", png(2, 2))
        self.path("delta.txt", "alone")
        self.run_cli("add", self.dir, "--tag", "Project X, draft")
        self.run_cli("untag", "delta.txt", "project-x", "draft")
        self.run_cli("link", "beta.md", "gamma.png", "--as", "illustrated by")
        ties = {r["name"]: r["why"] for r in self.run_cli("related", "gamma.png")}
        self.assertEqual(sorted(ties), ["alpha.md", "beta.md"])
        self.assertIn("linked from it (illustrated by)", ties["beta.md"])
        self.assertIn("mentioned by it as [[…]]", ties["alpha.md"])
        self.assertTrue(any(w.startswith("shares tags:") for w in ties["alpha.md"]))
        self.assertEqual(self.run_cli("related", "delta.txt"), [])
        self.assertEqual(self.names(tag="project-x"), ["alpha.md", "beta.md", "gamma.png"])
        self.assertEqual(self.names("project-x"), ["alpha.md", "beta.md", "gamma.png"])  # tags are searched too
        kinds = {e["type"] for e in self.run_cli("graph")["edges"]}
        self.assertEqual(kinds, {"link", "mention", "tag"})
        self.run_cli("remove", a)
        self.assertEqual(sorted(r["name"] for r in self.run_cli("related", "gamma.png")), ["beta.md"])

    def test_changes_are_picked_up_and_what_was_given_is_kept(self):
        f = self.path("note.txt", "the first wording")
        self.run_cli("add", f, "--tag", "keep", "--summary", "my own words")
        self.assertEqual(self.run_cli("add", f)[0]["status"], "unchanged")
        self.path("note.txt", "a second wording entirely")
        os.utime(f, (1, 1))
        self.assertEqual(self.run_cli("add", f)[0]["status"], "updated")
        self.assertEqual(self.names("first"), [])
        self.assertEqual(self.names("second"), ["note.txt"])
        shown = self.run_cli("show", "note")
        self.assertEqual((shown["summary"], shown["tags"]), ("my own words", ["keep"]))
        self.assertEqual([r["action"] for r in self.run_cli("log")], ["updated", "added"])

    def test_the_store_is_one_file_that_can_give_files_back(self):
        raw = png(3, 3)
        f = self.path("keep.png", raw)
        self.run_cli("add", f, "--embed")
        os.remove(f)
        moved = os.path.join(self.dir, "elsewhere.db")
        os.rename(self.db, moved)
        self.assertEqual(os.listdir(os.path.dirname(self.db)), [])   # nothing beside the one file
        self.db = moved
        back = os.path.join(self.dir, "back.png")
        self.run_cli("export", "keep.png", back)
        with open(back, "rb") as fh:
            self.assertEqual(fh.read(), raw)

    def test_mistakes_are_said_plainly(self):
        self.path("one.txt", "x")
        self.path("one.md", "y")
        self.run_cli("add", self.dir)
        self.assertIn("matches several", self.run_cli("show", "one", code=1))
        self.assertIn("no item matches", self.run_cli("show", "zzz", code=1))
        missing = self.run_cli("add", os.path.join(self.dir, "not-there"))
        self.assertTrue(missing[0]["status"].startswith("failed"))


if __name__ == "__main__":
    unittest.main()
