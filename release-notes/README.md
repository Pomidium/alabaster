One file per change, named `<number>.md` after its pull request (or the next free number), holding one line per thing a user would notice:

    feat: what can be done now that could not before
    fix: what went wrong and no longer does
    feat!: a change that breaks something, and what to do about it

`python3 tools/release-notes.py <version>` publishes them and empties this folder.
