# EVE Route Watcher

Lightweight Windows background route scanner and native Tkinter GUI for EVE Online, based on the Route scanner in `Eve-flipper-master`.

![EVE Route Watcher](assets/screenshot.jpg)

## What It Does
- **Invisible Background Scanning**: Runs via `pythonw.exe` (`watcher.py`) with no console window (~26 MB standby RAM), waits for internet connectivity on startup, and scans every **25 minutes** using a short-lived worker (`scan_worker.py`) that exits after each scan to release memory.
- **Order-Book Route Engine**: Builds a compact SQLite SDE cache (`data/sde_cache.db`) and streams live ESI market orders across the nearest 12 regions to find 1–2 hop routes with VWAP order-book slippage simulation, empty hops, and balanced mode sorting.
- **Windows Notifications**: Sends a Windows toast notification with sound whenever a route has top-book profit **≥ 20M ISK** (configurable).
- **Native GUI (`gui.py`)**:
  - View **Past Screenings**, **Best All-Time**, and **Best ISK/Jump** routes, plus hop-by-hop breakdowns and live **Watcher Logs**.
  - **Force Scan Now**, **Kill / Start Watcher**, **Run on Windows Startup** toggle, and editable filters (System with autocomplete, optional Station filter, Cargo m³, Margin %, Min Profit, Hops, Mode, Security, Structures, Tax/Broker fees, Interval).
  - Click **Buy/Sell System** in the hop breakdown to copy it to clipboard; click **Item** to open the in-game market window via EVE SSO (`esi-ui.open_window.v1`).

## Quick Start
- **Open GUI**: Double-click `open_gui.vbs` (or run `pythonw.exe gui.py`).
- **Start Watcher Invisibly**: Double-click `start_watcher.vbs` (or click **Start Watcher** / **Force Scan Now** in the GUI).
