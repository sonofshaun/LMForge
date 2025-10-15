# General-purpose content cleaner for arbitrary websites.
# Works if you have HTML (best) or if you only have plaintext (fallback).

import re
from bs4 import BeautifulSoup, Comment
from urllib.parse import urlparse

_WS = re.compile(r"[ \t]+")
_MANY_NL = re.compile(r"\n{3,}")

# Headings/phrases that typically mean "end of real article"
_CUTOFF_PHRASES = [
    "latest ai news", "mixture of experts", "related", "related content",
    "related solutions", "resources", "report", "training", "video",
    "ebook", "guide", "footnotes", "take the next step",
    "further reading", "you may also like", "sponsored", "newsletter",
    "subscribe"
]

_NOISE_PHRASES = [
    "authors", "ibm think", "share", "link copied", "subscribe",
    "watch all episodes", "the latest ai news", "mixture of experts",
    "ibm ai academy", "explore the series", "read the report",
    "read the ebook", "read the guide"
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

def _is_heading_like(s: str) -> bool:
    # Short-ish, Title Case or ALL CAPS → likely a heading
    if len(s) <= 90:
        if s == s.title() or s.isupper():
            return True
    return False

def _post_filter_lines(lines):
    # Normalize for comparisons
    def norm(s: str) -> str:
        s = s.strip().lower()
        s = " ".join(s.split())
        return s

    def looks_like_footnote_number(s: str) -> bool:
        ss = s.strip()
        return ss.isdigit() and len(ss) <= 2

    def has_any(hay: str, needles) -> bool:
        low = norm(hay)
        return any(needle in low for needle in needles)

    out = []
    seen_heads = set()
    cutoff_hit = False

    for ln in lines:
        if not ln:
            out.append(ln)
            continue

        n = norm(ln)

        # Cut at the first "rail" section
        if has_any(n, _CUTOFF_PHRASES):
            cutoff_hit = True
            break

        # Drop pure footnote markers like "1", "2"
        if looks_like_footnote_number(ln):
            continue

        # Drop common boilerplate
        if has_any(n, _NOISE_PHRASES):
            continue

        # Drop very short non-heading lines (leftover nav crumbs)
        word_count = len(n.split())
        if word_count < 3 and not _is_heading_like(ln):
            continue

        # Deduplicate exact headings/short blurbs
        if _is_heading_like(ln):
            key = n
            if key in seen_heads:
                continue
            seen_heads.add(key)

        out.append(ln)

    # Collapse multiple blank lines
    compact = []
    blank = False
    for ln in out:
        if ln.strip():
            compact.append(ln)
            blank = False
        else:
            if not blank:
                compact.append("")
                blank = True

    return compact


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

    # --- HARD CUTOFF: delete rails/promos starting at the nearest child of MAIN ---
    def _txt(el):
        try:
            return el.get_text(" ", strip=True).lower()
        except Exception:
            return ""

    RAIL_MARKERS = [
        "latest ai news", "mixture of experts", "newsletter", "subscribe",
        "related", "related content", "related solutions",
        "resources", "report", "training", "video", "ebook", "guide",
        "footnotes", "take the next step", "further reading",
        "you may also like", "sponsored"
    ]

    def _first_marker_main_child(main):
        for el in main.descendants:                     # search ANY tag
            if not getattr(el, "name", None):
                continue
            if not el.get_text(strip=True):
                continue
            if any(m in _txt(el) for m in RAIL_MARKERS):
                # climb to the nearest ancestor that is a DIRECT child of MAIN
                anc = el
                while anc is not None and anc.parent is not main:
                    anc = anc.parent
                return anc or el
        return None

    cut = _first_marker_main_child(main)
    if cut is not None:
        # remove that main-child and all following siblings under MAIN
        node = cut
        while node is not None:
            nxt = node.next_sibling
            try:
                node.decompose()
            except Exception:
                pass
            node = nxt

    # extra sweep within main
    for t in main.find_all(True):
        if _looks_junk(t):
            t.decompose()
    # Remove common side-rails/promos if present
    for selector in [
        "[role='complementary']",
        "[data-testid='rail']",
        ".related-content", ".recommended", ".promo", ".newsletter"
    ]:
        for el in main.select(selector):
            el.decompose()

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

        # --- FRONT TRIM: drop top boilerplate until we hit the first real paragraph ---
    def _is_real_para(s: str) -> bool:
        # consider it "real body" if it has 120+ chars or >= 20 words
        s2 = s.strip()
        return (len(s2) >= 120) or (len(s2.split()) >= 20)

    leadout = []
    started = False
    for ln in lines:
        if not started:
            # skip known boilerplate at the top
            low = ln.strip().lower()
            if (
                not ln.strip() or
                low.startswith("authors") or
                "share" in low or
                "link copied" in low or
                "subscribe" in low or
                low == "ibm think" or
                len(low) <= 3
            ):
                continue
            if _is_real_para(ln):
                started = True
                leadout.append(ln)
            else:
                # keep headings that are likely part of the article title
                if ln == ln.title() or ln.isupper():
                    leadout.append(ln)
                # else drop as preface noise
        else:
            leadout.append(ln)

    lines = leadout


    lines = [_collapse_ws(x) for x in lines]
    lines = _post_filter_lines(lines)            # <-- this MUST be here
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