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
from typing import Any, Dict, List, Optional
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
        self.root = root
        self.root.title("EVE Route Watcher")
        self.root.geometry("1220x800")
        self.root.minsize(1000, 680)

        self.cfg = load_config()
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
        self._stop_polling = threading.Event()
        self._last_ui_state: Optional[tuple] = None

        self._apply_theme()
        self._build_ui()
        self._load_settings_to_ui()
        self.refresh_data()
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
        self._add_field(r1, "Hops:", self.v_min_hops, 3)
        ttk.Label(r1, text="-").pack(side=tk.LEFT, padx=(0, 2))
        ttk.Entry(r1, textvariable=self.v_max_hops, width=3).pack(side=tk.LEFT, padx=(0, 10))

        r2 = ttk.Frame(cfg_frame)
        r2.pack(fill=tk.X, pady=(4, 2))
        ttk.Label(r2, text="Mode:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(
            r2, textvariable=self.v_mode, values=["balanced", "fastest", "safest"], state="readonly", width=10
        ).pack(side=tk.LEFT, padx=(0, 10))
        self._add_field(r2, "Min Sec (0=All, 0.45=HS):", self.v_min_sec, 5)
        self._add_field(r2, "Tax %:", self.v_tax, 5)
        self._add_field(r2, "Broker %:", self.v_broker, 5)
        self._add_field(r2, "Every (min):", self.v_interval, 4)
        ttk.Checkbutton(r2, text="Empty Hops", variable=self.v_empty).pack(side=tk.LEFT, padx=(4, 8))
        ttk.Checkbutton(r2, text="Structures", variable=self.v_structures).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(r2, text="Sound", variable=self.v_sound).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(r2, text="Save Settings", command=self.on_save_settings).pack(side=tk.RIGHT)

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

    def _add_field(self, parent: ttk.Frame, label: str, var: tk.StringVar, width: int) -> None:
        ttk.Label(parent, text=label).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(parent, textvariable=var, width=width).pack(side=tk.LEFT, padx=(0, 10))

    def _build_main_tab(self, parent: ttk.Frame) -> None:
        pane = ttk.PanedWindow(parent, orient=tk.VERTICAL)
        pane.pack(fill=tk.BOTH, expand=True, pady=4)

        # 1st (Top): Hop Details Breakdown
        f_hop = ttk.Frame(pane)
        ttk.Label(
            f_hop,
            text="Selected Route Hop Breakdown  (click Station/Qty to copy | click Item to open in EVE Market)",
            style="Header.TLabel",
        ).pack(anchor=tk.W, pady=(2, 4))
        cols_hop = ("hop", "from_st", "to_st", "sec", "item", "units", "buy", "sell", "profit", "jumps", "empty")
        self.tree_hop = ttk.Treeview(f_hop, columns=cols_hop, show="headings", height=4)
        headings_hop = {
            "hop": ("Hop", 40),
            "from_st": ("Buy Station (copy)", 220),
            "to_st": ("Sell Station (copy)", 220),
            "sec": ("Sec", 145),
            "item": ("Item (open market)", 190),
            "units": ("Qty (copy)", 75),
            "buy": ("Buy ISK", 95),
            "sell": ("Sell ISK", 95),
            "profit": ("Hop Profit", 100),
            "jumps": ("Jumps", 55),
            "empty": ("Empty", 55),
        }
        for c, (txt, w) in headings_hop.items():
            self.tree_hop.heading(c, text=txt)
            self.tree_hop.column(c, width=w, anchor=tk.E if c in ("hop", "units", "buy", "sell", "profit", "jumps", "empty") else tk.W)
        self.tree_hop.bind("<ButtonRelease-1>", self.on_hop_click)
        self.tree_hop.pack(fill=tk.BOTH, expand=True)
        pane.add(f_hop, weight=2)

        # 2nd: Route Security & Ship Kills
        f_sec = ttk.Frame(pane)
        hdr_sec = ttk.Frame(f_sec)
        hdr_sec.pack(fill=tk.X, pady=(4, 4))
        ttk.Label(
            hdr_sec,
            text="Route Security & Ship Kills (3h / 12h / 48h)",
            style="Header.TLabel",
        ).pack(side=tk.LEFT)
        self.lbl_sec_summary = ttk.Label(
            hdr_sec,
            text="Select a route to inspect security & ship kills.",
            foreground="#c9d1d9",
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_sec_summary.pack(side=tk.LEFT, padx=(14, 0))
        ttk.Button(
            hdr_sec, text="Refresh Kills", command=self.on_refresh_route_kills
        ).pack(side=tk.RIGHT)
        self.btn_sec_full = ttk.Button(
            hdr_sec, text="Full Route", command=self.on_show_full_route_kills, state=tk.DISABLED
        )
        self.btn_sec_full.pack(side=tk.RIGHT, padx=(0, 6))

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
        pane.add(f_sec, weight=1)

        # 3rd (Bottom): Routes
        f_rt = ttk.Frame(pane)
        hdr_rt = ttk.Frame(f_rt)
        hdr_rt.pack(fill=tk.X, pady=(4, 4))
        self.lbl_routes_hdr = ttk.Label(hdr_rt, text="Routes", style="Header.TLabel")
        self.lbl_routes_hdr.pack(side=tk.LEFT)
        ttk.Button(hdr_rt, text="Best All-Time (>= Threshold)", command=self.show_all_best_profit).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(hdr_rt, text="Best ISK/Jump All-Time", command=self.show_all_best_ppj).pack(side=tk.RIGHT)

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
                include_structures=bool(self.v_structures.get()),
                notify_sound=bool(self.v_sound.get()),
                sso_client_id=self.cfg.sso_client_id,
                sso_access_token=self.cfg.sso_access_token,
                sso_refresh_token=self.cfg.sso_refresh_token,
                sso_expires_at=self.cfg.sso_expires_at,
                sso_character_name=self.cfg.sso_character_name,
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
        self.current_routes = get_routes_for_screening(screening_id)
        self.lbl_routes_hdr.config(text=f"Routes for Screening #{screening_id} ({len(self.current_routes)})")
        self._render_routes()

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

    def _render_routes(self) -> None:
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
        self.tree_hop.delete(*self.tree_hop.get_children())
        self._update_route_security([])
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
        if self.current_routes:
            self.tree_rt.selection_set("0")
            self.on_select_route()

    def on_select_route(self, _evt=None) -> None:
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
            sec_str = self._format_hop_sec(h)
            self.tree_hop.insert(
                "",
                tk.END,
                iid=str(i - 1),
                values=(
                    i,
                    h.get("station_name") or f"Station {h['location_id']}",
                    h.get("dest_station_name") or f"Station {h['dest_location_id']}",
                    sec_str,
                    h["type_name"],
                    h["units"],
                    f"{h['buy_price']:,.2f}",
                    f"{h['sell_price']:,.2f}",
                    f"{format_isk(h['profit'])} ISK",
                    h["jumps"],
                    h["empty_jumps"],
                ),
            )
        self._update_route_security(hops)

    def on_refresh_route_kills(self) -> None:
        if self._sec_hops:
            self._update_route_security(self._sec_hops, force=True, scope_label=self._sec_scope_label)

    def on_show_full_route_kills(self) -> None:
        if self._current_hops:
            self._update_route_security(self._current_hops)

    def _update_route_security(
        self, hops: List[Dict[str, Any]], force: bool = False, scope_label: str = ""
    ) -> None:
        self._sec_req_id += 1
        req_id = self._sec_req_id
        self._sec_hops = list(hops)
        self._sec_scope_label = scope_label
        self.btn_sec_full.config(state=tk.NORMAL if scope_label and self._current_hops else tk.DISABLED)
        self.tree_sec.delete(*self.tree_sec.get_children())

        if not hops:
            self.lbl_sec_summary.config(text="Select a route to inspect security & ship kills.")
            return

        sys_ids, total_jumps = self._sys_graph.extract_route_systems(
            hops, min_security=self.cfg.min_route_security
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

        prefix = f"[{scope_label}]  " if scope_label else ""
        summary = (
            f"{prefix}{total_jumps} jumps ({' / '.join(sys_parts)})  |  "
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

    def _format_hop_sec(self, h: Dict[str, Any]) -> str:
        s_sec = h.get("start_sec")
        e_sec = h.get("end_sec")
        m_sec = h.get("min_sec")
        if s_sec is not None and e_sec is not None and m_sec is not None:
            return f"{s_sec:.1f}-{e_sec:.1f} (lowest {m_sec:.2f})"
        s_sec = self._get_sys_sec(h.get("system_id", 0))
        e_sec = self._get_sys_sec(h.get("dest_system_id", 0))
        if s_sec is not None and e_sec is not None:
            return f"{s_sec:.1f}-{e_sec:.1f}"
        return "-"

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
        self._update_route_security([hop], scope_label=f"Hop {hop_idx + 1}")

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

    def _on_close(self) -> None:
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
