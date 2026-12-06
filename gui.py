import ctypes
import datetime
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
from typing import Any, Dict, List, Optional, Tuple
import winreg

import psutil

from config import (
    BASE_DIR,
    LOG_PATH,
    PID_PATH,
    PORT_PATH,
    SDE_DB_PATH,
    WatcherConfig,
    load_config,
    save_config,
)
from db import get_best_routes, get_routes_for_screening, init_db, list_screenings
from notify import format_isk
from route_security import KillStatsFetcher, SystemGraph, sec_class
from scanner import refresh_single_route
from sso import open_market_in_eve, start_sso_pkce_login

RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_NAME = "EveRouteWatcher"


def get_pythonw_exe() -> str:
    exe = Path(sys.executable)
    pw = exe.with_name("pythonw.exe")
    if pw.exists():
        return str(pw)
    return str(exe)


from pathlib import Path


def is_startup_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REG_NAME)
            return bool(val)
    except OSError:
        return False


def set_startup_enabled(enable: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enable:
            if getattr(sys, "frozen", False):
                cmd = f'"{sys.executable}" --daemon'
            else:
                pw = get_pythonw_exe()
                script = str(BASE_DIR / "watcher.py")
                cmd = f'"{pw}" "{script}"'
            winreg.SetValueEx(key, RUN_REG_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, RUN_REG_NAME)
            except FileNotFoundError:
                pass


def send_watcher_cmd(cmd: str, timeout: float = 1.5) -> Optional[str]:
    if not PORT_PATH.exists():
        return None
    try:
        port = int(PORT_PATH.read_text(encoding="utf-8").strip())
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.sendall(cmd.encode("utf-8"))
            return s.recv(4096).decode("utf-8", errors="ignore").strip()
    except Exception:
        return None


def get_watcher_pid() -> Optional[int]:
    if not PID_PATH.exists():
        return None
    try:
        pid = int(PID_PATH.read_text(encoding="utf-8").strip())
        if psutil.pid_exists(pid):
            p = psutil.Process(pid)
            if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                return pid
    except Exception:
        pass
    return None


def start_watcher_process() -> None:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--daemon"]
    else:
        cmd = [get_pythonw_exe(), str(BASE_DIR / "watcher.py")]
    subprocess.Popen(
        cmd,
        cwd=str(BASE_DIR),
        creationflags=creationflags,
        close_fds=True,
    )


def kill_watcher_process() -> bool:
    resp = send_watcher_cmd("KILL", timeout=1.0)
    pid = get_watcher_pid()
    if pid is not None:
        try:
            p = psutil.Process(pid)
            p.wait(timeout=2.0)
            return True
        except Exception:
            try:
                p.kill()
                return True
            except Exception:
                return False
    return resp is not None


def fmt_ts(ts: int) -> str:
    if not ts:
        return "-"
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


class EveRouteWatcherGUI:
    def __init__(self, root: tk.Tk) -> None:
        self.cfg = load_config()
        self.root = root
        self.root.title("EVE Route Watcher")
        geom = (self.cfg.window_geometry or "").strip() or "1220x800"
        try:
            self.root.geometry(geom)
        except tk.TclError:
            self.root.geometry("1220x800")
        self.root.minsize(1000, 680)
        if self.cfg.window_maximized:
            try:
                self.root.state("zoomed")
            except tk.TclError:
                pass
        self._raw_routes: List[Dict[str, Any]] = []
        self.current_routes: List[Dict[str, Any]] = []
        self.view_mode = "screening"  # "screening" | "all_best"
        self.selected_screening_id: Optional[int] = None
        self.sort_col = "total_profit"
        self.sort_desc = True
        self._last_log_size = 0
        self._last_known_scan_ts = 0
        self._was_scanning = False
        self._system_names: List[str] = self._load_system_names()
        self._ac_popup: Optional[tk.Toplevel] = None
        self._ac_list: Optional[tk.Listbox] = None
        self._current_hops: List[Dict[str, Any]] = []
        self._sys_sec_cache: Dict[int, float] = {}
        self._sys_graph = SystemGraph()
        self._kill_fetcher = KillStatsFetcher()
        self._sec_req_id = 0
        self._sec_hops: List[Dict[str, Any]] = []
        self._sec_scope_label = ""
        self._sec_debounce_after_id: Optional[str] = None
        self._last_sec_path_key: Optional[tuple] = None
        self._live_save_after_id: Optional[str] = None
        self._win_save_after_id: Optional[str] = None
        self._restoring_layout = True
        self._sec_reach_cache: Dict[Tuple[tuple, float], bool] = {}
        self._leg_jumps_cache: Dict[Tuple[int, int, float], Optional[int]] = {}
        self._stop_polling = threading.Event()
        self._last_ui_state: Optional[tuple] = None

        self._apply_theme()
        self._build_ui()
        self._load_settings_to_ui()
        self.refresh_data()
        self.root.after(100, lambda: self._restore_pane_sashes(done=False))
        self.root.after(350, lambda: self._restore_pane_sashes(done=True))
        self._bind_tree_column_saves()
        self.root.bind("<F5>", lambda _e: self.on_refresh_selected_route())
        self.root.bind("<Configure>", self._on_window_configure)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        threading.Thread(target=self._bg_poll_loop, daemon=True).start()

    def _apply_theme(self) -> None:
        bg = "#11161d"
        fg = "#e6edf3"
        panel = "#18202a"
        sel = "#1f3a5f"
        self.root.configure(bg=bg)

        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", background=bg, foreground=fg, fieldbackground=panel, bordercolor="#2a3543")
        style.configure("TFrame", background=bg)
        style.configure("Card.TFrame", background=panel)
        style.configure("TLabel", background=bg, foreground=fg, font=("Segoe UI", 9))
        style.configure("Header.TLabel", background=bg, foreground="#58a6ff", font=("Segoe UI", 10, "bold"))
        style.configure("StatusOK.TLabel", background=bg, foreground="#3fb950", font=("Segoe UI", 9, "bold"))
        style.configure("StatusStop.TLabel", background=bg, foreground="#f85149", font=("Segoe UI", 9, "bold"))
        style.configure("TButton", background="#232d3b", foreground=fg, padding=(10, 4), font=("Segoe UI", 9))
        style.map("TButton", background=[("active", "#2f3d50")])
        style.configure("Accent.TButton", background="#1f6feb", foreground="#ffffff", font=("Segoe UI", 9, "bold"))
        style.map("Accent.TButton", background=[("active", "#388bfd")])
        style.configure("Danger.TButton", background="#8e2a2a", foreground="#ffffff", font=("Segoe UI", 9, "bold"))
        style.map("Danger.TButton", background=[("active", "#b33636")])
        style.configure("TCheckbutton", background=bg, foreground=fg, font=("Segoe UI", 9))
        style.configure("TEntry", fieldbackground=panel, foreground=fg, insertcolor=fg)
        style.configure("TCombobox", fieldbackground=panel, foreground=fg, background=panel, arrowcolor=fg)
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", panel), ("disabled", bg)],
            foreground=[("readonly", fg)],
            selectbackground=[("readonly", panel)],
            selectforeground=[("readonly", fg)],
            background=[("readonly", "#232d3b"), ("active", "#2f3d50")],
        )
        self.root.option_add("*TCombobox*Listbox*Background", panel)
        self.root.option_add("*TCombobox*Listbox*Foreground", fg)
        self.root.option_add("*TCombobox*Listbox*selectBackground", sel)
        self.root.option_add("*TCombobox*Listbox*selectForeground", "#ffffff")
        style.configure("TNotebook", background=bg, borderwidth=0)
        style.configure("TNotebook.Tab", background=panel, foreground=fg, padding=(12, 5))
        style.map("TNotebook.Tab", background=[("selected", "#232d3b")], foreground=[("selected", "#58a6ff")])
        style.configure(
            "Treeview",
            background=panel,
            foreground=fg,
            fieldbackground=panel,
            rowheight=24,
            font=("Segoe UI", 9),
        )
        style.configure("Treeview.Heading", background="#222c38", foreground="#c9d1d9", font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", sel)], foreground=[("selected", "#ffffff")])

    def _build_ui(self) -> None:
        # 1. Top Status Bar
        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill=tk.X)

        self.lbl_status = ttk.Label(top, text="Watcher: Checking...", style="StatusStop.TLabel")
        self.lbl_status.pack(side=tk.LEFT)

        self.lbl_countdown = ttk.Label(top, text="", foreground="#8b949e")
        self.lbl_countdown.pack(side=tk.LEFT, padx=(14, 0))

        self.btn_kill = ttk.Button(top, text="Kill Watcher", style="Danger.TButton", command=self.on_kill_or_start)
        self.btn_kill.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_force = ttk.Button(top, text="Force Scan Now", style="Accent.TButton", command=self.on_force_scan)
        self.btn_force.pack(side=tk.RIGHT, padx=(6, 0))

        self.var_startup = tk.BooleanVar(value=is_startup_enabled())
        chk_startup = ttk.Checkbutton(
            top, text="Run on Windows Startup", variable=self.var_startup, command=self.on_toggle_startup
        )
        chk_startup.pack(side=tk.RIGHT, padx=(0, 12))

        sso_lbl = f"EVE: {self.cfg.sso_character_name}" if self.cfg.sso_character_name else "EVE SSO Login"
        self.btn_sso = ttk.Button(top, text=sso_lbl, command=self.on_sso_login)
        self.btn_sso.pack(side=tk.RIGHT, padx=(0, 10))

        self.lbl_toast = ttk.Label(top, text="", foreground="#3fb950", font=("Segoe UI", 9, "bold"))
        self.lbl_toast.pack(side=tk.RIGHT, padx=(0, 12))

        # 2. Settings Panel
        cfg_frame = ttk.LabelFrame(self.root, text="Scanner Settings", padding=(10, 6))
        cfg_frame.pack(fill=tk.X, padx=10, pady=(0, 6))

        self.v_system = tk.StringVar()
        self.v_station = tk.StringVar()
        self.v_cargo = tk.StringVar()
        self.v_margin = tk.StringVar()
        self.v_min_profit_m = tk.StringVar()
        self.v_min_hops = tk.StringVar()
        self.v_max_hops = tk.StringVar()
        self.v_mode = tk.StringVar()
        self.v_min_sec = tk.StringVar()
        self.v_tax = tk.StringVar()
        self.v_broker = tk.StringVar()
        self.v_interval = tk.StringVar()
        self.v_empty = tk.BooleanVar()
        self.v_structures = tk.BooleanVar()
        self.v_sound = tk.BooleanVar()
        self.v_budget_m = tk.StringVar()
        self.v_min_item_profit_m = tk.StringVar()
        self.v_multi_item = tk.BooleanVar()
        self.v_single_hop = tk.BooleanVar()

        r1 = ttk.Frame(cfg_frame)
        r1.pack(fill=tk.X, pady=2)
        ttk.Label(r1, text="System:").pack(side=tk.LEFT, padx=(0, 4))
        self.ent_system = ttk.Entry(r1, textvariable=self.v_system, width=14)
        self.ent_system.pack(side=tk.LEFT, padx=(0, 10))
        self.ent_system.bind("<KeyRelease>", self._on_system_key)
        self.ent_system.bind("<Down>", self._on_system_down)
        self.ent_system.bind("<Return>", self._on_system_accept)
        self.ent_system.bind("<Escape>", lambda _e: self._hide_autocomplete())
        self.ent_system.bind("<FocusOut>", lambda _e: self.root.after(150, self._hide_autocomplete))
        self._add_field(r1, "Station (optional):", self.v_station, 26)
        self._add_field(r1, "Cargo (m³):", self.v_cargo, 7)
        self._add_field(r1, "Min Margin %:", self.v_margin, 6)
        self._add_field(r1, "Min Profit (M ISK):", self.v_min_profit_m, 7)
        self.ent_min_hops = self._add_field(r1, "Hops:", self.v_min_hops, 3)
        ttk.Label(r1, text="-").pack(side=tk.LEFT, padx=(0, 2))
        self.ent_max_hops = ttk.Entry(r1, textvariable=self.v_max_hops, width=3)
        self.ent_max_hops.pack(side=tk.LEFT, padx=(0, 10))

        r2 = ttk.Frame(cfg_frame)
        r2.pack(fill=tk.X, pady=(4, 2))
        ttk.Label(r2, text="Mode:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(
            r2, textvariable=self.v_mode, values=["balanced", "fastest", "safest"], state="readonly", width=10
        ).pack(side=tk.LEFT, padx=(0, 10))
        self.ent_min_sec = self._add_field(r2, "Min Sec (0=All, 0.45=HS):", self.v_min_sec, 5)
        self._add_field(r2, "Tax %:", self.v_tax, 5)
        self._add_field(r2, "Broker %:", self.v_broker, 5)
        self._add_field(r2, "Every (min):", self.v_interval, 4)
        ttk.Checkbutton(r2, text="Empty Hops", variable=self.v_empty).pack(side=tk.LEFT, padx=(4, 8))
        ttk.Checkbutton(r2, text="Structures", variable=self.v_structures).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(r2, text="Sound", variable=self.v_sound).pack(side=tk.LEFT, padx=(0, 8))

        r3 = ttk.Frame(cfg_frame)
        r3.pack(fill=tk.X, pady=(4, 2))
        self.ent_budget = self._add_field(r3, "Budget (M ISK, 0=Unlim):", self.v_budget_m, 8)
        self.ent_min_item_profit = self._add_field(r3, "Min Item Profit (M ISK):", self.v_min_item_profit_m, 6)

        self._bind_live_numeric_entry(
            self.ent_min_hops, self.v_min_hops, step=1, min_val=1, max_val=10, is_int=True, field_name="min_hops"
        )
        self._bind_live_numeric_entry(
            self.ent_max_hops, self.v_max_hops, step=1, min_val=1, max_val=10, is_int=True, field_name="max_hops"
        )
        self._bind_live_numeric_entry(
            self.ent_min_sec, self.v_min_sec, step=0.05, min_val=0.0, max_val=1.0, fmt="{:.2f}", field_name="min_sec"
        )
        self._bind_live_numeric_entry(
            self.ent_budget, self.v_budget_m, step=1.0, shift_step=10.0, min_val=0.0, fmt="{:.1f}", field_name="budget"
        )
        self._bind_live_numeric_entry(
            self.ent_min_item_profit, self.v_min_item_profit_m, step=0.1, shift_step=1.0, min_val=0.0, fmt="{:.1f}", field_name="min_item_profit"
        )
        ttk.Checkbutton(
            r3, text="Multi-Item (pack under cargo)", variable=self.v_multi_item, command=self._on_toggle_setting
        ).pack(side=tk.LEFT, padx=(4, 12))
        ttk.Checkbutton(
            r3, text="1-Hop Cargo Only (off = carry across hops & loop)", variable=self.v_single_hop, command=self._on_toggle_setting
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(r3, text="Save Settings", command=self.on_save_settings).pack(side=tk.RIGHT)

        # 3. Notebook Tabs
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        self.tab_main = ttk.Frame(self.nb)
        self.tab_screenings = ttk.Frame(self.nb)
        self.tab_logs = ttk.Frame(self.nb)
        self.nb.add(self.tab_main, text="Routes & Breakdown")
        self.nb.add(self.tab_screenings, text="Past Screenings")
        self.nb.add(self.tab_logs, text="Watcher Logs")

        self._build_main_tab(self.tab_main)
        self._build_screenings_tab(self.tab_screenings)
        self._build_logs_tab(self.tab_logs)

    def _add_field(self, parent: ttk.Frame, label: str, var: tk.StringVar, width: int) -> ttk.Entry:
        ttk.Label(parent, text=label).pack(side=tk.LEFT, padx=(0, 4))
        ent = ttk.Entry(parent, textvariable=var, width=width)
        ent.pack(side=tk.LEFT, padx=(0, 10))
        return ent

    def _build_main_tab(self, parent: ttk.Frame) -> None:
        pane = ttk.PanedWindow(parent, orient=tk.VERTICAL)
        self.main_pane = pane
        pane.pack(fill=tk.BOTH, expand=True, pady=4)
        pane.bind("<ButtonRelease-1>", lambda _e: self._schedule_save_window_state())

        # 1st (Top): Hop Details Breakdown
        f_hop = ttk.Frame(pane)
        hdr_hop = ttk.Frame(f_hop)
        hdr_hop.pack(fill=tk.X, pady=(2, 4))
        ttk.Label(
            hdr_hop,
            text="Selected Route Hop Breakdown  (click Station/Qty to copy | click Item to open in EVE Market)",
            style="Header.TLabel",
        ).pack(side=tk.LEFT)
        self.btn_refresh_route = ttk.Button(
            hdr_hop,
            text="Refresh Route Orders (F5)",
            style="Accent.TButton",
            command=self.on_refresh_selected_route,
        )
        self.btn_refresh_route.pack(side=tk.RIGHT)
        self.lbl_route_live = ttk.Label(
            hdr_hop,
            text="",
            foreground="#8b949e",
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_route_live.pack(side=tk.RIGHT, padx=(0, 10))
        cols_hop = ("hop", "from_st", "to_st", "sec", "item", "units", "vol", "buy", "sell", "profit", "jumps", "empty")
        self.tree_hop = ttk.Treeview(f_hop, columns=cols_hop, show="headings", height=4)
        headings_hop = {
            "hop": ("Hop", 50),
            "from_st": ("Buy Station (copy)", 215),
            "to_st": ("Sell Station (copy)", 215),
            "sec": ("Sec", 140),
            "item": ("Item (open market)", 185),
            "units": ("Qty (copy)", 75),
            "vol": ("Vol m³", 65),
            "buy": ("Buy ISK", 95),
            "sell": ("Sell ISK", 95),
            "profit": ("Item Profit", 100),
            "jumps": ("Jumps", 55),
            "empty": ("Empty", 55),
        }
        for c, (txt, w) in headings_hop.items():
            self.tree_hop.heading(c, text=txt)
            self.tree_hop.column(c, width=w, anchor=tk.E if c in ("hop", "units", "vol", "buy", "sell", "profit", "jumps", "empty") else tk.W)
        self.tree_hop.tag_configure("high", foreground="#3fb950")
        self.tree_hop.tag_configure("low", foreground="#d29922")
        self.tree_hop.tag_configure("null", foreground="#f85149")
        self.tree_hop.tag_configure("muted", foreground="#8b949e")
        self.tree_hop.bind("<ButtonRelease-1>", self.on_hop_click)
        self.tree_hop.pack(fill=tk.BOTH, expand=True)
        pane.add(f_hop, weight=2)

        # 2nd: Split Middle Pane -> Shopping List (left) + Route Security & Ship Kills (right)
        mid_pane = ttk.PanedWindow(pane, orient=tk.HORIZONTAL)
        self.mid_pane = mid_pane
        pane.add(mid_pane, weight=1)
        mid_pane.bind("<ButtonRelease-1>", lambda _e: self._schedule_save_window_state())

        # 2a (Left): Shopping List
        f_shop = ttk.Frame(mid_pane)
        hdr_shop = ttk.Frame(f_shop)
        hdr_shop.pack(fill=tk.X, pady=(4, 4))
        ttk.Label(
            hdr_shop,
            text="Shopping List (by stop & station)",
            style="Header.TLabel",
        ).pack(side=tk.LEFT)
        self.lbl_shop_summary = ttk.Label(
            hdr_shop,
            text="",
            foreground="#8b949e",
            font=("Segoe UI", 9),
        )
        self.lbl_shop_summary.pack(side=tk.LEFT, padx=(10, 0))

        cols_shop = ("stop", "station", "item", "units", "vol", "cost", "dests")
        self.tree_shop = ttk.Treeview(f_shop, columns=cols_shop, show="headings", height=4)
        headings_shop = {
            "stop": ("Stop", 42),
            "station": ("Buy Station (copy)", 190),
            "item": ("Item (open market)", 165),
            "units": ("Qty (copy)", 75),
            "vol": ("Vol m³", 65),
            "cost": ("Est. Cost", 85),
            "dests": ("Unload Hops", 130),
        }
        for c, (txt, w) in headings_shop.items():
            self.tree_shop.heading(c, text=txt)
            self.tree_shop.column(
                c,
                width=w,
                anchor=tk.E if c in ("stop", "units", "vol", "cost") else tk.W,
            )
        sb_shop = ttk.Scrollbar(f_shop, orient=tk.VERTICAL, command=self.tree_shop.yview)
        self.tree_shop.configure(yscrollcommand=sb_shop.set)
        self.tree_shop.bind("<ButtonRelease-1>", self.on_shop_click)
        self.tree_shop.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb_shop.pack(side=tk.RIGHT, fill=tk.Y)
        mid_pane.add(f_shop, weight=1)

        # 2b (Right): Route Security & Ship Kills
        f_sec = ttk.Frame(mid_pane)
        hdr_sec = ttk.Frame(f_sec)
        hdr_sec.pack(fill=tk.X, pady=(4, 4))
        ttk.Label(
            hdr_sec,
            text="Route Security & Ship Kills (3h / 12h / 48h)",
            style="Header.TLabel",
        ).pack(side=tk.LEFT)

        cols_sec = ("order", "system", "sec", "k3", "k12", "k48")
        self.tree_sec = ttk.Treeview(f_sec, columns=cols_sec, show="headings", height=4)
        headings_sec = {
            "order": ("#", 45),
            "system": ("System (click to copy)", 190),
            "sec": ("Security", 110),
            "k3": ("3h Kills", 90),
            "k12": ("12h Kills", 95),
            "k48": ("48h Kills", 95),
        }
        for c, (txt, w) in headings_sec.items():
            self.tree_sec.heading(c, text=txt)
            self.tree_sec.column(
                c,
                width=w,
                anchor=tk.E if c in ("order", "k3", "k12", "k48") else tk.W,
            )
        self.tree_sec.tag_configure("high", foreground="#3fb950")
        self.tree_sec.tag_configure("low", foreground="#d29922")
        self.tree_sec.tag_configure("null", foreground="#f85149")
        self.tree_sec.tag_configure("muted", foreground="#8b949e")
        sb_sec = ttk.Scrollbar(f_sec, orient=tk.VERTICAL, command=self.tree_sec.yview)
        self.tree_sec.configure(yscrollcommand=sb_sec.set)
        self.tree_sec.bind("<ButtonRelease-1>", self.on_sec_click)
        self.tree_sec.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb_sec.pack(side=tk.RIGHT, fill=tk.Y)
        mid_pane.add(f_sec, weight=1)

        # 3rd (Bottom): Routes
        f_rt = ttk.Frame(pane)
        hdr_rt = ttk.Frame(f_rt)
        hdr_rt.pack(fill=tk.X, pady=(4, 2))
        self.lbl_routes_hdr = ttk.Label(hdr_rt, text="Routes", style="Header.TLabel")
        self.lbl_routes_hdr.pack(side=tk.LEFT)
        ttk.Button(hdr_rt, text="Refresh Kills", command=self.on_refresh_route_kills).pack(side=tk.RIGHT)

        self.lbl_sec_summary = ttk.Label(
            f_rt,
            text="Select a route to inspect security & ship kills.",
            foreground="#c9d1d9",
            font=("Segoe UI", 9, "bold"),
            justify=tk.LEFT,
        )
        self.lbl_sec_summary.pack(fill=tk.X, pady=(0, 4))
        f_rt.bind(
            "<Configure>",
            lambda e: self.lbl_sec_summary.config(wraplength=max(200, e.width - 20)),
        )

        cols_rt = ("rank", "total_profit", "profit_per_jump", "total_jumps", "hop_count", "margin_percent", "cargo_m3", "summary")
        self.tree_rt = ttk.Treeview(f_rt, columns=cols_rt, show="headings", height=12)
        headings_rt = {
            "rank": ("#", 38),
            "total_profit": ("Top-Book Profit", 120),
            "profit_per_jump": ("ISK / Jump", 110),
            "total_jumps": ("Jumps", 60),
            "hop_count": ("Hops", 50),
            "margin_percent": ("Margin %", 75),
            "cargo_m3": ("Cargo m³", 80),
            "summary": ("Route & Items", 520),
        }
        for c, (txt, w) in headings_rt.items():
            self.tree_rt.heading(c, text=txt, command=lambda col=c: self.on_sort_routes(col))
            self.tree_rt.column(
                c,
                width=w,
                anchor=tk.E if c in ("rank", "total_profit", "profit_per_jump", "total_jumps", "hop_count", "margin_percent", "cargo_m3") else tk.W,
            )
        sb_rt = ttk.Scrollbar(f_rt, orient=tk.VERTICAL, command=self.tree_rt.yview)
        self.tree_rt.configure(yscrollcommand=sb_rt.set)
        self.tree_rt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb_rt.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_rt.bind("<<TreeviewSelect>>", self.on_select_route)
        pane.add(f_rt, weight=4)

    def _build_screenings_tab(self, parent: ttk.Frame) -> None:
        f_scr = ttk.Frame(parent, padding=(0, 4))
        f_scr.pack(fill=tk.BOTH, expand=True)
        hdr_scr = ttk.Frame(f_scr)
        hdr_scr.pack(fill=tk.X, pady=(2, 6))
        ttk.Label(
            hdr_scr,
            text="Past Screenings  (double-click a screening to view its routes)",
            style="Header.TLabel",
        ).pack(side=tk.LEFT)
        ttk.Button(hdr_scr, text="Reload History", command=self.refresh_data).pack(side=tk.RIGHT)

        cols_scr = ("id", "time", "system", "station", "qual", "total", "top_profit", "best_ppj", "dur", "status")
        self.tree_scr = ttk.Treeview(f_scr, columns=cols_scr, show="headings")
        headings_scr = {
            "id": ("ID", 45),
            "time": ("Time", 145),
            "system": ("System", 85),
            "station": ("Station Filter", 160),
            "qual": (">= Threshold", 90),
            "total": ("Total Routes", 85),
            "top_profit": ("Top Profit", 105),
            "best_ppj": ("Best ISK/Jump", 105),
            "dur": ("Duration", 75),
            "status": ("Status", 70),
        }
        for c, (txt, w) in headings_scr.items():
            self.tree_scr.heading(c, text=txt)
            self.tree_scr.column(c, width=w, anchor=tk.E if c in ("id", "qual", "total", "top_profit", "best_ppj", "dur") else tk.W)
        sb_scr = ttk.Scrollbar(f_scr, orient=tk.VERTICAL, command=self.tree_scr.yview)
        self.tree_scr.configure(yscrollcommand=sb_scr.set)
        self.tree_scr.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb_scr.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_scr.bind("<<TreeviewSelect>>", self.on_select_screening)
        self.tree_scr.bind("<Double-1>", lambda _e: self.nb.select(self.tab_main))

    def _build_logs_tab(self, parent: ttk.Frame) -> None:
        bar = ttk.Frame(parent, padding=(0, 6))
        bar.pack(fill=tk.X)
        self.v_autoscroll = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Auto-scroll", variable=self.v_autoscroll).pack(side=tk.LEFT)
        ttk.Button(bar, text="Clear Log", command=self.on_clear_log).pack(side=tk.RIGHT)
        ttk.Button(bar, text="Refresh", command=lambda: self._poll_logs(force=True)).pack(side=tk.RIGHT, padx=6)

        self.txt_log = tk.Text(
            parent,
            bg="#0d1117",
            fg="#c9d1d9",
            insertbackground="#ffffff",
            font=("Consolas", 9),
            wrap=tk.NONE,
            state=tk.DISABLED,
        )
        sb_y = ttk.Scrollbar(parent, orient=tk.VERTICAL, command=self.txt_log.yview)
        sb_x = ttk.Scrollbar(parent, orient=tk.HORIZONTAL, command=self.txt_log.xview)
        self.txt_log.configure(yscrollcommand=sb_y.set, xscrollcommand=sb_x.set)
        sb_y.pack(side=tk.RIGHT, fill=tk.Y)
        sb_x.pack(side=tk.BOTTOM, fill=tk.X)
        self.txt_log.pack(fill=tk.BOTH, expand=True)

    def _load_settings_to_ui(self) -> None:
        c = self.cfg
        self.v_system.set(c.system_name)
        self.v_station.set(c.station_filter)
        self.v_cargo.set(str(c.cargo_capacity))
        self.v_margin.set(str(c.min_margin))
        self.v_min_profit_m.set(f"{c.min_profit_isk / 1_000_000:.1f}")
        self.v_min_hops.set(str(c.min_hops))
        self.v_max_hops.set(str(c.max_hops))
        self.v_mode.set(c.route_mode)
        self.v_min_sec.set(str(c.min_route_security))
        self.v_tax.set(str(c.sales_tax_percent))
        self.v_broker.set(str(c.broker_fee_percent))
        self.v_interval.set(str(c.scan_interval_minutes))
        self.v_empty.set(c.allow_empty_hops)
        self.v_structures.set(c.include_structures)
        self.v_sound.set(c.notify_sound)
        self.v_budget_m.set(f"{c.budget_isk / 1_000_000:.1f}")
        self.v_min_item_profit_m.set(f"{c.min_item_profit_isk / 1_000_000:.2f}".rstrip("0").rstrip("."))
        self.v_multi_item.set(c.multi_item)
        self.v_single_hop.set(c.single_hop_cargo)

    def _save_settings_silent(self) -> bool:
        try:
            c = WatcherConfig(
                system_name=self.v_system.get().strip() or "Jita",
                station_filter=self.v_station.get().strip(),
                cargo_capacity=max(1.0, float(self.v_cargo.get())),
                min_margin=max(0.0, float(self.v_margin.get())),
                min_profit_isk=max(0.0, float(self.v_min_profit_m.get()) * 1_000_000.0),
                min_hops=max(1, int(self.v_min_hops.get())),
                max_hops=max(1, int(self.v_max_hops.get())),
                route_mode=self.v_mode.get() or "balanced",
                min_route_security=max(0.0, min(1.0, float(self.v_min_sec.get()))),
                sales_tax_percent=max(0.0, min(100.0, float(self.v_tax.get()))),
                broker_fee_percent=max(0.0, min(100.0, float(self.v_broker.get()))),
                scan_interval_minutes=max(1, int(self.v_interval.get())),
                allow_empty_hops=bool(self.v_empty.get()),
                multi_item=bool(self.v_multi_item.get()),
                single_hop_cargo=bool(self.v_single_hop.get()),
                budget_isk=max(0.0, float(self.v_budget_m.get()) * 1_000_000.0),
                min_item_profit_isk=max(0.0, float(self.v_min_item_profit_m.get()) * 1_000_000.0),
                include_structures=bool(self.v_structures.get()),
                notify_sound=bool(self.v_sound.get()),
                sso_client_id=self.cfg.sso_client_id,
                sso_access_token=self.cfg.sso_access_token,
                sso_refresh_token=self.cfg.sso_refresh_token,
                sso_expires_at=self.cfg.sso_expires_at,
                sso_character_name=self.cfg.sso_character_name,
                window_geometry=self.cfg.window_geometry,
                window_maximized=self.cfg.window_maximized,
                main_sashes=self.cfg.main_sashes,
                mid_sash=self.cfg.mid_sash,
                column_widths=dict(self.cfg.column_widths) if isinstance(self.cfg.column_widths, dict) else {},
            )
            if c.max_hops < c.min_hops:
                c.max_hops = c.min_hops
            self.cfg = c
            save_config(c)
            self._load_settings_to_ui()
            return True
        except ValueError as e:
            messagebox.showerror("Invalid Input", f"Check numeric fields: {e}")
            return False

    def on_save_settings(self) -> None:
        if self._save_settings_silent():
            messagebox.showinfo("Saved", "Settings saved. They will apply on the next scan.")

    def on_toggle_startup(self) -> None:
        try:
            set_startup_enabled(self.var_startup.get())
        except Exception as e:
            messagebox.showerror("Startup Error", str(e))
            self.var_startup.set(is_startup_enabled())

    def on_force_scan(self) -> None:
        if not self._save_settings_silent():
            return
        self.btn_force.config(text="Scanning...", state=tk.DISABLED)
        pid = get_watcher_pid()
        if pid is None:
            start_watcher_process()
            self.root.after(1000, self._poll_status)
            return
        resp = send_watcher_cmd("SCAN")
        if resp is None:
            kill_watcher_process()
            start_watcher_process()
        self.root.after(500, self._poll_status)

    def on_kill_or_start(self) -> None:
        pid = get_watcher_pid()
        if pid is not None:
            kill_watcher_process()
        else:
            start_watcher_process()
        self.root.after(400, self._poll_status)

    def refresh_data(self) -> None:
        init_db()
        screenings = list_screenings(limit=100)
        self.tree_scr.delete(*self.tree_scr.get_children())
        for s in screenings:
            self.tree_scr.insert(
                "",
                tk.END,
                iid=str(s["id"]),
                values=(
                    s["id"],
                    fmt_ts(s["started_at"]),
                    s["system_name"],
                    s["station_filter"] or "(All)",
                    s["qualifying_routes"],
                    s["total_routes"],
                    format_isk(s["top_profit"]),
                    format_isk(s["best_isk_per_jump"]),
                    f"{s['duration_ms'] / 1000:.1f}s",
                    s["status"],
                ),
            )
        if screenings and self.view_mode == "screening":
            first_id = str(screenings[0]["id"])
            self.tree_scr.selection_set(first_id)
            self._load_screening_routes(int(first_id))

    def on_select_screening(self, _evt=None) -> None:
        sel = self.tree_scr.selection()
        if not sel:
            return
        self.view_mode = "screening"
        self._load_screening_routes(int(sel[0]))

    def _load_screening_routes(self, screening_id: int) -> None:
        self.selected_screening_id = screening_id
        self._raw_routes = get_routes_for_screening(screening_id)
        self._last_sec_path_key = None
        self._apply_live_filters(update_sec=True)

    def _bind_live_numeric_entry(
        self,
        entry: ttk.Entry,
        var: tk.StringVar,
        step: float,
        min_val: float,
        max_val: Optional[float] = None,
        is_int: bool = False,
        fmt: str = "{:.1f}",
        shift_step: Optional[float] = None,
        field_name: str = "",
    ) -> None:
        s_step = shift_step if shift_step is not None else step

        def _step(delta: float) -> str:
            try:
                cur = float(var.get())
            except (ValueError, tk.TclError):
                cur = min_val
            nxt = cur + delta
            if nxt < min_val:
                nxt = min_val
            if max_val is not None and nxt > max_val:
                nxt = max_val
            if is_int:
                iv = int(round(nxt))
                var.set(str(iv))
                if field_name == "min_hops":
                    try:
                        mx = int(float(self.v_max_hops.get()))
                        if iv > mx:
                            self.v_max_hops.set(str(iv))
                    except (ValueError, tk.TclError):
                        pass
                elif field_name == "max_hops":
                    try:
                        mn = int(float(self.v_min_hops.get()))
                        if iv < mn:
                            self.v_min_hops.set(str(iv))
                    except (ValueError, tk.TclError):
                        pass
            else:
                nxt = round(nxt, 4)
                txt = fmt.format(nxt)
                if "." in txt and fmt == "{:.2f}":
                    txt = txt.rstrip("0").rstrip(".")
                var.set(txt)
            self._apply_live_filters(update_sec=False)
            self._schedule_save_live_settings()
            return "break"

        def _on_key(event) -> None:
            if event.keysym in ("Up", "Down", "Shift_L", "Shift_R"):
                return
            try:
                float(var.get())
            except (ValueError, tk.TclError):
                return
            self._apply_live_filters(update_sec=False)
            self._schedule_save_live_settings()

        entry.bind("<Up>", lambda _e: _step(step))
        entry.bind("<Down>", lambda _e: _step(-step))
        entry.bind("<Shift-Up>", lambda _e: _step(s_step))
        entry.bind("<Shift-Down>", lambda _e: _step(-s_step))
        entry.bind("<KeyRelease>", _on_key)

    def _schedule_save_live_settings(self) -> None:
        if self._live_save_after_id is not None:
            try:
                self.root.after_cancel(self._live_save_after_id)
            except Exception:
                pass
        self._live_save_after_id = self.root.after(400, self._persist_live_settings)

    def _persist_live_settings(self) -> None:
        self._live_save_after_id = None
        try:
            mn = max(1, min(10, int(float(self.v_min_hops.get()))))
            mx = max(mn, min(10, int(float(self.v_max_hops.get()))))
            self.cfg.min_hops = mn
            self.cfg.max_hops = mx
            self.cfg.min_route_security = max(0.0, min(1.0, float(self.v_min_sec.get())))
            self.cfg.budget_isk = max(0.0, float(self.v_budget_m.get()) * 1_000_000.0)
            self.cfg.min_item_profit_isk = max(0.0, float(self.v_min_item_profit_m.get()) * 1_000_000.0)
            save_config(self.cfg)
        except (ValueError, tk.TclError):
            pass

    def _on_toggle_setting(self) -> None:
        self.cfg.multi_item = bool(self.v_multi_item.get())
        self.cfg.single_hop_cargo = bool(self.v_single_hop.get())
        save_config(self.cfg)

    def _current_min_sec(self) -> float:
        try:
            return max(0.0, min(1.0, float(self.v_min_sec.get())))
        except (ValueError, tk.TclError):
            return self.cfg.min_route_security

    def _leg_jumps(self, src: int, dst: int, min_sec: float) -> Optional[int]:
        if src == dst:
            return 0
        ckey = (src, dst, round(min_sec, 4))
        if ckey in self._leg_jumps_cache:
            return self._leg_jumps_cache[ckey]
        if self._sys_graph.ensure_loaded():
            path = self._sys_graph.shortest_path(src, dst, min_sec)
            res = (len(path) - 1) if path else None
        else:
            s_ok = (self._get_sys_sec(src) or 0.0) >= min_sec
            d_ok = (self._get_sys_sec(dst) or 0.0) >= min_sec
            res = 0 if (s_ok and d_ok) else None
        self._leg_jumps_cache[ckey] = res
        return res

    def _route_meets_min_sec(self, hops: List[Dict[str, Any]], min_sec: float) -> bool:
        if min_sec <= 0.0 or not hops:
            return True
        if len(hops) > 1 and isinstance(hops[0].get("path_legs"), list):
            legs = tuple((int(leg[0]), int(leg[1])) for leg in hops[0]["path_legs"])
        else:
            legs = tuple((int(h["system_id"]), int(h["dest_system_id"])) for h in hops)
        ckey = (legs, round(min_sec, 4))
        cached = self._sec_reach_cache.get(ckey)
        if cached is not None:
            return cached

        if self._sys_graph.ensure_loaded():
            ok = True
            for idx, (src, dst) in enumerate(legs):
                if idx > 0 and legs[idx - 1][1] != src:
                    if not self._sys_graph.shortest_path(legs[idx - 1][1], src, min_sec):
                        ok = False
                        break
                if not self._sys_graph.shortest_path(src, dst, min_sec):
                    ok = False
                    break
        else:
            ok = all(
                (self._get_sys_sec(src) or 0.0) >= min_sec
                and (self._get_sys_sec(dst) or 0.0) >= min_sec
                for src, dst in legs
            )
        self._sec_reach_cache[ckey] = ok
        return ok

    def _apply_live_filters(self, update_sec: bool = False) -> None:
        try:
            cutoff_m = max(0.0, float(self.v_min_item_profit_m.get()))
        except (ValueError, tk.TclError):
            cutoff_m = 0.0
        cutoff = cutoff_m * 1_000_000.0

        try:
            budget_m = max(0.0, float(self.v_budget_m.get()))
        except (ValueError, tk.TclError):
            budget_m = 0.0
        budget_isk = budget_m * 1_000_000.0

        try:
            min_hops = max(1, int(float(self.v_min_hops.get())))
        except (ValueError, tk.TclError):
            min_hops = 1
        try:
            max_hops = max(min_hops, int(float(self.v_max_hops.get())))
        except (ValueError, tk.TclError):
            max_hops = min_hops

        min_sec = self._current_min_sec()
        buy_cost_mult = 1.0 + max(0.0, min(100.0, self.cfg.broker_fee_percent)) / 100.0
        sell_rev_mult = max(
            0.0,
            1.0
            - (max(0.0, min(100.0, self.cfg.broker_fee_percent)) + max(0.0, min(100.0, self.cfg.sales_tax_percent)))
            / 100.0,
        )

        filtered: List[Dict[str, Any]] = []
        for r in self._raw_routes:
            hop_count = int(r.get("hop_count") or len(r.get("hops", [])))
            if hop_count < min_hops or hop_count > max_hops:
                continue

            orig_hops = r.get("hops", [])
            if not orig_hops:
                continue
            if not self._route_meets_min_sec(orig_hops, min_sec):
                continue

            kept = [h for h in orig_hops if float(h.get("profit", 0.0)) >= cutoff]
            if not kept:
                continue

            # Enforce wallet budget stop-by-stop if budget_isk > 0
            if budget_isk > 0.0:
                cash = budget_isk
                has_legs = any("leg" in h for h in kept)
                if has_legs:
                    max_leg = max(int(h.get("sell_leg") or h.get("leg") or 1) for h in kept)
                    budget_kept: List[Dict[str, Any]] = []
                    for stop in range(1, max_leg + 1):
                        if stop > 1:
                            for bh in budget_kept:
                                if int(bh.get("sell_leg") or bh.get("leg") or 1) == stop - 1:
                                    cash += float(bh["sell_price"]) * sell_rev_mult * int(bh["units"])
                        at_stop = sorted(
                            [h for h in kept if int(h.get("leg") or 1) == stop],
                            key=lambda x: float(x.get("profit", 0.0)),
                            reverse=True,
                        )
                        for h in at_stop:
                            cost = float(h["buy_price"]) * buy_cost_mult * int(h["units"])
                            if cost <= cash + 1e-6:
                                cash -= cost
                                budget_kept.append(h)
                    kept = budget_kept
                else:
                    budget_kept = []
                    for h in kept:
                        cost = float(h["buy_price"]) * buy_cost_mult * int(h["units"])
                        if cost <= cash + 1e-6:
                            cash -= cost
                            cash += float(h["sell_price"]) * sell_rev_mult * int(h["units"])
                            budget_kept.append(h)
                    kept = budget_kept
                if not kept:
                    continue

            if len(kept) == len(orig_hops) and not self._sys_graph.ensure_loaded():
                filtered.append(dict(r))
                continue

            nr = dict(r)
            nr["hops"] = [dict(h) for h in kept]
            total_profit = sum(float(h["profit"]) for h in kept)

            if self._sys_graph.ensure_loaded():
                if isinstance(orig_hops[0].get("path_legs"), list):
                    legs = orig_hops[0]["path_legs"]
                    nr["hops"][0]["path_legs"] = legs
                    leg_j = []
                    for leg_src, leg_dst in legs:
                        lj = self._leg_jumps(int(leg_src), int(leg_dst), min_sec)
                        if lj is None:
                            leg_j = []
                            break
                        leg_j.append(lj)
                    if not leg_j:
                        continue
                    tj = max(1, sum(leg_j))
                    for h in nr["hops"]:
                        if "leg" in h and "sell_leg" in h:
                            l1 = max(1, int(h["leg"]))
                            l2 = max(l1, int(h["sell_leg"]))
                            h["jumps"] = sum(leg_j[l1 - 1 : l2])
                            if int(h.get("empty_jumps", 0)) > 0 and l1 >= 2:
                                h["empty_jumps"] = leg_j[l1 - 2]
                        else:
                            hj = self._leg_jumps(int(h["system_id"]), int(h["dest_system_id"]), min_sec)
                            if hj is not None:
                                h["jumps"] = hj
                else:
                    tj = 0
                    for idx_h, h in enumerate(nr["hops"]):
                        hj = self._leg_jumps(int(h["system_id"]), int(h["dest_system_id"]), min_sec)
                        if hj is not None:
                            h["jumps"] = hj
                        ej = int(h.get("empty_jumps", 0))
                        if idx_h > 0 and ej > 0:
                            prev_dst = int(nr["hops"][idx_h - 1]["dest_system_id"])
                            rej = self._leg_jumps(prev_dst, int(h["system_id"]), min_sec)
                            if rej is not None:
                                h["empty_jumps"] = rej
                                ej = rej
                        tj += int(h.get("jumps", 0)) + ej
                    tj = max(1, tj)
            else:
                if isinstance(orig_hops[0].get("path_legs"), list):
                    nr["hops"][0]["path_legs"] = orig_hops[0]["path_legs"]
                    tj = int(r["total_jumps"])
                else:
                    tj = sum(int(h.get("jumps", 0)) + int(h.get("empty_jumps", 0)) for h in kept)
                tj = max(1, tj)
            total_buy = sum(float(h["buy_price"]) * buy_cost_mult * int(h["units"]) for h in kept)
            margin_pct = (total_profit / total_buy * 100.0) if total_buy > 0 else 0.0

            if any("leg" in h for h in kept):
                max_leg = max(int(h.get("sell_leg") or h.get("leg") or 1) for h in kept)
                peak_cargo = 0.0
                for leg_idx in range(1, max_leg + 1):
                    onboard = sum(
                        float(h.get("cargo_m3", 0.0))
                        for h in kept
                        if int(h.get("leg") or 1) <= leg_idx <= int(h.get("sell_leg") or h.get("leg") or 1)
                    )
                    peak_cargo = max(peak_cargo, onboard)
            else:
                peak_cargo = max((float(h.get("cargo_m3", 0.0)) for h in kept), default=0.0)

            nr["total_profit"] = total_profit
            nr["total_jumps"] = tj
            nr["profit_per_jump"] = total_profit / tj
            nr["margin_percent"] = round(margin_pct, 2)
            nr["cargo_m3"] = round(peak_cargo, 2)
            if len(kept) != len(orig_hops):
                nr["summary"] = " -> ".join(
                    [f"{h['system_name']} ({h['type_name']})" for h in kept]
                    + ([kept[-1]["dest_system_name"]] if kept else [])
                )
            filtered.append(nr)

        self.current_routes = filtered
        if self.view_mode == "screening" and self.selected_screening_id is not None:
            self.lbl_routes_hdr.config(
                text=f"Routes for Screening #{self.selected_screening_id} ({len(self.current_routes)})"
            )
        self._render_routes(defer_sec=not update_sec)

    def show_all_best_profit(self) -> None:
        self.view_mode = "all_best"
        self.sort_col = "total_profit"
        self.sort_desc = True
        self.current_routes = get_best_routes(self.cfg.min_profit_isk, limit=200, order_by="total_profit")
        self.lbl_routes_hdr.config(
            text=f"Best All-Time Routes >= {format_isk(self.cfg.min_profit_isk)} ({len(self.current_routes)})"
        )
        self._render_routes()

    def show_all_best_ppj(self) -> None:
        self.view_mode = "all_best"
        self.sort_col = "profit_per_jump"
        self.sort_desc = True
        self.current_routes = get_best_routes(self.cfg.min_profit_isk, limit=200, order_by="profit_per_jump")
        self.lbl_routes_hdr.config(
            text=f"Best ISK/Jump All-Time >= {format_isk(self.cfg.min_profit_isk)} ({len(self.current_routes)})"
        )
        self._render_routes()

    def on_sort_routes(self, col: str) -> None:
        if col == "rank":
            return
        if self.sort_col == col:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_col = col
            self.sort_desc = True
        self._render_routes()

    def _render_routes(self, defer_sec: bool = False) -> None:
        key_map = {
            "total_profit": lambda r: r["total_profit"],
            "profit_per_jump": lambda r: r["profit_per_jump"],
            "total_jumps": lambda r: r["total_jumps"],
            "hop_count": lambda r: r["hop_count"],
            "margin_percent": lambda r: r.get("margin_percent", 0.0),
            "cargo_m3": lambda r: r.get("cargo_m3", 0.0),
            "summary": lambda r: r.get("summary", ""),
        }
        key_fn = key_map.get(self.sort_col, lambda r: r["total_profit"])
        self.current_routes.sort(key=key_fn, reverse=self.sort_desc)

        self.tree_rt.delete(*self.tree_rt.get_children())
        if not self.current_routes:
            self.tree_hop.delete(*self.tree_hop.get_children())
            self.tree_shop.delete(*self.tree_shop.get_children())
            self._shopping_items = []
            self.lbl_shop_summary.config(text="")
            self._last_sec_path_key = None
            self._update_route_security([])
            return

        for idx, r in enumerate(self.current_routes, start=1):
            self.tree_rt.insert(
                "",
                tk.END,
                iid=str(idx - 1),
                values=(
                    idx,
                    f"{format_isk(r['total_profit'])} ISK",
                    f"{format_isk(r['profit_per_jump'])}/j",
                    r["total_jumps"],
                    r["hop_count"],
                    f"{r.get('margin_percent', 0.0):.1f}%",
                    f"{r.get('cargo_m3', 0.0):.1f}",
                    r.get("summary", ""),
                ),
            )
        self.tree_rt.selection_set("0")
        self.on_select_route(defer_sec=defer_sec)

    def _run_deferred_sec(self, hops: List[Dict[str, Any]], path_key: tuple) -> None:
        self._sec_debounce_after_id = None
        if path_key != self._last_sec_path_key:
            self._last_sec_path_key = path_key
            self._update_route_security(hops)

    def on_select_route(self, _evt=None, defer_sec: bool = False) -> None:
        sel = self.tree_rt.selection()
        if not sel:
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self.current_routes):
            return
        hops = self.current_routes[idx]["hops"]
        self._current_hops = hops
        self.tree_hop.delete(*self.tree_hop.get_children())
        for i, h in enumerate(hops, start=1):
            sec_str, lowest_sec = self._hop_sec_info(h)
            if h.get("leg") and h.get("sell_leg"):
                hop_lbl = str(h["leg"]) if h["leg"] == h["sell_leg"] else f"{h['leg']}→{h['sell_leg']}"
            else:
                hop_lbl = str(i)
            sec_tags = ()
            if h.get("_expired"):
                sec_tags = ("null",)
                profit_str = "EXPIRED (0)"
            elif h.get("_reduced"):
                sec_tags = ("low",)
                profit_str = f"{format_isk(h['profit'])} ISK (!)"
            else:
                profit_str = f"{format_isk(h['profit'])} ISK"
                if lowest_sec is not None:
                    if lowest_sec >= 0.45:
                        sec_tags = ("high",)
                    elif lowest_sec > 0.0:
                        sec_tags = ("low",)
                    else:
                        sec_tags = ("null",)
            self.tree_hop.insert(
                "",
                tk.END,
                iid=str(i - 1),
                values=(
                    hop_lbl,
                    h.get("station_name") or f"Station {h['location_id']}",
                    h.get("dest_station_name") or f"Station {h['dest_location_id']}",
                    sec_str,
                    h["type_name"],
                    h["units"],
                    f"{h.get('cargo_m3', 0.0):.1f}",
                    f"{h['buy_price']:,.2f}",
                    f"{h['sell_price']:,.2f}",
                    profit_str,
                    h["jumps"],
                    h["empty_jumps"],
                ),
                tags=sec_tags,
            )
        self._populate_shopping_list(hops)
        if len(hops) > 1 and isinstance(hops[0].get("path_legs"), list):
            path_key = tuple(tuple(leg) for leg in hops[0]["path_legs"])
        else:
            path_key = tuple((int(h["system_id"]), int(h["dest_system_id"])) for h in hops)

        if defer_sec:
            if path_key != self._last_sec_path_key:
                if self._sec_debounce_after_id is not None:
                    try:
                        self.root.after_cancel(self._sec_debounce_after_id)
                    except Exception:
                        pass
                self._sec_debounce_after_id = self.root.after(
                    180, lambda h=hops, pk=path_key: self._run_deferred_sec(h, pk)
                )
        else:
            self._last_sec_path_key = path_key
            self._update_route_security(hops)

    def _populate_shopping_list(self, hops: List[Dict[str, Any]]) -> None:
        self.tree_shop.delete(*self.tree_shop.get_children())
        self._shopping_items = []
        if not hops:
            self.lbl_shop_summary.config(text="")
            return

        # Group by (buy_stop, location_id, type_id) so items bought at the same stop & station
        # for different unload destinations combine (e.g. 20 + 200 = 220), while loop-back
        # buys at a later stop stay separate.
        grouped: Dict[Tuple[int, int, int], Dict[str, Any]] = {}
        order_keys: List[Tuple[int, int, int]] = []
        for i, h in enumerate(hops, start=1):
            units = int(h["units"])
            if units <= 0:
                continue
            buy_stop = int(h.get("leg") or i)
            sell_stop = int(h.get("sell_leg") or buy_stop)
            loc_id = int(h["location_id"])
            tid = int(h["type_id"])
            key = (buy_stop, loc_id, tid)
            units = int(h["units"])
            vol = float(h.get("cargo_m3", 0.0))
            cost = float(h["buy_price"]) * units
            hop_lbl = str(buy_stop) if buy_stop == sell_stop else f"{buy_stop}→{sell_stop}"

            if key not in grouped:
                grouped[key] = {
                    "stop": buy_stop,
                    "location_id": loc_id,
                    "station_name": h.get("station_name") or f"Station {loc_id}",
                    "type_id": tid,
                    "type_name": h["type_name"],
                    "units": 0,
                    "vol": 0.0,
                    "cost": 0.0,
                    "dest_parts": [],
                }
                order_keys.append(key)

            entry = grouped[key]
            entry["units"] += units
            entry["vol"] += vol
            entry["cost"] += cost
            entry["dest_parts"].append((hop_lbl, units))

        total_cost = 0.0
        for idx, key in enumerate(order_keys):
            entry = grouped[key]
            total_cost += entry["cost"]
            if len(entry["dest_parts"]) == 1:
                dest_str = f"Hop {entry['dest_parts'][0][0]}"
            else:
                dest_str = ", ".join(f"{hl} ({u})" for hl, u in entry["dest_parts"])
            self._shopping_items.append(entry)
            self.tree_shop.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(
                    entry["stop"],
                    entry["station_name"],
                    entry["type_name"],
                    entry["units"],
                    f"{entry['vol']:.1f}",
                    f"{format_isk(entry['cost'])} ISK",
                    dest_str,
                ),
            )

        self.lbl_shop_summary.config(
            text=f"{len(self._shopping_items)} buys  |  Total cost: {format_isk(total_cost)} ISK"
        )

    def _load_route_sde_meta(self, hops: List[Dict[str, Any]]) -> Tuple[Dict[int, int], Dict[int, float]]:
        sys_ids = {int(h["system_id"]) for h in hops} | {int(h["dest_system_id"]) for h in hops}
        type_ids = {int(h["type_id"]) for h in hops}
        sys_regions: Dict[int, int] = {}
        type_volumes: Dict[int, float] = {}
        if not SDE_DB_PATH.exists():
            return sys_regions, type_volumes
        try:
            with sqlite3.connect(str(SDE_DB_PATH), timeout=3.0) as conn:
                if sys_ids:
                    q = ",".join("?" for _ in sys_ids)
                    for sid, rid in conn.execute(
                        f"SELECT id, region_id FROM systems WHERE id IN ({q})", tuple(sys_ids)
                    ):
                        sys_regions[int(sid)] = int(rid)
                if type_ids:
                    q = ",".join("?" for _ in type_ids)
                    for tid, vol in conn.execute(
                        f"SELECT id, volume FROM types WHERE id IN ({q})", tuple(type_ids)
                    ):
                        type_volumes[int(tid)] = float(vol)
        except Exception:
            pass
        return sys_regions, type_volumes

    def on_refresh_selected_route(self) -> None:
        sel = self.tree_rt.selection()
        if not sel:
            self._show_toast("Select a route first", "#d29922")
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self.current_routes):
            return
        route = dict(self.current_routes[idx])
        hops = route.get("hops", [])
        if not hops:
            return

        self.btn_refresh_route.config(state=tk.DISABLED)
        self.lbl_route_live.config(text="Checking live ESI orders...", foreground="#58a6ff")

        def _worker() -> None:
            try:
                sys_regions, type_volumes = self._load_route_sde_meta(hops)
                updated_route, stats = refresh_single_route(route, self.cfg, sys_regions, type_volumes)
                err = None
            except Exception as e:
                updated_route, stats, err = None, None, str(e)

            def _ui() -> None:
                self.btn_refresh_route.config(state=tk.NORMAL)
                if err or updated_route is None or stats is None:
                    self.lbl_route_live.config(text=f"Live check failed: {err}", foreground="#f85149")
                    return

                if 0 <= idx < len(self.current_routes):
                    self.current_routes[idx] = updated_route
                    self.tree_rt.item(
                        str(idx),
                        values=(
                            idx + 1,
                            f"{format_isk(updated_route['total_profit'])} ISK",
                            f"{format_isk(updated_route['profit_per_jump'])}/j",
                            updated_route["total_jumps"],
                            updated_route["hop_count"],
                            f"{updated_route.get('margin_percent', 0.0):.1f}%",
                            f"{updated_route.get('cargo_m3', 0.0):.1f}",
                            updated_route.get("summary", ""),
                        ),
                    )
                    self.on_select_route(defer_sec=True)

                exp_cnt = stats["expired"]
                red_cnt = stats["reduced"]
                ok_cnt = stats["ok"]
                ts_now = datetime.datetime.now().strftime("%H:%M:%S")
                if exp_cnt > 0:
                    msg = f"Checked {ts_now}: {exp_cnt} EXPIRED, {red_cnt} reduced, {ok_cnt} OK"
                    col = "#f85149"
                elif red_cnt > 0:
                    msg = f"Checked {ts_now}: {red_cnt} reduced, {ok_cnt} OK"
                    col = "#d29922"
                else:
                    msg = f"Checked {ts_now}: all {ok_cnt} OK"
                    col = "#3fb950"
                self.lbl_route_live.config(text=msg, foreground=col)
                self._show_toast(msg, col)

            self.root.after(0, _ui)

        threading.Thread(target=_worker, daemon=True).start()

    def on_shop_click(self, event) -> None:
        row_id = self.tree_shop.identify_row(event.y)
        col_id = self.tree_shop.identify_column(event.x)
        if not row_id or not col_id:
            return
        try:
            idx = int(row_id)
            col_num = int(col_id.replace("#", ""))
        except ValueError:
            return
        if idx < 0 or idx >= len(self._shopping_items):
            return
        entry = self._shopping_items[idx]

        # #2 = Buy Station, #4 = Qty -> copy to clipboard
        if col_num in (2, 4):
            val = entry["station_name"] if col_num == 2 else str(entry["units"])
            self.root.clipboard_clear()
            self.root.clipboard_append(val)
            self.root.update()
            self._show_toast(f'Copied "{val}" to clipboard')
            return

        # #3 = Item -> Open Market in EVE + copy item name
        if col_num == 3:
            type_id = entry["type_id"]
            type_name = entry["type_name"]
            self.root.clipboard_clear()
            self.root.clipboard_append(type_name)
            self.root.update()

            def _bg():
                ok, msg = open_market_in_eve(type_id, self.cfg)
                def _ui():
                    if ok:
                        self._show_toast(f"Opened {type_name} in EVE Market")
                    elif msg == "not_logged_in":
                        self._show_toast(f'Copied "{type_name}" (login EVE SSO to open in-game)', "#d29922")
                    else:
                        self._show_toast(msg, "#f85149")
                self.root.after(0, _ui)

            threading.Thread(target=_bg, daemon=True).start()

    def on_refresh_route_kills(self) -> None:
        if self._sec_hops:
            self._update_route_security(self._sec_hops, force=True, scope_label=self._sec_scope_label)

    def _update_route_security(
        self, hops: List[Dict[str, Any]], force: bool = False, scope_label: str = ""
    ) -> None:
        self._sec_req_id += 1
        req_id = self._sec_req_id
        self._sec_hops = list(hops)
        self._sec_scope_label = scope_label
        self.tree_sec.delete(*self.tree_sec.get_children())

        if not hops:
            self.lbl_sec_summary.config(text="Select a route to inspect security & ship kills.")
            return

        sys_ids, total_jumps = self._sys_graph.extract_route_systems(
            hops, min_security=self._current_min_sec()
        )
        if not sys_ids:
            self.lbl_sec_summary.config(text="SDE stargate data unavailable (run a scan or wait for SDE).")
            return

        route_sys_info = []
        for idx, sid in enumerate(sys_ids, start=1):
            name, sec = self._sys_graph.system_info(sid)
            route_sys_info.append((idx, sid, name, sec, sec_class(sec)))

        # Fetch lowest-security systems first so dangerous systems appear immediately
        fetch_order = [item[1] for item in sorted(route_sys_info, key=lambda x: (x[3], x[0]))]
        live_results: Dict[int, tuple] = {}
        if not force:
            for sid in fetch_order:
                cached = self._kill_fetcher.get_cached(sid)
                if cached is not None:
                    live_results[sid] = cached

        if len(live_results) == len(sys_ids):
            self._render_route_security(
                req_id, route_sys_info, total_jumps, live_results, 0, len(sys_ids), len(sys_ids), scope_label
            )
            return

        if live_results:
            self._render_route_security(
                req_id, route_sys_info, total_jumps, dict(live_results), 0, len(live_results), len(sys_ids), scope_label
            )
        else:
            prefix = f"[{scope_label}] " if scope_label else ""
            self.lbl_sec_summary.config(
                text=f"{prefix}{total_jumps} jumps ({len(sys_ids)} systems)  |  Fetching kill data (0/{len(sys_ids)})..."
            )

        def _worker() -> None:
            errors_cnt = 0

            def _on_sys(sid: int, val: Optional[tuple], done: int, total: int) -> None:
                nonlocal errors_cnt
                if req_id != self._sec_req_id:
                    return
                if sid != -1:
                    if val is not None:
                        live_results[sid] = val
                    else:
                        errors_cnt += 1
                snap = dict(live_results)
                err_snap = errors_cnt
                self.root.after(
                    0,
                    lambda s=snap, e=err_snap, d=done, t=total: self._render_route_security(
                        req_id, route_sys_info, total_jumps, s, e, d, t, scope_label
                    ),
                )

            results, errors = self._kill_fetcher.fetch_systems_batch(
                fetch_order,
                force=force,
                on_system=_on_sys,
                cancel_check=lambda: req_id != self._sec_req_id,
            )
            if req_id == self._sec_req_id:
                self.root.after(
                    0,
                    lambda: self._render_route_security(
                        req_id, route_sys_info, total_jumps, results, errors, len(sys_ids), len(sys_ids), scope_label
                    ),
                )

        threading.Thread(target=_worker, daemon=True).start()

    def _render_route_security(
        self,
        req_id: int,
        route_sys_info: List[tuple],
        total_jumps: int,
        results: Dict[int, tuple],
        errors: int,
        done: int = 0,
        total: int = 0,
        scope_label: str = "",
    ) -> None:
        if req_id != self._sec_req_id:
            return

        self.tree_sec.delete(*self.tree_sec.get_children())
        hs_cnt = ls_cnt = ns_cnt = 0
        tot = [0, 0, 0]
        hs_k = [0, 0, 0]
        ls_k = [0, 0, 0]
        ns_k = [0, 0, 0]
        shown = 0

        for idx, sid, name, sec, band in route_sys_info:
            k3, k12, k48 = results.get(sid, (0, 0, 0))
            tot[0] += k3
            tot[1] += k12
            tot[2] += k48
            if band == "High":
                hs_cnt += 1
                hs_k[0] += k3
                hs_k[1] += k12
                hs_k[2] += k48
                tag = "high"
            elif band == "Low":
                ls_cnt += 1
                ls_k[0] += k3
                ls_k[1] += k12
                ls_k[2] += k48
                tag = "low"
            else:
                ns_cnt += 1
                ns_k[0] += k3
                ns_k[1] += k12
                ns_k[2] += k48
                tag = "null"

            if k48 > 0:
                shown += 1
                self.tree_sec.insert(
                    "",
                    tk.END,
                    values=(idx, name, f"{sec:.1f} ({band})", k3, k12, k48),
                    tags=(tag,),
                )

        is_complete = total > 0 and done >= total
        if shown == 0 and is_complete:
            self.tree_sec.insert(
                "",
                tk.END,
                values=("", "No ship kills in the last 48h along this route", "", 0, 0, 0),
                tags=("muted",),
            )

        sys_parts = [f"{hs_cnt} HS", f"{ls_cnt} LS"]
        if ns_cnt > 0:
            sys_parts.append(f"{ns_cnt} NS")
        min_route_sec = min((item[3] for item in route_sys_info), default=1.0)

        prefix = f"[{scope_label}]  " if scope_label else ""
        summary = (
            f"{prefix}{total_jumps} jumps (Lowest {min_route_sec:.1f} | {' / '.join(sys_parts)})  |  "
            f"Total Kills (3h/12h/48h): {tot[0]} / {tot[1]} / {tot[2]}  |  "
            f"Highsec: {hs_k[0]} / {hs_k[1]} / {hs_k[2]}  |  "
            f"Lowsec: {ls_k[0]} / {ls_k[1]} / {ls_k[2]}"
        )
        if ns_cnt > 0 or ns_k[2] > 0:
            summary += f"  |  Nullsec: {ns_k[0]} / {ns_k[1]} / {ns_k[2]}"
        if not is_complete and total > 0:
            summary += f"  |  Fetching ({done}/{total})..."
        if errors > 0:
            summary += f"  |  ({errors} failed)"
        self.lbl_sec_summary.config(text=summary)

    def on_sec_click(self, event) -> None:
        row_id = self.tree_sec.identify_row(event.y)
        col_id = self.tree_sec.identify_column(event.x)
        if not row_id or col_id != "#2":
            return
        vals = self.tree_sec.item(row_id, "values")
        if not vals or not vals[0]:
            return
        sys_name = str(vals[1])
        self.root.clipboard_clear()
        self.root.clipboard_append(sys_name)
        self.root.update()
        self._show_toast(f"Copied: {sys_name}")

    def _get_sys_sec(self, system_id: int) -> Optional[float]:
        if system_id in self._sys_sec_cache:
            return self._sys_sec_cache[system_id]
        if not SDE_DB_PATH.exists():
            return None
        try:
            with sqlite3.connect(str(SDE_DB_PATH), timeout=2.0) as conn:
                row = conn.execute("SELECT security FROM systems WHERE id = ?", (system_id,)).fetchone()
                if row:
                    self._sys_sec_cache[system_id] = float(row[0])
                    return float(row[0])
        except Exception:
            pass
        return None

    def _hop_sec_info(self, h: Dict[str, Any]) -> Tuple[str, Optional[float]]:
        s_sec = h.get("start_sec")
        e_sec = h.get("end_sec")
        m_sec = h.get("min_sec")
        if s_sec is not None and e_sec is not None and m_sec is not None:
            return f"{s_sec:.1f}-{e_sec:.1f} (lowest {m_sec:.1f})", float(m_sec)
        h_single = {k: v for k, v in h.items() if k != "path_legs"} if "path_legs" in h else h
        sys_ids, _ = self._sys_graph.extract_route_systems(
            [h_single], min_security=self._current_min_sec()
        )
        if sys_ids:
            secs = [self._sys_graph.system_info(sid)[1] for sid in sys_ids]
            s_sec = secs[0]
            e_sec = secs[-1]
            m_sec = min(secs)
            return f"{s_sec:.1f}-{e_sec:.1f} (lowest {m_sec:.1f})", m_sec
        s_sec = self._get_sys_sec(h.get("system_id", 0))
        e_sec = self._get_sys_sec(h.get("dest_system_id", 0))
        if s_sec is not None and e_sec is not None:
            m_sec = min(s_sec, e_sec)
            return f"{s_sec:.1f}-{e_sec:.1f}", m_sec
        return "-", None

    def _format_hop_sec(self, h: Dict[str, Any]) -> str:
        return self._hop_sec_info(h)[0]

    def _load_system_names(self) -> List[str]:
        if not SDE_DB_PATH.exists():
            return ["Jita", "Amarr", "Dodixie", "Rens", "Hek"]
        try:
            with sqlite3.connect(str(SDE_DB_PATH), timeout=3.0) as conn:
                rows = conn.execute("SELECT name FROM systems ORDER BY name").fetchall()
                return [r[0] for r in rows] if rows else ["Jita", "Amarr", "Dodixie", "Rens", "Hek"]
        except Exception:
            return ["Jita", "Amarr", "Dodixie", "Rens", "Hek"]

    def _on_system_key(self, event) -> None:
        if event.keysym in ("Up", "Down", "Return", "Escape", "Tab"):
            return
        query = self.v_system.get().strip().lower()
        if not query:
            self._hide_autocomplete()
            return
        if not self._system_names:
            self._system_names = self._load_system_names()
        starts = [s for s in self._system_names if s.lower().startswith(query)]
        contains = [s for s in self._system_names if query in s.lower() and not s.lower().startswith(query)]
        matches = (starts + contains)[:10]
        if not matches:
            self._hide_autocomplete()
            return

        if self._ac_popup is None or not self._ac_popup.winfo_exists():
            pop = tk.Toplevel(self.root)
            pop.wm_overrideredirect(True)
            pop.attributes("-topmost", True)
            lb = tk.Listbox(
                pop,
                bg="#18202a",
                fg="#e6edf3",
                selectbackground="#1f6feb",
                selectforeground="#ffffff",
                highlightthickness=1,
                highlightcolor="#30363d",
                font=("Segoe UI", 9),
                activestyle="none",
            )
            lb.pack(fill=tk.BOTH, expand=True)
            lb.bind("<ButtonRelease-1>", self._on_ac_click)
            lb.bind("<Return>", self._on_system_accept)
            self._ac_popup = pop
            self._ac_list = lb

        self._ac_list.delete(0, tk.END)
        for m in matches:
            self._ac_list.insert(tk.END, m)
        self._ac_list.selection_set(0)

        x = self.ent_system.winfo_rootx()
        y = self.ent_system.winfo_rooty() + self.ent_system.winfo_height()
        h = min(len(matches), 10) * 20 + 4
        self._ac_popup.geometry(f"180x{h}+{x}+{y}")
        self._ac_popup.deiconify()

    def _on_system_down(self, _evt=None):
        if self._ac_popup and self._ac_popup.winfo_exists() and self._ac_list:
            cur = self._ac_list.curselection()
            idx = (cur[0] + 1) if cur else 0
            if idx < self._ac_list.size():
                self._ac_list.selection_clear(0, tk.END)
                self._ac_list.selection_set(idx)
                self._ac_list.see(idx)
            return "break"

    def _on_system_accept(self, _evt=None):
        if self._ac_popup and self._ac_popup.winfo_exists() and self._ac_list:
            cur = self._ac_list.curselection()
            if cur:
                val = self._ac_list.get(cur[0])
                self.v_system.set(val)
                self.ent_system.icursor(tk.END)
                self._hide_autocomplete()
                return "break"

    def _on_ac_click(self, _evt=None) -> None:
        if self._ac_list:
            cur = self._ac_list.curselection()
            if cur:
                self.v_system.set(self._ac_list.get(cur[0]))
                self.ent_system.icursor(tk.END)
        self._hide_autocomplete()

    def _hide_autocomplete(self) -> None:
        if self._ac_popup and self._ac_popup.winfo_exists():
            self._ac_popup.withdraw()

    def _show_toast(self, msg: str, color: str = "#3fb950") -> None:
        self.lbl_toast.config(text=msg, foreground=color)
        self.root.after(4000, lambda: self.lbl_toast.config(text=""))

    def on_sso_login(self) -> None:
        cid = self.cfg.sso_client_id.strip()
        if not cid:
            cid = simpledialog.askstring(
                "EVE SSO Client ID",
                "Enter your EVE Developer App Client ID\n"
                "(Callback URL must be: http://localhost:13370/callback\n"
                "Scope: esi-ui.open_window.v1):",
                parent=self.root,
            )
            if not cid or not cid.strip():
                return
            cid = cid.strip()
            self.cfg.sso_client_id = cid
            save_config(self.cfg)

        self._show_toast("Opening browser for EVE SSO...", "#58a6ff")

        def _done(res: dict):
            def _ui():
                if res.get("ok"):
                    self.cfg.sso_access_token = res["access_token"]
                    self.cfg.sso_refresh_token = res.get("refresh_token", "")
                    self.cfg.sso_expires_at = res.get("expires_at", 0)
                    self.cfg.sso_character_name = res.get("character_name", "EVE Pilot")
                    save_config(self.cfg)
                    self.btn_sso.config(text=f"EVE: {self.cfg.sso_character_name}")
                    self._show_toast(res["msg"], "#3fb950")
                else:
                    messagebox.showerror("EVE SSO Login Failed", res.get("msg", "Unknown error"))
            self.root.after(0, _ui)

        start_sso_pkce_login(cid, callback_port=13370, on_done=_done)

    def on_hop_click(self, event) -> None:
        row_id = self.tree_hop.identify_row(event.y)
        col_id = self.tree_hop.identify_column(event.x)
        if not row_id or not col_id:
            return
        try:
            hop_idx = int(row_id)
            col_num = int(col_id.replace("#", ""))
        except ValueError:
            return
        if hop_idx < 0 or hop_idx >= len(self._current_hops):
            return
        hop = self._current_hops[hop_idx]
        single_hop = dict(hop)
        single_hop.pop("path_legs", None)
        self._update_route_security([single_hop], scope_label=f"Hop {hop_idx + 1}")

        # #2 = Buy Station, #3 = Sell Station, #6 = Qty -> copy to clipboard
        if col_num in (2, 3, 6):
            if col_num == 2:
                val = hop.get("station_name") or f"Station {hop['location_id']}"
            elif col_num == 3:
                val = hop.get("dest_station_name") or f"Station {hop['dest_location_id']}"
            else:
                val = str(hop["units"])
            self.root.clipboard_clear()
            self.root.clipboard_append(val)
            self.root.update()
            self._show_toast(f'Copied "{val}" to clipboard')
            return

        # #5 = Item -> Open Market in EVE (or prompt SSO login + copy item name)
        if col_num == 5:
            type_id = hop["type_id"]
            type_name = hop["type_name"]
            self.root.clipboard_clear()
            self.root.clipboard_append(type_name)
            self.root.update()

            def _bg():
                ok, msg = open_market_in_eve(type_id, self.cfg)
                def _ui():
                    if ok:
                        self._show_toast(f"Opened {type_name} in EVE Market")
                    elif msg == "not_logged_in":
                        self._show_toast(f'Copied "{type_name}" (login EVE SSO to open in-game)', "#d29922")
                    else:
                        self._show_toast(msg, "#f85149")
                self.root.after(0, _ui)

            threading.Thread(target=_bg, daemon=True).start()

    def _tree_map(self) -> Dict[str, ttk.Treeview]:
        return {
            "hop": self.tree_hop,
            "shop": self.tree_shop,
            "sec": self.tree_sec,
            "rt": self.tree_rt,
            "scr": self.tree_scr,
        }

    def _bind_tree_column_saves(self) -> None:
        for tree in self._tree_map().values():
            tree.bind("<ButtonRelease-1>", lambda _e: self._schedule_save_window_state(), add="+")

    def _restore_pane_sashes(self, done: bool = True) -> None:
        try:
            self.root.update_idletasks()
            if self.cfg.main_sashes:
                parts = [int(x) for x in self.cfg.main_sashes.split(",") if x.strip()]
                for idx in range(len(parts) - 1, -1, -1):
                    if parts[idx] > 0:
                        self.main_pane.sashpos(idx, parts[idx])
                self.root.update_idletasks()
                for idx, pos in enumerate(parts):
                    if pos > 0:
                        self.main_pane.sashpos(idx, pos)
            if self.cfg.mid_sash and int(self.cfg.mid_sash) > 0:
                self.mid_pane.sashpos(0, int(self.cfg.mid_sash))
            if isinstance(self.cfg.column_widths, dict):
                for name, tree in self._tree_map().items():
                    widths = self.cfg.column_widths.get(name)
                    if not isinstance(widths, dict):
                        continue
                    valid_cols = set(tree["columns"])
                    for col, w in widths.items():
                        if col in valid_cols and isinstance(w, (int, float)) and int(w) >= 15:
                            tree.column(col, width=int(w))
        except Exception:
            pass
        finally:
            if done:
                self._restoring_layout = False

    def _on_window_configure(self, event) -> None:
        if event.widget is not self.root or self._restoring_layout:
            return
        self._schedule_save_window_state()

    def _schedule_save_window_state(self) -> None:
        if self._restoring_layout:
            return
        if self._win_save_after_id is not None:
            try:
                self.root.after_cancel(self._win_save_after_id)
            except Exception:
                pass
        self._win_save_after_id = self.root.after(500, self._save_window_state)

    def _save_window_state(self) -> None:
        self._win_save_after_id = None
        try:
            state = self.root.state()
            is_zoomed = state == "zoomed"
            self.cfg.window_maximized = is_zoomed
            if state == "normal":
                self.cfg.window_geometry = self.root.geometry()
            try:
                s0 = self.main_pane.sashpos(0)
                s1 = self.main_pane.sashpos(1)
                if s0 > 0 and s1 > s0:
                    self.cfg.main_sashes = f"{s0},{s1}"
            except Exception:
                pass
            try:
                ms = self.mid_pane.sashpos(0)
                if ms > 0:
                    self.cfg.mid_sash = ms
            except Exception:
                pass
            try:
                col_map: Dict[str, Dict[str, int]] = {}
                for name, tree in self._tree_map().items():
                    col_map[name] = {c: int(tree.column(c, "width")) for c in tree["columns"]}
                self.cfg.column_widths = col_map
            except Exception:
                pass
            save_config(self.cfg)
        except Exception:
            pass

    def _on_close(self) -> None:
        self._save_window_state()
        self._stop_polling.set()
        self.root.destroy()

    def _bg_poll_loop(self) -> None:
        while not self._stop_polling.is_set():
            try:
                self._poll_status_bg()
                self._poll_logs_bg(force=False)
            except Exception:
                pass
            self._stop_polling.wait(2.0)

    def _poll_status_bg(self) -> None:
        pid = get_watcher_pid()
        if pid is not None:
            ram_str = ""
            try:
                mem_mb = psutil.Process(pid).memory_info().rss / (1024 * 1024)
                ram_str = f" | {mem_mb:.1f} MB RAM"
            except Exception:
                pass

            info = send_watcher_cmd("PING", timeout=0.5)
            status_extra = ""
            is_scanning = False
            need_refresh = False
            if info:
                try:
                    d = json.loads(info)
                    is_scanning = bool(d.get("scanning"))
                    last_ts = int(d.get("last_scan_ts") or 0)
                    if (self._was_scanning and not is_scanning) or (
                        last_ts > 0 and last_ts != self._last_known_scan_ts
                    ):
                        self._last_known_scan_ts = last_ts
                        need_refresh = True
                    self._was_scanning = is_scanning

                    if is_scanning:
                        status_extra = self._latest_log_status() or "Scanning ESI markets now..."
                    elif d.get("next_scan_ts"):
                        rem = max(0, int(d["next_scan_ts"] - datetime.datetime.now().timestamp()))
                        mins, secs = divmod(rem, 60)
                        status_extra = f"Next scan in {mins:02d}:{secs:02d}"
                except Exception:
                    pass

            state = (True, pid, ram_str, is_scanning, status_extra)
            if state != self._last_ui_state or need_refresh:
                self._last_ui_state = state
                self.root.after(0, lambda s=state, nr=need_refresh: self._apply_status_ui(s, nr))
        else:
            self._was_scanning = False
            state = (False, None, "", False, "")
            if state != self._last_ui_state:
                self._last_ui_state = state
                self.root.after(0, lambda s=state: self._apply_status_ui(s, False))

    def _latest_log_status(self) -> str:
        if not LOG_PATH.exists():
            return ""
        try:
            size = LOG_PATH.stat().st_size
            with open(LOG_PATH, "rb") as f:
                if size > 2048:
                    f.seek(-2048, os.SEEK_END)
                lines = f.read().decode("utf-8", errors="replace").strip().splitlines()
            if lines:
                last = lines[-1]
                idx = last.find("] ")
                return last[idx + 2:] if idx != -1 else last
        except Exception:
            pass
        return ""

    def _apply_status_ui(self, state: tuple, need_refresh: bool) -> None:
        running, pid, ram_str, is_scanning, status_extra = state
        if running:
            self.btn_force.config(
                text="Scanning..." if is_scanning else "Force Scan Now",
                state=tk.DISABLED if is_scanning else tk.NORMAL,
            )
            self.lbl_status.config(text=f"Watcher: RUNNING (PID {pid}{ram_str})", style="StatusOK.TLabel")
            self.lbl_countdown.config(text=status_extra)
            self.btn_kill.config(text="Kill Watcher", style="Danger.TButton")
            if need_refresh:
                self.refresh_data()
        else:
            self.btn_force.config(text="Force Scan Now", state=tk.NORMAL)
            self.lbl_status.config(text="Watcher: STOPPED", style="StatusStop.TLabel")
            self.lbl_countdown.config(text="")
            self.btn_kill.config(text="Start Watcher", style="Accent.TButton")

    def _poll_status(self) -> None:
        threading.Thread(target=self._poll_status_bg, daemon=True).start()

    def _poll_logs_bg(self, force: bool = False) -> None:
        if not LOG_PATH.exists():
            return
        try:
            size = LOG_PATH.stat().st_size
            if force or size != self._last_log_size:
                self._last_log_size = size
                with open(LOG_PATH, "rb") as f:
                    if size > 65536:
                        f.seek(-65536, os.SEEK_END)
                    text = f.read().decode("utf-8", errors="replace")
                self.root.after(0, lambda t=text: self._apply_logs_ui(t))
        except Exception:
            pass

    def _apply_logs_ui(self, text: str) -> None:
        self.txt_log.config(state=tk.NORMAL)
        self.txt_log.delete("1.0", tk.END)
        self.txt_log.insert(tk.END, text)
        if self.v_autoscroll.get():
            self.txt_log.see(tk.END)
        self.txt_log.config(state=tk.DISABLED)

    def _poll_logs(self, force: bool = False) -> None:
        threading.Thread(target=lambda: self._poll_logs_bg(force=force), daemon=True).start()

    def on_clear_log(self) -> None:
        try:
            LOG_PATH.write_text("", encoding="utf-8")
            self._last_log_size = 0
            self._poll_logs(force=True)
        except Exception as e:
            messagebox.showerror("Error", str(e))


def main() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    EveRouteWatcherGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
