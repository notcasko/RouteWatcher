import logging
import threading


def format_isk(val: float) -> str:
    if val >= 1_000_000_000:
        return f"{val / 1_000_000_000:.2f}B"
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000:.1f}K"
    return f"{val:.0f}"


def send_route_notification(
    qualifying_count: int,
    best_route: dict,
    system_name: str,
    play_sound: bool = True,
    log: logging.Logger = None,
) -> None:
    top_profit = format_isk(best_route["total_profit"])
    ppj = format_isk(best_route["profit_per_jump"])
    hops = best_route["hops"]
    if hops and isinstance(hops[0].get("path_legs"), list):
        legs = hops[0]["path_legs"]
        sys_names = {}
        for h in hops:
            sys_names[h["system_id"]] = h["system_name"]
            sys_names[h["dest_system_id"]] = h["dest_system_name"]
        path_str = " -> ".join(
            [sys_names.get(leg[0], str(leg[0])) for leg in legs]
            + ([sys_names.get(legs[-1][1], str(legs[-1][1]))] if legs else [])
        )
    else:
        path_str = " -> ".join(
            [h["system_name"] for h in hops] + ([hops[-1]["dest_system_name"]] if hops else [])
        )
    shown_items = hops[:4]
    items_str = ", ".join(f"{h['type_name']} x{h['units']}" for h in shown_items)
    if len(hops) > 4:
        items_str += f" (+{len(hops) - 4} more)"

    title = f"EVE Route: {top_profit} ISK ({qualifying_count} found from {system_name})"
    body = (
        f"{path_str} ({best_route['total_jumps']}j, {ppj} ISK/j)\n"
        f"{items_str}"
    )

    def _run():
        try:
            from win11toast import notify as win_notify

            kwargs = {}
            if play_sound:
                kwargs["audio"] = "ms-winsoundevent:Notification.Default"
            else:
                kwargs["audio"] = {"silent": "true"}

            win_notify(title, body, app_id="EVE Route Watcher", **kwargs)
        except Exception as e:
            if log:
                log.warning(f"win11toast failed ({e}), falling back to winsound")
            if play_sound:
                try:
                    import winsound
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                except Exception:
                    pass

    t = threading.Thread(target=_run, daemon=True)
    t.start()
