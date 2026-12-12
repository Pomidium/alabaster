# Alabaster

A second brain for AI agents. Give it any file; it keeps the file's text, or, when the file is not text, a summary it writes itself. Find things again by keyword, and tie them together with tags and links the way Obsidian does.

- **One file.** The whole brain is a single SQLite file. Copy it to a USB stick, a synced folder (Dropbox, iCloud, Drive), a server or a git repository, and it works there.
- **Light.** One Python file, standard library only, nothing to install beyond Python 3.8+. The store is about 1.1 to 1.6 times the size of the text in it.
- **Fast.** Measured on a laptop with 5,000 notes (20 MB): added in 3.3 s, checked again for changes in 0.15 s, any search answered in under 0.1 s.

## Install

    git clone https://github.com/Pomidium/alabaster.git
    ln -s "$PWD/alabaster/alabaster.py" ~/.local/bin/alabaster

or `pip install git+https://github.com/Pomidium/alabaster.git`, or just copy `alabaster.py` and run it with `python3`.

## Use

    alabaster add notes/ report.pdf photo.jpg --tag project-x    # files or whole folders
    echo "decided: ship friday" | alabaster add - --name decision.txt
    alabaster search ship frid                 # every word must be there; parts of words match
    alabaster search --tag project-x --kind image
    alabaster search budget --in report.pdf    # "command-F" inside one item: every matching line
    alabaster show report.pdf                  # summary, tags; --body for the text, --lines 40-60 for part
    alabaster describe photo.jpg "whiteboard after the planning meeting"
    alabaster tag report.pdf finance q3
    alabaster link report.pdf photo.jpg --as "illustrated by"
    alabaster related report.pdf               # everything tied to it, and why
    alabaster graph                            # all items and ties as JSON
    alabaster export photo.jpg copy.jpg
    alabaster log                              # what changed in the store
    alabaster stats

An item is named by its number (`12` or `#12`), its path, its name, or any part of its name that fits only one item. Add `--json` to any command for JSON. Running `add` again on the same files only re-reads the ones that changed, and keeps their tags and your descriptions.

### Where the store lives

`--db FILE`, else `$ALABASTER_DB`, else `./alabaster.db` if there is one, else `~/.alabaster/brain.db`. The store records where each file was and what it said, not the file itself; `add --embed` puts the file inside too, so that `export` can give it back anywhere.

### How items are tied

- **Tags**: items sharing a tag are related.
- **Links**: `link A B --as "cites"`, one direction, with an optional label.
- **Mentions**: `[[name]]` in a text file ties it to the item of that name, as in Obsidian, even if that item is added later.

### What is made of each kind of file

| File | What becomes searchable |
| --- | --- |
| Text of any kind (notes, code, CSV, JSON…) | the text itself |
| PDF | its text (`pdftotext`, or macOS's own reader, or a built-in reader for simple PDFs) |
| Word, PowerPoint, Excel, OpenDocument, EPUB, RTF, web pages | their text |
| Images | size; on macOS also what the picture shows and any writing in it; elsewhere writing is read if `tesseract` is installed |
| Audio, video | length, streams and embedded tags, if `ffprobe` is installed |
| Zip and tar archives | the list of files inside |
| SQLite databases | tables and their definitions |
| Anything else | what `file` says it is, plus the readable strings inside it |

Speech in audio and video is not transcribed, and a picture with no writing in it gets only a few words. For those, either let the agent write the summary (`describe`, or `add --summary`), or set `ALABASTER_SUMMARIZER` to a command that takes a file path and prints a description; its output is added to the summary of every file that is not text.

## From Python

    import alabaster
    con = alabaster.connect("brain.db")
    alabaster.add_path(con, "report.pdf", tags=["finance"])
    words, rows = alabaster.search(con, "budget")
    con.commit()

## Development

    python3 -m unittest discover -s tests

The changelog is kept the way [Forgejo](https://codeberg.org/forgejo/forgejo) keeps its own: see [RELEASE-NOTES.md](RELEASE-NOTES.md) and [release-notes](release-notes/README.md).

## Licence

<!-- BLANK: no licence chosen yet. Until one is added here, others may read this code but not reuse it. -->
Not chosen yet.
