#!/usr/bin/env python3
"""Standalone tests for shared.tiers (no pytest needed):

    python3 tests/test_tiers.py
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from shared.tiers import (DEPTH_TO_TIER, TIER_TO_DEPTH, Tier, TierConfig, idle_days,
                          parse_tier, target_tier)

NOW = datetime(2026, 11, 7, tzinfo=timezone.utc)
CFG = TierConfig()          # warm after 14d, cold after 60d, promote on access


def check(name, actual, expected):
    assert actual == expected, f"{name}: expected {expected!r}, got {actual!r}"
    print(f"ok  {name}")


def days(n):
    return NOW - timedelta(days=n)


def tgt(cur, *, accessed=None, indexed=None, changed=None, cfg=CFG):
    return target_tier(cur, cfg, last_accessed_at=accessed, last_indexed_at=indexed,
                       last_tier_change=changed, now=NOW)[0]


def main():
    # --- codes ---
    check("legacy t0 -> hot", parse_tier("t0"), Tier.hot)
    check("legacy t1/t2 -> warm", (parse_tier("t1"), parse_tier("t2")), (Tier.warm, Tier.warm))
    check("legacy t3 -> cold", parse_tier("t3"), Tier.cold)
    check("current code", parse_tier("cold"), Tier.cold)
    check("depth map", DEPTH_TO_TIER["full"], Tier.hot)
    check("tier map", TIER_TO_DEPTH[Tier.warm], "summary")

    # --- idle clock: later of last access and last index ---
    check("idle from index when never accessed", round(idle_days(None, days(10), NOW) or -1, 6), 10.0)
    check("idle from the later stamp", round(idle_days(days(3), days(10), NOW) or -1, 6), 3.0)
    check("no stamps -> None", idle_days(None, None, NOW), None)

    # --- demotion by idle time (S3 Intelligent-Tiering) ---
    check("fresh hot page stays hot", tgt(Tier.hot, indexed=days(5), changed=days(5)), Tier.hot)
    check("hot idle 14d -> warm", tgt(Tier.hot, indexed=days(14), changed=days(14)), Tier.warm)
    check("warm idle 59d stays warm", tgt(Tier.warm, indexed=days(59), changed=days(45)), Tier.warm)
    check("warm idle 60d -> cold", tgt(Tier.warm, indexed=days(60), changed=days(46)), Tier.cold)
    check("hot idle 70d -> straight to cold (catch-up)",
          tgt(Tier.hot, indexed=days(70), changed=days(70)), Tier.cold)
    check("a recent click keeps a page hot",
          tgt(Tier.hot, accessed=days(2), indexed=days(40), changed=days(40)), Tier.hot)
    check("never demotes into a higher tier",
          tgt(Tier.cold, indexed=days(20), changed=days(1)), Tier.cold)
    check("no clock -> hold", tgt(Tier.hot), Tier.hot)

    # --- promotion on access ---
    check("cold + access after the move -> hot",
          tgt(Tier.cold, accessed=days(1), indexed=days(90), changed=days(30)), Tier.hot)
    check("warm + access after the move -> hot",
          tgt(Tier.warm, accessed=days(0.5), indexed=days(20), changed=days(6)), Tier.hot)
    check("an access BEFORE the move does not promote",
          tgt(Tier.cold, accessed=days(80), indexed=days(90), changed=days(30)), Tier.cold)
    check("legacy row without last_tier_change + access -> hot",
          tgt(Tier.cold, accessed=days(1)), Tier.hot)
    off = TierConfig(promote_on_access=False)
    check("promote_on_access=false keeps it cold",
          tgt(Tier.cold, accessed=days(1), indexed=days(90), changed=days(30), cfg=off), Tier.cold)
    tier, reason = target_tier(Tier.hot, CFG, last_accessed_at=None, last_indexed_at=days(20),
                               last_tier_change=days(20), now=NOW)
    assert "warm_after_days" in reason, reason
    print("ok  reason text")

    try:
        TierConfig(warm_after_days=30, cold_after_days=10)
        raise AssertionError("cold < warm accepted")
    except ValueError:
        print("ok  cold_after_days < warm_after_days rejected")

    # --- declarative config (config/tiers.yaml) ---
    import tempfile, types
    from shared.tiers import load_tiers_file, tier_config_for

    tf = load_tiers_file()
    check("repo file loads", os.path.exists(tf.path), True)
    check("file defaults == code defaults", TierConfig(**tf.defaults_raw), TierConfig())
    check("no partner blocks in the shipped file", tf.partners, {})

    yaml = """
config:
  - type: defaults
    warm_after_days: 10
    cold_after_days: 40
  - type: partner
    domain: slow.example
    warm_after_days: 30
    cold_after_days: 180
    max_hot_pages: 100
"""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        f.write(yaml)
        tmp = f.name
    tft = load_tiers_file(tmp)
    os.remove(tmp)
    check("defaults block parsed", tft.defaults_raw.get("warm_after_days"), 10)
    check("partner block parsed", tft.partners.get("slow.example", {}).get("cold_after_days"), 180)

    plain = types.SimpleNamespace(domain="plain.example", tier_config=None)
    db_only = types.SimpleNamespace(domain="plain.example", tier_config={"cold_after_days": 90})
    drift = types.SimpleNamespace(domain="slow.example",
                                  tier_config={"warm_after_days": 5, "promote_on_access": False})
    check("no partner -> file defaults", tier_config_for(plain, tft).warm_after_days, 10.0)
    check("partner None -> file defaults", tier_config_for(None, tft).warm_after_days, 10.0)
    check("db column applies when no file block", tier_config_for(db_only, tft).cold_after_days, 90.0)
    check("db column fills keys the file block lacks",
          tier_config_for(drift, tft).promote_on_access, False)
    check("file block wins over db column (terraform)",
          tier_config_for(drift, tft).warm_after_days, 30.0)
    eff = tier_config_for(drift, tft)
    check("file block value used by the logic",
          tgt(Tier.hot, indexed=days(20), changed=days(20), cfg=eff), Tier.hot)
    check("future key kept, not rejected", getattr(eff, "max_hot_pages", None), 100)
    check("missing file falls back to code defaults",
          load_tiers_file("/nonexistent/tiers.yaml").defaults_raw.get("warm_after_days"), 14.0)

    print("all tier tests passed")


if __name__ == "__main__":
    main()
