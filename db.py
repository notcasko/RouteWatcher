import json
import sqlite3
import time
from typing import Any, Dict, List, Optional

from config import HISTORY_DB_PATH, ensure_data_dir


def get_conn() -> sqlite3.Connection:
    ensure_data_dir()
    conn = sqlite3.connect(str(HISTORY_DB_PATH), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS screenings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at INTEGER NOT NULL,
                finished_at INTEGER NOT NULL,
                duration_ms INTEGER NOT NULL,
                system_name TEXT NOT NULL,
                station_filter TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                error_msg TEXT NOT NULL DEFAULT '',
                total_routes INTEGER NOT NULL DEFAULT 0,
                qualifying_routes INTEGER NOT NULL DEFAULT 0,
                top_profit REAL NOT NULL DEFAULT 0,
                best_isk_per_jump REAL NOT NULL DEFAULT 0,
                params_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS routes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                screening_id INTEGER NOT NULL,
                total_profit REAL NOT NULL,
                total_jumps INTEGER NOT NULL,
                profit_per_jump REAL NOT NULL,
                hop_count INTEGER NOT NULL,
                margin_percent REAL NOT NULL DEFAULT 0,
                cargo_m3 REAL NOT NULL DEFAULT 0,
                summary TEXT NOT NULL DEFAULT '',
                hops_json TEXT NOT NULL,
                FOREIGN KEY (screening_id) REFERENCES screenings(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_screenings_started ON screenings(started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_routes_screening ON routes(screening_id);
            CREATE INDEX IF NOT EXISTS idx_routes_profit ON routes(total_profit DESC);
            CREATE INDEX IF NOT EXISTS idx_routes_ppj ON routes(profit_per_jump DESC);
            """
        )


def insert_screening(
    started_at: int,
    finished_at: int,
    duration_ms: int,
    system_name: str,
    station_filter: str,
    status: str,
    error_msg: str,
    routes: List[Dict[str, Any]],
    min_profit_isk: float,
    params: Dict[str, Any],
    max_routes_saved: int = 100,
) -> int:
    qualifying = [r for r in routes if r["total_profit"] >= min_profit_isk]
    top_profit = max((r["total_profit"] for r in routes), default=0.0)
    best_ppj = max((r["profit_per_jump"] for r in routes), default=0.0)

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO screenings (
                started_at, finished_at, duration_ms, system_name, station_filter,
                status, error_msg, total_routes, qualifying_routes,
                top_profit, best_isk_per_jump, params_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                started_at,
                finished_at,
                duration_ms,
                system_name,
                station_filter,
                status,
                error_msg,
                len(routes),
                len(qualifying),
                top_profit,
                best_ppj,
                json.dumps(params),
            ),
        )
        screening_id = cur.lastrowid

        to_save = routes[:max_routes_saved]
        if to_save:
            rows = []
            for r in to_save:
                hops = r["hops"]
                if hops and isinstance(hops[0].get("path_legs"), list):
                    legs = hops[0]["path_legs"]
                    sys_names = {}
                    for h in hops:
                        sys_names[h["system_id"]] = h["system_name"]
                        sys_names[h["dest_system_id"]] = h["dest_system_name"]
                    parts = []
                    for i, leg in enumerate(legs):
                        sname = sys_names.get(leg[0], str(leg[0]))
                        leg_items = [h for h in hops if h.get("leg") == i + 1]
                        if not leg_items:
                            lbl = "empty" if i == 0 or not any(
                                int(h.get("leg") or 1) <= i + 1 <= int(h.get("sell_leg") or 1) for h in hops
                            ) else "carry"
                            parts.append(f"{sname} ({lbl})")
                        elif len(leg_items) == 1:
                            parts.append(f"{sname} ({leg_items[0]['type_name']})")
                        else:
                            parts.append(
                                f"{sname} ({len(leg_items)} items: {leg_items[0]['type_name']} +{len(leg_items) - 1})"
                            )
                    if legs:
                        parts.append(sys_names.get(legs[-1][1], str(legs[-1][1])))
                    summary = " -> ".join(parts)
                else:
                    summary = " -> ".join(
                        [f"{h['system_name']} ({h['type_name']})" for h in hops]
                        + ([hops[-1]["dest_system_name"]] if hops else [])
                    )
                rows.append(
                    (
                        screening_id,
                        r["total_profit"],
                        r["total_jumps"],
                        r["profit_per_jump"],
                        r["hop_count"],
                        r.get("margin_percent", 0.0),
                        r.get("cargo_m3", 0.0),
                        summary,
                        json.dumps(hops),
                    )
                )
            conn.executemany(
                """
                INSERT INTO routes (
                    screening_id, total_profit, total_jumps, profit_per_jump,
                    hop_count, margin_percent, cargo_m3, summary, hops_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

        # Prune old screenings beyond 500 to keep DB tiny
        conn.execute(
            """
            DELETE FROM screenings
            WHERE id NOT IN (
                SELECT id FROM screenings ORDER BY started_at DESC LIMIT 500
            )
            """
        )
        conn.execute("PRAGMA foreign_keys = ON")
        return int(screening_id)


def list_screenings(limit: int = 100) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, started_at, finished_at, duration_ms, system_name,
                   station_filter, status, error_msg, total_routes,
                   qualifying_routes, top_profit, best_isk_per_jump
            FROM screenings
            ORDER BY started_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_routes_for_screening(screening_id: int) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT r.*, s.started_at
            FROM routes r
            JOIN screenings s ON s.id = r.screening_id
            WHERE r.screening_id = ?
            ORDER BY r.total_profit DESC
            """,
            (screening_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["hops"] = json.loads(d.pop("hops_json"))
            out.append(d)
        return out


def get_best_routes(min_profit_isk: float = 0.0, limit: int = 200, order_by: str = "total_profit") -> List[Dict[str, Any]]:
    col = "r.total_profit" if order_by != "profit_per_jump" else "r.profit_per_jump"
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT r.*, s.started_at, s.system_name
            FROM routes r
            JOIN screenings s ON s.id = r.screening_id
            WHERE r.total_profit >= ?
            ORDER BY {col} DESC
            LIMIT ?
            """,
            (min_profit_isk, limit),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["hops"] = json.loads(d.pop("hops_json"))
            out.append(d)
        return out
