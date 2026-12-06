import logging
from logging.handlers import RotatingFileHandler
import sys
import time

from config import LOG_PATH, ensure_data_dir, load_config
from db import init_db, insert_screening
from esi import check_internet
from notify import format_isk, send_route_notification
from scanner import run_route_scan
from sde import load_sde


def setup_logger() -> logging.Logger:
    ensure_data_dir()
    log = logging.getLogger("EveRouteWatcher")
    log.setLevel(logging.INFO)
    if not log.handlers:
        handler = RotatingFileHandler(
            str(LOG_PATH), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        handler.setFormatter(fmt)
        log.addHandler(handler)
    return log


def main() -> int:
    log = setup_logger()
    init_db()
    cfg = load_config()

    if not check_internet():
        log.warning("Internet unavailable for scan_worker; skipping this cycle.")
        return 2

    started_ts = int(time.time())
    t0 = time.perf_counter()
    try:
        sde = load_sde(log)
        log.info(
            f"Starting scan: system={cfg.system_name} station='{cfg.station_filter}' "
            f"cargo={cfg.cargo_capacity}m3 budget={format_isk(cfg.budget_isk) if cfg.budget_isk > 0 else 'Unlim'} "
            f"margin>={cfg.min_margin}% hops={cfg.min_hops}-{cfg.max_hops} mode={cfg.route_mode} "
            f"empty={cfg.allow_empty_hops} multi_item={cfg.multi_item} single_hop={cfg.single_hop_cargo} "
            f"sec>={cfg.min_route_security} structs={cfg.include_structures} min_profit={format_isk(cfg.min_profit_isk)}"
        )
        routes = run_route_scan(sde, cfg, log)
        duration_ms = int((time.perf_counter() - t0) * 1000)
        finished_ts = int(time.time())

        qualifying = [r for r in routes if r["total_profit"] >= cfg.min_profit_isk]
        top_profit = max((r["total_profit"] for r in routes), default=0.0)

        insert_screening(
            started_at=started_ts,
            finished_at=finished_ts,
            duration_ms=duration_ms,
            system_name=cfg.system_name,
            station_filter=cfg.station_filter,
            status="ok",
            error_msg="",
            routes=routes,
            min_profit_isk=cfg.min_profit_isk,
            params={
                "cargo_capacity": cfg.cargo_capacity,
                "min_margin": cfg.min_margin,
                "route_mode": cfg.route_mode,
                "min_hops": cfg.min_hops,
                "max_hops": cfg.max_hops,
                "allow_empty_hops": cfg.allow_empty_hops,
                "multi_item": cfg.multi_item,
                "single_hop_cargo": cfg.single_hop_cargo,
                "budget_isk": cfg.budget_isk,
                "min_item_profit_isk": cfg.min_item_profit_isk,
                "min_profit_isk": cfg.min_profit_isk,
                "min_route_security": cfg.min_route_security,
                "sales_tax_percent": cfg.sales_tax_percent,
                "broker_fee_percent": cfg.broker_fee_percent,
                "include_structures": cfg.include_structures,
            },
        )

        log.info(
            f"Scan complete in {duration_ms}ms: {len(routes)} routes total, "
            f"{len(qualifying)} >= {format_isk(cfg.min_profit_isk)} "
            f"(top={format_isk(top_profit)})"
        )

        if qualifying:
            best = max(qualifying, key=lambda r: r["total_profit"])
            send_route_notification(
                qualifying_count=len(qualifying),
                best_route=best,
                system_name=cfg.system_name,
                play_sound=cfg.notify_sound,
                log=log,
            )
            # Give toast thread a moment to dispatch before process exits
            time.sleep(1.5)
        return 0
    except Exception as e:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        finished_ts = int(time.time())
        log.exception(f"Scan failed: {e}")
        try:
            insert_screening(
                started_at=started_ts,
                finished_at=finished_ts,
                duration_ms=duration_ms,
                system_name=cfg.system_name,
                station_filter=cfg.station_filter,
                status="error",
                error_msg=str(e),
                routes=[],
                min_profit_isk=cfg.min_profit_isk,
                params={},
            )
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
