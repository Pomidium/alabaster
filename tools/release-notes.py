#!/usr/bin/env python3
"""Publish the release notes the way Forgejo does (https://codeberg.org/forgejo/forgejo).

Each change adds one file, release-notes/<number>.md, holding lines such as
`feat: ...`, `fix: ...` or, when it breaks something, `feat!: ...`.
`tools/release-notes.py 0.2.0` gathers them into release-notes-published/0.2.0.md,
lists that release at the top of RELEASE-NOTES.md and removes the gathered files.
"""
import glob
import os
import re
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
GROUPS = [("!", "Breaking changes"), ("feat", "Features"), ("fix", "Bug fixes"), ("", "Other changes")]


def main(version):
    os.chdir(ROOT)
    files = sorted(glob.glob("release-notes/[0-9]*.md"), key=lambda f: int(re.findall(r"\d+", f)[-1]))
    if not files:
        sys.exit("no release-notes/<number>.md files to publish")
    found = {title: [] for _, title in GROUPS}
    for f in files:
        for entry in filter(None, (l.strip() for l in open(f, encoding="utf-8"))):
            m = re.match(r"(\w+)(\([^)]*\))?(!)?:\s*(.*)", entry)
            kind, text = (("!" if m.group(3) else m.group(1)), m.group(4)) if m else ("", entry)
            found[dict(GROUPS).get(kind, "Other changes")].append(text)
    out = ["# Alabaster %s" % version, ""]
    for _, title in GROUPS:
        if found[title]:
            out += ["## %s" % title, ""] + ["- %s" % t for t in found[title]] + [""]
    os.makedirs("release-notes-published", exist_ok=True)
    with open("release-notes-published/%s.md" % version, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out))
    index = open("RELEASE-NOTES.md", encoding="utf-8").read()
    head, mark, rest = index.partition("\n## ")
    entry = "\n## %s\n\nSee the [Alabaster %s release notes](release-notes-published/%s.md).\n" % ((version,) * 3)
    with open("RELEASE-NOTES.md", "w", encoding="utf-8") as fh:
        fh.write(head.rstrip("\n") + "\n" + entry + (mark + rest if mark else ""))
    for f in files:
        os.remove(f)
    print("published release-notes-published/%s.md from %d files" % (version, len(files)))


if __name__ == "__main__":
    main(sys.argv[1]) if len(sys.argv) == 2 else sys.exit(__doc__)
