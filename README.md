# Research paper site

Static site served by GitHub Pages from `docs/`. Built by `build.py`, a standalone copy of the
site engine.

| Path | What |
|---|---|
| `data/site.json` | Identity, bio, groups, papers (concept DOIs or local entries), banner, tools. |
| `data/zenodo/<slug>.json` | Cached latest Zenodo record per paper. |
| `data/pdf/<slug>.pdf` | The PDF served for each paper. |
| `data/img/`, `data/static/` | Images; files served verbatim at the site root (e.g. Google verification). |
| `style.css` | Site stylesheet. |
| `docs/` | Build output. Regenerated on every build; never edit by hand. |

    python3 build.py            build docs/ and check it
    python3 build.py --refresh  pull the latest Zenodo versions, then build
    python3 build.py --check    validate docs/ only
