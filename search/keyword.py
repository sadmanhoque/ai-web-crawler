"""Keyword leg over the keyword rows in page_stats (docs/tiering.md).

Every partner page — hot, warm or cold — has a keyword row (title,
description, keywords). This leg searches all of them, so a page stays
findable however far it has cooled: for a cold page (no vectors) this is the
ONLY way it is found; for hot/warm pages it adds lexical recall next to the
vector search. The search server merges these hits with its vector hits and
reranks them together.

Postgres: full-text search over the weighted document crawler.db.FTS_DOCUMENT
(title A > keywords B > description C), GIN-indexed, ranked by ts_rank_cd,
OR-semantics (more matched terms rank higher). Other databases (the SQLite
tests): the same weights applied in Python.
"""
import re

from sqlalchemy import text

from crawler.db import FTS_DOCUMENT, PageStat, Partner, SessionLocal, Site, engine
from shared.config import load_profiles
from shared.keywords import STOPWORDS, url_terms
from shared.tiers import parse_tier

TITLE_WEIGHT, KEYWORD_WEIGHT, URL_WEIGHT, DESC_WEIGHT = 3.0, 2.0, 2.0, 1.0
MAX_TERMS = 12


def _terms(query: str) -> list[str]:
    seen = dict.fromkeys(t for t in re.split(r"[^a-z0-9]+", query.lower())
                         if len(t) >= 2 and t not in STOPWORDS)
    return list(seen)[:MAX_TERMS]


def _collection(profile: str | None, override: str | None, partner_coll: str | None) -> str | None:
    if partner_coll:
        return partner_coll
    if override:
        return override
    try:
        return load_profiles()[profile or "general"].collection
    except (KeyError, OSError):
        return None


def _result(url, title, description, tier, hits, domain, collection, score) -> dict:
    return {"url": url, "title": title or url, "snippet": description or "",
            "tier": parse_tier(tier).value if tier else "hot", "domain": domain,
            "collection": collection, "hits": hits or 0, "score": round(float(score), 4),
            "source": "keyword"}


def _search_postgres(terms: list[str], partner: str | None, limit: int) -> list[dict]:
    sql = text(f"""
        SELECT ps.url, ps.title, ps.description, ps.tier, ps.hits,
               s.domain, s.profile, s.collection_override, p.collection AS partner_collection,
               ts_rank_cd({FTS_DOCUMENT}, q) AS score
        FROM page_stats ps
        JOIN sites s ON s.id = ps.site_id
        LEFT JOIN partners p ON p.site_id = s.id
        CROSS JOIN to_tsquery('english', :tsq) AS q
        WHERE ({FTS_DOCUMENT}) @@ q
          AND (CAST(:partner AS TEXT) IS NULL OR s.domain = :partner)
        ORDER BY score DESC, ps.hits DESC, ps.url
        LIMIT :limit""")
    with SessionLocal() as s:
        rows = s.execute(sql, {"tsq": " | ".join(terms), "partner": partner,
                               "limit": limit}).mappings().all()
    return [_result(r["url"], r["title"], r["description"], r["tier"], r["hits"], r["domain"],
                    _collection(r["profile"], r["collection_override"], r["partner_collection"]),
                    r["score"]) for r in rows]


def _field_score(value: str | None, terms: list[str]) -> int:
    if not value:
        return 0
    words = set(re.split(r"[^a-z0-9]+", value.lower()))
    return sum(1 for t in terms if t in words)


def _search_python(terms: list[str], partner: str | None, limit: int) -> list[dict]:
    with SessionLocal() as s:
        q = (s.query(PageStat, Site, Partner)
             .join(Site, Site.id == PageStat.site_id)
             .outerjoin(Partner, Partner.site_id == Site.id))
        if partner:
            q = q.filter(Site.domain == partner)
        rows = q.all()
    out = []
    for ps, site, p in rows:
        score = (TITLE_WEIGHT * _field_score(ps.title, terms)
                 + KEYWORD_WEIGHT * _field_score(ps.keywords, terms)
                 + URL_WEIGHT * sum(1 for t in terms if t in set(url_terms(ps.url)))
                 + DESC_WEIGHT * _field_score(ps.description, terms))
        if score > 0:
            out.append(_result(ps.url, ps.title, ps.description, ps.tier, ps.hits, site.domain,
                               _collection(site.profile, site.collection_override,
                                           p.collection if p else None), score))
    out.sort(key=lambda r: (-r["score"], -r["hits"], r["url"]))
    return out[:limit]


def keyword_search(query: str, *, partner: str | None = None, limit: int = 20) -> list[dict]:
    """Keyword matches over every page's keyword row, any tier. Each result:
    url, title, snippet, tier, domain, collection, hits, score, source."""
    terms = _terms(query)
    if not terms:
        return []
    limit = max(1, min(limit, 100))
    if engine.dialect.name == "postgresql":
        return _search_postgres(terms, partner, limit)
    return _search_python(terms, partner, limit)
