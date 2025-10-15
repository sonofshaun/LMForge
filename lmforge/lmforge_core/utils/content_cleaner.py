# General-purpose content cleaner for arbitrary websites.
# Works if you have HTML (best) or if you only have plaintext (fallback).

import re
from bs4 import BeautifulSoup, Comment
from urllib.parse import urlparse

_WS = re.compile(r"[ \t]+")
_MANY_NL = re.compile(r"\n{3,}")

# Sections that usually mark the end of real content across many sites
_CUTOFF_HEADINGS = [
    "related", "resources", "report", "training", "video", "ebook", "guide",
    "tools", "newsletter", "subscribe", "footnotes", "further reading",
    "take the next step", "you may also like", "sponsored"
]

# Junk lines commonly found above/below the article body
_BAD_LINE_PREFIXES = [
    "authors", "share", "link copied", "subscribe", "comments", "disclaimer",
]

# Class/id/role hints for non-content chrome
_JUNK_HINTS = [
    "cookie", "gdpr", "consent", "banner", "popover", "modal", "subscribe",
    "advert", "ad-", "ads-", "promo", "promo-", "footer", "nav", "breadcrumbs",
    "newsletter", "signup", "social", "share", "overlay", "paywall", "sidebar",
    "related", "recommended", "outbrain", "taboola", "toc", "table-of-contents",
    "comments", "comment", "discuss", "survey"
]

def _collapse_ws(s: str) -> str:
    s = _WS.sub(" ", s)
    s = _MANY_NL.sub("\n\n", s)
    return s.strip()

def _looks_junk(tag) -> bool:
    t = " ".join([tag.get("id","") or "", " ".join(tag.get("class",[]))]).lower()
    return any(h in t for h in _JUNK_HINTS)

def _text_len(tag) -> int:
    return len(tag.get_text(" ", strip=True))

def _densest_block(soup: BeautifulSoup):
    for sel in ("article", "main", "[role='main']"):
        node = soup.select_one(sel)
        if node and _text_len(node) > 200:
            return node
    cands = soup.find_all(["section","div","article","main"])
    if not cands:
        return soup.body or soup
    best, score = None, -1
    for c in cands:
        ptext = sum(_text_len(p) for p in c.find_all("p"))
        hbonus = len(c.find_all(["h1","h2","h3"])) * 200
        sc = ptext + hbonus
        if sc > score:
            best, score = c, sc
    return best or soup

def _post_filter_lines(lines):
    # Drop junky single-number footnotes, chrome, etc.
    def bad(line: str) -> bool:
        low = line.strip().lower()
        if not low: return False
        if len(low) <= 3 and low.isdigit():  # "1", "2"
            return True
        return any(low.startswith(p) for p in _BAD_LINE_PREFIXES)

    lines = [ln for ln in lines if not bad(ln)]

    # Cut at first obvious non-article section
    def cutoff(line: str) -> bool:
        low = line.strip().lower()
        return any(low.startswith(h) for h in _CUTOFF_HEADINGS)

    trimmed = []
    for ln in lines:
        if cutoff(ln):
            break
        trimmed.append(ln)

    # Deduplicate exact headings and short repeats
    seen = set(); out = []
    for ln in trimmed:
        key = ln.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(ln)
    return out

def clean_html_anysite(html_bytes: bytes, url: str) -> dict:
    soup = BeautifulSoup(html_bytes, "html.parser")

    # Remove obvious noise
    for t in soup(["script","style","noscript","template","svg","iframe"]):
        t.decompose()
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for t in soup.find_all(True):
        if _looks_junk(t):
            t.decompose()

    main = _densest_block(soup)
    # extra sweep within main
    for t in main.find_all(True):
        if _looks_junk(t):
            t.decompose()

    # Convert UL>LI to bullets; unwrap anchors
    for ul in main.find_all("ul"):
        items = []
        for li in ul.find_all("li", recursive=False):
            txt = li.get_text(" ", strip=True)
            if txt:
                items.append(f"- {txt}")
        if items:
            ul.replace_with("\n".join(items))
    for a in main.find_all("a"):
        a.replace_with(a.get_text(" ", strip=True))

    # Keep only headings/paragraphs
    allowed = {"h1","h2","h3","h4","p"}
    for t in list(main.find_all(True)):
        if t.name not in allowed:
            t.unwrap()

    # Linearize
    lines = []
    for node in main.children:
        name = getattr(node, "name", None)
        if name in {"h1","h2","h3","h4"}:
            lines.append(node.get_text(" ", strip=True))
            lines.append("")
        elif name == "p":
            txt = node.get_text(" ", strip=True)
            if txt:
                lines.append(txt)
        elif isinstance(node, str):
            txt = node.strip()
            if txt:
                lines.append(txt)

    lines = [_collapse_ws(x) for x in lines]
    lines = _post_filter_lines(lines)
    body = _collapse_ws("\n".join(lines))

    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    title = re.sub(r"\s+\|\s+.*$", "", title)  # drop site suffixes
    site = urlparse(url).netloc

    return {"title": title, "site": site, "url": url, "body": body}

def clean_plaintext_anysite(text: str) -> str:
    """
    Fallback if you only have raw plaintext for the whole page.
    Heuristically removes chrome/rails and tidies structure.
    """
    # Normalize breaks and spaces
    txt = text.replace("\r\n", "\n")
    # split on blank lines to get paragraphs/headings-ish blocks
    blocks = [b.strip() for b in txt.split("\n\n") if b.strip()]
    out = []
    for b in blocks:
        b_norm = _collapse_ws(b)
        low = b_norm.lower()
        # drop obvious rails/promos
        if any(low.startswith(h) for h in _CUTOFF_HEADINGS):
            break
        if any(low.startswith(p) for p in _BAD_LINE_PREFIXES):
            continue
        # drop pure links lists / navigationy short blocks
        if len(b_norm) < 4:
            continue
        out.append(b_norm)
    # dedupe and join
    seen = set(); kept = []
    for p in out:
        k = p.lower()
        if k in seen: 
            continue
        seen.add(k)
        kept.append(p)
    return _collapse_ws("\n\n".join(kept))