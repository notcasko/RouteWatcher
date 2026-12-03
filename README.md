# EVE Route Watcher

Lightweight Windows route scanner and alert app for EVE Online.

![EVE Route Watcher](assets/screenshot.jpg)

## Quick Start
1. Double-click **`EveRouteWatcher.exe`** to open the app.
2. Click **Start Watcher** (or **Force Scan Now**) to begin scanning in the background.
3. Check **Run on Windows Startup** if you want the background scanner to start automatically when Windows boots.

## Features
- **Background Scanning**: Runs invisibly in the background (~26 MB standby RAM), waits for internet on startup, and scans every **25 minutes** (configurable).
- **Windows Notifications**: Sends a Windows notification with sound whenever a route meets or exceeds your **Min Profit** threshold (default **20M ISK**).
- **Route & Screening History**: View past screenings, best all-time profits, best ISK/jump, and hop-by-hop breakdowns.
- **Quick Copy & In-Game Market**:
  - Click **Buy System**, **Sell System**, **Buy Station**, **Sell Station**, or **Qty** in the hop breakdown to copy it to your clipboard.
  - Click **Item** to open its market window in your running EVE client (after logging in once via **EVE SSO Login**).
- **Portable Data**: All settings, logs, and scan history are stored in the `data/` folder next to `EveRouteWatcher.exe`.

