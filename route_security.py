from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from config import SDE_DB_PATH, USER_AGENT

CAPSULE_TYPE_IDS = {670, 33328}
CACHE_TTL_SEC = 300
MAX_PAGES_PER_SYSTEM = 3
MAX_WORKERS = 8
ZKILL_BASE_URL = "https://zkillboard.com/api/kills/solarSystemID/{system_id}/pastSeconds/172800/"


def sec_class(security: float) -> str:
    """Return EVE security band ('High', 'Low', or 'Null') using EVE's 0.45 rounding threshold."""
    if security >= 0.45:
        return "High"
    if security > 0.0:
        return "Low"
    return "Null"


class SystemGraph:
    """Lightweight stargate graph loaded from sde_cache.db for route path reconstruction."""

    def __init__(self) -> None:
        self.systems: Dict[int, Tuple[str, float]] = {}
        self.adj: Dict[int, List[int]] = defaultdict(list)
        self._loaded = False
        self._lock = threading.Lock()

    def ensure_loaded(self, db_path: Path = SDE_DB_PATH) -> bool:
        with self._lock:
            if self._loaded:
                return True
            if not db_path.exists():
                return False
            try:
                with sqlite3.connect(str(db_path), timeout=10.0) as conn:
                    for sid, name, sec in conn.execute("SELECT id, name, security FROM systems"):
                        self.systems[int(sid)] = (str(name), float(sec))
                    seen_edges = set()
                    for src, dst in conn.execute("SELECT from_sys, to_sys FROM stargates"):
                        s_id, d_id = int(src), int(dst)
                        if (s_id, d_id) not in seen_edges:
                            seen_edges.add((s_id, d_id))
                            self.adj[s_id].append(d_id)
                        if (d_id, s_id) not in seen_edges:
                            seen_edges.add((d_id, s_id))
                            self.adj[d_id].append(s_id)
                self._loaded = True
                return True
            except Exception:
                return False

    def system_info(self, system_id: int) -> Tuple[str, float]:
        return self.systems.get(system_id, (f"System {system_id}", 0.0))

    def shortest_path(
        self, src_id: int, dst_id: int, min_security: float = 0.0
    ) -> List[int]:
        if src_id == dst_id:
            return [src_id]
        if src_id not in self.systems or dst_id not in self.systems:
            return [src_id, dst_id]

        path = self._bfs(src_id, dst_id, min_security)
        if not path and min_security > 0.0:
            path = self._bfs(src_id, dst_id, 0.0)
        return path if path else [src_id, dst_id]

    def _bfs(self, src_id: int, dst_id: int, min_security: float) -> List[int]:
        if min_security > 0.0:
            if (
                self.systems.get(src_id, ("", 0.0))[1] < min_security
                or self.systems.get(dst_id, ("", 0.0))[1] < min_security
            ):
                return []

        parent: Dict[int, Optional[int]] = {src_id: None}
        q = deque([src_id])
        adj = self.adj
        systems = self.systems

        while q:
            cur = q.popleft()
            if cur == dst_id:
                out: List[int] = []
                node: Optional[int] = dst_id
                while node is not None:
                    out.append(node)
                    node = parent[node]
                out.reverse()
                return out

            for nxt in adj.get(cur, ()):
                if nxt in parent:
                    continue
                if min_security > 0.0:
                    s_info = systems.get(nxt)
                    if not s_info or s_info[1] < min_security:
                        continue
                parent[nxt] = cur
                q.append(nxt)
        return []

    def extract_route_systems(
        self, hops: List[Dict[str, Any]], min_security: float = 0.0
    ) -> Tuple[List[int], int]:
        """Return (unique_system_ids_in_travel_order, total_jumps) for a list of route hops."""
        if not hops or not self.ensure_loaded():
            return [], 0

        full_path: List[int] = []
        if hops and isinstance(hops[0].get("path_legs"), list):
            leg_pairs = [(int(leg[0]), int(leg[1])) for leg in hops[0]["path_legs"]]
        else:
            leg_pairs = [(int(h["system_id"]), int(h["dest_system_id"])) for h in hops]

        for idx, (src, dst) in enumerate(leg_pairs):
            if idx > 0:
                prev_dst = leg_pairs[idx - 1][1]
                if prev_dst != src:
                    empty_leg = self.shortest_path(prev_dst, src, min_security)
                    if not full_path:
                        full_path.extend(empty_leg)
                    else:
                        full_path.extend(empty_leg[1:])

            trade_leg = self.shortest_path(src, dst, min_security)
            if not full_path:
                full_path.extend(trade_leg)
            else:
                full_path.extend(trade_leg[1:])

        unique_systems: List[int] = []
        seen = set()
        for sid in full_path:
            if sid not in seen:
                seen.add(sid)
                unique_systems.append(sid)

        total_jumps = max(0, len(full_path) - 1)
        return unique_systems, total_jumps


class KillStatsFetcher:
    """Fetches and caches 3h / 12h / 48h ship kill counts per system from zKillboard."""

    def __init__(self, ttl_seconds: int = CACHE_TTL_SEC) -> None:
        self.ttl_seconds = ttl_seconds
        self._cache: Dict[int, Tuple[float, Tuple[int, int, int]]] = {}
        self._lock = threading.Lock()
        self._thread_local = threading.local()

    def _get_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update(
                {
                    "User-Agent": USER_AGENT,
                    "Accept-Encoding": "gzip",
                }
            )
            self._thread_local.session = sess
        return sess

    def get_cached(self, system_id: int) -> Optional[Tuple[int, int, int]]:
        now = time.time()
        with self._lock:
            entry = self._cache.get(system_id)
            if entry and (now - entry[0]) < self.ttl_seconds:
                return entry[1]
        return None

    def fetch_system_kills(
        self, system_id: int, force: bool = False
    ) -> Tuple[int, int, int]:
        if not force:
            cached = self.get_cached(system_id)
            if cached is not None:
                return cached

        sess = self._get_session()
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        k3 = 0
        k12 = 0
        k48 = 0
        base_url = ZKILL_BASE_URL.format(system_id=system_id)

        for page in range(1, MAX_PAGES_PER_SYSTEM + 1):
            url = base_url if page == 1 else f"{base_url}page/{page}/"
            resp = sess.get(url, timeout=12)
            if resp.status_code == 429:
                time.sleep(1.0)
                resp = sess.get(url, timeout=12)
            resp.raise_for_status()
            items = resp.json()
            if not isinstance(items, list) or not items:
                break

            oldest_age = 0.0
            for km in items:
                victim = km.get("victim") or {}
                ship_tid = victim.get("ship_type_id")
                if ship_tid in CAPSULE_TYPE_IDS:
                    continue
                ts_str = km.get("killmail_time")
                if not ts_str:
                    continue
                try:
                    dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    age = (now_utc - dt).total_seconds()
                except ValueError:
                    continue
                if age < 0:
                    age = 0.0
                if age > oldest_age:
                    oldest_age = age
                if age <= 172800.0:
                    k48 += 1
                    if age <= 43200.0:
                        k12 += 1
                        if age <= 10800.0:
                            k3 += 1

            if len(items) < 195 or oldest_age > 172800.0:
                break

        result = (k3, k12, k48)
        with self._lock:
            self._cache[system_id] = (time.time(), result)
        return result

    def fetch_systems_batch(
        self,
        system_ids: List[int],
        force: bool = False,
        on_system: Optional[Callable[[int, Optional[Tuple[int, int, int]], int, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Tuple[Dict[int, Tuple[int, int, int]], int]:
        """Fetch kill counts for all system_ids (in given priority order). Returns (results_by_sys, error_count)."""
        results: Dict[int, Tuple[int, int, int]] = {}
        to_fetch: List[int] = []

        for sid in system_ids:
            if not force:
                cached = self.get_cached(sid)
                if cached is not None:
                    results[sid] = cached
                    continue
            to_fetch.append(sid)

        total = len(system_ids)
        done = len(results)
        if on_system and results:
            on_system(-1, None, done, total)

        if not to_fetch:
            return results, 0

        errors = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {
                pool.submit(self.fetch_system_kills, sid, force): sid
                for sid in to_fetch
            }
            for fut in as_completed(futures):
                if cancel_check and cancel_check():
                    break
                sid = futures[fut]
                val: Optional[Tuple[int, int, int]] = None
                try:
                    val = fut.result()
                    results[sid] = val
                except Exception:
                    errors += 1
                done += 1
                if on_system:
                    on_system(sid, val, done, total)

        return results, errors
