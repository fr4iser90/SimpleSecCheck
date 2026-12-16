"""
Asset cache freshness — shared between the scanner (registration-time metadata)
and the worker (asset API), so both report age from the same filesystem logic.
"""
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional


def get_asset_last_updated(path: str) -> Optional[Dict[str, Any]]:
    """
    Get last updated timestamp for an asset by checking filesystem.

    Returns dict with updated_at (ISO string), age_seconds, and age_human,
    or None if asset path doesn't exist or can't be read.
    """
    try:
        asset_path = Path(path)
        if not asset_path.exists():
            return None

        # Get mtime of directory or newest file in directory
        if asset_path.is_file():
            mtime = asset_path.stat().st_mtime
        elif asset_path.is_dir():
            # Find newest file in directory (recursive). rglob silently skips
            # directories it cannot read (e.g. a 0700 grype schema dir created
            # by the update job), so also consider the directory's own mtime —
            # it changes whenever entries are added or removed (e.g. when a new
            # schema dir appears), keeping the age honest.
            newest_mtime = 0
            try:
                for file_path in asset_path.rglob("*"):
                    if file_path.is_file():
                        file_mtime = file_path.stat().st_mtime
                        if file_mtime > newest_mtime:
                            newest_mtime = file_mtime
                mtime = max(newest_mtime, asset_path.stat().st_mtime)
            except (PermissionError, OSError) as e:
                raise ValueError(f"Cannot read asset files in {asset_path}: {e}")
        else:
            return None

        # Calculate age
        updated_at = datetime.fromtimestamp(mtime)
        now = datetime.now()
        age_delta = now - updated_at
        age_seconds = int(age_delta.total_seconds())

        # Format human-readable age
        if age_seconds < 60:
            age_human = f"{age_seconds}s ago"
        elif age_seconds < 3600:
            age_human = f"{age_seconds // 60}m ago"
        elif age_seconds < 86400:
            age_human = f"{age_seconds // 3600}h ago"
        elif age_seconds < 604800:
            age_human = f"{age_seconds // 86400}d ago"
        else:
            age_human = f"{age_seconds // 604800}w ago"

        return {
            "updated_at": updated_at.isoformat(),
            "age_seconds": age_seconds,
            "age_human": age_human
        }
    except Exception:
        # If anything fails, return None (asset not found or can't be read)
        return None