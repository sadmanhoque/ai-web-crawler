"""Search side: keyword leg + on-demand promotion + web leg (docs/tiering.md).

This is the tiering-related slice of the search server:

  GET  /search    keyword leg over every page's keyword row (hot, warm AND
                  cold) — how cold pages, which have no vectors, stay
                  findable. The ai-web-search backend merges these hits with
                  its vector hits and reranks them together.
  POST /promote   move a page to a tier now (default hot): live fetch +
                  re-embed, the same pipeline the tier bot uses on access.
                  /restore is kept as an alias for older tooling.
  GET  /web       CSE/Bing web-search leg (search/web.py).

Run (search side, same DATABASE_URL/REDIS_URL as crawler+indexer):
    uvicorn search.app:app
"""
from dataclasses import asdict

import os

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from crawler.db import PageStat, Partner, SessionLocal, Site
from crawler.tierbot import transition_page
from shared.messages import get_redis
from shared.tiers import Tier, parse_tier

from .keyword import keyword_search
from .web import WebSearchError, web_search

app = FastAPI(title="search (tiering slice)")


class PromoteReq(BaseModel):
    url: str
    tier: str = "hot"      # hot (full, default) or warm (summary)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/search")
def search(q: str, partner: str | None = None, limit: int = 20):
    """Keyword leg: pages in any tier matching title / keywords / description."""
    return {"query": q, "results": keyword_search(q, partner=partner, limit=limit)}


@app.post("/promote")
@app.post("/restore")
def promote(body: PromoteReq):
    """Promote one partner page now (live fetch + re-embed)."""
    try:
        tier = parse_tier(body.tier)
    except ValueError:
        raise HTTPException(400, f"tier must be hot or warm (got {body.tier!r})")
    if tier is Tier.cold:
        raise HTTPException(400, "promote target must be hot or warm")
    with SessionLocal() as db:
        ps = db.get(PageStat, body.url)
        if ps is None:
            raise HTTPException(404, f"unknown page {body.url}")
        site = db.get(Site, ps.site_id)
        partner = (db.query(Partner).filter(Partner.site_id == ps.site_id,
                                            Partner.enabled.is_(True)).first())
        if site is None or partner is None:
            raise HTTPException(409, "tiering applies to enabled partner pages only")
        frm = parse_tier(ps.tier).value
        result = transition_page(db=db, r=get_redis(), ps=ps, site=site, partner=partner,
                                 to_tier=tier, via="manual")
    if result == "fetch_failed":
        raise HTTPException(502, f"live fetch failed for {body.url}; page stays {frm}")
    if result == "gone":
        raise HTTPException(410, f"{body.url} no longer exists upstream; dropped")
    return {"url": body.url, "result": result, "from": frm, "tier": tier.value}


@app.get("/web")
def web(q: str, provider: str | None = None, num: int = 10):
    """Web search leg (CSE/Bing union source, search/web.py): parallel
    retrieval alongside the vector + keyword legs. Provider: `provider`
    param, else WEB_SEARCH_PROVIDER (default google). Missing API key ->
    400 (misconfiguration); upstream 403/429/5xx -> 502 with the status."""
    try:
        hits = web_search(q, provider=provider, num=min(max(num, 1), 50))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except WebSearchError as e:
        raise HTTPException(502, str(e))
    return {"query": q, "provider": provider or os.getenv("WEB_SEARCH_PROVIDER", "google"),
            "results": [asdict(h) for h in hits]}
