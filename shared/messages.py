"""Contract between crawler and indexer (Redis Stream)."""
from enum import Enum
from typing import Annotated, Literal, Union
import redis
from pydantic import BaseModel, Field, TypeAdapter
from .config import REDIS_URL, STREAM
from .tiers import Tier, TierField


class Depth(str, Enum):
    headline = "headline"   # title + h1 + meta description only
    summary = "summary"     # LLM summary of the page
    full = "full"           # every section


class Section(BaseModel):
    heading: str
    heading_tag: str
    text: str


class PageMsg(BaseModel):
    type: Literal["page"] = "page"
    crawl_id: str
    site_id: int
    domain: str
    profile: str
    collection: str
    url: str
    title: str
    depth: Depth
    sections: list[Section]


class CloseMsg(BaseModel):
    """Sent once per crawl. complete=True lets the indexer delete stale points."""
    type: Literal["close"] = "close"
    crawl_id: str
    site_id: int
    collection: str
    total: int
    complete: bool


class MoveMsg(BaseModel):
    type: Literal["move"] = "move"
    site_id: int
    profile: str
    src: str
    dst: str


class DemoteMsg(BaseModel):
    """Tier -> cold: remove the page's vectors from Qdrant. Its keyword row
    (page_stats) is already in place, so the page stays searchable."""
    type: Literal["demote"] = "demote"
    site_id: int
    collection: str
    url: str
    to_tier: TierField = Tier.cold


class PromoteMsg(BaseModel):
    """Re-embed the provided sections at `to_tier` (hot: every section of a
    live fetch; warm: one summary section), deleting the page's old points
    first."""
    type: Literal["promote"] = "promote"
    site_id: int
    domain: str
    profile: str
    collection: str
    url: str
    title: str
    to_tier: TierField
    sections: list[Section]


class RetierMsg(BaseModel):
    """hot -> warm without a live fetch: the indexer summarizes the page
    from its own hot chunks in Qdrant and replaces them with one summary
    vector. fallback_text (title + description) is embedded instead when
    the page has no hot chunks left to summarize."""
    type: Literal["retier"] = "retier"
    site_id: int
    domain: str
    profile: str
    collection: str
    url: str
    title: str
    to_tier: TierField = Tier.warm
    fallback_text: str = ""


Event = Annotated[Union[PageMsg, CloseMsg, MoveMsg, DemoteMsg, PromoteMsg, RetierMsg],
                  Field(discriminator="type")]
_adapter = TypeAdapter(Event)


def parse_event(data: str):
    return _adapter.validate_json(data)


def get_redis() -> redis.Redis:
    # Explicit socket_timeout: must stay > the indexer's XREADGROUP block=5000
    # (an idle read holds the socket for the full block). redis-py 8.x changed
    # the default from None to 5s, which crashed idle consumers; we pin redis<8
    # in requirements anyway, but the explicit value keeps intent clear.
    return redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=30)


def publish(r: redis.Redis, msg: BaseModel):
    r.xadd(STREAM, {"data": msg.model_dump_json()}, maxlen=1_000_000, approximate=True)
