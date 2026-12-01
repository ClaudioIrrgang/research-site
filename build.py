#!/usr/bin/env python3
"""Static research-paper site engine (Google Scholar ready). The canonical copy lives with the
site-management tooling; each site carries an identical copy as <site>/build.py so it builds standalone.

    python3 build.py            build docs/ from data/
    python3 build.py --refresh  fetch latest Zenodo versions (metadata + PDF), then build
    python3 build.py --check    validate docs/ against the Scholar/SEO rules (exit 1 on problems)

Site layout (all paths relative to this file):
    data/site.json        configuration: identity, bio, groups, papers, banner, tools
    data/zenodo/<slug>.json  cached Zenodo record (latest version) per Zenodo paper
    data/pdf/<slug>.pdf   the PDF served for each paper (Zenodo download or local file)
    data/img/             images (banner copies), copied to docs/img/
    data/static/          files copied verbatim to the docs root (e.g. google*.html)
    style.css             copied to docs/style.css
    docs/                 OUTPUT ONLY. Regenerated on every build; never edit by hand.
"""
import html
import json
import re
import shutil
import sys
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

ZENODO_API = "https://zenodo.org/api"
MAX_PDF_BYTES = 5 * 1024 * 1024          # Google Scholar: each file must not exceed 5MB
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ZENODO_DOI_RE = re.compile(r"^10\.5281/zenodo\.(\d+)$")

LICENSES = {
    "cc-by-4.0": ("Creative Commons Attribution 4.0 International (CC BY 4.0)",
                  "https://creativecommons.org/licenses/by/4.0/"),
    "cc-by-sa-4.0": ("Creative Commons Attribution-ShareAlike 4.0 International (CC BY-SA 4.0)",
                     "https://creativecommons.org/licenses/by-sa/4.0/"),
    "cc-by-nc-4.0": ("Creative Commons Attribution-NonCommercial 4.0 International (CC BY-NC 4.0)",
                     "https://creativecommons.org/licenses/by-nc/4.0/"),
    "cc0-1.0": ("Creative Commons Zero v1.0 Universal (CC0 1.0)",
                "https://creativecommons.org/publicdomain/zero/1.0/"),
}
LICENSE_TERMS = {
    "cc-by-4.0": "You may copy, redistribute, and adapt the papers for any purpose, including "
                 "commercially, provided you give appropriate credit (cite the paper and its DOI), "
                 "link to the license, and indicate if changes were made.",
}


# ================================================================ small helpers
def esc(s):
    return html.escape(str(s), quote=True)


class _Sanitizer(HTMLParser):
    """Keep only a few inline/paragraph tags; drop every attribute and every other tag."""
    OK = {"p", "em", "strong", "i", "b", "sub", "sup", "br"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []

    def handle_starttag(self, tag, attrs):
        if tag in self.OK:
            self.out.append(f"<{tag}>")

    def handle_endtag(self, tag):
        if tag in self.OK and tag != "br":
            self.out.append(f"</{tag}>")

    def handle_data(self, data):
        self.out.append(html.escape(data.replace("\xa0", " "), quote=False))


def clean(desc):
    s = _Sanitizer()
    s.feed(desc)
    return re.sub(r"\s+</p>", "</p>", "".join(s.out)).strip()


TEX_SYMBOLS = {"pm": "±", "times": "×", "cdot": "·", "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥", "neq": "≠",
               "ne": "≠", "approx": "≈", "sim": "~", "infty": "∞", "to": "→", "rightarrow": "→", "in": "∈",
               "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε",
               "theta": "θ", "lambda": "λ", "mu": "μ", "nu": "ν", "pi": "π", "rho": "ρ", "sigma": "σ",
               "tau": "τ", "phi": "φ", "psi": "ψ", "omega": "ω", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
               "Sigma": "Σ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω", "langle": "⟨", "rangle": "⟩", "ldots": "…",
               "dots": "…", "partial": "∂", "nabla": "∇", "sum": "Σ", "int": "∫", "hbar": "ħ"}


def tex_to_text(tex):
    """Readable plain text for a TeX formula (descriptions and JSON-LD; the page itself shows MathML)."""
    s = re.sub(r"\\(?:mathrm|mathit|mathbf|text|textrm|operatorname|mathcal|mathbb)\s*\{([^{}]*)\}", r"\1", tex)
    s = re.sub(r"\\(?:left|right|Big|big|quad|qquad|[,;!])", " ", s)
    s = re.sub(r"\\([A-Za-z]+)", lambda m: TEX_SYMBOLS.get(m.group(1), m.group(1)), s)
    s = s.replace("{", "").replace("}", "").replace("~", " ")
    return re.sub(r"\s+", " ", s).strip()


def plain(desc, n=None):
    desc = re.sub(r'<math\b.*?<annotation encoding="application/x-tex">(.*?)</annotation>.*?</math>',
                  lambda m: tex_to_text(html.unescape(m.group(1))), desc, flags=re.S)
    desc = re.sub(r"<annotation[^>]*>.*?</annotation>", "", desc, flags=re.S)
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", desc))).strip()
    t = re.sub(r" ([.,;:!?)\]])", r"\1", t)      # tags around math leave a space before punctuation
    t = re.sub(r"([(\[]) ", r"\1", t)
    if n and len(t) > n:
        t = t[:n].rsplit(" ", 1)[0] + "…"
    return t


TITLE_MAX, DESC_MIN, DESC_MAX = 70, 25, 160       # search-engine snippet limits (Bing flags outside these)


def title_tag(title, name):
    """<title> within TITLE_MAX: "Title | Name", else the title alone, else its main title (before the colon)
    with the name, else a word-cut. citation_title and og:title keep the full title."""
    for cand in (f"{title} | {name}", title, f"{title.split(':')[0].strip()} | {name}"):
        if len(cand) <= TITLE_MAX:
            return cand
    words = title[:TITLE_MAX - 1].rsplit(" ", 1)[0].split()
    while len(words) > 1 and words[-1].lower() in {"a", "an", "the", "of", "for", "from", "in", "on", "to", "with",
                                                    "and", "or", "by", "at"}:
        words.pop()                                      # never end on a dangling small word
    return " ".join(words) + "…"


def snippet(text, n=DESC_MAX):
    """Whole sentences up to n characters; a word-cut of the first sentence when it alone is longer."""
    t = plain(text)
    if len(t) <= n:
        return t
    out = ""
    for s in re.split(r"(?<=[.!?])\s+", t):
        if len(out) + len(s) + (1 if out else 0) > n:
            break
        out = f"{out} {s}" if out else s
    return out or t[:n - 1].rsplit(" ", 1)[0] + "…"


def display_name(citation_name):
    """'Irrgang, Claudio' -> 'Claudio Irrgang'; a name without a comma is returned unchanged."""
    if "," not in citation_name:
        return citation_name.strip()
    last, first = citation_name.split(",", 1)
    return f"{first.strip()} {last.strip()}"


def apa_name(citation_name):
    """'Irrgang, Claudio Maria' -> 'Irrgang, C. M.'"""
    if "," not in citation_name:
        return citation_name.strip()
    last, first = citation_name.split(",", 1)
    initials = " ".join(w[0] + "." for w in re.split(r"[\s-]+", first.strip()) if w)
    return f"{last.strip()}, {initials}"


def apa_authors(names):
    a = [apa_name(n) for n in names]
    if len(a) == 1:
        return a[0]
    return ", ".join(a[:-1]) + ", & " + a[-1]


def surname(citation_name):
    return re.sub(r"\W", "", citation_name.split(",")[0].lower())


def hosts_pdf(cfg, p):
    """Whether the site serves this paper's PDF itself. With "pdf_host": "zenodo" a Zenodo paper's PDF
    is only on Zenodo (so Zenodo counts every view and download); local papers are always hosted."""
    return not (p.get("zenodo") and cfg.get("pdf_host") == "zenodo")


def pdf_name(cfg, slug):
    return f"{surname(cfg['citation_name'])}-{slug}.pdf"


def zenodo_recid(doi):
    m = ZENODO_DOI_RE.match(doi or "")
    if not m:
        raise ValueError(f"not a Zenodo DOI: {doi!r}")
    return m.group(1)


def fetch_url(url):
    req = urllib.request.Request(url, headers={"User-Agent": "research-site-builder"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


# ================================================================ config
def load_cfg(root):
    return json.loads((Path(root) / "data" / "site.json").read_text(encoding="utf-8"))


def save_cfg(root, cfg):
    p = Path(root) / "data" / "site.json"
    txt = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
    p.write_text(txt, encoding="utf-8")
    if p.read_text(encoding="utf-8") != txt:          # NTFS/9P guard: verify the write
        raise SystemExit(f"write verification failed: {p}")


def real_date(d):
    if not DATE_RE.match(d or ""):
        return False
    try:
        import datetime
        datetime.date.fromisoformat(d)
        return True
    except ValueError:
        return False


def validate_cfg(cfg):
    """Return a list of configuration problems (empty = valid)."""
    errs = []
    for k in ("base_url", "name", "citation_name", "groups", "papers"):
        if k not in cfg:
            errs.append(f"missing key: {k}")
    if errs:
        return errs
    if not cfg["base_url"].startswith("https://"):
        errs.append("base_url must start with https://")
    c = cfg.get("contact")
    if c is not None and (not isinstance(c, dict) or c.get("service") not in CONTACT_SERVICES or not c.get("key")):
        errs.append("contact needs a service (web3forms or formspree) and a key")
    elif c and c.get("captcha") and (c["captcha"] != "hcaptcha" or c["service"] != "web3forms"):
        errs.append("captcha 'hcaptcha' is available with web3forms only")
    an = cfg.get("analytics")
    if an is not None and (not isinstance(an, dict) or not re.fullmatch(r"[a-z0-9-]{2,40}", an.get("code", ""))):
        errs.append("analytics needs a GoatCounter code (lowercase letters, digits, hyphens)")
    pslugs = [g.get("slug", "") for g in cfg.get("pages", [])]
    for g in cfg.get("pages", []):
        s = g.get("slug", "")
        if not SLUG_RE.match(s) or s in RESERVED_SLUGS:
            errs.append(f"page: bad slug {s!r}")
        if pslugs.count(s) > 1:
            errs.append(f"page: duplicate slug {s!r}")
        if not g.get("title"):
            errs.append(f"page {s}: needs a title")
        if g.get("paper") and g["paper"] not in [p.get("slug") for p in cfg.get("papers", [])]:
            errs.append(f"page {s}: unknown paper {g['paper']!r}")
    if cfg.get("pdf_host", "local") not in ("local", "zenodo"):
        errs.append("pdf_host must be 'local' or 'zenodo'")
    gids = [g["id"] for g in cfg["groups"]]
    if len(gids) != len(set(gids)):
        errs.append("duplicate group id")
    slugs = [p.get("slug", "") for p in cfg["papers"]]
    for s in sorted({s for s in slugs if slugs.count(s) > 1}):
        errs.append(f"duplicate slug: {s}")
    dois = [p["doi"] for p in cfg["papers"] if p.get("doi")]
    for d in sorted({d for d in dois if dois.count(d) > 1}):
        errs.append(f"duplicate doi: {d}")
    for p in cfg["papers"]:
        s = p.get("slug", "")
        if not SLUG_RE.match(s):
            errs.append(f"bad slug: {s!r}")
        if p.get("group") not in gids:
            errs.append(f"{s}: unknown group {p.get('group')!r}")
        if p.get("license") and p["license"] not in LICENSES:
            errs.append(f"{s}: unknown license {p['license']!r} (known: {', '.join(sorted(LICENSES))})")
        if p.get("url") and not p["url"].startswith("https://"):
            errs.append(f"{s}: url must start with https://")
        src = p.get("source")
        if src == "zenodo":
            try:
                zenodo_recid(p.get("doi"))
            except ValueError as e:
                errs.append(f"{s}: {e}")
        elif src == "local":
            for k in ("title", "date"):
                if not p.get(k):
                    errs.append(f"{s}: local paper needs {k}")
            if not p.get("abstract_html") and not p.get("tex"):
                errs.append(f"{s}: local paper needs abstract_html (or a tex source)")
            if p.get("date") and not real_date(p["date"]):
                errs.append(f"{s}: date must be YYYY-MM-DD")
        else:
            errs.append(f"{s}: source must be 'zenodo' or 'local'")
    return errs


# ================================================================ Zenodo
def refresh(root, fetch=fetch_url, slugs=None):
    """Fetch the latest version of each Zenodo paper. Returns [(slug, old_version, new_version)]."""
    root = Path(root)
    cfg = load_cfg(root)
    (root / "data" / "zenodo").mkdir(parents=True, exist_ok=True)
    (root / "data" / "pdf").mkdir(parents=True, exist_ok=True)
    changes = []
    for p in cfg["papers"]:
        if p["source"] != "zenodo" or (slugs and p["slug"] not in slugs):
            continue
        cache = root / "data" / "zenodo" / f"{p['slug']}.json"
        old = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else None
        raw = fetch(f"{ZENODO_API}/records/{zenodo_recid(p['doi'])}/versions/latest")
        rec = json.loads(raw)
        if rec.get("conceptdoi") != p["doi"]:
            raise SystemExit(f"{p['slug']}: Zenodo returned concept {rec.get('conceptdoi')}, expected {p['doi']}")
        pdfs = [f for f in rec["files"] if f["key"].lower().endswith(".pdf")]
        if not pdfs:
            raise SystemExit(f"{p['slug']}: the Zenodo record has no PDF")
        if cfg.get("pdf_host") != "zenodo":
            pdf = fetch(pdfs[0]["links"]["self"])
            if not pdf.startswith(b"%PDF"):
                raise SystemExit(f"{p['slug']}: downloaded file is not a PDF")
            (root / "data" / "pdf" / f"{p['slug']}.pdf").write_bytes(pdf)
        cache.write_bytes(raw)
        changes.append((p["slug"], old["metadata"].get("version", "") if old else None,
                        rec["metadata"].get("version", "")))
    return changes


def unlisted(root, fetch=fetch_url):
    """Zenodo records matching the site's zenodo_query whose concept DOI is not in site.json."""
    cfg = load_cfg(root)
    if not cfg.get("zenodo_query"):
        return []
    known = {p.get("doi") for p in cfg["papers"]}
    url = f"{ZENODO_API}/records?" + urllib.parse.urlencode({"q": cfg["zenodo_query"], "size": 25})
    hits = json.loads(fetch(url))["hits"]["hits"]
    return [(h["conceptdoi"], h["metadata"]["title"]) for h in hits if h["conceptdoi"] not in known]


# ================================================================ collect
def collect(root, cfg=None, include_hidden=False):
    """Merge site.json entries with cached Zenodo metadata into display records."""
    root = Path(root)
    cfg = cfg or load_cfg(root)
    papers = []
    for p in cfg["papers"]:
        if p.get("hidden") and not include_hidden:
            continue
        if p["source"] == "zenodo":
            cache = root / "data" / "zenodo" / f"{p['slug']}.json"
            if not cache.exists():
                raise SystemExit(f"{p['slug']}: no Zenodo cache (run with --refresh)")
            rec = json.loads(cache.read_text(encoding="utf-8"))
            md = rec["metadata"]
            base = {
                "title": md["title"], "date": md["publication_date"],
                "version": md.get("version", ""), "doi": rec["conceptdoi"],
                "description": md["description"], "keywords": md.get("keywords", []),
                "license": md.get("license", {}).get("id", ""),
                "authors": [c["name"] for c in md.get("creators", [])] or [cfg["citation_name"]],
                "orcids": {**owner_orcid(cfg),
                           **{c["name"]: c["orcid"] for c in md.get("creators", []) if c.get("orcid")}},
                "landing": f"https://doi.org/{rec['conceptdoi']}",
                "versions_url": (f"https://zenodo.org/search?q=parent.id%3A{rec['conceptrecid']}"
                                 "&f=allversions%3Atrue") if rec.get("conceptrecid") else "",
                "extras": [f["key"] for f in rec["files"] if not f["key"].lower().endswith(".pdf")],
                "zenodo": True,
            }
        else:
            base = {
                "title": p["title"], "date": p["date"], "version": p.get("version", ""),
                "doi": p.get("doi", ""), "description": p.get("abstract_html", ""),
                "keywords": p.get("keywords", []), "license": p.get("license", ""),
                "authors": p.get("authors") or [cfg["citation_name"]],
                "orcids": owner_orcid(cfg),
                "landing": f"https://doi.org/{p['doi']}" if p.get("doi") else (p.get("url") or ""),
                "extras": [], "zenodo": False,
            }
        base["citation_title"] = base["title"]              # what Scholar matches against the PDF
        if p.get("title") and p["source"] == "zenodo":
            base["title"] = p["title"]                      # display title only
        for k in ("keywords", "license"):                   # per-paper overrides
            if p.get(k) and p["source"] == "zenodo":
                base[k] = p[k]
        if p.get("abstract_html") and p["source"] == "zenodo":
            base["description"] = p["abstract_html"]
        base["links"] = [dict(x) for x in p.get("links", [])]          # extra records: PhilArchive, arXiv, ...
        base.update(slug=p["slug"], group=p["group"], order=p.get("order"),
                    hidden=bool(p.get("hidden")), banner=p.get("banner"))
        tex = load_tex(root, p["slug"])
        if tex.get("abstract_html") and not p.get("abstract_override"):
            # generated by pandoc from the author's own .tex (MathML, links): kept as is
            base["abstract_html"] = tex["abstract_html"]
            base["abstract_txt"] = plain(tex["abstract_html"])
        else:
            base["abstract_html"] = clean(base["description"])
            base["abstract_txt"] = plain(base["description"])
        base["abstract_html"] = link_terms(base["abstract_html"], p.get("term_links"))
        base["tex_warnings"] = tex.get("warnings", [])
        base["references_html"] = tex.get("references_html", "")
        base["references"] = tex.get("references", [])
        papers.append(base)
    # explicit order first (ascending), then newest first, then slug for stability
    papers.sort(key=lambda x: (x["order"] is None, x["order"] or 0, _neg_date(x["date"]), x["slug"]))
    return papers


def load_tex(root, slug):
    """data/tex/<slug>.json written by the skill's texsrc.sync; {} when absent."""
    f = Path(root) / "data" / "tex" / f"{slug}.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def citation_reference(r):
    """One Highwire citation_reference value for a cited work."""
    parts = [("citation_title", r.get("title"))]
    parts += [("citation_author", a) for a in r.get("authors", [])]
    parts += [("citation_publication_date", r.get("year")), ("citation_journal_title", r.get("journal")),
              ("citation_doi", r.get("doi"))]
    return "; ".join(f"{k}={str(v).replace(';', ',')}" for k, v in parts if v)


def owner_orcid(cfg):
    """The site owner's ORCID, keyed by their citation name (fallback when Zenodo omits it)."""
    return {cfg["citation_name"]: cfg["orcid"]} if cfg.get("orcid") else {}


def _neg_date(d):
    return tuple(-int(x) for x in d.split("-"))


# ================================================================ rendering
def page(cfg, title, body, rel, head_extra="", desc="", canonical="", prev=None, nxt=None):
    foot = [esc(cfg["name"])]
    if cfg.get("orcid"):
        foot.append(f'<a href="https://orcid.org/{cfg["orcid"]}">ORCID {cfg["orcid"]}</a>')
    if cfg.get("zenodo_query"):
        foot.append(f'<a href="https://zenodo.org/search?q={urllib.parse.quote(cfg["zenodo_query"])}">Zenodo</a>')
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(desc)}">
<link rel="canonical" href="{esc(canonical)}">
{style_tag(cfg, rel)}
{favicon_tags(cfg, rel)}{analytics_tag(cfg)}{head_extra}</head>
<body>
<header class="site">{header_nav(cfg, rel)}{prevnext(prev, nxt)}</header>
<main>
{body}
</main>
<footer>
<p>{' · '.join(foot)}</p>
</footer>
</body>
</html>
"""


def style_tag(cfg, rel):
    """Inline the stylesheet when the build supplied it (saves a render-blocking request)."""
    if cfg.get("_css"):
        return f"<style>{cfg['_css']}</style>"
    return f'<link rel="stylesheet" href="{rel}style.css">'


def analytics_tag(cfg):
    """GoatCounter (no cookies): page views, referrers, and clicks on links marked data-goatcounter-click."""
    a = cfg.get("analytics")
    if not a:
        return ""
    return (f'<script data-goatcounter="https://{a["code"]}.goatcounter.com/count" '
            'async src="https://gc.zgo.at/count.js"></script>\n')


def track(cfg, name):
    """Attribute that makes GoatCounter count a click on this link as event `name`."""
    return f' data-goatcounter-click="{esc(name)}"' if cfg.get("analytics") else ""


def favicon_tags(cfg, rel):
    """Browser-tab and home-screen icons (files written by `sitectl favicon`)."""
    if not cfg.get("favicon"):
        return ""
    return (f'<link rel="icon" href="{rel}favicon.ico" sizes="48x48">\n'
            f'<link rel="icon" href="{rel}img/favicon.svg" type="image/svg+xml">\n'
            f'<link rel="apple-touch-icon" href="{rel}img/apple-touch-icon.png">\n')


PLACEHOLDER_KEY = "REPLACE-WITH-YOUR-KEY"
CONTACT_SERVICES = {
    "web3forms": {"action": "https://api.web3forms.com/submit", "key_field": "access_key", "honeypot": "botcheck"},
    "formspree": {"action": "https://formspree.io/f/{key}", "key_field": "", "honeypot": "_gotcha"},
}


def header_nav(cfg, rel):
    """The one bar at the top of every page: [All papers] [Contact Author] on the left."""
    links = f'<a href="{rel or './'}">All papers</a>'
    if cfg.get("contact"):
        links += f'<a href="{rel}contact/">Contact Author</a>'
    return f'<nav class="top">{links}</nav>'


def prevnext(prev, nxt):
    """Right side of the bar on paper pages: compact Previous / Next (full titles on hover)."""
    side = ""
    if prev:
        side += f'<a rel="prev" href="../{prev["slug"]}/" title="{esc(prev["title"])}">← Previous</a>'
    if prev and nxt:
        side += " · "
    if nxt:
        side += f'<a rel="next" href="../{nxt["slug"]}/" title="{esc(nxt["title"])}">Next →</a>'
    return f'<span class="pn">{side}</span>' if side else ""


def captcha_html(c):
    """Web3Forms' free hCaptcha (zero-config); theme follows the visitor's light/dark setting."""
    if c.get("captcha") != "hcaptcha":
        return ""
    return ('<div class="h-captcha" data-captcha="true" id="hcap"></div>\n'
            '<script>if(matchMedia("(prefers-color-scheme: dark)").matches)'
            'document.getElementById("hcap").setAttribute("data-theme","dark");</script>\n')


def captcha_script(c):
    if c.get("captcha") != "hcaptcha":
        return ""
    return '\n<script src="https://web3forms.com/client/script.js" async defer></script>'


def contact_page(cfg, papers):
    """A form that a mail-forwarding service delivers to the author: no address appears on the site."""
    c = cfg["contact"]
    svc = CONTACT_SERVICES[c["service"]]
    action = svc["action"].replace("{key}", c["key"])
    hidden = f'<input type="hidden" name="{svc["key_field"]}" value="{esc(c["key"])}">\n' if svc["key_field"] else ""
    hidden += f'<input type="hidden" name="from_name" value="{esc(cfg["name"])} website">\n'
    options = '<option value="">General enquiry</option>' + "".join(
        f'<option>Comment on: {esc(p["title"])}</option>' for p in papers)
    body = f"""<article>
<h1>Contact the author</h1>
<p>Questions, comments on a paper, or corrections are welcome. Messages are forwarded to {esc(cfg['name'])}.</p>
<form class="contact" action="{esc(action)}" method="POST">
{hidden}<input type="checkbox" name="{svc['honeypot']}" class="hp" tabindex="-1" autocomplete="off" aria-hidden="true">
<label>Your name<input name="name" required autocomplete="name"></label>
<label>Your email<input name="email" type="email" required autocomplete="email"></label>
<label>Subject<select name="subject" id="subject">{options}</select></label>
<label>Message<textarea name="message" rows="8" required></textarea></label>
{captcha_html(c)}<button class="btn" type="submit">Send</button>
</form>{captcha_script(c)}
<script>var s=new URLSearchParams(location.search).get("paper");if(s){{var o=document.getElementById("subject").options;for(var i=0;i<o.length;i++)if(o[i].text==="Comment on: "+s)o[i].selected=true;}}</script>
</article>"""
    base = cfg["base_url"].rstrip("/")
    return page(cfg, f"Contact | {cfg['name']}", body, "../", "", f"Send {cfg['name']} a message or a comment about one of the papers.", base + "/contact/")


def lic_line(p):
    name, url = LICENSES.get(p["license"], (p["license"], ""))
    return f'<a href="{url}" rel="license">{esc(name)}</a>' if url else esc(name)


def license_html(cfg, papers):
    by = {}
    for p in papers:
        if p["license"]:
            by.setdefault(p["license"], []).append(p)
    if not by:
        return ""
    terms = {**LICENSE_TERMS, **cfg.get("license_terms", {})}
    parts = []
    for lic, ps in by.items():
        name, url = LICENSES.get(lic, (lic, ""))
        if len(by) == 1 and len(ps) == len(papers):
            who = "All papers on this site are"
        else:
            who = ", ".join(esc(p["title"]) for p in ps) + (" is" if len(ps) == 1 else " are")
        link = f'<a href="{url}" rel="license">{esc(name)}</a>' if url else esc(name)
        parts.append(f"<p>{who} licensed under the {link}. {esc(terms.get(lic, ''))}</p>")
    parts.append('<p class="note">' + esc(cfg.get(
        "license_note", "The license of each paper is also stated on its page and its Zenodo record. "
                        "Supplementary files on Zenodo carry the license of their record.")) + "</p>")
    return "<h2>License</h2>\n" + "\n".join(parts)


def tools_html(cfg):
    if not cfg.get("tools"):
        return ""
    rows = "".join(f"<dt>{esc(t['group'])}</dt><dd>{esc(', '.join(t['items']))}</dd>\n"
                   for t in cfg["tools"])
    return (f'<h2>Tools</h2>\n<p class="note">{esc(cfg.get("tools_intro", ""))}</p>\n'
            f'<dl class="tools">\n{rows}</dl>')


def banner_html(b, prefix=""):
    """Banner figure: JPEG <img> with an optional WebP <source> (smaller; every current browser)."""
    if not b:
        return ""
    w, h = b.get("width", 2172), b.get("height", 724)
    sizes = 'sizes="(max-width: 44rem) 100vw, 44rem"'
    mid = f'{prefix}{b["medium"]} 800w, ' if b.get("medium") else ""          # optional 800 px copy
    img = (f'<img src="{prefix}{b["small"]}" '
           f'srcset="{mid}{prefix}{b["small"]} 1200w, {prefix}{b["large"]} {w}w" '
           f'{sizes} width="{w}" height="{h}" fetchpriority="high" alt="{esc(b["alt"])}">')
    if b.get("small_webp") and b.get("large_webp"):
        mid = f'{prefix}{b["medium_webp"]} 800w, ' if b.get("medium_webp") else ""
        src = (f'<source type="image/webp" srcset="{mid}{prefix}{b["small_webp"]} 1200w, '
               f'{prefix}{b["large_webp"]} {w}w" {sizes}>')
        img = f"<picture>{src}{img}</picture>"
    if b.get("link"):                             # a flagship banner opens its paper
        img = f'<a href="{prefix}papers/{b["link"]}/">{img}</a>'
    cap = f'<figcaption>{esc(b["caption"])}</figcaption>' if b.get("caption") else ""
    if cap and b.get("link"):
        cap = (f'<figcaption><a href="{prefix}papers/{b["link"]}/">'
               f'{esc(b["caption"])}</a></figcaption>')
    return f'<figure class="banner">{img}{cap}</figure>\n'


def minify_css(css):
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"\s+", " ", css)
    return re.sub(r"\s*([{};:,>])\s*", r"\1", css).replace(";}", "}").strip()


def reading_order(cfg, papers):
    """Papers in home-page order: sections as configured, then each section's own order."""
    return [p for g in cfg["groups"] for p in papers if p["group"] == g["id"]]


def pager_html(prev, nxt):
    """Previous / Next links between paper pages (reading order of the home page)."""
    if not prev and not nxt:
        return ""
    cell = lambda p, cls, label: (f'<a class="{cls}" rel="{cls}" href="../{p["slug"]}/">'
                                  f'<span class="dir">{label}</span><span class="pt">{esc(p["title"])}</span></a>'
                                  if p else f'<span class="{cls}"></span>')
    return (f'<nav class="pager" aria-label="Papers">{cell(prev, "prev", "← Previous")}'
            f'{cell(nxt, "next", "Next →")}</nav>\n')


def paper_page(cfg, p, prev=None, nxt=None):
    base = cfg["base_url"].rstrip("/")
    url = f"{base}/papers/{p['slug']}/"
    pname = pdf_name(cfg, p["slug"])
    pdf_url = url + pname
    y, m, d = p["date"].split("-")
    real = p.get("citation_title") or p["title"]
    meta = [("citation_title", real)]
    for a in p["authors"]:
        meta.append(("citation_author", a))
        if p["orcids"].get(a):
            meta.append(("citation_author_orcid", f"https://orcid.org/{p['orcids'][a]}"))
    meta += [("citation_publication_date", f"{y}/{m}/{d}"),
             ("citation_online_date", f"{y}/{m}/{d}")]
    if p["doi"]:
        meta.append(("citation_doi", p["doi"]))
    if hosts_pdf(cfg, p):
        meta.append(("citation_pdf_url", pdf_url))
    meta += [("citation_abstract_html_url", url),
             ("citation_language", "en")] + [("citation_keywords", k) for k in p["keywords"]]
    meta += [("citation_reference", citation_reference(r)) for r in p.get("references", []) if r.get("title")]
    people = []
    for a in p["authors"]:
        person = {"@type": "Person", "name": display_name(a)}
        if p["orcids"].get(a):
            person["sameAs"] = f"https://orcid.org/{p['orcids'][a]}"
        people.append(person)
    ld = {"@context": "https://schema.org", "@type": "ScholarlyArticle",
          "headline": real[:110], "name": real,
          "author": people[0] if len(people) == 1 else people,
          "datePublished": p["date"], "abstract": p["abstract_txt"],
          "keywords": ", ".join(p["keywords"])}
    if p["doi"]:
        ld["identifier"] = f"https://doi.org/{p['doi']}"
    if p["landing"]:
        ld["sameAs"] = p["landing"]
    ld["url"] = url
    if p["license"]:
        ld["license"] = LICENSES.get(p["license"], ("", ""))[1] or p["license"]
    if hosts_pdf(cfg, p):
        ld["encoding"] = {"@type": "MediaObject", "contentUrl": pdf_url, "encodingFormat": "application/pdf"}
    head = "".join(f'<meta name="{k}" content="{esc(v)}">\n' for k, v in meta)
    head += f'<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>\n'
    og = [("og:type", "article"), ("og:url", url), ("og:title", p["title"]),
          ("og:description", plain(p["abstract_txt"], 200)), ("og:site_name", cfg["name"])]
    if cfg.get("banner"):
        og.append(("og:image", f"{base}/{cfg['banner']['large']}"))
    head += "".join(f'<meta property="{k}" content="{esc(v)}">\n' for k, v in og)
    head += f'<meta name="twitter:card" content="{"summary_large_image" if cfg.get("banner") else "summary"}">\n'

    key = surname(p["authors"][0]) + y + p["slug"].split("-")[0]
    bib = f"@misc{{{key},\n  author    = {{{' and '.join(p['authors'])}}},\n  title     = {{{real}}},\n  year      = {{{y}}},\n"
    if p["zenodo"]:
        bib += "  publisher = {Zenodo},\n"
    if p["doi"]:
        bib += f"  doi       = {{{p['doi']}}},\n  url       = {{https://doi.org/{p['doi']}}}\n}}"
    else:
        bib += f"  url       = {{{url}}}\n}}"
    apa = f"{esc(apa_authors(p['authors']))} ({y}). <em>{esc(real)}</em>."
    if p["zenodo"]:
        apa += " Zenodo."
    target = f"https://doi.org/{p['doi']}" if p["doi"] else url
    apa += f' <a href="{target}">{target}</a>'

    if hosts_pdf(cfg, p):
        actions = f'<a class="btn" href="{pname}">Download PDF</a>'
        if p["zenodo"]:
            actions += f'\n<a class="btn alt" href="{p["landing"]}">Zenodo record</a>'
    else:
        actions = f'<a class="btn" href="{p["landing"]}"{track(cfg, "zenodo: " + p["slug"])}>Zenodo</a>'
    for x in p.get("links", []):
        actions += (f'\n<a class="btn alt" href="{esc(x["url"])}"'
                    f'{track(cfg, x["label"].lower() + ": " + p["slug"])}>{esc(x["label"])}</a>')
    extras = ""
    if p["extras"]:
        extras = (f'<p class="note">Supplementary files ({esc(", ".join(p["extras"]))}) '
                  f'are on <a href="{p["landing"]}">Zenodo</a>.</p>')
    note = ('<p class="note">The DOI in the citation covers all versions and always resolves to the latest.</p>\n'
            if p["zenodo"] else "")
    lic = f"<h2>License</h2>\n<p class=\"cite\">{lic_line(p)}</p>\n" if p["license"] else ""
    kw = f"<h2>Keywords</h2>\n<p class=\"kw\">{', '.join(esc(k) for k in p['keywords'])}</p>\n" if p["keywords"] else ""
    byline = ", ".join(esc(display_name(a)) for a in p["authors"])
    body = f"""<article>
{banner_html(p['banner'])}<h1>{esc(p['title'])}</h1>
<p class="byline">{byline} · {p['date']}{(' · ' + esc(p['version'])) if p['version'] else ''}{versions_link(p)}</p>
<p class="actions">{actions}{comment_link(cfg, p)}{explainer_button(cfg, p)}</p>
<h2>Abstract</h2>
{p['abstract_html']}
{extras}
<h2>Cite</h2>
<p class="cite">{apa}</p>
<button class="copy" type="button" onclick="navigator.clipboard.writeText(this.nextElementSibling.textContent);this.textContent='Copied'">Copy BibTeX</button>
<pre class="bib">{esc(bib)}</pre>
{note}{refs_html(p)}{lic}{kw}</article>
{pager_html(prev, nxt)}"""
    return page(cfg, title_tag(p["title"], cfg["name"]), body, "../../", head,
                snippet(p["abstract_txt"]), url, prev, nxt)


RESERVED_SLUGS = {"papers", "contact", "img", "index", "404"}


def explainers(cfg, paper_slug):
    return [g for g in cfg.get("pages", []) if g.get("paper") == paper_slug]


INTERNAL_INDEX = re.compile(r'href="((?:\.\./)*(?:[\w.-]+/)*)index\.html([?#][^"]*)?"')


def clean_links(html_text):
    """Internal links use the canonical directory form ("papers/x/", "./"), never ".../index.html":
    one URL per page for search engines. `sitectl preview` serves docs/ over HTTP so these resolve locally."""
    return INTERNAL_INDEX.sub(lambda m: f'href="{m.group(1) or "./"}{m.group(2) or ""}"', html_text)


def external_new_tab(html_text, base):
    """Links to other sites open in a new tab (rel="noopener" so the new page cannot reach this one);
    links within the site, absolute or relative, stay in the same tab."""
    host = urllib.parse.urlparse(base).netloc
    def one(m):
        tag, url = m.group(0), m.group(1)
        if urllib.parse.urlparse(url).netloc in ("", host) or "target=" in tag:
            return tag
        if ' rel="' in tag:                                  # one rel attribute: merge, never duplicate
            return re.sub(r' rel="([^"]*)"', r' rel="\1 noopener"', tag, count=1)[:-1] + ' target="_blank">'
        return tag[:-1] + ' target="_blank" rel="noopener">'
    return re.sub(r'<a\b[^>]*\bhref="(https?://[^"]+)"[^>]*>', one, html_text)


QA = re.compile(r'<p class="qa"><strong>(?:<span id="([\w-]+)">)?(.*?)(?:</span>)?</strong>\s*(.*?)</p>', re.S)


def qa_headings(body_html):
    """A Q&A paragraph (bold question, answer) becomes an <h3> with an id, then the answer paragraph."""
    used = set(re.findall(r'id="([\w-]+)"', body_html))
    def one(m):
        anchor, q, ans = m.group(1), m.group(2).strip(), m.group(3).strip()
        if not anchor:
            base = re.sub(r"[^a-z0-9]+", "-", plain(q).lower()).strip("-")
            if len(base) > 60:                           # cut at a whole word, never mid-word
                base = base[:61].rsplit("-", 1)[0]
            base = base or "q"
            anchor, n = base, 2
            while anchor in used:
                anchor, n = f"{base}-{n}", n + 1
            used.add(anchor)
        return f'<h3 class="qa" id="{anchor}">{q}</h3>\n<p>{ans}</p>' if ans else f'<h3 class="qa" id="{anchor}">{q}</h3>'
    return QA.sub(one, body_html)


def link_terms(html_text, links):
    """Link the first plain-text use of each term (case-insensitive) to its definition; skips links and MathML."""
    if not links:
        return html_text
    parts = re.split(r"(<[^>]+>)", html_text)
    done, depth = set(), {"a": 0, "math": 0}
    for i, part in enumerate(parts):
        m = re.match(r"<(/?)(a|math)\b", part)
        if m:
            depth[m.group(2)] += -1 if m.group(1) else 1
            continue
        if part.startswith("<") or depth["a"] or depth["math"]:
            continue
        for term, href in links.items():
            if term in done:
                continue
            hit = re.search(r"\b" + re.escape(term) + r"\b", part, re.I)
            if hit:
                part = (part[:hit.start()] + f'<a class="term" href="{esc(href)}">' + hit.group(0) + "</a>"
                        + part[hit.end():])
                done.add(term)
        parts[i] = part
    return "".join(parts)


def explainer_button(cfg, p):
    return "".join(f'\n<a class="btn alt" href="../../{g["slug"]}/">{esc(g["title"])}</a>'
                   for g in explainers(cfg, p["slug"]))


def explainer_page(cfg, g, html_body, paper):
    """A plain-language page (Markdown source in data/pages/<slug>.md, converted by the skill)."""
    base = cfg["base_url"].rstrip("/")
    url = f"{base}/{g['slug']}/"
    byline = f'<p class="byline">{esc(cfg["name"])} · {esc(g.get("byline", "introduction"))}</p>'
    body_html = re.sub(r"(</h1>)", r"\1\n" + byline.replace("\\", "\\\\"), html_body, count=1) \
        if "</h1>" in html_body else f"<h1>{esc(g['title'])}</h1>\n{byline}\n{html_body}"
    actions = ""
    if paper:
        if paper.get("landing"):
            actions += f'<a class="btn" href="{paper["landing"]}"{track(cfg, "zenodo: " + paper["slug"])}>Zenodo</a>\n'
        actions += f'<a class="btn alt" href="../papers/{paper["slug"]}/">Paper page</a>'
        if cfg.get("contact"):
            q = urllib.parse.quote(paper["title"])
            actions += f'\n<a class="btn alt" href="../contact/?paper={q}">Comment on this paper</a>'
    body_html = body_html.replace("<p><strong>", '<p class="qa"><strong>')   # Q&A: paragraph opens with the question
    body_html = qa_headings(body_html)
    body = f'<article class="explainer">\n{body_html}\n<p class="actions">{actions}</p>\n</article>'
    desc = g.get("description") or plain(html_body, 200)
    ld = {"@context": "https://schema.org", "@type": "Article", "headline": g["title"][:110], "name": g["title"],
          "author": {"@type": "Person", "name": cfg["name"], **({"sameAs": f"https://orcid.org/{cfg['orcid']}"}
                                                                 if cfg.get("orcid") else {})},
          "url": url, "description": desc}
    if paper:
        ld["about"] = {"@type": "ScholarlyArticle", "name": paper.get("citation_title") or paper["title"],
                       "url": f"{base}/papers/{paper['slug']}/"}
    kws = list(paper.get("keywords") or []) if paper else []           # the explained paper's keywords
    for tm in g.get("terms", []):                                       # plus the terms this page defines
        if tm["name"].lower() not in {k.lower() for k in kws}:
            kws.append(tm["name"])
    if kws:
        ld["keywords"] = kws
    if g.get("terms"):
        ld["mentions"] = [{"@type": "DefinedTerm", "name": tm["name"], "url": f"{url}#{tm['anchor']}",
                           **({"description": tm["description"]} if tm.get("description") else {})}
                          for tm in g["terms"]]
    head = f'<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>\n'
    og = [("og:type", "article"), ("og:url", url), ("og:title", g["title"]), ("og:description", desc),
          ("og:site_name", cfg["name"])]
    if cfg.get("banner"):
        og.append(("og:image", f"{base}/{cfg['banner']['large']}"))
    head += "".join(f'<meta property="{k}" content="{esc(v)}">\n' for k, v in og)
    return page(cfg, f"{g['title']} | {cfg['name']}", body, "../", head, desc, url)


def comment_link(cfg, p):
    if not cfg.get("contact"):
        return ""
    q = urllib.parse.quote(p["title"])
    return f'\n<a class="btn alt" href="../../contact/?paper={q}">Comment on this paper</a>'


def versions_link(p):
    return f' · <a href="{p["versions_url"]}">all versions</a>' if p.get("versions_url") else ""


def refs_html(p):
    if not p.get("references_html"):
        return ""
    return f'<h2>References</h2>\n<div class="refs">{p["references_html"]}</div>\n'


def home_page(cfg, papers):
    base = cfg["base_url"].rstrip("/")
    groups = []
    for g in cfg["groups"]:
        items = ""
        for p in papers:
            if p["group"] != g["id"]:
                continue
            if hosts_pdf(cfg, p):
                links = f'<a href="papers/{p["slug"]}/{pdf_name(cfg, p["slug"])}">PDF</a>'
                if p["doi"]:
                    links += f' · <a href="https://doi.org/{p["doi"]}">DOI {p["doi"]}</a>'
            else:                                 # the DOI is the Zenodo link: one link, DOI shown as text
                links = (f'<a href="{p["landing"]}"{track(cfg, "zenodo: " + p["slug"])}>Zenodo</a>'
                         + "".join(f' · <a href="{esc(x["url"])}"{track(cfg, x["label"].lower() + ": " + p["slug"])}>'
                                   f'{esc(x["label"])}</a>' for x in p.get("links", []))
                         + (f' · DOI {p["doi"]}' if p["doi"] else ""))
            items += (f'<li><a class="t" href="papers/{p["slug"]}/">{esc(p["title"])}</a>\n'
                      f'<span class="m">{p["date"][:4]} · {links}</span>\n'
                      f'<details class="abs"><summary>Abstract</summary>{p["abstract_html"]}</details>'
                      + "".join(f'<a class="explain" href="{g["slug"]}/">{esc(g["title"])}</a>'
                                for g in explainers(cfg, p["slug"])) + '</li>\n')
        if items:
            groups.append(f"<h2>{esc(g['title'])}</h2>\n<ul class=\"papers\">\n{items}</ul>")
    items = [f'<a href="https://orcid.org/{cfg["orcid"]}">ORCID {cfg["orcid"]}</a>'] if cfg.get("orcid") else []
    items += [f'<a href="{esc(x["url"])}">{esc(x["name"])}</a>' for x in cfg.get("profiles", [])]
    links = f'<p class="links">{" · ".join(items)}</p>\n' if items else ""
    body = f"""{banner_html(cfg.get('banner'))}<section class="intro">
<h1>{esc(cfg['name'])}</h1>
{''.join(f'<p>{esc(x)}</p>' for x in cfg.get('bio', []))}
{links}</section>
{''.join(groups)}
{license_html(cfg, papers)}
{tools_html(cfg)}"""
    person = {"@type": "Person", "@id": base + "/#person", "name": cfg["name"], "url": base + "/"}
    same = ([f"https://orcid.org/{cfg['orcid']}"] if cfg.get("orcid") else []) + \
        [x["url"] for x in cfg.get("profiles", [])]
    if same:
        person["sameAs"] = same
    site = {"@type": "WebSite", "name": cfg["name"], "url": base + "/", "author": {"@id": base + "/#person"}}
    ld = {"@context": "https://schema.org", "@graph": [site, person]}
    head = f'<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>\n'
    desc = cfg.get("meta_description", "")
    og = [("og:type", "website"), ("og:url", base + "/"),
          ("og:title", f"{cfg['name']} | {cfg.get('tagline', 'Research papers')}"), ("og:description", desc)]
    if cfg.get("banner"):
        og.append(("og:image", f"{base}/{cfg['banner']['large']}"))
    head += "".join(f'<meta property="{k}" content="{esc(v)}">\n' for k, v in og)
    head += '<meta name="twitter:card" content="summary_large_image">\n'
    return page(cfg, f"{cfg['name']} | {cfg.get('tagline', 'Research papers')}", body, "", head, desc, base + "/")


# ================================================================ build
CONTENT_KEYS = ("title", "citation_title", "abstract_html", "references_html", "authors", "doi", "date",
                "version", "keywords", "license", "extras")


def page_lastmods(root, papers, today, state_key=None):
    """Sitemap <lastmod> per paper: the build date when the page's CONTENT changed since the last build,
    else the date already recorded (first build: the publication date). State in data/pagestate.json."""
    import hashlib
    f = Path(root) / "data" / "pagestate.json"
    full = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    state = full.get("_" + state_key, {}) if state_key else {k: v for k, v in full.items() if not k.startswith("_")}
    out, new = {}, {}
    for p in papers:
        h = hashlib.sha256(json.dumps([p.get(k) for k in CONTENT_KEYS], sort_keys=True,
                                      ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
        old = state.get(p["slug"])
        if old is None:
            lm = p["date"] or today                   # a page without a date starts at its first build
        elif old.get("hash") != h:
            lm = today
        else:
            lm = old.get("lastmod", p["date"])
        out[p["slug"]] = max(lm, p["date"] or "")
        new[p["slug"]] = {"hash": h, "lastmod": out[p["slug"]]}
    if new != state:
        if state_key:
            full["_" + state_key] = new
        else:
            full = {**{k: v for k, v in full.items() if k.startswith("_")}, **new}
        f.write_text(json.dumps(full, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return out


def build(root, today=None):
    """Regenerate docs/ from data/. Returns the number of paper pages written."""
    import datetime
    today = today or datetime.date.today().isoformat()
    root = Path(root)
    cfg = load_cfg(root)
    errs = validate_cfg(cfg)
    if errs:
        raise SystemExit("site.json problems:\n  " + "\n  ".join(errs))
    papers = collect(root, cfg)
    cfg = {**cfg, "_css": minify_css((root / "style.css").read_text(encoding="utf-8"))}
    if not papers:
        raise SystemExit("no visible papers")
    missing = [p["slug"] for p in papers
               if hosts_pdf(cfg, p) and not (root / "data" / "pdf" / f"{p['slug']}.pdf").exists()]
    if missing:
        raise SystemExit(f"missing PDFs in data/pdf/: {missing}")
    base = cfg["base_url"].rstrip("/")

    docs = root / "docs"
    if docs.exists():
        shutil.rmtree(docs)
    (docs / "papers").mkdir(parents=True)
    shutil.copyfile(root / "style.css", docs / "style.css")
    for sub, dest in (("img", docs / "img"), ("static", docs)):
        src = root / "data" / sub
        if src.is_dir():
            shutil.copytree(src, dest, dirs_exist_ok=True)

    order = reading_order(cfg, papers)
    for i, p in enumerate(order):
        d = docs / "papers" / p["slug"]
        d.mkdir()
        if hosts_pdf(cfg, p):
            shutil.copyfile(root / "data" / "pdf" / f"{p['slug']}.pdf", d / pdf_name(cfg, p["slug"]))
        prev = order[i - 1] if i > 0 else None
        nxt = order[i + 1] if i + 1 < len(order) else None
        (d / "index.html").write_text(external_new_tab(clean_links(paper_page(cfg, p, prev, nxt)), base), encoding="utf-8")

    (docs / "index.html").write_text(external_new_tab(clean_links(home_page(cfg, papers)), base), encoding="utf-8")
    by_slug = {p["slug"]: p for p in papers}
    page_dates = {}
    for g in cfg.get("pages", []):
        src = root / "data" / "pages" / f"{g['slug']}.html"
        if not src.exists():
            raise SystemExit(f"page {g['slug']}: data/pages/{g['slug']}.html missing (run the skill's build)")
        html_body = src.read_text(encoding="utf-8")
        (docs / g["slug"]).mkdir()
        (docs / g["slug"] / "index.html").write_text(
            external_new_tab(clean_links(explainer_page(cfg, g, html_body, by_slug.get(g.get("paper")))), base), encoding="utf-8")
        page_dates[g["slug"]] = {"slug": "page:" + g["slug"], "date": "", "abstract_html": html_body}
    if cfg.get("contact"):
        (docs / "contact").mkdir()
        (docs / "contact" / "index.html").write_text(external_new_tab(clean_links(contact_page(cfg, order)), base), encoding="utf-8")
    (docs / "404.html").write_text(external_new_tab(
        page(cfg, "Not found", '<h1>Page not found</h1><p><a href="/">All papers</a></p>', "/", "", "", base + "/"), base),
        encoding="utf-8")
    lastmod = page_lastmods(root, papers, today)
    plm = page_lastmods(root, list(page_dates.values()), today, state_key="pages") if page_dates else {}
    urls = [(base + "/", max(list(lastmod.values()) + list(plm.values())))] + \
           [(f"{base}/papers/{p['slug']}/", lastmod[p["slug"]]) for p in papers] + \
           [(f"{base}/{s}/", plm["page:" + s]) for s in page_dates]
    sm = "".join(f"  <url><loc>{u}</loc><lastmod>{d}</lastmod></url>\n" for u, d in urls)
    (docs / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + sm + "</urlset>\n",
        encoding="utf-8")
    (docs / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n", encoding="utf-8")
    (docs / "CNAME").write_text(urllib.parse.urlparse(base).netloc + "\n", encoding="utf-8")
    (docs / ".nojekyll").write_text("", encoding="utf-8")
    return len(papers)


# ================================================================ check
def _meta(html_text, name):
    return re.findall(rf'<meta name="{re.escape(name)}" content="([^"]*)">', html_text)


def check(root):
    """Validate the built docs/ against Google Scholar and sitemap rules. Returns a list of problems."""
    root = Path(root)
    cfg = load_cfg(root)
    probs = list(validate_cfg(cfg))
    if probs:
        return probs
    docs = root / "docs"
    base = cfg["base_url"].rstrip("/")
    papers = collect(root, cfg, include_hidden=True)
    visible = [p for p in papers if not p["hidden"]]
    if not (docs / "index.html").exists():
        return ["docs/index.html missing (run build)"]
    home = (docs / "index.html").read_text(encoding="utf-8")
    sitemap = (docs / "sitemap.xml").read_text(encoding="utf-8") if (docs / "sitemap.xml").exists() else ""
    if not sitemap:
        probs.append("sitemap.xml missing")
    robots = (docs / "robots.txt").read_text(encoding="utf-8") if (docs / "robots.txt").exists() else ""
    if f"Sitemap: {base}/sitemap.xml" not in robots:
        probs.append("robots.txt lacks the Sitemap line")
    if "Disallow: /" in robots:
        probs.append("robots.txt disallows crawling")
    cname = (docs / "CNAME").read_text(encoding="utf-8").strip() if (docs / "CNAME").exists() else ""
    if cname != urllib.parse.urlparse(base).netloc:
        probs.append(f"CNAME {cname!r} does not match base_url host")
    titles = {}
    for p in visible:
        d = docs / "papers" / p["slug"]
        page_file = d / "index.html"
        url = f"{base}/papers/{p['slug']}/"
        if not page_file.exists():
            probs.append(f"{p['slug']}: page missing")
            continue
        t = page_file.read_text(encoding="utf-8")
        for req in ("citation_title", "citation_author", "citation_publication_date"):
            if not _meta(t, req):
                probs.append(f"{p['slug']}: missing {req}")
        for date in _meta(t, "citation_publication_date"):
            if not re.match(r"^\d{4}/\d{2}/\d{2}$", date):
                probs.append(f"{p['slug']}: bad citation_publication_date {date!r}")
        pdf_urls = _meta(t, "citation_pdf_url")
        if not hosts_pdf(cfg, p):
            if pdf_urls or any(f.suffix == ".pdf" for f in d.iterdir()):
                probs.append(f"{p['slug']}: PDF is hosted on Zenodo but the page carries a local PDF")
        elif len(pdf_urls) != 1:
            probs.append(f"{p['slug']}: needs exactly one citation_pdf_url")
        else:
            pu = pdf_urls[0]
            if not pu.startswith(url) or "/" in pu[len(url):]:
                probs.append(f"{p['slug']}: citation_pdf_url not absolute in the abstract's directory")
            f = d / pu[len(url):]
            if not f.exists():
                probs.append(f"{p['slug']}: PDF file missing")
            else:
                head = f.read_bytes()
                if not head.startswith(b"%PDF"):
                    probs.append(f"{p['slug']}: PDF file is not a PDF")
                if not re.search(rb"/Type\s*/Page[^s]", head):
                    probs.append(f"{p['slug']}: PDF has no pages")
                if len(head) > MAX_PDF_BYTES:
                    probs.append(f"{p['slug']}: PDF exceeds 5MB ({len(head)} bytes)")
        for w in p.get("tex_warnings", []):
            if w.startswith("unresolved reference"):
                probs.append(f"{p['slug']}: {w}")
        if re.search(r"\\(begin|end|cite|cref|ref|emph|textit)\b|\$[^$<]+\$", p["abstract_html"]):
            probs.append(f"{p['slug']}: abstract contains raw LaTeX (take it from the .tex with `sitectl tex`)")
        if "<h2>Abstract</h2>" not in t:
            probs.append(f"{p['slug']}: abstract not visible on page")
        if f'<link rel="canonical" href="{url}">' not in t:
            probs.append(f"{p['slug']}: canonical link wrong")
        m = re.search(r"<title>([^<]*)</title>", t)
        if m and len(html.unescape(m.group(1))) > TITLE_MAX:
            probs.append(f"{p['slug']}: <title> is {len(html.unescape(m.group(1)))} characters (limit {TITLE_MAX})")
        md = re.search(r'<meta name="description" content="([^"]*)"', t)
        if md and len(html.unescape(md.group(1))) > DESC_MAX:      # a short abstract is the author's text
            probs.append(f"{p['slug']}: meta description is {len(html.unescape(md.group(1)))} characters (limit {DESC_MAX})")
        if m:
            if m.group(1) in titles:
                probs.append(f"{p['slug']}: duplicate <title> with {titles[m.group(1)]}")
            titles[m.group(1)] = p["slug"]
        if f'href="papers/{p["slug"]}/"' not in home:
            probs.append(f"{p['slug']}: not linked from the home page")
        if f"<loc>{url}</loc>" not in sitemap:
            probs.append(f"{p['slug']}: not in sitemap")
    for p in papers:
        if p["hidden"]:
            if (docs / "papers" / p["slug"]).exists():
                probs.append(f"{p['slug']}: hidden but its page exists")
            if f"/papers/{p['slug']}/" in sitemap:
                probs.append(f"{p['slug']}: hidden but in sitemap")
    for g in cfg.get("pages", []):
        f = docs / g["slug"] / "index.html"
        if not f.exists():
            probs.append(f"page {g['slug']}: missing")
            continue
        if "—" in f.read_text(encoding="utf-8").split("<main>", 1)[-1]:
            probs.append(f"page {g['slug']}: contains an em-dash")
        if f"<loc>{base}/{g['slug']}/</loc>" not in sitemap:
            probs.append(f"page {g['slug']}: not in sitemap")
        d = g.get("description", "")
        if d and not DESC_MIN <= len(d) <= DESC_MAX:
            probs.append(f"page {g['slug']}: description is {len(d)} characters (Bing and Google want {DESC_MIN}-{DESC_MAX})")
        if g.get("paper") and f'href="{g["slug"]}/"' not in home:
            probs.append(f"page {g['slug']}: not linked from the home page")
    if cfg.get("contact"):
        if not (docs / "contact" / "index.html").exists():
            probs.append("contact page missing")
        if cfg["contact"]["key"] == PLACEHOLDER_KEY:
            probs.append("contact form has no real key yet (sitectl contact --service ... --key ...)")
    known = {p["slug"] for p in visible}
    if (docs / "papers").is_dir():
        for d in sorted((docs / "papers").iterdir()):
            if d.name not in known:
                probs.append(f"stale directory docs/papers/{d.name}")
    return probs


def main(argv, fetch=None):
    root = Path(__file__).resolve().parent
    if "--refresh" in argv:
        for slug, old, new in refresh(root, fetch=fetch or fetch_url):
            print(f"refreshed {slug}: {old} -> {new}" if old != new else f"refreshed {slug}: {new} (unchanged)")
    if "--check" in argv and "--refresh" not in argv and len(argv) == 1:
        probs = check(root)
    else:
        print(f"built {build(root)} paper pages")
        probs = check(root)
    for pr in probs:
        print("PROBLEM", pr)
    print("check:", "clean" if not probs else f"{len(probs)} problem(s)")
    return 1 if probs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
