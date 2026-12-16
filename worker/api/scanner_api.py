"""
Worker API for Scanner Discovery

Provides HTTP API for backend to query available scanners.
Worker reads scanners from database (scanner writes directly to DB).
"""
import json
import asyncio
import time
import os
import re
from pathlib import Path
from typing import List, Dict, Any, Optional
from datetime import datetime
from fastapi import APIRouter, HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
import docker.errors

from shared.asset_freshness import get_asset_last_updated
from worker.infrastructure.docker_adapter import DockerAdapter
from worker.infrastructure.logging_config import get_logger
from worker.infrastructure.database_adapter import PostgreSQLAdapter

logger = get_logger("worker.api.scanner")
router = APIRouter(prefix="/api/scanners", tags=["scanners"])

# Global database adapter (set by init_router)
_database_adapter: Optional[PostgreSQLAdapter] = None

# Cache for scanner list with TTL
_scanner_cache: Optional[List[Dict[str, Any]]] = None
_cache_timestamp: Optional[float] = None
_cache_lock = asyncio.Lock()  # Lock to prevent race conditions when fetching scanners

# Cache TTL in seconds (default: 1 hour, configurable via env var)
CACHE_TTL_SECONDS = int(os.getenv("SCANNER_CACHE_TTL_SECONDS", "3600"))  # 1 hour default

ASSET_UPDATE_PREFIX = "asset-update"
CONTAINER_PATH_PLACEHOLDER = "{container_path}"
# {env:NAME} in update commands pulls from the rendered job environment (see
# _render_asset_update_command).
_ENV_PLACEHOLDER_RE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
ASSET_UPDATE_DEFAULT_TIMEOUT_SECONDS = 1800

# docker-compose mounts the repo read-only here (.:/project:ro); the asset host
# tree is readable through it even when the host-side path is not.
PROJECT_MOUNT_PATH = os.environ.get("PROJECT_MOUNT_PATH", "/project")


def _asset_update_timeout(update: Dict[str, Any]) -> int:
    """Per-asset wait window; OWASP's NVD sync needs far more than the default."""
    try:
        seconds = int(update.get("timeout_seconds") or ASSET_UPDATE_DEFAULT_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        seconds = ASSET_UPDATE_DEFAULT_TIMEOUT_SECONDS
    return max(60, min(7200, seconds))


def _render_asset_update_command(
    command: List[Any],
    *,
    container_path: str,
    env_context: Optional[Dict[str, str]] = None,
) -> List[str]:
    """
    Manifest commands carry {container_path} and {env:NAME} placeholders.

    {env:NAME} pulls from the job container's rendered environment (manifest
    `env` plus `env_from_host`). A missing value fails loudly instead of
    silently running the tool unauthenticated — dependency-check 12.x ignores
    NVD_API_KEY in the environment and needs --nvdApiKey on the command line.
    """
    context = env_context or {}
    missing: List[str] = []
    rendered: List[str] = []
    for arg in command:
        text = str(arg).replace(CONTAINER_PATH_PLACEHOLDER, str(container_path))
        for match in _ENV_PLACEHOLDER_RE.finditer(text):
            name = match.group(1)
            if not context.get(name):
                missing.append(name)
        rendered.append(_ENV_PLACEHOLDER_RE.sub(lambda m: str(context.get(m.group(1), "")), text))
    if missing:
        raise ValueError(
            "Update command requires environment variable(s) not set on the worker: "
            + ", ".join(dict.fromkeys(missing))
        )
    return rendered


def _render_asset_update_env(
    env_map: Optional[Dict[str, Any]],
    *,
    container_path: str,
    env_from_host: Optional[List[str]],
) -> Dict[str, str]:
    rendered = {
        str(k): str(v).replace(CONTAINER_PATH_PLACEHOLDER, str(container_path))
        for k, v in (env_map or {}).items()
        if k and v is not None
    }
    for name in env_from_host or []:
        value = os.environ.get(str(name))
        if value:
            rendered[str(name)] = value
    return rendered


def _asset_update_log_path(container_name: str) -> str:
    root = os.environ.get("RESULTS_DIR_CONTAINER", "/app/results")
    return str(Path(root) / "asset-updates" / f"{container_name}.log")


def _persist_asset_update_log(container_name: str, logs_text: str) -> None:
    """Job containers are removed after the run — keep their output somewhere."""
    log_path = _asset_update_log_path(container_name)
    try:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text(logs_text or "", encoding="utf-8", errors="replace")
    except OSError as e:
        logger.warning("Could not persist asset update log %s: %s", log_path, e)


def _safe_remove_container(container) -> None:
    try:
        container.remove(force=True)
    except Exception as e:
        logger.warning("Could not remove asset update container: %s", e)


def _docker_safe_name(*parts: str, prefix: str = ASSET_UPDATE_PREFIX, max_len: int = 63) -> str:
    """Docker container names: [a-zA-Z0-9][a-zA-Z0-9_.-]* , max 63 chars."""
    raw = "-".join(str(p) for p in parts if p)
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "-", raw).strip(".-")
    if not cleaned:
        cleaned = "job"
    if cleaned[0] in "_.-":
        cleaned = f"x{cleaned}"
    name = f"{prefix}-{cleaned}-{int(time.time())}"
    name = re.sub(r"-{2,}", "-", name)
    return name[:max_len].rstrip(".-") or f"{prefix}-{int(time.time())}"


def init_router(database_adapter: PostgreSQLAdapter) -> APIRouter:
    """Initialize router with database adapter."""
    global _database_adapter
    _database_adapter = database_adapter
    return router


async def _check_scanners_table_exists() -> bool:
    """Check if the scanners table exists in the database."""
    if not _database_adapter:
        return False
    
    try:
        async with _database_adapter.get_session() as session:
            result = await session.execute(
                text("SELECT to_regclass(:table_name)"),
                {"table_name": "public.scanners"}
            )
            table_exists = result.scalar() is not None
            return table_exists
    except Exception as e:
        logger.debug(f"Failed to check if scanners table exists: {e}")
        return False


async def _wait_for_database_ready(max_wait_seconds: int = 30, check_interval: float = 1.0) -> bool:
    """
    Wait for database to be ready and writable.
    
    Validates:
    1. Database connection works
    2. Scanners table exists
    3. Can write to database (test insert/delete)
    
    Returns:
        True if database is ready, False if timeout
    """
    if not _database_adapter:
        return False
    
    start_time = time.time()
    
    while time.time() - start_time < max_wait_seconds:
        try:
            # Check connection
            async with _database_adapter.get_session() as session:
                # Check if table exists
                result = await session.execute(
                    text("SELECT to_regclass(:table_name)"),
                    {"table_name": "public.scanners"}
                )
                table_exists = result.scalar() is not None
                
                if not table_exists:
                    logger.debug(f"Scanners table not found, waiting... ({time.time() - start_time:.1f}s)")
                    await asyncio.sleep(check_interval)
                    continue
                
                # Test write capability (try to query - if it works, DB is ready)
                await session.execute(text("SELECT 1 FROM scanners LIMIT 1"))
                await session.commit()
                
                logger.info("Database is ready and writable")
                return True
                
        except Exception as e:
            logger.debug(f"Database not ready yet: {e}, waiting... ({time.time() - start_time:.1f}s)")
            await asyncio.sleep(check_interval)
    
    logger.warning(f"Database not ready after {max_wait_seconds}s")
    return False


async def _get_scanners_from_database() -> List[Dict[str, Any]]:
    """Get scanner list from database. If database is empty, trigger scanner container to populate it."""
    if not _database_adapter:
        raise HTTPException(status_code=503, detail="Database adapter not initialized")
    
    # Check if scanners table exists first
    table_exists = await _check_scanners_table_exists()
    if not table_exists:
        logger.warning("Scanners table does not exist yet, waiting for database initialization...")
        raise HTTPException(
            status_code=503,
            detail="Database tables not initialized yet. Please wait a moment and try again."
        )
    
    try:
        async with _database_adapter.get_session() as session:
            result = await session.execute(text("SELECT * FROM scanners ORDER BY priority"))
            rows = result.fetchall()
            
            # If database is empty OR scanners have no metadata, trigger scanner container to populate it
            needs_refresh = False
            if not rows:
                needs_refresh = True
                logger.info("Database is empty, triggering scanner container to populate scanner list")
            else:
                # Check if any scanner is missing metadata (migration scenario)
                for row in rows:
                    try:
                        scanner_metadata = getattr(row, 'scanner_metadata', None)
                        if scanner_metadata is None or (isinstance(scanner_metadata, str) and scanner_metadata.strip() in ['', '{}', 'null']):
                            needs_refresh = True
                            logger.info("Found scanners without metadata, triggering scanner container to populate metadata")
                            break
                    except AttributeError:
                        needs_refresh = True
                        logger.info("scanner_metadata column missing, triggering scanner container")
                        break
            
            if needs_refresh:
                await _ensure_scanners_loaded()
                # Retry query after refresh
                result = await session.execute(text("SELECT * FROM scanners ORDER BY priority"))
                rows = result.fetchall()
                
                # Verify that scanners were actually written
                if not rows:
                    logger.error("Scanner refresh completed but no scanners found in database")
                    raise HTTPException(
                        status_code=503,
                        detail="Failed to populate scanners. Please try again or check logs."
                    )
            
            scanners = []
            for row in rows:
                # Convert row to dict
                scanner_dict = {
                    "name": row.name,
                    "scan_types": row.scan_types if isinstance(row.scan_types, list) else json.loads(row.scan_types) if row.scan_types else [],
                    "priority": row.priority,
                    "requires_condition": row.requires_condition,
                    "enabled": row.enabled,
                }
                
                # Extract metadata (description, categories, icon, assets)
                # Handle case where scanner_metadata column doesn't exist yet (migration pending)
                try:
                    scanner_metadata = getattr(row, 'scanner_metadata', None)
                    if scanner_metadata is None:
                        metadata = {}
                    elif isinstance(scanner_metadata, dict):
                        metadata = scanner_metadata
                    else:
                        metadata = json.loads(scanner_metadata) if scanner_metadata else {}
                except (AttributeError, KeyError, json.JSONDecodeError):
                    # Column doesn't exist yet or invalid JSON, use empty metadata
                    metadata = {}
                scanner_dict["description"] = metadata.get("description")
                scanner_dict["categories"] = metadata.get("categories", [])
                scanner_dict["icon"] = metadata.get("icon")
                scanner_dict["assets"] = metadata.get("assets", [])
                
                scanners.append(scanner_dict)
            
            logger.info(f"Retrieved {len(scanners)} scanners from database")
            return scanners
            
    except Exception as e:
        logger.error(f"Failed to get scanners from database: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to get scanners from database: {str(e)}"
        )


async def _require_database_ready() -> None:
    """Wait until the database is reachable (raises 503 if not)."""
    if not _database_adapter:
        raise HTTPException(status_code=503, detail="Database adapter not initialized")

    db_ready = await _wait_for_database_ready(max_wait_seconds=30)
    if not db_ready:
        raise HTTPException(
            status_code=503,
            detail="Database not ready after waiting. Please check database connection.",
        )


async def _ensure_scanners_loaded() -> None:
    """
    Ensure scanners are loaded in database (first-time bootstrap only).

    If the scanners table is empty, runs discovery via scanner container.
    Does not re-sync when rows already exist — use refresh_scanners() for that.
    """
    await _require_database_ready()

    # Check if scanners already exist
    async with _database_adapter.get_session() as session:
        result = await session.execute(text("SELECT COUNT(*) FROM scanners"))
        count = result.scalar() or 0

        if count > 0:
            logger.info(f"Scanners already loaded ({count} scanners found)")
            return

    # Load scanners from container
    logger.info("Loading scanners from container...")
    await _refresh_scanners_from_container()
    
    # Verify scanners were loaded
    async with _database_adapter.get_session() as session:
        result = await session.execute(text("SELECT COUNT(*) FROM scanners"))
        count = result.scalar() or 0
        
        if count == 0:
            raise HTTPException(
                status_code=503,
                detail="Failed to load scanners. Scanner container may not be available."
            )
        
        logger.info(f"Successfully loaded {count} scanners")


async def _refresh_scanners_from_container() -> None:
    """Trigger scanner container to update database with latest scanner list."""
    docker_adapter = DockerAdapter()
    if not docker_adapter.client:
        logger.error("Docker client not available")
        raise HTTPException(status_code=503, detail="Docker not available")
    
    try:
        scanner_image = "simpleseccheck-scanner:latest"

        environment_vars: Dict[str, str] = {}
        for k in ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"):
            v = (os.environ.get(k) or "").strip()
            if not v:
                raise HTTPException(
                    status_code=503,
                    detail=f"Missing {k} in worker environment (required for scanner refresh).",
                )
            environment_vars[k] = v
        environment_vars["POSTGRES_SSL"] = (os.environ.get("POSTGRES_SSL") or "false").strip().lower()

        logger.info(f"Starting scanner container to refresh scanner list in database")
        container_name = f"scanner-refresh-{int(time.time())}"
        
        # Find the actual network name (Docker Compose adds project prefix)
        # Look for network containing "app" in its name (e.g., simpleseccheck_app)
        network_name = None
        try:
            networks = await asyncio.to_thread(docker_adapter.client.networks.list)
            for net in networks:
                # Match networks like "simpleseccheck_app" or just "app"
                if net.name.endswith("_app") or net.name == "app":
                    network_name = net.name
                    logger.info(f"Found network: {network_name}")
                    break
            if not network_name:
                # Fallback: try to find any network with "app" in the name
                for net in networks:
                    if "app" in net.name.lower():
                        network_name = net.name
                        logger.info(f"Found network (fallback): {network_name}")
                        break
        except Exception as e:
            logger.warning(f"Failed to find network: {e}")
        
        if not network_name:
            raise HTTPException(
                status_code=503,
                detail="Could not find Docker network. Make sure docker-compose networks are created."
            )
        
        # Automatically detect PUID/PGID from /project mount (same as container_spec.py)
        # This ensures scanner container uses correct UID/GID for file permissions
        from worker.infrastructure.system_state_reader import read_worker_system_state

        setup_complete, _ = await read_worker_system_state(_database_adapter)
        
        # During setup, suppress scanner logs (only show errors)
        if not setup_complete:
            environment_vars["LOG_LEVEL"] = "ERROR"
        
        try:
            project_path = "/project"
            if os.path.exists(project_path):
                project_root_stat = os.stat(project_path)
                environment_vars["PUID"] = str(project_root_stat.st_uid)
                environment_vars["PGID"] = str(project_root_stat.st_gid)
                logger.debug(f"Detected PUID={environment_vars['PUID']} PGID={environment_vars['PGID']} from /project mount")
        except (OSError, AttributeError) as e:
            logger.warning(f"Could not detect host UID/GID from /project mount: {e}. Scanner will use default (1000:1000)")
        
        # Create container with --list and POSTGRES_* (scanner builds DB URL internally)
        # Use same network as DB so scanner can resolve 'postgres' hostname
        container = await asyncio.to_thread(
            docker_adapter.client.containers.create,
            image=scanner_image,
            command=["python3", "-m", "scanner.core.orchestrator", "--list"],
            name=container_name,
            detach=False,
            auto_remove=False,
            network=network_name,
            environment=environment_vars
        )
        
        container.start()
        exit_code_dict = container.wait(timeout=30)
        exit_code = exit_code_dict.get('StatusCode', 1) if isinstance(exit_code_dict, dict) else exit_code_dict
        
        # Get logs before removing container (for debugging)
        logs_text = "No logs available"
        try:
            logs = container.logs(stdout=True, stderr=True, tail=100)
            logs_text = logs.decode('utf-8') if logs else "No logs available"
        except Exception as e:
            logger.warning(f"Failed to read container logs: {e}")
        
        # Remove container
        try:
            container.remove()
        except Exception as e:
            logger.warning(f"Failed to remove container: {e}")
        
        if exit_code != 0:
            logger.error(f"Scanner container failed with exit code {exit_code}. Logs:\n{logs_text}")
            raise HTTPException(
                status_code=503,
                detail=f"Scanner container failed with exit code {exit_code}. Check worker logs for details."
            )
        
        logger.info("Scanner list refreshed in database")
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to refresh scanners from container: {e}", exc_info=True)
        raise HTTPException(
            status_code=503,
            detail=f"Failed to refresh scanners: {str(e)}"
        )


def _is_cache_valid() -> bool:
    """Check if cache is still valid based on TTL."""
    global _scanner_cache, _cache_timestamp
    
    if _scanner_cache is None or _cache_timestamp is None:
        return False
    
    age_seconds = time.time() - _cache_timestamp
    is_valid = age_seconds < CACHE_TTL_SECONDS
    
    if not is_valid:
        logger.debug(f"Cache expired (age: {age_seconds:.0f}s, TTL: {CACHE_TTL_SECONDS}s)")
    
    return is_valid


@router.get("/")
async def get_scanners(scan_type: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    """
    Get list of available scanners from database, optionally filtered by scan type.
    
    Uses cache with TTL to avoid multiple database queries.
    Cache is automatically revalidated after CACHE_TTL_SECONDS (default: 1 hour).
    """
    global _scanner_cache, _cache_timestamp
    
    try:
        # Use lock to prevent multiple simultaneous fetches
        async with _cache_lock:
            # Check if cache is valid (exists and not expired)
            if not _is_cache_valid():
                if _scanner_cache is None:
                    logger.info("Cache miss - fetching scanners from database")
                else:
                    age_seconds = time.time() - _cache_timestamp
                    logger.info(f"Cache expired ({age_seconds:.0f}s old, TTL: {CACHE_TTL_SECONDS}s) - refreshing")
                
                _scanner_cache = await _get_scanners_from_database()
                _cache_timestamp = time.time()
                logger.info(f"Scanner cache refreshed, will expire in {CACHE_TTL_SECONDS}s")
            else:
                age_seconds = time.time() - _cache_timestamp
                remaining_seconds = CACHE_TTL_SECONDS - age_seconds
                logger.debug(f"Using cached scanner list (age: {age_seconds:.0f}s, expires in {remaining_seconds:.0f}s)")
        
        scanners = _scanner_cache.copy()
        
        # Filter by scan_type if provided
        if scan_type:
            scanners = [
                s for s in scanners
                if scan_type.lower() in [st.lower() for st in s.get("scan_types", [])]
            ]
        
        return {"scanners": scanners}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get scanners", error=str(e))
        raise HTTPException(
            status_code=500,
            detail=f"Failed to get scanners: {str(e)}"
        )


@router.post("/refresh")
async def refresh_scanners() -> Dict[str, Any]:
    """Refresh scanner list from the scanner image and update the database."""
    global _scanner_cache, _cache_timestamp
    
    try:
        async with _cache_lock:
            logger.info("Refreshing scanner list - triggering scanner container")
            await _require_database_ready()
            await _refresh_scanners_from_container()
            # Reload from database after refresh
            _scanner_cache = await _get_scanners_from_database()
            _cache_timestamp = time.time()
            from worker.infrastructure.worker_result_collection import (
                invalidate_merged_worker_result_collection_cache,
            )

            invalidate_merged_worker_result_collection_cache()
        return {"status": "ok", "count": len(_scanner_cache)}
    except Exception as e:
        logger.error("Failed to refresh scanners", error=str(e))
        raise HTTPException(
            status_code=500,
            detail=f"Failed to refresh scanners: {str(e)}"
        )


@router.get("/assets")
async def get_scanner_assets() -> Dict[str, List[Dict[str, Any]]]:
    """
    Get list of all scanner assets from database.
    
    Assets are stored in scanner metadata in database.
    Uses cache with TTL if available, otherwise fetches fresh data.
    """
    global _scanner_cache, _cache_timestamp
    
    try:
        # Use cache if valid, otherwise fetch (with lock to prevent race conditions)
        async with _cache_lock:
            if not _is_cache_valid():
                if _scanner_cache is None:
                    logger.info("Cache miss - fetching scanners for assets")
                else:
                    logger.info("Cache expired - refreshing for assets")
                _scanner_cache = await _get_scanners_from_database()
                _cache_timestamp = time.time()
            else:
                logger.debug("Using cached scanner list for assets")
        
        scanners = _scanner_cache.copy()
        
        # Extract assets from scanners
        assets_list = []
        for scanner in scanners:
            scanner_name = scanner.get("name")
            scanner_assets = scanner.get("assets", [])
            
            for asset in scanner_assets:
                # Extract last_updated from asset dict if present (copy to avoid mutating original)
                asset_copy = asset.copy()
                last_updated = asset_copy.pop("last_updated", None)
                # Stored last_updated is a registration-time snapshot; asset update
                # jobs rewrite the files without re-registering, so prefer live age.
                host_subpath = (asset_copy.get("mount") or {}).get("host_subpath")
                if host_subpath:
                    live = get_asset_last_updated(
                        os.path.join(PROJECT_MOUNT_PATH, str(host_subpath))
                    )
                    if live:
                        last_updated = live
                assets_list.append({
                    "scanner": scanner_name,
                    "asset": asset_copy,
                    "last_updated": last_updated
                })
        
        logger.info(f"Extracted {len(assets_list)} scanner assets from {len(scanners)} scanners")
        return {"assets": assets_list}
        
    except Exception as e:
        logger.error(f"Failed to get scanner assets: {e}", exc_info=True)
        return {"assets": []}


@router.get("/assets/update/active")
async def list_active_asset_updates() -> Dict[str, Any]:
    """
    Report which asset-update job containers are actually running right now.

    The backend uses this to tell a live job from a stale "running" status left
    behind by a restarted backend — the flag alone cannot be trusted to lock UI.
    """
    docker_adapter = DockerAdapter()
    if not docker_adapter.client:
        return {"active": False, "containers": [], "docker_available": False}
    try:
        containers = await asyncio.to_thread(
            docker_adapter.client.containers.list,
            filters={"name": ASSET_UPDATE_PREFIX},
        )
        names = [c.name for c in containers]
        return {"active": bool(names), "containers": names, "docker_available": True}
    except Exception as e:
        logger.error("Could not list asset update containers: %s", e, exc_info=True)
        return {"active": False, "containers": [], "docker_available": False}


@router.post("/assets/{scanner_name}/{asset_id}/update")
async def run_scanner_asset_update(scanner_name: str, asset_id: str) -> Dict[str, Any]:
    """
    Run a one-off Docker job to refresh a scanner asset cache (e.g. Trivy vuln DB).

    Mounts host_subpath → container_path, applies update.env, runs update.command.
    """
    docker_adapter = DockerAdapter()
    if not docker_adapter.client:
        raise HTTPException(status_code=503, detail="Docker not available")

    assets_payload = await get_scanner_assets()
    asset_found = None
    for item in assets_payload.get("assets") or []:
        if (
            str(item.get("scanner") or "").lower() == scanner_name.lower()
            and str((item.get("asset") or {}).get("id") or "") == asset_id
        ):
            asset_found = item.get("asset")
            break

    if not asset_found:
        raise HTTPException(status_code=404, detail=f"Asset {asset_id} not found for {scanner_name}")

    update = asset_found.get("update") or {}
    if not update.get("enabled") or not update.get("command"):
        raise HTTPException(status_code=400, detail=f"Asset {asset_id} does not support updates")

    mount = asset_found.get("mount") or {}
    host_subpath = mount.get("host_subpath")
    container_path = mount.get("container_path")
    if not host_subpath or not container_path:
        raise HTTPException(status_code=400, detail="Asset mount paths missing")

    results_dir_host = os.environ.get("RESULTS_DIR_HOST")
    if not results_dir_host:
        raise HTTPException(
            status_code=503,
            detail="RESULTS_DIR_HOST required to resolve asset host paths",
        )
    host_project_root = os.path.dirname(results_dir_host)
    asset_host_path = os.path.join(host_project_root, host_subpath)
    # RESULTS_DIR_HOST is a *host* path used for Docker bind mounts. The worker
    # container usually cannot mkdir that tree (e.g. /home/docker/...), so failure
    # is non-fatal — the Docker daemon resolves/creates the bind on the host.
    try:
        os.makedirs(asset_host_path, exist_ok=True)
    except OSError as e:
        logger.warning(
            "Could not mkdir asset path inside worker (%s): %s — continuing; "
            "ensure the dir exists on the host or let Docker create the bind",
            asset_host_path,
            e,
        )

    environment = _render_asset_update_env(
        update.get("env"),
        container_path=container_path,
        env_from_host=update.get("env_from_host"),
    )

    raw_command = update.get("command")
    if not isinstance(raw_command, list) or not raw_command:
        raise HTTPException(status_code=400, detail="Invalid update command")
    try:
        command = _render_asset_update_command(
            raw_command, container_path=container_path, env_context=environment
        )
    except ValueError as e:
        raise HTTPException(status_code=500, detail=str(e))
    if any(CONTAINER_PATH_PLACEHOLDER in arg for arg in command) or any(
        _ENV_PLACEHOLDER_RE.search(arg) for arg in command
    ):
        raise HTTPException(status_code=400, detail="Unresolved placeholders in update command")

    wait_timeout = _asset_update_timeout(update)
    scanner_image = os.environ.get("SCANNER_IMAGE", "simpleseccheck-scanner:latest")
    container_name = _docker_safe_name(scanner_name, asset_id)

    logger.info(
        "Starting asset update %s/%s → %s (cmd=%s, env=%s, timeout=%ss)",
        scanner_name,
        asset_id,
        asset_host_path,
        command,
        sorted(environment.keys()),
        wait_timeout,
    )

    try:
        container = await asyncio.to_thread(
            docker_adapter.client.containers.create,
            image=scanner_image,
            command=command,
            name=container_name,
            detach=True,
            auto_remove=False,
            environment=environment or None,
            volumes={
                asset_host_path: {"bind": container_path, "mode": "rw"},
            },
        )
        await asyncio.to_thread(container.start)
    except docker.errors.ImageNotFound:
        raise HTTPException(status_code=503, detail=f"Scanner image not found: {scanner_image}")
    except Exception as e:
        logger.error("Asset update could not start: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Asset update failed: {e}")

    try:
        try:
            result = await asyncio.to_thread(container.wait, timeout=wait_timeout)
        except Exception as e:
            # A job that outlives its window must not linger: it keeps writing to the
            # shared cache dir and holds its lock file against every later run.
            logger.error(
                "Asset update %s/%s did not finish within %ss (%s)",
                scanner_name,
                asset_id,
                wait_timeout,
                e,
            )
            timed_out_logs = ""
            try:
                raw = await asyncio.to_thread(container.logs, stdout=True, stderr=True, tail=500)
                timed_out_logs = raw.decode("utf-8", errors="replace") if raw else ""
            except Exception:
                pass
            _persist_asset_update_log(container_name, timed_out_logs)
            await asyncio.to_thread(_safe_remove_container, container)
            raise HTTPException(
                status_code=504,
                detail=(
                    f"{scanner_name}/{asset_id} did not finish within {wait_timeout}s and was "
                    f"stopped; log: {_asset_update_log_path(container_name)}"
                ),
            )

        exit_code = (
            result.get("StatusCode", 1) if isinstance(result, dict) else int(result or 1)
        )
        logs_text = ""
        try:
            logs = await asyncio.to_thread(container.logs, stdout=True, stderr=True, tail=500)
            logs_text = logs.decode("utf-8", errors="replace") if logs else ""
        except Exception:
            pass
        _persist_asset_update_log(container_name, logs_text)
        await asyncio.to_thread(_safe_remove_container, container)

        ok = exit_code == 0
        if not ok:
            logger.error(
                "Asset update %s/%s failed with exit %s — log: %s",
                scanner_name,
                asset_id,
                exit_code,
                _asset_update_log_path(container_name),
            )
        return {
            "ok": ok,
            "exit_code": exit_code,
            "scanner": scanner_name,
            "asset_id": asset_id,
            "log_file": _asset_update_log_path(container_name),
            "error_message": None if ok else (logs_text[-2000:] or f"exit {exit_code}"),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Asset update failed: %s", e, exc_info=True)
        await asyncio.to_thread(_safe_remove_container, container)
        raise HTTPException(status_code=500, detail=f"Asset update failed: {e}")
