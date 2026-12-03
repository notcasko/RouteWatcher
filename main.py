import sys


def main() -> int:
    args = set(sys.argv[1:])
    if "--daemon" in args:
        import watcher
        watcher.main()
        return 0
    if "--scan-worker" in args:
        import scan_worker
        return scan_worker.main()
    import gui
    gui.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
