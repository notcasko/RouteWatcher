import logging
import math
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

from config import WatcherConfig
from esi import fetch_orders_for_pairs, resolve_station_names, stream_region_orders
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


def _consume_order_book(
    orders: List[Tuple[float, int]], qty: int, is_buy: bool
) -> List[Tuple[float, int]]:
    if qty <= 0 or not orders:
        return list(orders)
    ordered = sorted(orders, key=lambda x: x[0], reverse=(not is_buy))
    rem = qty
    out: List[Tuple[float, int]] = []
    for p, v in ordered:
        if v <= 0:
            continue
        if rem <= 0:
            out.append((p, v))
        elif v <= rem:
            rem -= v
        else:
            out.append((p, v - rem))
            rem = 0
    return out


def _find_safe_execution_quantity(
    ask_orders: List[Tuple[float, int]],
    bid_orders: List[Tuple[float, int]],
    desired_qty: int,
    buy_cost_mult: float,
    sell_rev_mult: float,
    max_budget: float = 0.0,
) -> Tuple[int, float, float, float]:
    """
    Binary-search largest executable & profitable quantity up to desired_qty
    and within max_budget (if max_budget > 0).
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
        if max_budget > 0.0 and (b_vwap * buy_cost_mult * q) > max_budget:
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
    trades_by_dest: Dict[int, Dict[int, List[dict]]] = {}
    budget_isk = max(0.0, float(getattr(cfg, "budget_isk", 0.0)))
    min_item_profit = max(0.0, float(getattr(cfg, "min_item_profit_isk", 1_000_000.0)))
    multi_item = bool(getattr(cfg, "multi_item", False))
    single_hop_cargo = bool(getattr(cfg, "single_hop_cargo", True))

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
            trades_by_dest[from_sys] = {}
            return []

        candidates = []
        by_dest: Dict[int, List[Tuple[float, float, dict]]] = defaultdict(list)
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
                        ask_book, bid_book, max_units, buy_cost_mult, sell_rev_mult, max_budget=budget_isk
                    )
                    if safe_qty <= 0 or profit <= 0:
                        continue
                    if min_item_profit > 0.0 and profit < min_item_profit:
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
                    hop_dict = {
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
                        "_min_vol": min_vol,
                    }
                    candidates.append((score, profit / jumps, hop_dict))
                    by_dest[buy_sys].append((score, profit / max(0.001, safe_qty * t_vol), hop_dict))

        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        out = [c[2] for c in candidates[:40]]
        trades_cache[from_sys] = out

        dest_map: Dict[int, List[dict]] = {}
        for dest_sys, d_list in by_dest.items():
            d_list.sort(key=lambda x: (x[0], x[1]), reverse=True)
            dest_map[dest_sys] = [x[2] for x in d_list[:25]]
        trades_by_dest[from_sys] = dest_map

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

    def _re_evaluate_hop(
        cand: dict,
        avail_vol: float,
        avail_cash: float,
        empty_jumps: int = 0,
        ask_overrides: Optional[Dict[Tuple[int, int, int], List[Tuple[float, int]]]] = None,
        bid_overrides: Optional[Dict[Tuple[int, int, int], List[Tuple[float, int]]]] = None,
    ) -> Optional[dict]:
        t_vol = cand["volume_m3"]
        if t_vol <= 0 or avail_vol < t_vol:
            return None
        max_units = int(math.floor(avail_vol / t_vol))
        if max_units <= 0:
            return None

        src_sys = cand["system_id"]
        tid = cand["type_id"]
        src_loc = cand["location_id"]
        dst_sys = cand["dest_system_id"]
        dst_loc = cand["dest_location_id"]
        min_vol = int(cand.get("_min_vol", 0))

        akey = (src_sys, tid, src_loc)
        bkey = (dst_sys, tid, dst_loc)
        ask_book = ask_overrides[akey] if (ask_overrides is not None and akey in ask_overrides) else idx.sell_by_loc.get(akey)
        bid_book = bid_overrides[bkey] if (bid_overrides is not None and bkey in bid_overrides) else idx.buy_by_loc.get(bkey)
        if not ask_book or not bid_book:
            return None

        safe_qty, buy_vwap, sell_vwap, profit = _find_safe_execution_quantity(
            ask_book, bid_book, max_units, buy_cost_mult, sell_rev_mult, max_budget=avail_cash
        )
        if safe_qty <= 0 or profit <= 0:
            return None
        if min_item_profit > 0.0 and profit < min_item_profit:
            return None
        if min_vol > 0 and safe_qty < min_vol:
            return None

        eff_buy = buy_vwap * buy_cost_mult
        if eff_buy <= 0:
            return None
        margin = (profit / safe_qty) / eff_buy * 100.0
        if margin < cfg.min_margin:
            return None

        out = dict(cand)
        out.pop("_min_vol", None)
        out["units"] = safe_qty
        out["buy_price"] = buy_vwap
        out["sell_price"] = sell_vwap
        out["profit"] = profit
        out["margin_percent"] = margin
        out["cargo_m3"] = round(safe_qty * t_vol, 2)
        out["empty_jumps"] = empty_jumps
        return out

    def _pack_items(
        cand_entries: List[Tuple[dict, int, int, int]],
        avail_vol: float,
        avail_cash: float,
        allow_multi: bool,
        ask_overrides: Optional[Dict[Tuple[int, int, int], List[Tuple[float, int]]]] = None,
        bid_overrides: Optional[Dict[Tuple[int, int, int], List[Tuple[float, int]]]] = None,
    ) -> List[Tuple[dict, int]]:
        """
        Pack 1 or multiple items into (avail_vol, avail_cash).
        cand_entries: list of (cand_dict, sell_leg_idx, jumps_carried, empty_jumps)
        Returns list of (evaluated_hop_dict, sell_leg_idx).
        """
        if avail_vol <= 0 or not cand_entries:
            return []

        initial: List[Tuple[dict, int, int]] = []
        for cand, sell_leg, j_carried, empty_j in cand_entries:
            ev = _re_evaluate_hop(
                cand, avail_vol, avail_cash, empty_jumps=empty_j,
                ask_overrides=ask_overrides, bid_overrides=bid_overrides,
            )
            if ev is not None:
                initial.append((ev, sell_leg, max(1, j_carried)))

        if not initial:
            return []

        if not allow_multi:
            best_ev, best_leg, _ = max(
                initial,
                key=lambda x: (_route_search_score(x[0]["profit"], x[2], cfg.route_mode), x[0]["profit"]),
            )
            return [(best_ev, best_leg)]

        sort_keys = [
            lambda x: (x[0]["profit"] / max(0.001, x[0]["cargo_m3"] * x[2]), x[0]["profit"]),
            lambda x: (x[0]["profit"] / x[2], x[0]["profit"]),
        ]
        if avail_cash > 0.0:
            sort_keys.append(
                lambda x: (
                    x[0]["profit"] / max(1.0, x[0]["buy_price"] * buy_cost_mult * x[0]["units"] * x[2]),
                    x[0]["profit"],
                )
            )

        best_bundle: List[Tuple[dict, int]] = []
        best_profit = -1.0

        for skey in sort_keys:
            ordered = sorted(initial, key=skey, reverse=True)
            rem_vol = avail_vol
            rem_cash = avail_cash
            used_keys: Set[Tuple[int, int, int]] = set()
            bundle: List[Tuple[dict, int]] = []
            bundle_profit = 0.0

            for ev0, sell_leg, _ in ordered:
                if rem_vol < 0.01 or (avail_cash > 0.0 and rem_cash < 1.0):
                    break
                ukey = (ev0["type_id"], ev0["location_id"], ev0["dest_location_id"])
                if ukey in used_keys:
                    continue
                ev = _re_evaluate_hop(
                    ev0, rem_vol, rem_cash if avail_cash > 0.0 else 0.0, empty_jumps=ev0["empty_jumps"],
                    ask_overrides=ask_overrides, bid_overrides=bid_overrides,
                )
                if ev is None:
                    continue
                used_keys.add(ukey)
                bundle.append((ev, sell_leg))
                bundle_profit += ev["profit"]
                rem_vol -= ev["cargo_m3"]
                if avail_cash > 0.0:
                    rem_cash -= ev["buy_price"] * buy_cost_mult * ev["units"]

            if bundle_profit > best_profit:
                best_profit = bundle_profit
                best_bundle = bundle

        return best_bundle

    def _clean_hop(h: dict) -> dict:
        out = dict(h)
        out.pop("_min_vol", None)
        return out

    beam_width = 50
    branch_factor = 10
    completed: List[dict] = []

    def visits_system(hops: List[dict], sid: int) -> bool:
        return any(h["system_id"] == sid or h["dest_system_id"] == sid for h in hops)

    def finalize_legs(
        hops: List[dict],
        path_legs: List[List[int]],
        total_profit: float,
        total_jumps: int,
        peak_cargo: float,
    ) -> Optional[dict]:
        if total_jumps <= 0 or not hops:
            return None
        out_hops = [_clean_hop(h) for h in hops]
        if len(path_legs) > 1 and out_hops:
            out_hops[0]["path_legs"] = path_legs
        total_buy_cost = sum(h["buy_price"] * buy_cost_mult * h["units"] for h in out_hops)
        margin_pct = (total_profit / total_buy_cost * 100.0) if total_buy_cost > 0 else 0.0
        return {
            "hops": out_hops,
            "total_profit": total_profit,
            "total_jumps": total_jumps,
            "profit_per_jump": total_profit / total_jumps,
            "hop_count": len(path_legs) if path_legs else len(out_hops),
            "margin_percent": round(margin_pct, 2),
            "cargo_m3": round(peak_cargo, 2),
        }

    if not single_hop_cargo:
        # Multi-stop mode: items can be carried across hops, unloaded partially, and routes can loop back to start_id.
        path_beam: List[List[int]] = [[start_id]]
        candidate_paths: List[List[int]] = []
        seen_paths: Set[Tuple[int, ...]] = set()

        for depth in range(1, cfg.max_hops + 1):
            next_paths: List[Tuple[float, List[int]]] = []
            for path in path_beam:
                last_sys = path[-1]
                next_dests: List[Tuple[float, int]] = []
                seen_dst: Set[int] = set()

                for hop in select_best_hop_candidates(last_sys, branch_factor * 2):
                    if cfg.allow_empty_hops and hop["empty_jumps"] > 0:
                        src = hop["system_id"]
                        if src not in seen_dst and src != last_sys and src != start_id and src not in path[1:]:
                            seen_dst.add(src)
                            sc = _route_search_score(
                                hop["profit"], max(1, hop["jumps"] + hop["empty_jumps"]), cfg.route_mode
                            )
                            next_dests.append((sc, src))

                    dst = hop["dest_system_id"]
                    if dst in seen_dst or dst == last_sys:
                        continue
                    if dst != start_id and dst in path[1:]:
                        continue
                    if dst == start_id and start_id in path[1:]:
                        continue
                    seen_dst.add(dst)
                    sc = _route_search_score(hop["profit"], max(1, hop["jumps"]), cfg.route_mode)
                    next_dests.append((sc, dst))

                # Explicitly allow looping back to start_id if reachable and profitable from any visited stop
                if last_sys != start_id and start_id not in path[1:] and start_id not in seen_dst:
                    j_back = sde.jumps_between(last_sys, start_id, min_security=cfg.min_route_security)
                    if 0 < j_back <= MAX_TRADE_JUMPS:
                        has_trade_home = any(
                            bool(trades_by_dest.get(s, {}).get(start_id))
                            for s in path
                        )
                        if has_trade_home:
                            next_dests.append((1.0, start_id))

                next_dests.sort(reverse=True)
                for sc, dst in next_dests[:branch_factor]:
                    np = path + [dst]
                    pt = tuple(np)
                    if pt not in seen_paths:
                        seen_paths.add(pt)
                        next_paths.append((sc, np))
                        if depth >= cfg.min_hops:
                            candidate_paths.append(np)

            next_paths.sort(key=lambda x: x[0], reverse=True)
            path_beam = [x[1] for x in next_paths[:beam_width]]
            if not path_beam:
                break

        for path in candidate_paths:
            num_legs = len(path) - 1
            leg_jumps = []
            valid_path = True
            for i in range(num_legs):
                j = sde.jumps_between(path[i], path[i + 1], min_security=cfg.min_route_security)
                if j <= 0 or j > MAX_TRADE_JUMPS:
                    valid_path = False
                    break
                leg_jumps.append(j)
            if not valid_path:
                continue

            cash = budget_isk
            used_vol = 0.0
            peak_cargo = 0.0
            carried: List[Tuple[dict, int]] = []
            all_items: List[dict] = []
            leg_has_cargo = [False] * num_legs
            used_asks: Dict[Tuple[int, int, int], List[Tuple[float, int]]] = {}
            used_bids: Dict[Tuple[int, int, int], List[Tuple[float, int]]] = {}

            for i in range(num_legs + 1):
                # 1. Unload items destined for stop i
                still_carried: List[Tuple[dict, int]] = []
                for item, sell_idx in carried:
                    if sell_idx == i:
                        used_vol = max(0.0, used_vol - item["cargo_m3"])
                        if budget_isk > 0.0:
                            cash += item["sell_price"] * sell_rev_mult * item["units"]
                    else:
                        still_carried.append((item, sell_idx))
                carried = still_carried

                if i == num_legs:
                    break

                # 2. Buy items at stop i for any future stop j > i
                avail_vol = max(0.0, cfg.cargo_capacity - used_vol)
                if avail_vol > 0.01:
                    find_trades_from_system(path[i], 40)
                    dest_map = trades_by_dest.get(path[i], {})
                    cand_entries: List[Tuple[dict, int, int, int]] = []
                    cum_jumps = 0
                    for j in range(i + 1, num_legs + 1):
                        cum_jumps += leg_jumps[j - 1]
                        if path[j] == path[i]:
                            continue
                        for c in dest_map.get(path[j], []):
                            cand_entries.append((c, j, cum_jumps, 0))

                    packed = _pack_items(
                        cand_entries,
                        avail_vol,
                        cash if budget_isk > 0.0 else 0.0,
                        allow_multi=multi_item,
                        ask_overrides=used_asks,
                        bid_overrides=used_bids,
                    )
                    for idx_p, (item, sell_idx) in enumerate(packed):
                        item["leg"] = i + 1
                        item["sell_leg"] = sell_idx
                        item["jumps"] = sum(leg_jumps[i:sell_idx])
                        if idx_p == 0 and i > 0 and not leg_has_cargo[i - 1]:
                            item["empty_jumps"] = leg_jumps[i - 1]
                        used_vol += item["cargo_m3"]
                        if budget_isk > 0.0:
                            cash -= item["buy_price"] * buy_cost_mult * item["units"]
                        akey = (item["system_id"], item["type_id"], item["location_id"])
                        bkey = (item["dest_system_id"], item["type_id"], item["dest_location_id"])
                        cur_ask = used_asks.get(akey, idx.sell_by_loc.get(akey, []))
                        cur_bid = used_bids.get(bkey, idx.buy_by_loc.get(bkey, []))
                        used_asks[akey] = _consume_order_book(cur_ask, item["units"], is_buy=True)
                        used_bids[bkey] = _consume_order_book(cur_bid, item["units"], is_buy=False)
                        carried.append((item, sell_idx))
                        all_items.append(item)
                        for k in range(i, sell_idx):
                            leg_has_cargo[k] = True

                peak_cargo = max(peak_cargo, used_vol)

            if not all_items:
                continue
            if not cfg.allow_empty_hops and not all(leg_has_cargo):
                continue

            total_profit = sum(it["profit"] for it in all_items)
            total_jumps = sum(leg_jumps)
            path_legs = [[path[i], path[i + 1]] for i in range(num_legs)]
            res = finalize_legs(all_items, path_legs, total_profit, total_jumps, peak_cargo)
            if res:
                completed.append(res)

    elif multi_item:
        # Multi-item, 1-hop cargo only
        initial_raw = select_best_hop_candidates(start_id, branch_factor * 3)
        if not initial_raw:
            return []

        seen_init_legs: Set[Tuple[int, int, int]] = set()
        beam = []
        for h in initial_raw:
            lkey = (h["system_id"], h["dest_system_id"], h["empty_jumps"])
            if lkey in seen_init_legs:
                continue
            seen_init_legs.add(lkey)
            cands = [
                (c, 1, h["jumps"] + h["empty_jumps"], h["empty_jumps"])
                for c in trades_by_dest.get(h["system_id"], {}).get(h["dest_system_id"], [])
            ]
            packed = _pack_items(cands, cfg.cargo_capacity, budget_isk, allow_multi=True)
            if not packed:
                continue
            leg_items = []
            for it, _ in packed:
                it["leg"] = 1
                it["sell_leg"] = 1
                leg_items.append(it)
            leg_profit = sum(it["profit"] for it in leg_items)
            leg_jumps = h["jumps"] + h["empty_jumps"]
            leg_cargo = sum(it["cargo_m3"] for it in leg_items)
            next_cash = (budget_isk + leg_profit) if budget_isk > 0.0 else 0.0
            beam.append(
                {
                    "hops": leg_items,
                    "path_legs": [[h["system_id"], h["dest_system_id"]]],
                    "total_profit": leg_profit,
                    "total_jumps": leg_jumps,
                    "last_system": h["dest_system_id"],
                    "peak_cargo": leg_cargo,
                    "cash": next_cash,
                }
            )

        for depth in range(1, cfg.max_hops):
            if not beam:
                break
            if depth >= cfg.min_hops:
                for pr in beam:
                    res = finalize_legs(
                        pr["hops"], pr["path_legs"], pr["total_profit"], pr["total_jumps"], pr["peak_cargo"]
                    )
                    if res:
                        completed.append(res)

            next_beam = []
            for pr in beam:
                seen_next_legs: Set[Tuple[int, int, int]] = set()
                for h in select_best_hop_candidates(pr["last_system"], branch_factor * 2):
                    lkey = (h["system_id"], h["dest_system_id"], h["empty_jumps"])
                    if lkey in seen_next_legs:
                        continue
                    seen_next_legs.add(lkey)
                    if h["system_id"] != pr["last_system"] and visits_system(pr["hops"], h["system_id"]):
                        continue
                    if visits_system(pr["hops"], h["dest_system_id"]):
                        continue
                    cands = [
                        (c, depth + 1, h["jumps"] + h["empty_jumps"], h["empty_jumps"])
                        for c in trades_by_dest.get(h["system_id"], {}).get(h["dest_system_id"], [])
                    ]
                    packed = _pack_items(cands, cfg.cargo_capacity, pr["cash"], allow_multi=True)
                    if not packed:
                        continue
                    leg_items = []
                    for it, _ in packed:
                        it["leg"] = depth + 1
                        it["sell_leg"] = depth + 1
                        leg_items.append(it)
                    leg_profit = sum(it["profit"] for it in leg_items)
                    leg_jumps = h["jumps"] + h["empty_jumps"]
                    leg_cargo = sum(it["cargo_m3"] for it in leg_items)
                    next_cash = (pr["cash"] + leg_profit) if budget_isk > 0.0 else 0.0
                    next_beam.append(
                        {
                            "hops": pr["hops"] + leg_items,
                            "path_legs": pr["path_legs"] + [[h["system_id"], h["dest_system_id"]]],
                            "total_profit": pr["total_profit"] + leg_profit,
                            "total_jumps": pr["total_jumps"] + leg_jumps,
                            "last_system": h["dest_system_id"],
                            "peak_cargo": max(pr["peak_cargo"], leg_cargo),
                            "cash": next_cash,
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
            if len(pr["path_legs"]) >= cfg.min_hops:
                res = finalize_legs(
                    pr["hops"], pr["path_legs"], pr["total_profit"], pr["total_jumps"], pr["peak_cargo"]
                )
                if res:
                    completed.append(res)

    else:
        # Legacy single-item, 1-hop mode (with budget_isk support)
        initial_hops = select_best_hop_candidates(start_id, branch_factor * 3)
        if not initial_hops:
            return []

        beam = [
            {
                "hops": [_clean_hop(h)],
                "total_profit": h["profit"],
                "total_jumps": h["jumps"] + h["empty_jumps"],
                "last_system": h["dest_system_id"],
                "cash": (budget_isk + h["profit"]) if budget_isk > 0.0 else 0.0,
            }
            for h in initial_hops
        ]

        def finalize_single(pr: dict) -> Optional[dict]:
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
                    res = finalize_single(pr)
                    if res:
                        completed.append(res)

            next_beam = []
            for pr in beam:
                for hop in select_best_hop_candidates(pr["last_system"], branch_factor):
                    if hop["system_id"] != pr["last_system"] and visits_system(pr["hops"], hop["system_id"]):
                        continue
                    if visits_system(pr["hops"], hop["dest_system_id"]):
                        continue
                    if budget_isk > 0.0:
                        ev = _re_evaluate_hop(
                            hop, cfg.cargo_capacity, pr["cash"], empty_jumps=hop["empty_jumps"]
                        )
                        if ev is None:
                            continue
                    else:
                        ev = _clean_hop(hop)
                    next_beam.append(
                        {
                            "hops": pr["hops"] + [ev],
                            "total_profit": pr["total_profit"] + ev["profit"],
                            "total_jumps": pr["total_jumps"] + ev["jumps"] + ev["empty_jumps"],
                            "last_system": ev["dest_system_id"],
                            "cash": (pr["cash"] + ev["profit"]) if budget_isk > 0.0 else 0.0,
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
                res = finalize_single(pr)
                if res:
                    completed.append(res)

    completed.sort(key=lambda r: r["total_profit"], reverse=True)
    seen_keys: Set[str] = set()
    unique: List[dict] = []
    for r in completed:
        key = "|".join(f"{h['system_id']}>{h['dest_system_id']}:{h['type_id']}:{h['units']}" for h in r["hops"])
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


def refresh_single_route(
    route: Dict[str, Any],
    cfg: WatcherConfig,
    sys_regions: Dict[int, int],
    type_volumes: Dict[int, float],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Fetches live ESI orders only for the (region_id, type_id) pairs in `route`
    and re-evaluates every item's executable quantity, VWAP prices, and profit.
    """
    hops = route.get("hops", [])
    pairs: Set[Tuple[int, int]] = set()
    for h in hops:
        tid = int(h["type_id"])
        src_rid = sys_regions.get(int(h["system_id"]), 0)
        dst_rid = sys_regions.get(int(h["dest_system_id"]), 0)
        if src_rid:
            pairs.add((src_rid, tid))
        if dst_rid:
            pairs.add((dst_rid, tid))

    sell_by_loc, buy_by_loc, expires_hdr = fetch_orders_for_pairs(
        pairs, include_structures=cfg.include_structures
    )

    buy_cost_mult = 1.0 + max(0.0, min(100.0, cfg.broker_fee_percent)) / 100.0
    sell_rev_mult = max(
        0.0,
        1.0
        - (max(0.0, min(100.0, cfg.broker_fee_percent)) + max(0.0, min(100.0, cfg.sales_tax_percent)))
        / 100.0,
    )

    used_asks: Dict[Tuple[int, int, int], List[Tuple[float, int]]] = {}
    used_bids: Dict[Tuple[int, int, int], List[Tuple[float, int]]] = {}
    new_hops: List[Dict[str, Any]] = []
    ok_cnt = 0
    reduced_cnt = 0
    expired_cnt = 0

    for h in hops:
        nh = dict(h)
        src_sys = int(h["system_id"])
        dst_sys = int(h["dest_system_id"])
        tid = int(h["type_id"])
        src_loc = int(h["location_id"])
        dst_loc = int(h["dest_location_id"])
        orig_units = int(h.get("_orig_units") or h["units"])
        nh["_orig_units"] = orig_units
        t_vol = float(h.get("volume_m3") or type_volumes.get(tid, 0.0))

        akey = (src_sys, tid, src_loc)
        bkey = (dst_sys, tid, dst_loc)
        ask_book = used_asks.get(akey, sell_by_loc.get(akey, []))
        bid_book = used_bids.get(bkey, buy_by_loc.get(bkey, []))

        safe_qty, buy_vwap, sell_vwap, profit = _find_safe_execution_quantity(
            ask_book, bid_book, orig_units, buy_cost_mult, sell_rev_mult
        )

        if safe_qty <= 0 or profit <= 0:
            nh["units"] = 0
            nh["profit"] = 0.0
            nh["cargo_m3"] = 0.0
            nh["margin_percent"] = 0.0
            nh["_expired"] = True
            nh["_reduced"] = False
            expired_cnt += 1
        else:
            eff_buy = buy_vwap * buy_cost_mult
            margin = ((profit / safe_qty) / eff_buy * 100.0) if eff_buy > 0 else 0.0
            nh["units"] = safe_qty
            nh["buy_price"] = buy_vwap
            nh["sell_price"] = sell_vwap
            nh["profit"] = profit
            nh["margin_percent"] = margin
            nh["cargo_m3"] = round(safe_qty * t_vol, 2) if t_vol > 0 else float(h.get("cargo_m3", 0.0))
            nh["_expired"] = False
            nh["_reduced"] = safe_qty < orig_units
            if nh["_reduced"]:
                reduced_cnt += 1
            else:
                ok_cnt += 1
            used_asks[akey] = _consume_order_book(ask_book, safe_qty, is_buy=True)
            used_bids[bkey] = _consume_order_book(bid_book, safe_qty, is_buy=False)

        new_hops.append(nh)

    nr = dict(route)
    nr["hops"] = new_hops
    total_profit = sum(float(h["profit"]) for h in new_hops)
    tj = max(1, int(route.get("total_jumps", 1)))
    total_buy = sum(float(h["buy_price"]) * buy_cost_mult * int(h["units"]) for h in new_hops)
    margin_pct = (total_profit / total_buy * 100.0) if total_buy > 0 else 0.0

    if any("leg" in h for h in new_hops):
        max_leg = max(int(h.get("sell_leg") or h.get("leg") or 1) for h in new_hops)
        peak_cargo = 0.0
        for leg_idx in range(1, max_leg + 1):
            onboard = sum(
                float(h.get("cargo_m3", 0.0))
                for h in new_hops
                if int(h.get("leg") or 1) <= leg_idx <= int(h.get("sell_leg") or h.get("leg") or 1)
            )
            peak_cargo = max(peak_cargo, onboard)
    else:
        peak_cargo = max((float(h.get("cargo_m3", 0.0)) for h in new_hops), default=0.0)

    nr["total_profit"] = total_profit
    nr["profit_per_jump"] = total_profit / tj
    nr["margin_percent"] = round(margin_pct, 2)
    nr["cargo_m3"] = round(peak_cargo, 2)

    stats = {
        "checked": len(new_hops),
        "ok": ok_cnt,
        "reduced": reduced_cnt,
        "expired": expired_cnt,
        "expires": expires_hdr,
    }
    return nr, stats
