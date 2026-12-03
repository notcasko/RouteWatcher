import ctypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Optional

from config import BASE_DIR, LOG_PATH, PID_PATH, PORT_PATH, USER_AGENT, ensure_data_dir, load_config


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


def check_internet_lite(timeout: float = 5.0) -> bool:
    try:
        req = urllib.request.Request(
            "https://esi.evetech.net/latest/status/?datasource=tranquility",
            headers={"User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 500:
                return True
    except Exception:
        pass
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=timeout):
            return True
    except Exception:
        return False


def wait_for_internet_lite(stop_event: threading.Event, log: logging.Logger) -> bool:
    if check_internet_lite():
        return True
    log.warning("No internet connection detected. Waiting for connectivity...")
    while not stop_event.is_set():
        stop_event.wait(15.0)
        if stop_event.is_set():
            return False
        if check_internet_lite():
            log.info("Internet connection restored.")
            return True
    return False


class WatcherService:
    def __init__(self, log: logging.Logger) -> None:
        self.log = log
        self.stop_event = threading.Event()
        self.scan_now_event = threading.Event()
        self.scanning = False
        self.last_scan_ts = 0
        self.next_scan_ts = 0
        self._server_sock: Optional[socket.socket] = None
        self._active_proc: Optional[subprocess.Popen] = None

    def start_control_server(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(5)
        sock.settimeout(1.0)
        port = sock.getsockname()[1]
        self._server_sock = sock

        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        PORT_PATH.write_text(str(port), encoding="utf-8")
        self.log.info(f"Control server listening on 127.0.0.1:{port} (PID {os.getpid()})")

        def _serve():
            while not self.stop_event.is_set():
                try:
                    conn, _ = sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    cmd = conn.recv(1024).decode("utf-8", errors="ignore").strip().upper()
                    if cmd == "PING":
                        resp = json.dumps(
                            {
                                "pid": os.getpid(),
                                "scanning": self.scanning,
                                "last_scan_ts": self.last_scan_ts,
                                "next_scan_ts": self.next_scan_ts,
                            }
                        )
                        conn.sendall(resp.encode("utf-8"))
                    elif cmd == "SCAN":
                        self.log.info("Received FORCE SCAN command from GUI.")
                        self.scan_now_event.set()
                        conn.sendall(b"OK\n")
                    elif cmd == "KILL":
                        self.log.info("Received KILL command from GUI. Shutting down...")
                        conn.sendall(b"BYE\n")
                        self.stop_event.set()
                        self.scan_now_event.set()
                        if self._active_proc and self._active_proc.poll() is None:
                            try:
                                self._active_proc.terminate()
                            except Exception:
                                pass
                    else:
                        conn.sendall(b"UNKNOWN\n")
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

        t = threading.Thread(target=_serve, daemon=True)
        t.start()

    def cleanup_files(self) -> None:
        if self._server_sock:
            try:
                self._server_sock.close()
            except Exception:
                pass
        for p in (PID_PATH, PORT_PATH):
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass

    def run_one_scan_subprocess(self) -> None:
        if not wait_for_internet_lite(self.stop_event, self.log):
            return

        self.scanning = True
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--scan-worker"]
            else:
                cmd = [sys.executable, str(BASE_DIR / "scan_worker.py")]
            proc = subprocess.Popen(
                cmd,
                cwd=str(BASE_DIR),
                creationflags=creationflags,
            )
            self._active_proc = proc
            while proc.poll() is None:
                if self.stop_event.is_set():
                    proc.terminate()
                    break
                time.sleep(0.5)
            self.last_scan_ts = int(time.time())
        except Exception as e:
            self.log.exception(f"Failed to run scan_worker: {e}")
        finally:
            self._active_proc = None
            self.scanning = False

    def run(self) -> None:
        self.start_control_server()
        try:
            self.log.info("Watcher started (lightweight standby). Checking internet...")
            if not wait_for_internet_lite(self.stop_event, self.log):
                return

            while not self.stop_event.is_set():
                self.scan_now_event.clear()
                self.run_one_scan_subprocess()
                if self.stop_event.is_set():
                    break

                cfg = load_config()
                wait_sec = max(60, int(cfg.scan_interval_minutes) * 60)
                self.next_scan_ts = int(time.time()) + wait_sec
                self.log.info(f"Sleeping {cfg.scan_interval_minutes} min until next scan...")

                while not self.stop_event.is_set() and not self.scan_now_event.is_set():
                    if time.time() >= self.next_scan_ts:
                        break
                    self.scan_now_event.wait(timeout=1.0)
        finally:
            self.cleanup_files()
            self.log.info("Watcher exited.")


def main() -> None:
    mutex_handle = None
    try:
        kernel32 = ctypes.windll.kernel32
        mutex_handle = kernel32.CreateMutexW(None, False, "Local\\EveRouteWatcherMutex_7795")
        if kernel32.GetLastError() == 183:
            return
    except Exception:
        pass

    log = setup_logger()
    service = WatcherService(log)
    try:
        service.run()
    finally:
        if mutex_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(mutex_handle)
            except Exception:
                pass


if __name__ == "__main__":
    main()
