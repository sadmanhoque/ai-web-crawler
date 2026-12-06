import os
from datetime import datetime, timezone
from sqlalchemy import JSON, DateTime, Float, String, Text, create_engine, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from shared.urls import canonical_url

engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Site(Base):
    __tablename__ = "sites"
    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True)
    start_url: Mapped[str] = mapped_column(String(2048))
    profile: Mapped[str] = mapped_column(String(64), default="general")
    collection_override: Mapped[str | None] = mapped_column(String(128), default=None)
    source: Mapped[str] = mapped_column(String(16), default="manual")      # manual | partner
    enabled: Mapped[bool] = mapped_column(default=True)
    # --- popularity / depth ---
    visit_score: Mapped[float] = mapped_column(default=0.0)                # 0..1, recomputed per run
    depth_override: Mapped[str | None] = mapped_column(String(16), default=None)
    path_rules: Mapped[list] = mapped_column(JSON, default=list)           # [{"prefix","depth"}]
    # --- crawl scope ---
    max_pages: Mapped[int] = mapped_column(default=200)
    render_js: Mapped[bool] = mapped_column(default=False)
    delay_seconds: Mapped[float] = mapped_column(default=0.5)
    # --- schedule ---
    interval_hours: Mapped[int] = mapped_column(default=24)
    run_hour_utc: Mapped[int] = mapped_column(default=0)
    run_minute_utc: Mapped[int] = mapped_column(default=0)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str | None] = mapped_column(String(255))

    def to_dict(self):
        return {c.name: getattr(self, c.name) for c in self.__table__.columns}


class PageStat(Base):
    """One row per known page: visit metering (POST /hits from the search
    server), the page's tier, and its keyword row — title, description and
    keywords — which is what keeps a page searchable in EVERY tier (the
    cold tier has nothing else). See docs/tiering.md."""
    __tablename__ = "page_stats"
    url: Mapped[str] = mapped_column(String(2048), primary_key=True)
    site_id: Mapped[int] = mapped_column(index=True)
    hits: Mapped[int] = mapped_column(default=0)                     # page opens (clicks)
    impressions: Mapped[int] = mapped_column(default=0)              # appeared in a result set
    citations: Mapped[int] = mapped_column(default=0)                # cited by an AI summary
    tier: Mapped[str] = mapped_column(String(8), default="hot")      # hot|warm|cold, see shared/tiers.py
    heat: Mapped[float] = mapped_column(default=0.0)                 # DEPRECATED (pre-v2 heat score), unused
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))   # last click/citation
    last_indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))    # last full (hot) index
    last_tier_change: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    content_hash: Mapped[str | None] = mapped_column(String(64))
    title: Mapped[str | None] = mapped_column(String(2048))
    description: Mapped[str | None] = mapped_column(Text)            # result snippet (meta description / lede)
    keywords: Mapped[str | None] = mapped_column(Text)               # top terms, shared/keywords.py
    summary: Mapped[str | None] = mapped_column(Text)                # scheduler's summary cache (non-partner sites)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Partner(Base):
    """A partner website: the only sites we index into Qdrant and pay out for.
    Manual onboarding — the row is inserted by external tooling (plain SQL),
    so every column has a DATABASE-level default: a bare
    `INSERT INTO partners (domain) VALUES (...)` must work. The feed watcher
    picks the row up on its next tick and auto-creates the sites row.
    See docs/tiering.md."""
    __tablename__ = "partners"
    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True)
    profile: Mapped[str] = mapped_column(String(64), default="general",
                                         server_default=text("'general'"))
    collection: Mapped[str | None] = mapped_column(String(128), default=None)  # None = profile's shared collection
    site_id: Mapped[int | None] = mapped_column(default=None)                  # link to the crawler's sites row
    feed_type: Mapped[str] = mapped_column(String(16), default="crawl",
                                           server_default=text("'crawl'"))      # crawl | rss | api
    feed_url: Mapped[str | None] = mapped_column(String(2048))
    poll_interval_minutes: Mapped[int] = mapped_column(default=30, server_default=text("30"))
    backfill_cutoff_days: Mapped[int] = mapped_column(default=365, server_default=text("365"))
    tier_config: Mapped[dict] = mapped_column(JSON, default=dict,
                                              server_default=text("'{}'"))     # TierConfig overrides
    enabled: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    last_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 server_default=text("CURRENT_TIMESTAMP"))


class TierEvent(Base):
    """Append-only log of tiering actions: transitions (auto bot or manual
    tierctl), restores, and ingest-time archiving straight to the vault.
    Feeds `tierctl metrics` (transition rate, restore latency) and
    `tierctl transitions` (full history, not just each page's last change).
    Never updated or deleted: it is the system's audit trail."""
    __tablename__ = "tier_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    url: Mapped[str] = mapped_column(String(2048), index=True)
    site_id: Mapped[int] = mapped_column(index=True)
    kind: Mapped[str] = mapped_column(String(16))            # promote | demote | archive | gone
    from_tier: Mapped[str | None] = mapped_column(String(8))
    to_tier: Mapped[str | None] = mapped_column(String(8))
    via: Mapped[str] = mapped_column(String(8), default="auto")     # auto (bot) | manual (tierctl)
    dwell_hours: Mapped[float | None] = mapped_column(Float)        # hours in from_tier before this action


# Weighted full-text document over the keyword row (Postgres only). The GIN
# index and search/keyword.py MUST use this exact expression, or the planner
# cannot use the index.
FTS_DOCUMENT = ("setweight(to_tsvector('english', coalesce(title, '')), 'A') || "
                "setweight(to_tsvector('english', coalesce(keywords, '')), 'B') || "
                "setweight(to_tsvector('english', coalesce(description, '')), 'C')")

# Additive, idempotent schema upgrades for databases created before tiering
# v2 (no alembic in this repo). Data migration (tier codes, page_archives ->
# cold rows) is scripts/migrate_tiering_v2.py.
_PG_COLUMNS = {
    "citations": "INTEGER NOT NULL DEFAULT 0",
    "last_indexed_at": "TIMESTAMPTZ",
    "description": "TEXT",
    "keywords": "TEXT",
}
_PG_LOCK = 0x6C6D7363          # serializes concurrent replica startups


# One row per SITE: the rollup of its pages' metering. This is the table
# for partner-level reporting ("how is aws.amazon.com doing?") — page_stats
# itself stays per-page because the tier bot, the cold tier's keyword rows
# and the indexer's content tracking need page granularity. Idempotent
# CREATE OR REPLACE: every startup and every fresh deployment has it.
SITE_STATS_VIEW = """
CREATE OR REPLACE VIEW site_stats AS
SELECT s.id        AS site_id,
       s.domain    AS domain,
       COUNT(ps.url)              AS pages,
       COALESCE(SUM(ps.hits), 0)        AS hits,
       COALESCE(SUM(ps.impressions), 0) AS impressions,
       COALESCE(SUM(ps.citations), 0)   AS citations,
       MAX(ps.last_accessed_at)         AS last_accessed_at,
       COUNT(ps.url) FILTER (WHERE ps.tier = 'hot')  AS hot_pages,
       COUNT(ps.url) FILTER (WHERE ps.tier = 'warm') AS warm_pages,
       COUNT(ps.url) FILTER (WHERE ps.tier = 'cold') AS cold_pages
FROM sites s
LEFT JOIN page_stats ps ON ps.site_id = s.id
GROUP BY s.id, s.domain
"""


def init_db():
    Base.metadata.create_all(engine)
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _PG_LOCK})
        have = set(conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'page_stats' AND table_schema = current_schema()")).scalars())
        for col, ddl in _PG_COLUMNS.items():
            if col not in have:
                conn.execute(text(f"ALTER TABLE page_stats ADD COLUMN {col} {ddl}"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_page_stats_fts "
                          f"ON page_stats USING GIN (({FTS_DOCUMENT}))"))
        conn.execute(text(SITE_STATS_VIEW))


def record_event(url: str, site_id: int, kind: str, from_tier: str | None = None,
                 to_tier: str | None = None, via: str = "auto",
                 dwell_hours: float | None = None, ts: datetime | None = None):
    """Append one row to the tiering event log. Its own session + commit:
    small and infrequent, and it must not hold the caller's session open."""
    with SessionLocal() as s:
        s.add(TierEvent(url=url, site_id=site_id, kind=kind, from_tier=from_tier,
                        to_tier=to_tier, via=via, dwell_hours=dwell_hours,
                        ts=ts or utcnow()))
        s.commit()


def save_page(url: str, site_id: int, **fields) -> str | None:
    """Upsert one page_stats row (keyword row + tier fields) in its own
    session. The url is canonicalised (shared/urls.py) so one webpage is
    always one row, however it was fetched. Returns the row's tier BEFORE
    the update (None if it is new), so callers know whether vectors
    existed. Unknown field names raise."""
    url = canonical_url(url)
    with SessionLocal() as s:
        row = s.get(PageStat, url)
        prev = row.tier if row is not None else None
        if row is None:
            row = PageStat(url=url, site_id=site_id, hits=0, impressions=0, citations=0)
            s.add(row)
        for k, v in fields.items():
            if not hasattr(PageStat, k):
                raise AttributeError(f"PageStat has no column {k!r}")
            setattr(row, k, v)
        row.updated_at = utcnow()
        s.commit()
        return prev
