"""Index tier model + pure transition logic (no I/O).

S3 Intelligent-Tiering for partner pages (see docs/tiering.md):

    hot   Frequent Access     every chunk embedded (full vector search)
    warm  Infrequent Access   one summary vector (LLM or extractive)
    cold  Archive Instant     no vectors; Postgres keyword row only

Every page, in every tier, keeps its keyword row in page_stats (title,
description, keywords, full-text index), so no tier is ever unsearchable;
the tiers only differ in how rich the *vector* representation is.

Like S3 Intelligent-Tiering the policy is driven by **days since last
access**, not by a popularity score:

  * a page not accessed for `warm_after_days` moves hot -> warm
  * a page not accessed for `cold_after_days` moves (hot|warm) -> cold
  * any access (a click or an AI-summary citation) promotes the page
    straight back to hot on the next tier-bot pass

A never-accessed page counts its idle time from when its content was last
indexed (S3 counts from upload). All decisions live here so the tier bot,
tierctl and the tests share one implementation.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, model_validator


class Tier(str, Enum):
    hot = "hot"      # all chunk vectors + text
    warm = "warm"    # one summary vector
    cold = "cold"    # no vectors; keyword row in Postgres only


TIER_ORDER = [Tier.hot, Tier.warm, Tier.cold]

# Codes written by the previous 4-tier ladder (t0 full, t1 lede, t2 stub,
# t3 vault). Read-compatible so rows and in-flight stream messages written
# before the migration still parse; scripts/migrate_tiering_v2.py rewrites
# them. t2 (one stub vector) maps to warm: it still holds a vector.
LEGACY_TIERS = {"t0": Tier.hot, "t1": Tier.warm, "t2": Tier.warm, "t3": Tier.cold}


def parse_tier(value: Any) -> Tier:
    """Tier from an enum, a current code or a legacy t0..t3 code."""
    if isinstance(value, Tier):
        return value
    v = str(value).strip().lower()
    if v in LEGACY_TIERS:
        return LEGACY_TIERS[v]
    return Tier(v)


# Pydantic field type that accepts legacy codes (stream messages).
TierField = Annotated[Tier, BeforeValidator(parse_tier)]

# PageMsg.depth describes what was fetched; it maps onto the tier a freshly
# indexed page is stored at. cold has no depth (nothing is embedded).
DEPTH_TO_TIER = {"full": Tier.hot, "summary": Tier.warm, "headline": Tier.warm}
TIER_TO_DEPTH = {Tier.hot: "full", Tier.warm: "summary"}


def tier_for_depth(depth: str) -> Tier:
    """Tier a freshly indexed page is stored at, given what was fetched."""
    return DEPTH_TO_TIER[depth]


class TierConfig(BaseModel):
    """Per-partner tiering parameters; the declarative source is
    config/tiers.yaml (see load_tiers_file / tier_config_for below)."""
    # The file may declare keys the code does not read yet; they are kept
    # (extra="allow"), never rejected.
    model_config = ConfigDict(extra="allow")

    warm_after_days: float = 14.0     # idle this long -> hot becomes warm
    cold_after_days: float = 60.0     # idle this long -> becomes cold
    promote_on_access: bool = True    # an access brings the page back to hot

    @model_validator(mode="after")
    def _ordered(self):
        if self.cold_after_days < self.warm_after_days:
            raise ValueError(f"cold_after_days ({self.cold_after_days}) must be >= "
                             f"warm_after_days ({self.warm_after_days})")
        return self


@dataclass
class TieringFile:
    """Parsed config/tiers.yaml: raw (key, value) blocks, pre-merge.
    Raw dicts are kept so future keys the code does not read yet survive
    the merge untouched."""
    defaults_raw: dict
    partners: dict[str, dict]    # domain -> declared params
    path: str


def load_tiers_file(path: str | None = None) -> TieringFile:
    """Read the declarative tiering config (TIERS_FILE env, else the repo's
    config/tiers.yaml). A missing file falls back to TierConfig() defaults."""
    p = path or os.getenv("TIERS_FILE") \
        or str(Path(__file__).resolve().parent.parent / "config" / "tiers.yaml")
    if not os.path.exists(p):
        return TieringFile(defaults_raw=dict(TierConfig().model_dump()),
                           partners={}, path=p)
    import yaml
    with open(p) as fh:
        data = yaml.safe_load(fh) or {}
    defaults_raw: dict = {}
    partners: dict[str, dict] = {}
    for block in data.get("config", []):
        kind = block.get("type")
        if kind == "defaults":
            defaults_raw = {k: v for k, v in block.items() if k != "type"}
        elif kind == "partner":
            dom = block.get("domain")
            if dom:
                partners[str(dom)] = {k: v for k, v in block.items()
                                      if k not in ("type", "domain")}
        # other block types: ignored for now (future)
    return TieringFile(defaults_raw=defaults_raw, partners=partners, path=p)


def tier_config_for(partner, tf: TieringFile | None = None) -> TierConfig:
    """Effective TierConfig for one partner row.
    Precedence (highest wins): file partner block > partners.tier_config DB
    column > file defaults. The file is the source of truth (terraform-style):
    when it and the DB column disagree, the file wins; tierctl config shows
    the drift."""
    tf = tf or load_tiers_file()
    merged = dict(tf.defaults_raw)
    if partner is not None:
        if partner.tier_config:
            merged.update(partner.tier_config)
        if partner.domain:
            merged.update(tf.partners.get(partner.domain, {}))
    return TierConfig(**merged)


def as_utc(dt: datetime | None) -> datetime | None:
    """Naive datetimes (e.g. read back from SQLite) are treated as UTC."""
    if dt is None or dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=timezone.utc)


def idle_since(last_accessed_at: datetime | None,
               last_indexed_at: datetime | None) -> datetime | None:
    """Start of the current idle period: the later of the last access and
    the last (re)index of the full content. None = no clock to measure."""
    stamps = [d for d in (as_utc(last_accessed_at), as_utc(last_indexed_at)) if d]
    return max(stamps) if stamps else None


def idle_days(last_accessed_at: datetime | None, last_indexed_at: datetime | None,
              now: datetime | None = None) -> float | None:
    start = idle_since(last_accessed_at, last_indexed_at)
    if start is None:
        return None
    now = as_utc(now) or datetime.now(timezone.utc)
    return max(0.0, (now - start).total_seconds() / 86400)


def accessed_since_change(last_accessed_at: datetime | None,
                          last_tier_change: datetime | None) -> bool:
    """True when the page was accessed after it last changed tier, i.e. an
    access the policy has not acted on yet."""
    acc, chg = as_utc(last_accessed_at), as_utc(last_tier_change)
    return acc is not None and (chg is None or acc > chg)


def target_tier(current: Tier, cfg: TierConfig, *,
                last_accessed_at: datetime | None,
                last_indexed_at: datetime | None,
                last_tier_change: datetime | None,
                now: datetime | None = None) -> tuple[Tier, str]:
    """Where the page should be now. Returns (tier, reason); tier == current
    means no transition. Pure function: shared by the tier bot, tierctl
    dry-run and the tests.

      1. promote: accessed since its last tier change and not hot -> hot
      2. demote:  idle >= cold_after_days -> cold, >= warm_after_days -> warm
                  (straight to the right tier; a bot that was down for a
                  while catches up in one pass, as S3 does)
    Never demotes into a *higher* tier than the current one and never
    promotes on age alone: only an access brings a page back."""
    current = parse_tier(current)
    now = as_utc(now) or datetime.now(timezone.utc)

    if (cfg.promote_on_access and current is not Tier.hot
            and accessed_since_change(last_accessed_at, last_tier_change)):
        return Tier.hot, f"accessed {as_utc(last_accessed_at):%Y-%m-%d %H:%M} UTC while {current.value}"

    idle = idle_days(last_accessed_at, last_indexed_at, now)
    if idle is None:
        return current, "no access/index timestamp yet"
    if idle >= cfg.cold_after_days:
        desired, rule = Tier.cold, f"idle {idle:.1f}d >= cold_after_days {cfg.cold_after_days:g}"
    elif idle >= cfg.warm_after_days:
        desired, rule = Tier.warm, f"idle {idle:.1f}d >= warm_after_days {cfg.warm_after_days:g}"
    else:
        return current, f"idle {idle:.1f}d < warm_after_days {cfg.warm_after_days:g}"

    if TIER_ORDER.index(desired) > TIER_ORDER.index(current):
        return desired, rule
    return current, f"{rule}; already {current.value}"
