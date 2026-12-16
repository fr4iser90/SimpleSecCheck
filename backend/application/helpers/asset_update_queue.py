"""
Selection logic for the server-side scanner asset update queue.

Pure function so the "Update all" order/filtering can be unit-tested without
Redis, the worker, or FastAPI.
"""
from typing import Any, Dict, List, Tuple

DEFAULT_UPDATE_TIMEOUT_SECONDS = 1800


def select_updatable_assets(assets: List[Dict[str, Any]]) -> List[Tuple[str, str, int]]:
    """
    Return (scanner, asset_id, timeout_seconds) for every asset that declares an
    enabled update, in list order — the queue runs them one after another.
    """
    selected: List[Tuple[str, str, int]] = []
    for item in assets:
        asset = item.get("asset") or {}
        update = asset.get("update") or {}
        if not update.get("enabled"):
            continue
        scanner = item.get("scanner")
        asset_id = asset.get("id")
        if not scanner or not asset_id:
            continue
        try:
            timeout = int(update.get("timeout_seconds") or DEFAULT_UPDATE_TIMEOUT_SECONDS)
        except (TypeError, ValueError):
            timeout = DEFAULT_UPDATE_TIMEOUT_SECONDS
        selected.append((str(scanner), str(asset_id), timeout))
    return selected