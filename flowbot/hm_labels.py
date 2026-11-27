"""Dealer GEX heatmap geometry around spot:
  1. structure   跳板 (springboard) / 悬崖 (cliff) / 无序 (unordered)
  2. dominant    strongest |GEX| node in the window: sign (+/-) and side (上 above / 下 below spot)
  3. path        cumulative |GEX| between spot and the target as a share of the window: 厚 thick / 薄 thin
"""
from __future__ import annotations


def label(agg: dict[float, float], spot: float, right: str, strike: float, *, win: float, target: str,
          thick: float, spring: float = 0.025) -> dict | None:
    if not spot:
        return None
    nodes = {k: v for k, v in agg.items() if win >= 1 or abs(k / spot - 1) <= win}
    if not nodes:
        return None
    dom_k, dom_v = max(nodes.items(), key=lambda kv: abs(kv[1]))
    up = right == "C"
    if target == "strike":
        tgt = strike
    elif target == "wall":
        tgt = dom_k
    else:  # fixed +-5%
        tgt = spot * (1.05 if up else 0.95)
    lo, hi = sorted((spot, tgt))
    total = sum(abs(v) for v in nodes.values())
    path = sum(abs(v) for k, v in nodes.items() if lo < k <= hi) / total if total else 0.0
    pos = max((k for k, v in nodes.items() if v > 0), key=lambda k: nodes[k], default=None)
    neg = min((k for k, v in nodes.items() if v < 0), key=lambda k: nodes[k], default=None)
    structure = "无序"
    if pos is not None and neg is not None and abs(spot / pos - 1) <= spring:
        if pos < neg and spot >= pos:
            structure = "跳板"
        elif pos > neg and spot <= pos:
            structure = "悬崖"
    return {"structure": structure, "sign": "+" if dom_v > 0 else "-", "side": "上" if dom_k > spot else "下",
            "path": "厚" if path >= thick else "薄", "path_ratio": path, "dom_strike": dom_k, "spot": spot,
            "pos_node": pos, "neg_node": neg}
