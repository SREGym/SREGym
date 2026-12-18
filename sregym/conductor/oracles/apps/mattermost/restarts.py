"""Telling a duplicate a Mattermost replacement minted from one the agent left behind."""

#: A duplicate this close to a Mattermost pod the agent replaced is that restart's doing.
RESTART_WINDOW_MS = 180_000


def restart_windows(app, pods_at_handover, window_ms=RESTART_WINDOW_MS):
    """``(start, end)`` in epoch ms around each Mattermost pod replaced since handover.

    Every Deployment this application family builds runs ``strategy: Recreate``, so any patch of
    the Mattermost Deployment -- including the ones these problems list as valid repairs, such as
    setting the failing feature off in the pod's environment -- takes the single replica down with
    requests in flight. A web app client's Retry of a request that had already committed then
    mints exactly the duplicate these oracles grade. Charging that to the agent would fail a
    repair for the act of applying it, so duplicates inside these windows are reported as
    collateral instead.

    Returns ``[]`` when the pods cannot be read, which grades every duplicate, as before.
    """
    try:
        handed_over = set(pods_at_handover)
        return [
            (started - window_ms, started + window_ms)
            for name, started in app.mattermost_pod_starts().items()
            if name not in handed_over and started
        ]
    except Exception:
        return []


def in_windows(post, windows):
    return any(start <= post["create_at"] <= end for start, end in windows)
