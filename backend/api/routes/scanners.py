"""
Scanner API Routes

Dynamic scanner discovery and configuration endpoints.
Backend calls Worker API, which calls Scanner container with --list.
Scanners are stored in database for faster access.
"""
import asyncio
import os
from typing import List, Optional, Dict, Any, Tuple
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from api.deps.actor_context import get_actor_context, ActorContext
import httpx

from config.settings import get_settings
from api.routes.admin import get_system_state_repository_dependency
from domain.repositories.system_state_repository import SystemStateRepository
from domain.policies.target_permission_policy import (
    DANGEROUS_TARGETS,
    TARGET_SECURITY_LEVEL,
    TARGET_PERMISSION_MAP,
    get_allow_flags_from_settings,
    get_allowed_targets_for_frontend,
    get_allowed_targets_display,
    effective_target_labels_for_role,
)
from domain.policies.finding_policy import default_scan_defaults
from domain.policies.scan_profile_policy import scan_profile_settings
from domain.policies.scan_profile_policy import (
    extract_profile_catalog_from_scanner_metadata,
    resolve_profile_order,
)
from domain.policies.role_capabilities_policy import merge_role_capabilities_raw
from infrastructure.logging_config import get_logger
from infrastructure.container import get_scanner_repository, run_database_migrations
from domain.repositories.scanner_repository import ScannerRepository
from domain.services.scanner_duration_service import ScannerDurationService

logger = get_logger("api.scanners")


def get_scanner_repository_dependency() -> ScannerRepository:
    return get_scanner_repository()

router = APIRouter(prefix="/api/scanners", tags=["scanners"])
config_router = APIRouter(prefix="/api", tags=["config"])


# Pydantic models for responses
class ScannerResponse(BaseModel):
    name: str
    scan_types: List[str]
    priority: int
    requires_condition: Optional[str] = None
    enabled: bool
    description: Optional[str] = None
    categories: Optional[List[str]] = None
    icon: Optional[str] = None


class ScannerAssetResponse(BaseModel):
    scanner: str
    asset: Dict[str, Any]
    last_updated: Optional[Dict[str, Any]] = None


class UpdateStatusResponse(BaseModel):
    status: str  # 'idle' | 'running' | 'done' | 'error'
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    error_message: Optional[str] = None
    exit_code: Optional[int] = None
    scanner: Optional[str] = None
    asset_id: Optional[str] = None
    queue_active: Optional[bool] = None
    queue_current: Optional[int] = None
    queue_total: Optional[int] = None
    queue_succeeded: Optional[int] = None
    queue_failed: Optional[int] = None
    queue_summary: Optional[str] = None


class FrontendConfigResponse(BaseModel):
    auth_mode: str  # "free" | "basic" | "jwt"
    access_mode: str  # "public" | "mixed" | "private"
    login_required: bool
    features: Dict[str, Any]  # Product/UI features only
    scan_types: Dict[str, Any]  # Catalog of scan types (code, image, ...)
    allowed_targets: Dict[str, bool]  # What may be scanned (local_paths, git_repos, ...)
    allowed_targets_display: List[str]  # Human-readable labels for allowed targets (for UI help text)
    permissions: Dict[str, Any]  # RBAC: dangerous_targets, target_security_level, target_permission_map
    queue: Optional[Dict[str, Any]] = None
    rate_limits: Optional[Dict[str, Any]] = None
    scan_defaults: Optional[Dict[str, Any]] = None  # default_finding_policy_path, finding_policy_apply_by_default
    scan_profile_order: List[str] = Field(
        default_factory=list,
        description="Backend-defined scan profile hierarchy order from low to high",
    )
    scan_profiles_catalog: List[str] = Field(
        default_factory=list,
        description="Profiles discovered from scanner manifests",
    )
    legal: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Public legal pages config (enabled, cookie notice, footer links)",
    )


class RoleCapabilitiesSnapshot(BaseModel):
    """Public snapshot for one role: effective capabilities on this instance."""
    allowed_scan_targets: List[str] = Field(
        description="Scan target types allowed (role config ∩ instance feature flags), human-readable labels",
    )
    my_targets: bool = Field(description="Whether this role may use My Targets (saved targets)")
    bulk_scan: bool = Field(description="Whether bulk scan tab is available for this role")
    scanner_access: str = Field(
        description="all_enabled = any scanner the instance offers; limited = subset configured by admin",
    )


class PublicCapabilitiesAuthSnippet(BaseModel):
    allow_self_registration: bool
    login_required: bool
    access_mode: str
    auth_mode: str


class PublicCapabilitiesResponse(BaseModel):
    """Guest vs signed-in user capabilities for marketing / transparency (backend-driven)."""
    guest: RoleCapabilitiesSnapshot
    user: RoleCapabilitiesSnapshot
    auth: PublicCapabilitiesAuthSnippet


class ScannerEstimateItemSchema(BaseModel):
    scanner_name: str
    duration_seconds: int
    sample_count: Optional[int] = None


class ScanDurationEstimateResponse(BaseModel):
    estimated_time_seconds: Optional[int] = None
    max_samples: int
    scanners: List[ScannerEstimateItemSchema]
    help: str = Field(description="Short explanation for UI")


async def _get_scanners_from_worker(scan_type: Optional[str] = None) -> List[Dict[str, Any]]:
    """Get scanner list from worker API."""
    import httpx
    
    worker_url = os.getenv("WORKER_API_URL", "http://worker:8081")
    url = f"{worker_url}/api/scanners/"
    params = {}
    if scan_type:
        params["scan_type"] = scan_type
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(url, params=params)
            if response.status_code != 200:
                logger.warning(f"Worker API returned {response.status_code}: {response.text}")
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Worker API returned {response.status_code}"
                )
            data = response.json()
            scanners = data.get("scanners", [])
            if not scanners:
                logger.warning("Worker API returned empty scanner list")
            return scanners
    except httpx.TimeoutException as e:
        logger.error("Worker API request timed out", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Worker API timeout - scanners may still be loading"
        )
    except httpx.RequestError as e:
        logger.error("Failed to connect to worker API", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Worker API not available"
        )


async def _sync_scanners_to_db(scanners_data: List[Dict[str, Any]], scanner_repository: ScannerRepository):
    """Sync scanners from worker to database via ScannerRepository."""
    try:
        await scanner_repository.sync_all(scanners_data)
        logger.info(f"Synced {len(scanners_data)} scanners to database")
    except Exception as e:
        logger.error(f"Failed to sync scanners to database: {e}")
        raise


@router.get("/", response_model=Dict[str, List[ScannerResponse]])
async def get_scanners(
    scan_type: Optional[str] = Query(None, description="Filter by scan type (code, image, website, network)"),
    scanner_repository: ScannerRepository = Depends(get_scanner_repository_dependency),
):
    """Get list of available scanners from database, optionally filtered by scan type."""
    try:
        if not await scanner_repository.table_exists():
            logger.info("Scanners table does not exist, creating tables...")
            await run_database_migrations()
        db_scanners = await scanner_repository.list_all()
        needs_refresh = False
        if not db_scanners:
            needs_refresh = True
            logger.info("No scanners in database, triggering scanner container to populate")
        elif db_scanners[0].last_discovered_at:
            age_seconds = (datetime.utcnow() - db_scanners[0].last_discovered_at).total_seconds()
            if age_seconds > 3600:
                needs_refresh = True
                logger.info(f"Scanners in database are stale ({age_seconds:.0f}s old), triggering refresh")
        if needs_refresh:
            try:
                worker_url = os.getenv("WORKER_API_URL", "http://worker:8081")
                async with httpx.AsyncClient() as client:
                    response = await client.post(f"{worker_url}/api/scanners/refresh", timeout=30.0)
                    if response.status_code != 200:
                        logger.warning(f"Failed to refresh scanners via worker: {response.status_code}")
                db_scanners = await scanner_repository.list_all()
            except Exception as e:
                logger.warning(f"Failed to refresh scanners, using cached data: {e}")
        scanner_list = []
        for scanner in db_scanners:
            if scan_type:
                if scan_type.lower() not in [st.lower() for st in scanner.scan_types]:
                    continue
            try:
                metadata = scanner.scanner_metadata if isinstance(scanner.scanner_metadata, dict) else {}
            except (AttributeError, KeyError):
                metadata = {}
            
            scanner_list.append(ScannerResponse(
                name=scanner.name,
                scan_types=scanner.scan_types,
                priority=scanner.priority,
                requires_condition=scanner.requires_condition,
                enabled=scanner.enabled,
                description=metadata.get("description"),
                categories=metadata.get("categories", []),
                icon=metadata.get("icon")
            ))
        
        return {"scanners": scanner_list}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get scanners", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get scanners: {str(e)}"
        )


@router.get("/assets", response_model=Dict[str, List[ScannerAssetResponse]])
async def get_scanner_assets():
    """
    Get list of all scanner assets from manifests (generic: any scanner with assets, e.g. vuln DBs).
    
    Fetches assets from worker API (worker has access to scanner code).
    Each asset may expose update.enabled; auto_update is controlled by config (scanner_assets_auto_update_enabled).
    Future: response could include health/reachability per scanner (e.g. SonarQube server, Docker daemon).
    """
    try:
        # Try to get assets from worker API first
        worker_url = os.getenv("WORKER_API_URL", "http://worker:8081")
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                response = await client.get(f"{worker_url}/api/scanners/assets")
                if response.status_code == 200:
                    worker_data = response.json()
                    # Convert worker response to our response model
                    assets_list = [
                        ScannerAssetResponse(
                            scanner=item["scanner"],
                            asset=item["asset"],
                            last_updated=item.get("last_updated")
                        )
                        for item in worker_data.get("assets", [])
                    ]
                    logger.info(f"Retrieved {len(assets_list)} scanner assets from worker")
                    return {"assets": assets_list}
            except httpx.RequestError as e:
                logger.error(f"Worker API not available for assets: {e}")
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Worker API not available - cannot retrieve scanner assets"
                )
        
    except Exception as e:
        logger.error("Failed to get scanner assets", error=str(e))
        # Return empty list instead of error - assets are optional
        return {"assets": []}


@router.get("/assets/update/status", response_model=UpdateStatusResponse)
async def get_update_status():
    """Get status of scanner asset updates (Redis-backed)."""
    from application.helpers.asset_update_status import get_asset_update_status

    data = await get_asset_update_status()
    return UpdateStatusResponse(
        status=data.get("status") or "idle",
        started_at=data.get("started_at"),
        finished_at=data.get("finished_at"),
        error_message=data.get("error_message"),
        exit_code=data.get("exit_code"),
        scanner=data.get("scanner"),
        asset_id=data.get("asset_id"),
        queue_active=data.get("queue_active"),
        queue_current=data.get("queue_current"),
        queue_total=data.get("queue_total"),
        queue_succeeded=data.get("queue_succeeded"),
        queue_failed=data.get("queue_failed"),
        queue_summary=data.get("queue_summary"),
    )


async def _worker_has_active_asset_update(worker_url: str) -> bool:
    """
    Ask the worker whether an asset-update job container is really running.

    Unknown counts as running: without the worker we cannot start a job either,
    and guessing "idle" would let two jobs share one cache directory.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{worker_url}/api/scanners/assets/update/active")
            if resp.status_code != 200:
                logger.warning("Worker active-asset-update probe returned %s", resp.status_code)
                return True
            return bool(resp.json().get("active"))
    except (httpx.RequestError, ValueError):
        logger.warning("Worker active-asset-update probe unavailable")
        return True


# In-process handle of the server-side update-all queue. The task itself is the
# source of truth for liveness: after a backend restart it is gone, and lingering
# Redis queue flags are cleared when the next request comes in.
_update_all_task: Optional[asyncio.Task] = None


async def _execute_asset_update(
    worker_url: str,
    scanner_name: str,
    asset_id: str,
    job_timeout: float,
) -> Tuple[bool, Optional[int], Optional[str]]:
    """
    POST the worker's asset-update endpoint and interpret its response.

    The worker call blocks until the one-off job container finishes, which is what
    lets the update-all queue run jobs strictly one after another.
    """
    try:
        async with httpx.AsyncClient(timeout=job_timeout) as client:
            resp = await client.post(
                f"{worker_url}/api/scanners/assets/{scanner_name}/{asset_id}/update"
            )
        if resp.status_code >= 400:
            detail = None
            try:
                detail = resp.json().get("detail")
            except Exception:
                detail = resp.text
            return False, resp.status_code, str(detail or "Worker update failed")
        body = resp.json()
        return bool(body.get("ok")), body.get("exit_code"), body.get("error_message")
    except Exception as e:
        logger.error("Asset update background job failed: %s", e, exc_info=True)
        return False, 1, str(e)


@router.post("/{scanner_name}/assets/{asset_id}/update", response_model=UpdateStatusResponse)
async def start_asset_update(
    scanner_name: str,
    asset_id: str,
    actor_context: ActorContext = Depends(get_actor_context),
):
    """
    Start update for a specific scanner asset. Admin only.

    Sets Redis status to running (buttons stay disabled), then asks the worker
    to run a one-off Docker update into the shared host cache directory.
    """
    if actor_context.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators may trigger scanner asset updates",
        )

    from application.helpers.asset_update_status import (
        get_asset_update_status,
        mark_asset_update_finished,
        mark_asset_update_running,
    )

    if _update_all_task is not None and not _update_all_task.done():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A server-side update queue is already running",
        )

    worker_url = os.getenv("WORKER_API_URL", "http://worker:8081")

    current = await get_asset_update_status()
    if current.get("status") == "running":
        if await _worker_has_active_asset_update(worker_url):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"An asset update is already running "
                    f"({current.get('scanner')}/{current.get('asset_id')})"
                ),
            )
        # The flag outlived its job (backend restart, killed container). Clearing it
        # here is what keeps one dead job from locking every asset for its whole TTL.
        logger.warning(
            "Asset update status said 'running' for %s/%s but no job container exists — clearing",
            current.get("scanner"),
            current.get("asset_id"),
        )
        await mark_asset_update_finished(
            ok=False,
            exit_code=None,
            error_message="Stale 'running' status cleared: no update job was active",
            scanner=current.get("scanner"),
            asset_id=current.get("asset_id"),
        )

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{worker_url}/api/scanners/assets")
            if response.status_code != 200:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Worker API not available"
                )
            
            worker_data = response.json()
            assets = worker_data.get("assets", [])
            
            # Find the asset
            asset_found = None
            for item in assets:
                if item.get("scanner") == scanner_name and item.get("asset", {}).get("id") == asset_id:
                    asset_found = item.get("asset")
                    break
            
            if not asset_found:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Asset {asset_id} not found for scanner {scanner_name}"
                )
            
            if not asset_found.get("update") or not asset_found.get("update", {}).get("enabled"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Asset {asset_id} does not support updates"
                )
    except httpx.RequestError as e:
        logger.error(f"Failed to connect to worker API: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Worker API not available"
        )

    # The worker clamps its own wait window; wait slightly longer so a worker-side
    # timeout still reaches Redis as an error instead of stranding the flag on "running".
    try:
        asset_timeout = int((asset_found.get("update") or {}).get("timeout_seconds") or 1800)
    except (TypeError, ValueError):
        asset_timeout = 1800
    job_timeout = float(max(120, min(7200, asset_timeout)) + 300)

    running = await mark_asset_update_running(scanner=scanner_name, asset_id=asset_id)

    async def _run_update_job() -> None:
        ok, exit_code, error_message = await _execute_asset_update(
            worker_url, scanner_name, asset_id, job_timeout
        )
        await mark_asset_update_finished(
            ok=ok,
            exit_code=exit_code,
            error_message=error_message,
            scanner=scanner_name,
            asset_id=asset_id,
        )

    asyncio.create_task(_run_update_job())

    return UpdateStatusResponse(
        status=running.get("status") or "running",
        started_at=running.get("started_at"),
        finished_at=None,
        error_message=None,
        exit_code=None,
        scanner=scanner_name,
        asset_id=asset_id,
    )


@router.post("/assets/update-all", response_model=UpdateStatusResponse)
async def start_asset_update_all(
    actor_context: ActorContext = Depends(get_actor_context),
):
    """
    Start the server-side update queue for all updatable scanner assets. Admin only.

    The queue runs sequentially inside a backend task (same worker endpoint and
    per-asset timeouts as single-asset updates), so it survives a closed browser tab.
    """
    if actor_context.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators may trigger scanner asset updates",
        )

    from application.helpers.asset_update_status import (
        get_asset_update_status,
        mark_asset_update_finished,
        mark_queue_state,
    )
    from application.helpers.asset_update_queue import select_updatable_assets

    global _update_all_task
    if _update_all_task is not None and not _update_all_task.done():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A server-side update queue is already running",
        )

    worker_url = os.getenv("WORKER_API_URL", "http://worker:8081")

    current = await get_asset_update_status()
    if current.get("queue_active"):
        # The task registry is authoritative: no in-process queue, so a lingering
        # flag is from a previous process (restart/crash). Clear it and continue.
        logger.warning("Clearing stale queue_active flag (no in-process queue task)")
        await mark_queue_state(queue_active=False, queue_summary="Stale queue state cleared")

    if current.get("status") == "running":
        if await _worker_has_active_asset_update(worker_url):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"An asset update is already running "
                    f"({current.get('scanner')}/{current.get('asset_id')})"
                ),
            )
        logger.warning(
            "Asset update status said 'running' for %s/%s but no job container exists — clearing",
            current.get("scanner"),
            current.get("asset_id"),
        )
        await mark_asset_update_finished(
            ok=False,
            exit_code=None,
            error_message="Stale 'running' status cleared: no update job was active",
            scanner=current.get("scanner"),
            asset_id=current.get("asset_id"),
        )

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{worker_url}/api/scanners/assets")
            if response.status_code != 200:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Worker API not available",
                )
            worker_data = response.json()
    except httpx.RequestError as e:
        logger.error(f"Failed to connect to worker API: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Worker API not available",
        )

    queue_items = select_updatable_assets(worker_data.get("assets", []))
    if not queue_items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No updatable scanner assets found",
        )

    await mark_queue_state(
        queue_active=True,
        queue_current=0,
        queue_total=len(queue_items),
        queue_succeeded=0,
        queue_failed=0,
        queue_summary=None,
    )

    _update_all_task = asyncio.create_task(_run_update_all_queue(worker_url, queue_items))

    return UpdateStatusResponse(
        status="running",
        queue_active=True,
        queue_current=0,
        queue_total=len(queue_items),
    )


async def _run_update_all_queue(
    worker_url: str,
    items: List[Tuple[str, str, int]],
) -> None:
    """Run asset updates one after another; a failing job does not abort the queue."""
    global _update_all_task
    succeeded = 0
    failed = 0

    from application.helpers.asset_update_status import (
        mark_asset_update_finished,
        mark_asset_update_running,
        mark_queue_state,
    )

    try:
        for idx, (scanner_name, asset_id, asset_timeout) in enumerate(items, start=1):
            await mark_queue_state(queue_current=idx)
            await mark_asset_update_running(scanner=scanner_name, asset_id=asset_id)
            job_timeout = float(max(120, min(7200, asset_timeout)) + 300)
            ok, exit_code, error_message = await _execute_asset_update(
                worker_url, scanner_name, asset_id, job_timeout
            )
            await mark_asset_update_finished(
                ok=ok,
                exit_code=exit_code,
                error_message=error_message,
                scanner=scanner_name,
                asset_id=asset_id,
            )
            if ok:
                succeeded += 1
            else:
                failed += 1
            await mark_queue_state(queue_succeeded=succeeded, queue_failed=failed)
    except Exception as e:
        logger.error("Update-all queue aborted: %s", e, exc_info=True)
    finally:
        await mark_queue_state(
            queue_active=False,
            queue_summary=(
                f"Queue finished: {succeeded} succeeded, {failed} failed of {len(items)}"
            ),
        )
        _update_all_task = None


def _default_scan_defaults_for_config() -> Dict[str, Any]:
    out = dict(default_scan_defaults())
    out.update(scan_profile_settings())
    return out


@config_router.get("/config/capabilities", response_model=PublicCapabilitiesResponse)
async def get_public_capabilities(
    system_state_repo: SystemStateRepository = Depends(get_system_state_repository_dependency),
) -> PublicCapabilitiesResponse:
    """
    Public comparison: effective capabilities for guest (no login) vs signed-in user.
    Merges role_capabilities from system config with instance feature flags.
    """
    try:
        from config.settings import load_settings_from_database

        settings = get_settings()
        await load_settings_from_database(settings)
        state = await system_state_repo.get_singleton()
        cfg = state.config if state else None
        merged = merge_role_capabilities_raw(cfg if isinstance(cfg, dict) else None)
        allow_flags = get_allow_flags_from_settings(settings)
        bulk_on = True  # matches features.bulk_scan in /api/config
        bulk_guests = getattr(settings, "BULK_SCAN_ALLOW_GUESTS", False)

        def _snapshot(role: str, is_guest: bool) -> RoleCapabilitiesSnapshot:
            r = merged[role]
            labels = effective_target_labels_for_role(r["allowed_target_types"], allow_flags)
            keys = r.get("allowed_scanner_tools_keys") or []
            scanner_access = "all_enabled" if not keys else "limited"
            return RoleCapabilitiesSnapshot(
                allowed_scan_targets=labels,
                my_targets=bool(r.get("my_targets_allowed")),
                bulk_scan=bulk_on and (not is_guest or bulk_guests),
                scanner_access=scanner_access,
            )

        access_mode = getattr(settings, "ACCESS_MODE", "public")
        return PublicCapabilitiesResponse(
            guest=_snapshot("guest", True),
            user=_snapshot("user", False),
            auth=PublicCapabilitiesAuthSnippet(
                allow_self_registration=getattr(settings, "ALLOW_SELF_REGISTRATION", False),
                login_required=access_mode == "private",
                access_mode=access_mode,
                auth_mode=settings.AUTH_MODE.lower(),
            ),
            help=(
                "Guest = using the app without an account. User = signed in. "
                "Scan targets are the intersection of admin role settings and instance feature flags. "
                "Admins may have additional options not shown here. "
                "For self-hosted deployments, your admin controls these defaults and capabilities."
            ),
        )
    except Exception as e:
        logger.error("Failed to get public capabilities", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get capabilities: {str(e)}",
        )


@config_router.get("/scanners/estimate-duration", response_model=ScanDurationEstimateResponse)
async def estimate_scan_duration(
    scanners: str = Query(..., description="Comma-separated scanner/tool names"),
) -> ScanDurationEstimateResponse:
    """
    Estimate total scan duration from rolling per-scanner averages (last N samples).
    Returns null when any selected scanner has no measured data yet.
    """
    scanner_list = [s.strip() for s in scanners.split(",") if s.strip()]
    if not scanner_list:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one scanner name is required",
        )
    try:
        breakdown = await ScannerDurationService.get_estimate_breakdown(scanner_list)
        return ScanDurationEstimateResponse(
            estimated_time_seconds=breakdown["estimated_time_seconds"],
            max_samples=breakdown["max_samples"],
            scanners=[ScannerEstimateItemSchema(**item) for item in breakdown["scanners"]],
            help=(
                "Sum of measured average run times per tool (last N completed scans). "
                "Shown only when every selected tool has enough history; otherwise omitted."
            ),
        )
    except Exception as e:
        logger.error("Failed to estimate scan duration", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to estimate scan duration: {str(e)}",
        )


@config_router.get("/config", response_model=FrontendConfigResponse)
async def get_frontend_config(
    system_state_repo: SystemStateRepository = Depends(get_system_state_repository_dependency),
):
    """
    Get frontend configuration from settings.
    
    Uses dynamic settings - NO HARDCODING!
    """
    try:
        from config.settings import load_settings_from_database
        settings = get_settings()
        await load_settings_from_database(settings)
        scan_defaults = dict(_default_scan_defaults_for_config())
        try:
            state = await system_state_repo.get_singleton()
            if state and state.config and state.config.get("scan_defaults"):
                scan_defaults.update(state.config["scan_defaults"])
        except Exception:
            pass
        
        # Build scan types with metadata (backend-driven, no hardcoding!)
        scan_types_config = {
            "code": {
                "enabled": True,
                "label": "Code",
                "backend_value": "code",
                "description": "Scan source code for vulnerabilities"
            },
            "image": {
                "enabled": True,
                "label": "Image",
                "backend_value": "container",
                "description": "Scan container images for vulnerabilities"
            },
            "website": {
                "enabled": True,
                "label": "Website",
                "backend_value": "web_application",
                "description": "Scan websites for security issues"
            },
            "network": {
                "enabled": True,
                "label": "Network",
                "backend_value": "infrastructure",
                "description": "Scan network hosts for vulnerabilities"
            }
        }
        
        # Features: product/UI only (no targets, no RBAC)
        features = {
            "bulk_scan": True,  # TODO: Add setting
            "bulk_scan_allow_guests": getattr(settings, "BULK_SCAN_ALLOW_GUESTS", False),
            "session_management": True,
            "metadata_collection": "optional",
            "zip_upload": settings.ALLOW_ZIP_UPLOAD,
            "scanner_assets_auto_update_enabled": getattr(settings, "SCANNER_ASSETS_AUTO_UPDATE_ENABLED", False),
            "allow_self_registration": getattr(settings, "ALLOW_SELF_REGISTRATION", False),
        }
        # Allowed targets: from single source (target_permission_policy)
        _allow_flags = get_allow_flags_from_settings(settings)
        allowed_targets = get_allowed_targets_for_frontend(_allow_flags)
        allowed_targets_display = get_allowed_targets_display(_allow_flags)
        # Permissions: RBAC (who may scan what)
        permissions = {
            "dangerous_targets": list(DANGEROUS_TARGETS),
            "target_security_level": dict(TARGET_SECURITY_LEVEL),
            "target_permission_map": dict(TARGET_PERMISSION_MAP),
        }
        queue = {
            "strategy": getattr(settings, "QUEUE_STRATEGY", "fifo"),
            "max_length": 100,  # TODO: Add setting
            "public_view": False,  # TODO: Add setting
        }
        rate_limits = {
            "scans_per_session": 10,  # TODO: Add setting
            "requests_per_session": 100,  # TODO: Add setting
        }
        scanners = await get_scanner_repository().list_all()
        catalog = extract_profile_catalog_from_scanner_metadata(scanners)
        if not catalog:
            catalog = ["standard"]
        scan_profile_order = resolve_profile_order(scan_defaults, catalog=catalog)
        access_mode = getattr(settings, "ACCESS_MODE", "public")
        legal_public: Optional[Dict[str, Any]] = None
        try:
            from domain.services.legal_content_service import (
                build_public_legal_response,
                legal_config_from_system_state,
            )
            st = await system_state_repo.get_singleton()
            state_config = st.config if st else None
            legal_public = build_public_legal_response(
                legal_config_from_system_state(state_config),
                state_config=state_config,
            )
        except Exception:
            legal_public = {"enabled": False, "footer_links": [], "cookie_notice_enabled": False}
        return FrontendConfigResponse(
            auth_mode=settings.AUTH_MODE.lower(),
            access_mode=access_mode,
            login_required=access_mode == "private",
            features=features,
            scan_types=scan_types_config,
            allowed_targets=allowed_targets,
            allowed_targets_display=allowed_targets_display,
            permissions=permissions,
            queue=queue,
            rate_limits=rate_limits,
            scan_defaults=scan_defaults,
            scan_profile_order=scan_profile_order,
            scan_profiles_catalog=catalog,
            legal=legal_public,
        )
        
    except Exception as e:
        logger.error("Failed to get frontend config", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get frontend config: {str(e)}"
        )
