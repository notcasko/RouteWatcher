from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import socket
import threading
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

import requests

from config import USER_AGENT
from sde import SDEData, save_station_names

ESI_BASE = "https://esi.evetech.net/latest"


def check_internet(timeout: float = 5.0) -> bool:
    """Quick connectivity check to ESI (or TCP fallback)."""
    try:
        r = requests.get(
            f"{ESI_BASE}/status/?datasource=tranquility",
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
        )
        if r.status_code < 500:
            return True
    except Exception:
        pass
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=timeout):
            return True
    except Exception:
        return False


def wait_for_internet(stop_event: threading.Event, log: logging.Logger) -> bool:
    """Block until internet is available or stop_event is set."""
    if check_internet():
        return True
    log.warning("No internet connection detected. Waiting for connectivity...")
    while not stop_event.is_set():
        stop_event.wait(15.0)
        if stop_event.is_set():
            return False
        if check_internet():
            log.info("Internet connection restored.")
            return True
    return False


def _fetch_page_sync(
    sess: requests.Session, url: str, retries: int = 3
) -> Tuple[List[dict], int]:
    for attempt in range(retries):
        try:
            resp = sess.get(url, timeout=(10, 25))
            if resp.status_code == 404:
                return [], 1
            if resp.status_code in (420, 429, 500, 502, 503, 504):
                time.sleep(1.2 * (attempt + 1))
                continue
            resp.raise_for_status()
            x_pages = int(resp.headers.get("X-Pages", "1"))
            return resp.json(), x_pages
        except Exception:
            if attempt + 1 >= retries:
                return [], 1
            time.sleep(0.8 * (attempt + 1))
    return [], 1


def stream_region_orders(
    region_ids: Set[int],
    search_systems: Set[int],
    include_structures: bool,
    on_sell_page: Callable[[List[dict]], None],
    on_buy_page: Callable[[List[dict]], None],
    log: logging.Logger,
) -> Tuple[int, int]:
    """
    Streams ESI market orders region-by-region (8 concurrent page fetches per region)
    and invokes callbacks immediately per page so raw JSON is never accumulated in RAM.
    """
    sell_count = 0
    buy_count = 0

    sess = requests.Session()
    sess.headers.update({"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"})
    adapter = requests.adapters.HTTPAdapter(pool_connections=12, pool_maxsize=12)
    sess.mount("https://", adapter)

    def _filter_page(page: List[dict]) -> List[dict]:
        out = []
        for o in page:
            if o.get("system_id", 0) not in search_systems:
                continue
            if not include_structures and o.get("location_id", 0) >= 1_000_000_000_000:
                continue
            if o.get("volume_remain", 0) <= 0:
                continue
            out.append(o)
        return out

    with ThreadPoolExecutor(max_workers=8) as pool:
        for rid in sorted(region_ids):
            for order_type, cb in (("sell", on_sell_page), ("buy", on_buy_page)):
                base_url = f"{ESI_BASE}/markets/{rid}/orders/?datasource=tranquility&order_type={order_type}"
                page1, total_pages = _fetch_page_sync(sess, f"{base_url}&page=1")
                filtered1 = _filter_page(page1)
                if filtered1:
                    cb(filtered1)
                    if order_type == "sell":
                        sell_count += len(filtered1)
                    else:
                        buy_count += len(filtered1)
                del page1, filtered1

                if total_pages > 1:
                    futures = [
                        pool.submit(_fetch_page_sync, sess, f"{base_url}&page={p}")
                        for p in range(2, total_pages + 1)
                    ]
                    for fut in as_completed(futures):
                        data, _ = fut.result()
                        if data:
                            filtered = _filter_page(data)
                            if filtered:
                                cb(filtered)
                                if order_type == "sell":
                                    sell_count += len(filtered)
                                else:
                                    buy_count += len(filtered)
                        del data

    sess.close()
    return sell_count, buy_count


def resolve_station_names(station_ids: Set[int], sde: SDEData, log: logging.Logger) -> None:
    missing = [
        sid for sid in station_ids
        if sid < 1_000_000_000_000 and (sid not in sde.stations or not sde.stations[sid][0])
    ]
    if not missing:
        return

    resolved = {}
    with requests.Session() as sess:
        sess.headers.update({"User-Agent": USER_AGENT})
        for sid in missing:
            try:
                r = sess.get(f"{ESI_BASE}/universe/stations/{sid}/?datasource=tranquility", timeout=8)
                if r.status_code == 200:
                    name = r.json().get("name", "")
                    if name:
                        resolved[sid] = name
                        old_sys = sde.stations.get(sid, ("", 0))[1]
                        sde.stations[sid] = (name, old_sys)
            except Exception as e:
                log.debug(f"Failed to resolve station {sid}: {e}")


def fetch_orders_for_pairs(
    pairs: Set[Tuple[int, int]],
    include_structures: bool = False,
) -> Tuple[
    Dict[Tuple[int, int, int], List[Tuple[float, int]]],
    Dict[Tuple[int, int, int], List[Tuple[float, int]]],
    Optional[str],
]:
    """
    Fetches live ESI market orders for specific (region_id, type_id) pairs only.
    Much faster than a full regional scan (typically 1 page per pair).
    Returns: (sell_by_loc, buy_by_loc, earliest_expires_header)
    """
    sell_by_loc: Dict[Tuple[int, int, int], List[Tuple[float, int]]] = {}
    buy_by_loc: Dict[Tuple[int, int, int], List[Tuple[float, int]]] = {}
    if not pairs:
        return sell_by_loc, buy_by_loc, None

    sess = requests.Session()
    sess.headers.update({"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"})
    adapter = requests.adapters.HTTPAdapter(pool_connections=12, pool_maxsize=12)
    sess.mount("https://", adapter)

    expires_list: List[str] = []

    def _fetch_pair(rid: int, tid: int) -> Tuple[List[dict], Optional[str]]:
        base_url = f"{ESI_BASE}/markets/{rid}/orders/?datasource=tranquility&order_type=all&type_id={tid}"
        all_orders: List[dict] = []
        exp_hdr: Optional[str] = None
        for attempt in range(3):
            try:
                resp = sess.get(f"{base_url}&page=1", timeout=(8, 20))
                if resp.status_code == 404:
                    return [], None
                if resp.status_code in (420, 429, 500, 502, 503, 504):
                    time.sleep(0.8 * (attempt + 1))
                    continue
                resp.raise_for_status()
                exp_hdr = resp.headers.get("Expires")
                x_pages = int(resp.headers.get("X-Pages", "1"))
                all_orders.extend(resp.json())
                for p in range(2, x_pages + 1):
                    p_data, _ = _fetch_page_sync(sess, f"{base_url}&page={p}")
                    if p_data:
                        all_orders.extend(p_data)
                return all_orders, exp_hdr
            except Exception:
                if attempt + 1 >= 3:
                    return [], exp_hdr
                time.sleep(0.5 * (attempt + 1))
        return [], exp_hdr

    try:
        with ThreadPoolExecutor(max_workers=min(8, len(pairs))) as pool:
            futs = [pool.submit(_fetch_pair, rid, tid) for rid, tid in pairs]
            for fut in as_completed(futs):
                orders, exp_hdr = fut.result()
                if exp_hdr:
                    expires_list.append(exp_hdr)
                for o in orders:
                    vol = int(o.get("volume_remain", 0))
                    if vol <= 0:
                        continue
                    loc_id = int(o.get("location_id", 0))
                    if not include_structures and loc_id >= 1_000_000_000_000:
                        continue
                    key = (int(o["system_id"]), int(o["type_id"]), loc_id)
                    entry = (float(o["price"]), vol)
                    if o.get("is_buy_order"):
                        buy_by_loc.setdefault(key, []).append(entry)
                    else:
                        sell_by_loc.setdefault(key, []).append(entry)
    finally:
        sess.close()

    return sell_by_loc, buy_by_loc, (expires_list[0] if expires_list else None)

    if resolved:
        save_station_names(resolved)
