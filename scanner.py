import logging
import math
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

from config import WatcherConfig
from esi import resolve_station_names, stream_region_orders
from sde import SDEData

MAX_TRADE_JUMPS = 50
MAX_ROUTE_SEARCH_REGIONS = 12
MAX_EMPTY_HOP_JUMPS = MAX_TRADE_JUMPS
MAX_EMPTY_HOP_SOURCES = 12
MAX_UNLIMITED_RESULTS = 200


def _route_search_score(profit: float, jumps: int, mode: str) -> float:
    if profit <= 0:
        return profit
    jf = float(max(1, jumps))
    if mode == "fastest":
        return profit / (jf ** 1.35)
    if mode == "safest":
        return profit / (jf ** 1.15)
    return profit


def _compute_execution_plan(
    orders: List[Tuple[float, int]], quantity: int, is_buy: bool
) -> Tuple[bool, float, float, int]:
    """
    Walks aggregated price levels to fill `quantity`.
    orders: list of (price, volume_remain)
    Returns: (can_fill, best_price, expected_vwap_price, total_depth)
    """
    if quantity <= 0 or not orders:
        return False, 0.0, 0.0, 0

    levels: Dict[float, int] = {}
    total_depth = 0
    for p, vol in orders:
        if vol <= 0:
            continue
        levels[p] = levels.get(p, 0) + vol
        total_depth += vol

    if total_depth == 0:
        return False, 0.0, 0.0, 0

    sorted_prices = sorted(levels.keys(), reverse=(not is_buy))
    best_price = sorted_prices[0]

    remaining = quantity
    cost_sum = 0.0
    filled = 0
    for p in sorted_prices:
        if remaining <= 0:
            break
        v = levels[p]
        take = v if v <= remaining else remaining
        remaining -= take
        cost_sum += p * take
        filled += take

    if filled <= 0:
        return False, best_price, 0.0, total_depth

    can_fill = filled >= quantity
    expected_price = cost_sum / filled
    return can_fill, best_price, expected_price, total_depth


def _find_safe_execution_quantity(
    ask_orders: List[Tuple[float, int]],
    bid_orders: List[Tuple[float, int]],
    desired_qty: int,
    buy_cost_mult: float,
    sell_rev_mult: float,
) -> Tuple[int, float, float, float]:
    """
    Binary-search largest executable & profitable quantity up to desired_qty.
    Returns: (safe_qty, buy_vwap, sell_vwap, expected_profit)
    """
    if desired_qty <= 0 or not ask_orders or not bid_orders:
        return 0, 0.0, 0.0, 0.0

    def evaluate(q: int) -> Tuple[bool, float, float, float, int]:
        if q <= 0:
            return False, 0.0, 0.0, 0.0, 0
        b_ok, _, b_vwap, b_depth = _compute_execution_plan(ask_orders, q, True)
        s_ok, _, s_vwap, s_depth = _compute_execution_plan(bid_orders, q, False)
        if not b_ok or not s_ok or b_vwap <= 0 or s_vwap <= 0:
            return False, b_vwap, s_vwap, 0.0, min(b_depth, s_depth)
        profit = (s_vwap * sell_rev_mult - b_vwap * buy_cost_mult) * q
        return profit > 0, b_vwap, s_vwap, profit, min(b_depth, s_depth)

    ok, b_vwap, s_vwap, profit, max_depth = evaluate(desired_qty)
    if ok:
        return desired_qty, b_vwap, s_vwap, profit

    max_fill = min(desired_qty, max_depth)
    if max_fill <= 0:
        return 0, 0.0, 0.0, 0.0

    ok1, b1, s1, p1, _ = evaluate(1)
    if not ok1:
        return 0, 0.0, 0.0, 0.0

    low = 1
    best_b, best_s, best_p = b1, s1, p1
    high = max_fill

    while low + 1 < high:
        mid = low + (high - low) // 2
        okm, bm, sm, pm, _ = evaluate(mid)
        if okm:
            low = mid
            best_b, best_s, best_p = bm, sm, pm
        else:
            high = mid

    okh, bh, sh, ph, _ = evaluate(high)
    if okh:
        return high, bh, sh, ph
    return low, best_b, best_s, best_p


def _select_closest_regions(
    sde: SDEData, reachable_systems: Dict[int, int], max_regions: int
) -> Set[int]:
    min_dist: Dict[int, int] = {}
    for sys_id, dist in reachable_systems.items():
        rid = sde.system_region(sys_id)
        if not rid:
            continue
        if rid not in min_dist or dist < min_dist[rid]:
            min_dist[rid] = dist

    ordered = sorted(min_dist.items(), key=lambda kv: (kv[1], kv[0]))
    if max_regions > 0:
        ordered = ordered[:max_regions]
    return {rid for rid, _ in ordered}


class _OrderIndex:
    def __init__(self) -> None:
        # cheapest_sell[system_id][type_id] = (price, location_id)
        self.cheapest_sell: Dict[int, Dict[int, Tuple[float, int]]] = defaultdict(dict)
        # highest_buy[system_id][type_id] = list of (price, min_volume, location_id)
        self.highest_buy: Dict[int, Dict[int, List[Tuple[float, int, int]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        # (system_id, type_id, location_id) -> list[(price, volume_remain)]
        self.sell_by_loc: Dict[Tuple[int, int, int], List[Tuple[float, int]]] = defaultdict(list)
        self.buy_by_loc: Dict[Tuple[int, int, int], List[Tuple[float, int]]] = defaultdict(list)

    def add_sell_page(self, orders: List[dict]) -> None:
        for o in orders:
            sys_id = o["system_id"]
            tid = o["type_id"]
            loc_id = o["location_id"]
            price = float(o["price"])
            vol = int(o["volume_remain"])
            self.sell_by_loc[(sys_id, tid, loc_id)].append((price, vol))
            cur = self.cheapest_sell[sys_id].get(tid)
            if cur is None or price < cur[0]:
                self.cheapest_sell[sys_id][tid] = (price, loc_id)

    def add_buy_page(self, orders: List[dict]) -> None:
        for o in orders:
            sys_id = o["system_id"]
            tid = o["type_id"]
            loc_id = o["location_id"]
            price = float(o["price"])
            vol = int(o["volume_remain"])
            min_vol = int(o.get("min_volume") or 0)
            self.buy_by_loc[(sys_id, tid, loc_id)].append((price, vol))
            self.highest_buy[sys_id][tid].append((price, min_vol, loc_id))

    def finalize_buy_levels(self) -> None:
        # Keep top 8 buy levels per (system_id, type_id) like route.go
        for by_type in self.highest_buy.values():
            for tid, entries in by_type.items():
                if len(entries) > 1:
                    entries.sort(key=lambda x: (x[0], -x[1]), reverse=True)
                if len(entries) > 8:
                    by_type[tid] = entries[:8]


def run_route_scan(
    sde: SDEData, cfg: WatcherConfig, log: logging.Logger
) -> List[Dict[str, Any]]:
    start_name = (cfg.system_name or "Jita").strip()
    start_id = sde.system_by_name.get(start_name.lower())
    if start_id is None:
        raise ValueError(f"System not found in SDE: {start_name}")

    search_radius = max(MAX_TRADE_JUMPS, cfg.max_hops * MAX_TRADE_JUMPS)
    reachable = sde.systems_within_radius(
        start_id, search_radius, min_security=cfg.min_route_security
    )
    if not reachable:
        raise ValueError(f"No reachable systems from {start_name}")

    regions = _select_closest_regions(sde, reachable, MAX_ROUTE_SEARCH_REGIONS)
    if not regions:
        raise ValueError(f"No reachable regions from {start_name}")

    search_systems = {
        sid for sid in reachable if sde.system_region(sid) in regions
    }

    log.info(
        f"Streaming ESI orders for {len(regions)} regions ({len(search_systems)} systems in envelope)..."
    )
    idx = _OrderIndex()
    sell_cnt, buy_cnt = stream_region_orders(
        regions,
        search_systems,
        include_structures=cfg.include_structures,
        on_sell_page=idx.add_sell_page,
        on_buy_page=idx.add_buy_page,
        log=log,
    )
    idx.finalize_buy_levels()
    log.info(f"Indexed {sell_cnt} sell, {buy_cnt} buy orders.")

    # Optional station filter on starting system
    station_filter = (cfg.station_filter or "").strip().lower()
    if station_filter and start_id in idx.cheapest_sell:
        start_locs = {loc for (_, _, loc) in idx.sell_by_loc if _ == start_id}
        if start_locs:
            resolve_station_names(start_locs, sde, log)
        allowed_locs = {
            loc for loc in start_locs if station_filter in sde.station_name(loc).lower()
        }
        if allowed_locs:
            new_cheapest: Dict[int, Tuple[float, int]] = {}
            for (sys_id, tid, loc_id), orders in idx.sell_by_loc.items():
                if sys_id == start_id and loc_id in allowed_locs:
                    best_p = min(p for p, _ in orders)
                    cur = new_cheapest.get(tid)
                    if cur is None or best_p < cur[0]:
                        new_cheapest[tid] = (best_p, loc_id)
            idx.cheapest_sell[start_id] = new_cheapest
            log.info(
                f"Station filter '{cfg.station_filter}' matched {len(allowed_locs)} location(s) in {start_name}."
            )
        else:
            log.warning(
                f"Station filter '{cfg.station_filter}' matched 0 stations in {start_name}; scanning all stations."
            )

    buy_cost_mult = 1.0 + max(0.0, min(100.0, cfg.broker_fee_percent)) / 100.0
    sell_rev_mult = max(
        0.0,
        1.0
        - (max(0.0, min(100.0, cfg.broker_fee_percent)) + max(0.0, min(100.0, cfg.sales_tax_percent)))
        / 100.0,
    )

    source_candidates_cache: Dict[int, List[Tuple[int, int]]] = {}
    trades_cache: Dict[int, List[dict]] = {}

    def nearest_sources(from_sys: int) -> List[Tuple[int, int]]:
        if not cfg.allow_empty_hops:
            return [(from_sys, 0)]
        cached = source_candidates_cache.get(from_sys)
        if cached is not None:
            return cached

        sources = [(from_sys, 0)]
        near = sde.systems_within_radius(
            from_sys, MAX_EMPTY_HOP_JUMPS, min_security=cfg.min_route_security
        )
        extra = []
        for sid, jumps in near.items():
            if sid == from_sys or jumps <= 0:
                continue
            if sid in idx.cheapest_sell:
                extra.append((jumps, sid))
        extra.sort()
        for jumps, sid in extra[:MAX_EMPTY_HOP_SOURCES]:
            sources.append((sid, jumps))
        source_candidates_cache[from_sys] = sources
        return sources

    def find_trades_from_system(from_sys: int, top_n: int) -> List[dict]:
        cached = trades_cache.get(from_sys)
        if cached is not None:
            return cached[:top_n]

        sells_here = idx.cheapest_sell.get(from_sys)
        if not sells_here:
            trades_cache[from_sys] = []
            return []

        candidates = []
        cargo = cfg.cargo_capacity
        min_margin = cfg.min_margin
        min_sec = cfg.min_route_security
        mode = cfg.route_mode

        for tid, (_, best_sell_loc) in sells_here.items():
            t_info = sde.types.get(tid)
            if not t_info:
                continue
            t_name, t_vol = t_info
            if t_vol <= 0:
                continue

            max_units = int(math.floor(cargo / t_vol))
            if max_units <= 0:
                continue

            ask_book = idx.sell_by_loc.get((from_sys, tid, best_sell_loc))
            if not ask_book:
                continue

            for buy_sys, buys_by_type in idx.highest_buy.items():
                if buy_sys == from_sys:
                    continue
                buy_entries = buys_by_type.get(tid)
                if not buy_entries:
                    continue

                seen_locs: Set[int] = set()
                for _, min_vol, dest_loc in buy_entries:
                    if dest_loc in seen_locs:
                        continue
                    seen_locs.add(dest_loc)

                    bid_book = idx.buy_by_loc.get((buy_sys, tid, dest_loc))
                    if not bid_book:
                        continue

                    safe_qty, buy_vwap, sell_vwap, profit = _find_safe_execution_quantity(
                        ask_book, bid_book, max_units, buy_cost_mult, sell_rev_mult
                    )
                    if safe_qty <= 0 or profit <= 0:
                        continue
                    if min_vol > 0 and safe_qty < min_vol:
                        continue

                    eff_buy = buy_vwap * buy_cost_mult
                    if eff_buy <= 0:
                        continue
                    margin = (profit / safe_qty) / eff_buy * 100.0
                    if margin < min_margin:
                        continue

                    jumps = sde.jumps_between(from_sys, buy_sys, min_security=min_sec)
                    if jumps <= 0 or jumps > MAX_TRADE_JUMPS:
                        continue

                    score = _route_search_score(profit, jumps, mode)
                    candidates.append(
                        (
                            score,
                            profit / jumps,
                            {
                                "system_id": from_sys,
                                "system_name": sde.system_name(from_sys),
                                "location_id": best_sell_loc,
                                "dest_system_id": buy_sys,
                                "dest_system_name": sde.system_name(buy_sys),
                                "dest_location_id": dest_loc,
                                "type_id": tid,
                                "type_name": t_name,
                                "buy_price": buy_vwap,
                                "sell_price": sell_vwap,
                                "units": safe_qty,
                                "profit": profit,
                                "margin_percent": margin,
                                "jumps": jumps,
                                "empty_jumps": 0,
                                "volume_m3": t_vol,
                                "cargo_m3": round(safe_qty * t_vol, 2),
                            },
                        )
                    )

        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        out = [c[2] for c in candidates[:40]]
        trades_cache[from_sys] = out
        return out[:top_n]

    def select_best_hop_candidates(from_sys: int, top_n: int) -> List[dict]:
        raw = []
        for src_sys, empty_j in nearest_sources(from_sys):
            per_src_n = top_n if empty_j == 0 else max(2, top_n // 2)
            for t in find_trades_from_system(src_sys, per_src_n):
                hop = dict(t)
                hop["empty_jumps"] = empty_j
                total_j = max(1, hop["jumps"] + empty_j)
                score = _route_search_score(hop["profit"], total_j, cfg.route_mode)
                raw.append((score, hop["profit"], hop))

        raw.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [x[2] for x in raw[:top_n]]

    beam_width = 50
    branch_factor = 10

    initial_hops = select_best_hop_candidates(start_id, branch_factor * 3)
    if not initial_hops:
        return []

    beam = [
        {
            "hops": [h],
            "total_profit": h["profit"],
            "total_jumps": h["jumps"] + h["empty_jumps"],
            "last_system": h["dest_system_id"],
        }
        for h in initial_hops
    ]

    completed: List[dict] = []

    def visits_system(hops: List[dict], sid: int) -> bool:
        return any(h["system_id"] == sid or h["dest_system_id"] == sid for h in hops)

    def finalize(pr: dict) -> Optional[dict]:
        tj = pr["total_jumps"]
        if tj <= 0:
            return None
        hops = pr["hops"]
        total_buy_cost = sum(h["buy_price"] * buy_cost_mult * h["units"] for h in hops)
        margin_pct = (pr["total_profit"] / total_buy_cost * 100.0) if total_buy_cost > 0 else 0.0
        max_cargo = max((h["cargo_m3"] for h in hops), default=0.0)
        return {
            "hops": [dict(h) for h in hops],
            "total_profit": pr["total_profit"],
            "total_jumps": tj,
            "profit_per_jump": pr["total_profit"] / tj,
            "hop_count": len(hops),
            "margin_percent": round(margin_pct, 2),
            "cargo_m3": round(max_cargo, 2),
        }

    for depth in range(1, cfg.max_hops):
        if not beam:
            break
        if depth >= cfg.min_hops:
            for pr in beam:
                res = finalize(pr)
                if res:
                    completed.append(res)

        next_beam = []
        for pr in beam:
            for hop in select_best_hop_candidates(pr["last_system"], branch_factor):
                if hop["system_id"] != pr["last_system"] and visits_system(pr["hops"], hop["system_id"]):
                    continue
                if visits_system(pr["hops"], hop["dest_system_id"]):
                    continue
                next_beam.append(
                    {
                        "hops": pr["hops"] + [hop],
                        "total_profit": pr["total_profit"] + hop["profit"],
                        "total_jumps": pr["total_jumps"] + hop["jumps"] + hop["empty_jumps"],
                        "last_system": hop["dest_system_id"],
                    }
                )

        next_beam.sort(
            key=lambda x: (
                _route_search_score(x["total_profit"], x["total_jumps"], cfg.route_mode),
                x["total_profit"],
            ),
            reverse=True,
        )
        beam = next_beam[:beam_width]

    for pr in beam:
        if len(pr["hops"]) >= cfg.min_hops:
            res = finalize(pr)
            if res:
                completed.append(res)

    completed.sort(key=lambda r: r["total_profit"], reverse=True)
    seen_keys: Set[str] = set()
    unique: List[dict] = []
    for r in completed:
        key = "|".join(f"{h['system_id']}>{h['dest_system_id']}:{h['type_id']}" for h in r["hops"])
        if key not in seen_keys:
            seen_keys.add(key)
            unique.append(r)

    unique = unique[:MAX_UNLIMITED_RESULTS]

    if cfg.route_mode == "fastest":
        unique.sort(key=lambda r: (r["total_jumps"], -r["profit_per_jump"], -r["total_profit"]))
    else:
        unique.sort(key=lambda r: (r["profit_per_jump"], r["total_profit"]), reverse=True)

    loc_ids: Set[int] = set()
    for r in unique:
        for h in r["hops"]:
            loc_ids.add(h["location_id"])
            loc_ids.add(h["dest_location_id"])
    if loc_ids:
        resolve_station_names(loc_ids, sde, log)
        for r in unique:
            for h in r["hops"]:
                h["station_name"] = sde.station_name(h["location_id"])
                h["dest_station_name"] = sde.station_name(h["dest_location_id"])

    return unique
