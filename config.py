import json
import os
import sys
from dataclasses import dataclass, asdict, field
from pathlib import Path

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
HISTORY_DB_PATH = DATA_DIR / "history.db"
SDE_DB_PATH = DATA_DIR / "sde_cache.db"
LOG_PATH = DATA_DIR / "watcher.log"
PID_PATH = DATA_DIR / "watcher.pid"
PORT_PATH = DATA_DIR / "watcher.port"

USER_AGENT = "EveRouteWatcher/1.0 (lightweight route scanner)"


@dataclass
class WatcherConfig:
    system_name: str = "Jita"
    station_filter: str = ""
    cargo_capacity: float = 400.0
    min_margin: float = 5.0
    route_mode: str = "balanced"
    min_hops: int = 1
    max_hops: int = 2
    allow_empty_hops: bool = True
    multi_item: bool = True
    single_hop_cargo: bool = True
    budget_isk: float = 0.0
    min_item_profit_isk: float = 1_000_000.0
    min_profit_isk: float = 20_000_000.0
    min_route_security: float = 0.45
    sales_tax_percent: float = 8.0
    broker_fee_percent: float = 0.0
    scan_interval_minutes: int = 25
    include_structures: bool = False
    notify_sound: bool = True
    sso_client_id: str = ""
    sso_access_token: str = ""
    sso_refresh_token: str = ""
    sso_expires_at: int = 0
    sso_character_name: str = ""
    window_geometry: str = "1220x800"
    window_maximized: bool = False
    main_sashes: str = ""
    mid_sash: int = 0
    column_widths: dict = field(default_factory=dict)


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def load_config() -> WatcherConfig:
    ensure_data_dir()
    if not CONFIG_PATH.exists():
        cfg = WatcherConfig()
        save_config(cfg)
        return cfg
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        defaults = asdict(WatcherConfig())
        for k, v in raw.items():
            if k in defaults:
                defaults[k] = v
        cfg = WatcherConfig(**defaults)
        # Clamp sane bounds
        cfg.min_hops = max(1, min(10, int(cfg.min_hops)))
        cfg.max_hops = max(cfg.min_hops, min(10, int(cfg.max_hops)))
        cfg.scan_interval_minutes = max(1, int(cfg.scan_interval_minutes))
        cfg.cargo_capacity = max(1.0, float(cfg.cargo_capacity))
        cfg.budget_isk = max(0.0, float(cfg.budget_isk))
        cfg.min_item_profit_isk = max(0.0, float(cfg.min_item_profit_isk))
        cfg.min_margin = max(0.0, float(cfg.min_margin))
        cfg.min_profit_isk = max(0.0, float(cfg.min_profit_isk))
        cfg.system_name = (cfg.system_name or "Jita").strip()
        cfg.station_filter = (cfg.station_filter or "").strip()
        if cfg.route_mode not in ("balanced", "fastest", "safest"):
            cfg.route_mode = "balanced"
        if not isinstance(cfg.column_widths, dict):
            cfg.column_widths = {}
        return cfg
    except Exception:
        return WatcherConfig()


def save_config(cfg: WatcherConfig) -> None:
    ensure_data_dir()
    tmp = CONFIG_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(asdict(cfg), f, indent=2)
    os.replace(tmp, CONFIG_PATH)
