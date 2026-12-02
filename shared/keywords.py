"""Keyword row for every partner page — the cold tier's whole representation
and the keyword leg's index for all tiers (docs/tiering.md).

Search-engine style: what survives when the vectors are gone is the page's
title, a short description (the result snippet) and its most significant
terms, weighted by where they occur (title > headings/URL > meta description
> body). Postgres full-text search (GIN index, see crawler/db.py) ranks over
title (A), keywords (B) and description (C).

Pure functions, no I/O.
"""
import re
from collections import Counter, defaultdict
from urllib.parse import urlparse

DESCRIPTION_CHARS = 300
KEYWORD_LIMIT = 48

# Keeps technical tokens intact: c++, c#, node.js, ec2, s3, k8s, 2024
_TOKEN = re.compile(r"[a-z0-9][a-z0-9+#]*(?:[.\-'][a-z0-9+#]+)*")

STOPWORDS = frozenset("""
a about above after again against all also am an and any are aren as at be because
been before being below between both but by can cannot could did do does doing down
during each few for from further get gets got had has have having he her here hers
herself him himself his how however i if in into is it its itself just let like may
me might more most must my myself no nor not now of off on once only or other ought
our ours ourselves out over own per same she should so some such than that the their
theirs them themselves then there these they this those through to too under until up
upon us use used using very via was we were what when where which while who whom why
will with within without would yes yet you your yours yourself yourselves one two new
see also page click here read more www http https com html htm php index
""".split())

W_TITLE, W_HEADING, W_URL, W_DESC, W_BODY = 6.0, 3.0, 3.0, 2.0, 1.0
BODY_TERM_CAP = 8          # one term repeated 500 times shouldn't dominate


def tokens(text: str) -> list[str]:
    return [t.strip(".-'") for t in _TOKEN.findall((text or "").lower())]


def _terms(text: str) -> list[str]:
    return [t for t in tokens(text) if len(t) >= 2 and t not in STOPWORDS]


def url_terms(url: str) -> list[str]:
    """Path/host words: /guides/kubernetes-autoscaling -> guides kubernetes autoscaling."""
    try:
        p = urlparse(url)
    except ValueError:
        return []
    host = (p.hostname or "").removeprefix("www.")
    host_words = host.split(".")[:-1] if "." in host else [host]
    return _terms(" ".join(host_words) + " " + re.sub(r"[/_\-.]+", " ", p.path))


def extract_keywords(*, title: str = "", headings: list[str] | None = None,
                     text: str = "", description: str = "", url: str = "",
                     limit: int = KEYWORD_LIMIT) -> str:
    """Top `limit` terms (unigrams + repeated bigrams) by positional weight,
    space-separated, most significant first."""
    score: defaultdict[str, float] = defaultdict(float)
    for t in _terms(title):
        score[t] += W_TITLE
    for h in headings or []:
        for t in _terms(h):
            score[t] += W_HEADING
    for t in url_terms(url):
        score[t] += W_URL
    for t in _terms(description):
        score[t] += W_DESC
    body = Counter(_terms(text))
    for t, n in body.items():
        score[t] += W_BODY * min(n, BODY_TERM_CAP)

    # bigrams that recur (phrases like "pod autoscaling"), title/headings count double
    bigrams: Counter = Counter()
    for src, w in ((title, 2), (" . ".join(headings or []), 2), (text, 1)):
        seq = tokens(src)
        for a, b in zip(seq, seq[1:]):
            if a in STOPWORDS or b in STOPWORDS or len(a) < 2 or len(b) < 2:
                continue
            bigrams[f"{a} {b}"] += w
    for bg, n in bigrams.items():
        if n >= 2:
            score[bg] += 1.5 * min(n, BODY_TERM_CAP)

    ranked = sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))
    out: list[str] = []
    for term, _ in ranked:
        if len(out) >= limit:
            break
        out.append(term)
    return " ".join(out)


def make_description(meta_description: str | None, text: str,
                     limit: int = DESCRIPTION_CHARS) -> str:
    """Result snippet: the meta description when the page has a real one,
    else the start of the body, cut on a word boundary."""
    d = (meta_description or "").strip()
    if len(d) >= 40:
        src = d
    else:
        src = " ".join((text or "").split())
    if len(src) <= limit:
        return src
    cut = src[:limit]
    if " " in cut:
        cut = cut[:cut.rfind(" ")]
    return cut + "…"


def keyword_row(*, url: str, title: str, sections=None, text: str = "",
                meta_description: str | None = None) -> dict:
    """(description, keywords) for page_stats, from whatever the caller has:
    full sections (crawl / live fetch) or plain text (rss/api items)."""
    headings: list[str] = []
    if sections:
        headings = [s.heading for s in sections if getattr(s, "heading", None)
                    and s.heading != "Introduction"]
        text = text or "\n".join(s.text for s in sections)
    description = make_description(meta_description, text)
    return {"description": description,
            "keywords": extract_keywords(title=title, headings=headings, text=text,
                                         description=meta_description or "", url=url)}
