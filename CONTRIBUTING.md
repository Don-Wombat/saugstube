# Contributing

Bug reports and ideas are welcome as [issues](https://github.com/Don-Wombat/saugstube/issues). For security problems use
*Security › Report a vulnerability* instead (see [SECURITY.md](SECURITY.md)).

## Development

```bash
./test.sh
```

creates `.venv-test` and runs the test suite (Python 3.11+; ffmpeg and fpcalc make a few more tests run). Run the app with
made-up data and without any other service:

```bash
cd app && DEMO=true DATA_DIR=/tmp/saugstube-demo python -m uvicorn saugstube.main:app --port 8080
```

The stack is FastAPI + Jinja + htmx with SQLite and no build step. Pages live in `app/saugstube/templates`, styles in
`static/saugstube.css`, behaviour in `static/saugstube.js` (`style.css` and `app.js` are shared with
[homelab-watchdog](https://github.com/Don-Wombat/homelab-watchdog) and stay unchanged).

## Conventions

- **Texts**: the source language is German. Mark texts with `tr("…")` in Python, `_("…")` in templates and `T("…")` in
  `saugstube.js`; add the English text to `app/saugstube/translations/en.json`. `tests/test_i18n.py` fails on missing,
  unused or mismatched entries.
- **Calm page**: nothing may move under the mouse pointer when parts of a page reload. Rows that come via htmx carry a stable
  `id` and `data-anchor`; new entries are appended, finished ones stay greyed out in place. Every button shows a spinner while
  its request runs and answers where it was clicked.
- **Files other services read** (music, `.m3u`) are never written halfway: write a temporary file, then rename it.
- **Database changes**: new tables in `SCHEMA`, new columns as a new entry at the end of `MIGRATIONS` in `db.py`.
- **Releases**: bump `app/saugstube/VERSION`, add a section to `CHANGELOG.md`, push the tag `v<version>`; the release
  workflow tests, builds the image for amd64 and arm64 and creates the GitHub release.
