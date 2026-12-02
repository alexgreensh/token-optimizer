"""Pooled spend since install, priced on the current reference card.

The weekly limit card divides the since-install saving by this spend. It is
the "now" arm of the like-for-like pricing alone: one SQL pass over
session_activity (parent and claim-disjoint sidechain rows) valued with
like_for_like.usable_value. It never runs the before/after comparison
(own_price_card.apply or the weight pool) that since_install_summary skips.

fields() returns {} on any error, a missing install date, no usable volume or
price coverage under the usual minimum, so the card hides itself. Never raises.
"""
from __future__ import annotations

from . import like_for_like

BASIS = "reference card"


def spend_since(facade, install_date):
    """Reference-card USD for every session dated on or after install_date, or None."""
    if not install_date:
        return None
    conn = facade._open_trends_db_readonly(timeout=1.0)
    if conn is None:
        return None
    try:
        window = facade._price_parent_window(
            conn, "AND date >= ?", (str(install_date),), facade._load_pricing_tier(),
            include_sidechains=True,
        )
    finally:
        conn.close()
    valued = like_for_like.usable_value(facade, window)
    if not valued:
        return None
    usd = float(valued.get("usd") or 0.0)
    return usd if usd > 0 else None


def fields(facade, install_date):
    """{"spend_usd", "spend_basis"} for the since-install summary, or {}."""
    try:
        usd = spend_since(facade, install_date)
    except Exception:
        return {}
    if usd is None:
        return {}
    return {"spend_usd": round(usd, 2), "spend_basis": BASIS}
