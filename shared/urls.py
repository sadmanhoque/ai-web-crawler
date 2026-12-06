"""Canonical page URLs: one canonical string per webpage.

The same webpage can reach the index under more than one URL — http vs
https variants, fragments, tracking parameters (icmpid, utm_*, ref_) and
host casing. Stored as separate "pages" they split the metering (two
rows for one page in page_stats) and show up as duplicate result cards.
canonical_url() is applied at every point where a URL enters the system
(crawl links, feed items, /hits from the search server, the indexer's
Qdrant payload) so a page is always stored, searched and metered under
one string.

Deliberately conservative: only changes that never change the page's
content are made. Trailing slashes are left alone (fetch.py strips them
itself when crawling, and some sites 404 on the slashed-less form), and
non-tracking query parameters are kept (some sites serve different
content per parameter — e.g. glossary ?term= pages).
"""
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Parameters that attribute the visit, never the content.
TRACKING_PARAMS = {
    "icmpid", "ref", "ref_", "mkt_tok",
    "sc_id", "sc_channel", "sc_campaign", "sc_content",
    "utm_source", "utm_medium", "utm_campaign", "utm_term",
    "utm_content", "utm_id",
    "gclid", "fbclid", "spm",
    "hsa_acc", "hsa_cam", "hsa_grp", "hsa_ad", "hsa_src", "hsa_tgt", "hsa_kw",
}


def canonical_url(url: str) -> str:
    """The canonical form of a page URL:

    * scheme forced to https (http/https are the same page)
    * host lowercased
    * fragment dropped (it selects in-page content, never another page)
    * tracking parameters removed (see TRACKING_PARAMS)
    * remaining query parameters sorted (same set, one order)

    Anything that is not an http(s) URL (local file paths, etc.) comes
    back unchanged."""
    if not url or "://" not in url:
        return url
    scheme, netloc, path, query, _frag = urlsplit(url)
    if scheme.lower() not in ("http", "https"):
        return url
    params = sorted((k, v) for k, v in parse_qsl(query, keep_blank_values=True)
                    if k.lower() not in TRACKING_PARAMS)
    return urlunsplit(("https", netloc.lower(), path, urlencode(params), ""))
