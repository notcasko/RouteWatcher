import logging
import os
import sqlite3
import tempfile
import zipfile
from collections import defaultdict, deque
from typing import Dict, List, Optional, Set, Tuple

import requests

try:
    import ujson as json_loads_lib
    def json_loads(b: bytes):
        return json_loads_lib.loads(b)
except ImportError:
    import json
    def json_loads(b: bytes):
        return json.loads(b)

from config import SDE_DB_PATH, USER_AGENT, ensure_data_dir

SDE_URL = "https://developers.eveonline.com/static-data/eve-online-static-data-latest-jsonl.zip"
UNREACHABLE_JUMPS = 999999


class SDEData:
    def __init__(self) -> None:
        self.regions: Dict[int, str] = {}
        # system_id -> (name, region_id, security)
        self.systems: Dict[int, Tuple[str, int, float]] = {}
        self.system_by_name: Dict[str, int] = {}
        # type_id -> (name, volume)
        self.types: Dict[int, Tuple[str, float]] = {}
        # system_id -> list[neighbor_system_id]
        self.adj: Dict[int, List[int]] = defaultdict(list)
        # station_id -> (name, system_id)
        self.stations: Dict[int, Tuple[str, int]] = {}
        self._dist_cache: Dict[Tuple[int, int, float], int] = {}

    def system_name(self, system_id: int) -> str:
        sys_info = self.systems.get(system_id)
        return sys_info[0] if sys_info else f"System {system_id}"

    def system_region(self, system_id: int) -> int:
        sys_info = self.systems.get(system_id)
        return sys_info[1] if sys_info else 0

    def system_security(self, system_id: int) -> float:
        sys_info = self.systems.get(system_id)
        return sys_info[2] if sys_info else 0.0

    def station_name(self, location_id: int) -> str:
        st = self.stations.get(location_id)
        if st and st[0]:
            return st[0]
        return f"Station {location_id}"

    def systems_within_radius(
        self,
        start_id: int,
        max_jumps: int,
        min_security: float = 0.0,
        ignored_systems: Optional[Set[int]] = None,
    ) -> Dict[int, int]:
        if start_id not in self.systems:
            return {}
        if ignored_systems and start_id in ignored_systems:
            return {}
        if min_security > 0 and self.system_security(start_id) < min_security:
            return {}

        visited: Dict[int, int] = {start_id: 0}
        q = deque([(start_id, 0)])
        adj = self.adj
        systems = self.systems

        while q:
            cur, dist = q.popleft()
            if dist >= max_jumps:
                continue
            nd = dist + 1
            for nxt in adj.get(cur, ()):
                if nxt in visited:
                    continue
                if ignored_systems and nxt in ignored_systems:
                    continue
                if min_security > 0:
                    s_info = systems.get(nxt)
                    if not s_info or s_info[2] < min_security:
                        continue
                visited[nxt] = nd
                q.append((nxt, nd))
        return visited

    def jumps_between(
        self,
        src_id: int,
        dst_id: int,
        min_security: float = 0.0,
    ) -> int:
        if src_id == dst_id:
            return 0
        key = (src_id, dst_id, min_security) if src_id < dst_id else (dst_id, src_id, min_security)
        cached = self._dist_cache.get(key)
        if cached is not None:
            return cached

        if src_id not in self.systems or dst_id not in self.systems:
            return UNREACHABLE_JUMPS
        if min_security > 0:
            if self.system_security(src_id) < min_security or self.system_security(dst_id) < min_security:
                self._dist_cache[key] = UNREACHABLE_JUMPS
                return UNREACHABLE_JUMPS

        visited = {src_id}
        q = deque([(src_id, 0)])
        adj = self.adj
        systems = self.systems

        while q:
            cur, dist = q.popleft()
            nd = dist + 1
            for nxt in adj.get(cur, ()):
                if nxt == dst_id:
                    self._dist_cache[key] = nd
                    return nd
                if nxt in visited:
                    continue
                if min_security > 0:
                    s_info = systems.get(nxt)
                    if not s_info or s_info[2] < min_security:
                        continue
                visited.add(nxt)
                q.append((nxt, nd))

        self._dist_cache[key] = UNREACHABLE_JUMPS
        return UNREACHABLE_JUMPS


def _is_sde_cache_valid() -> bool:
    if not SDE_DB_PATH.exists():
        return False
    try:
        with sqlite3.connect(str(SDE_DB_PATH), timeout=5.0) as conn:
            sys_cnt = conn.execute("SELECT COUNT(*) FROM systems").fetchone()[0]
            typ_cnt = conn.execute("SELECT COUNT(*) FROM types").fetchone()[0]
            gate_cnt = conn.execute("SELECT COUNT(*) FROM stargates").fetchone()[0]
            return sys_cnt > 1000 and typ_cnt > 1000 and gate_cnt > 1000
    except Exception:
        return False


def _find_zip_member(zf: zipfile.ZipFile, base_name: str) -> Optional[str]:
    target = f"{base_name}.jsonl"
    for name in zf.namelist():
        if name == target or name.endswith("/" + target):
            return name
    return None


def _build_sde_cache(log: logging.Logger) -> None:
    ensure_data_dir()
    log.info("SDE cache missing or incomplete. Downloading EVE SDE...")
    tmp_zip = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_zip_path = tmp_zip.name
    tmp_zip.close()

    try:
        with requests.get(
            SDE_URL,
            headers={"User-Agent": USER_AGENT},
            stream=True,
            timeout=(20, 120),
        ) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("Content-Length", 0))
            downloaded = 0
            last_pct = -1
            with open(tmp_zip_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            pct = int(downloaded * 100 / total)
                            if pct >= last_pct + 20:
                                log.info(f"Downloading SDE: {pct}% ({downloaded // (1024*1024)} MB)")
                                last_pct = pct

        log.info("Parsing needed SDE tables into compact SQLite cache...")
        tmp_db = str(SDE_DB_PATH) + ".tmp"
        if os.path.exists(tmp_db):
            os.remove(tmp_db)

        conn = sqlite3.connect(tmp_db)
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.executescript(
            """
            CREATE TABLE regions (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE systems (id INTEGER PRIMARY KEY, name TEXT NOT NULL, region_id INTEGER NOT NULL, security REAL NOT NULL);
            CREATE TABLE types (id INTEGER PRIMARY KEY, name TEXT NOT NULL, volume REAL NOT NULL);
            CREATE TABLE stargates (from_sys INTEGER NOT NULL, to_sys INTEGER NOT NULL);
            CREATE TABLE stations (id INTEGER PRIMARY KEY, name TEXT NOT NULL, system_id INTEGER NOT NULL);
            """
        )

        with zipfile.ZipFile(tmp_zip_path, "r") as zf:
            # 1. Regions
            m = _find_zip_member(zf, "mapRegions")
            if m:
                rows = []
                with zf.open(m) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        obj = json_loads(line)
                        name = (obj.get("name") or {}).get("en", "")
                        if name:
                            rows.append((int(obj["_key"]), name))
                conn.executemany("INSERT INTO regions VALUES (?, ?)", rows)

            # 2. Solar Systems
            sys_names: Dict[int, str] = {}
            m = _find_zip_member(zf, "mapSolarSystems")
            if m:
                rows = []
                with zf.open(m) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        obj = json_loads(line)
                        name = (obj.get("name") or {}).get("en", "")
                        if not name:
                            continue
                        sid = int(obj["_key"])
                        rid = int(obj.get("regionID", 0))
                        sec = float(obj.get("security", obj.get("securityStatus", 0.0)) or 0.0)
                        sys_names[sid] = name
                        rows.append((sid, name, rid, sec))
                conn.executemany("INSERT INTO systems VALUES (?, ?, ?, ?)", rows)

            # 3. Types (only published with marketGroupID)
            m = _find_zip_member(zf, "types")
            if m:
                rows = []
                with zf.open(m) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        obj = json_loads(line)
                        if not obj.get("published") or obj.get("marketGroupID") is None:
                            continue
                        name = (obj.get("name") or {}).get("en", "")
                        if not name:
                            continue
                        vol = float(obj.get("packagedVolume") or 0.0)
                        if vol <= 0:
                            vol = float(obj.get("volume") or 0.0)
                        if vol <= 0:
                            continue
                        rows.append((int(obj["_key"]), name, vol))
                conn.executemany("INSERT INTO types VALUES (?, ?, ?)", rows)

            # 4. Stargates
            m = _find_zip_member(zf, "mapStargates")
            if m:
                rows = []
                with zf.open(m) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        obj = json_loads(line)
                        src = int(obj.get("solarSystemID") or 0)
                        dst = int((obj.get("destination") or {}).get("solarSystemID") or 0)
                        if src and dst:
                            rows.append((src, dst))
                conn.executemany("INSERT INTO stargates VALUES (?, ?)", rows)

            # 5. NPC Stations
            m = _find_zip_member(zf, "npcStations")
            if m:
                rows = []
                with zf.open(m) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        obj = json_loads(line)
                        stid = int(obj["_key"])
                        sys_id = int(obj.get("solarSystemID") or 0)
                        rows.append((stid, "", sys_id))
                conn.executemany("INSERT INTO stations VALUES (?, ?, ?)", rows)

        conn.commit()
        conn.close()
        os.replace(tmp_db, SDE_DB_PATH)
        log.info("Compact SDE cache built successfully.")
    finally:
        if os.path.exists(tmp_zip_path):
            try:
                os.remove(tmp_zip_path)
            except OSError:
                pass


def load_sde(log: logging.Logger) -> SDEData:
    if not _is_sde_cache_valid():
        _build_sde_cache(log)

    sde = SDEData()
    with sqlite3.connect(str(SDE_DB_PATH), timeout=10.0) as conn:
        for rid, name in conn.execute("SELECT id, name FROM regions"):
            sde.regions[rid] = name

        for sid, name, rid, sec in conn.execute("SELECT id, name, region_id, security FROM systems"):
            sde.systems[sid] = (name, rid, sec)
            sde.system_by_name[name.lower()] = sid

        for tid, name, vol in conn.execute("SELECT id, name, volume FROM types"):
            sde.types[tid] = (name, vol)

        seen_edges = set()
        for src, dst in conn.execute("SELECT from_sys, to_sys FROM stargates"):
            if (src, dst) not in seen_edges:
                seen_edges.add((src, dst))
                sde.adj[src].append(dst)
            if (dst, src) not in seen_edges:
                seen_edges.add((dst, src))
                sde.adj[dst].append(src)

        for stid, name, sys_id in conn.execute("SELECT id, name, system_id FROM stations"):
            sde.stations[stid] = (name, sys_id)

    log.info(
        f"SDE loaded: {len(sde.systems)} systems, {len(sde.types)} market types, {len(sde.stations)} stations"
    )
    return sde


def save_station_names(mapping: Dict[int, str]) -> None:
    if not mapping or not SDE_DB_PATH.exists():
        return
    with sqlite3.connect(str(SDE_DB_PATH), timeout=10.0) as conn:
        for stid, name in mapping.items():
            conn.execute(
                """
                INSERT INTO stations (id, name, system_id) VALUES (?, ?, 0)
                ON CONFLICT(id) DO UPDATE SET name = excluded.name
                """,
                (stid, name),
            )
        conn.commit()
