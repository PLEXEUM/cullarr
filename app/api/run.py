from fastapi import APIRouter, HTTPException, BackgroundTasks
from pydantic import BaseModel
from typing import Optional
import asyncio
import uuid
from app.db.database import get_connection
from datetime import datetime
from app.core.run_engine import run_score_cycle, run_cull_cycle
from app.core.scheduler import get_next_score_run, get_next_cull_run
from app.core.run_state import _active_run
from app.utils.logger import get_logger

router = APIRouter()
logger = get_logger()

# AsyncIO lock to prevent race conditions on _active_run
_run_lock = asyncio.Lock()


async def _set_run_active(run_id: str, run_type: str, dry_run: bool = False):
    """Safely set run as active using lock."""
    async with _run_lock:
        if _active_run["is_running"]:
            return False
        _active_run["is_running"] = True
        _active_run["run_id"] = run_id
        _active_run["run_type"] = run_type
        _active_run["cancelled"] = False
        _active_run["dry_run"] = dry_run
        _active_run["dry_run_results"] = None
        _active_run["current"] = 0
        _active_run["total"] = 0
        _active_run["current_movie"] = ""
        _active_run["run_sequence"] += 1  
        _active_run["last_updated"] = datetime.now().isoformat()
        return True


async def _set_run_inactive():
    """Safely clear run state using lock."""
    async with _run_lock:
        _active_run["is_running"] = False
        _active_run["run_id"] = None
        _active_run["run_type"] = None
        _active_run["last_updated"] = datetime.now().isoformat()


async def _run_dry_score(run_id: str):
    """
    Dry run — scores movies and stores results in memory without
    writing anything to the scheduled_deletions table.
    """
    from app.core.radarr_client import RadarrClient
    from app.core.plex_client import PlexClient
    from app.core.scoring_engine import ScoringEngine

    try:
        conn = get_connection()
        radarr_config = conn.execute("SELECT * FROM radarr_config WHERE id = 1").fetchone()
        plex_config = conn.execute("SELECT * FROM plex_config WHERE id = 1").fetchone()
        settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()

        scheduled_ids = conn.execute(
            "SELECT movie_id FROM scored_movies_cache WHERE scheduled_for_deletion = 1"
        ).fetchall()
        scheduled_id_set = {row["movie_id"] for row in scheduled_ids}
        conn.close()

        if not radarr_config or not radarr_config["url"] or not radarr_config["api_key"]:
            logger.error("Radarr not configured, cannot run dry score")
            return

        radarr_client = RadarrClient(radarr_config["url"], radarr_config["api_key"])
        radarr_ok, radarr_msg = await radarr_client.test_connection()
        if not radarr_ok:
            logger.error(f"Radarr connection failed: {radarr_msg}")
            return

        # Plex play counts if enabled
        plex_play_counts = None
        plex_enabled = bool(
            plex_config and plex_config["enabled"] and
            plex_config["url"] and plex_config["api_key"]
        )
        if plex_enabled:
            plex_client = PlexClient(plex_config["url"], plex_config["api_key"])
            ok, _ = await plex_client.test_connection()
            if ok:
                plex_play_counts = await plex_client.get_play_counts_by_tmdb()

        _active_run["current_movie"] = "Fetching movies from Radarr..."
        movies = await radarr_client.get_movies()
        _active_run["total"] = len(movies)
        _active_run["current"] = 0

        conn = get_connection()
        try:
            engine = ScoringEngine(conn)
            scored = engine.get_scored_movies(movies, plex_play_counts, plex_enabled)
        finally:
            conn.close()

        # Filter already-queued movies and apply threshold
        max_queued = settings["max_queued"] if settings else 20
        threshold = settings["min_score_threshold"] if settings else 0
        deletions_per_day = int(settings["deletions_per_day"]) if settings and settings["deletions_per_day"] is not None else 0

        # Count preserved slots (already-queued, non-manual) and manual slots.
        # Collections count as 1 slot, individuals as 1 slot.
        # NOTE: `conn` was closed earlier in this function, so open a fresh one.
        _conn_slots = get_connection()
        try:
            manual_count = _conn_slots.execute("""
                SELECT COUNT(*) as count
                FROM scored_movies_cache
                WHERE scheduled_for_deletion = 1 AND manual_for_deletion = 1
            """).fetchone()["count"]

            slot_rows = _conn_slots.execute("""
                SELECT movie_id, collection_id
                FROM scored_movies_cache
                WHERE scheduled_for_deletion = 1 AND manual_for_deletion = 0
            """).fetchall()
        finally:
            _conn_slots.close()

        preserved_slot_keys = set()
        for row in slot_rows:
            if row["collection_id"]:
                preserved_slot_keys.add(("coll", row["collection_id"]))
            else:
                preserved_slot_keys.add(("movie", row["movie_id"]))
        preserved_slots = len(preserved_slot_keys)

        currently_queued = preserved_slots + manual_count
        headroom = max_queued - currently_queued

        if deletions_per_day > 0:
            fill_slots = (headroom // deletions_per_day) * deletions_per_day
            if fill_slots < 0:
                fill_slots = 0
        else:
            fill_slots = max(headroom, 0)

        # Diagnostic: surface over-cap state caused by manual entries
        if currently_queued > max_queued:
            pause_reason = (
                f"auto-fill paused until headroom >= {deletions_per_day}"
                if deletions_per_day > 0
                else "auto-fill limited to available headroom (unlimited mode)"
            )
            logger.info(
                f"[Dry run] Queue over cap ({currently_queued}/{max_queued}) due to manual entries — {pause_reason}"
            )

        # Filter: not already queued, not kept, AND score > threshold
        candidates = []
        for entry in scored:
            if entry.get("normalized_score", 0) <= threshold:
                continue
            if entry.get("keep_forever"):
                continue
            if entry.get("is_collection"):
                member_ids = {m["movie_id"] for m in entry.get("movies", [])}
                if member_ids.intersection(scheduled_id_set):
                    continue
            else:
                if entry.get("movie_id") in scheduled_id_set:
                    continue
            candidates.append(entry)

        # Apply block-fill: only queue up to fill_slots new entries
        would_queue = candidates[:fill_slots]

        _active_run["dry_run_results"] = would_queue
        _active_run["current"] = len(movies)
        _active_run["current_movie"] = (
            f"Dry run complete — {len(would_queue)} would be queued "
            f"(block-fill: {fill_slots} slot(s), {currently_queued}/{max_queued} currently queued)"
        )
        logger.info(
            f"Dry score run complete: {len(would_queue)} would be queued "
            f"(preserved={preserved_slots}, manual={manual_count}, "
            f"headroom={headroom}, fill_slots={fill_slots})"
        )

    except Exception as e:
        logger.error(f"Dry score run failed: {e}")
    finally:
        await _set_run_inactive()


@router.post("/run/score")
async def trigger_score_run(dry_run: bool = False, background_tasks: BackgroundTasks = None):
    """Manually trigger a score run."""
    conn = get_connection()
    settings = conn.execute("SELECT enabled FROM settings WHERE id = 1").fetchone()
    conn.close()

    if not settings or not settings["enabled"]:
        raise HTTPException(status_code=400, detail="Cullarr is disabled. Enable in Settings first.")

    acquired = await _set_run_active(str(uuid.uuid4()), "score", dry_run=dry_run)
    if not acquired:
        raise HTTPException(
            status_code=409,
            detail=f"A {_active_run['run_type']} run is already in progress"
        )

    run_id = _active_run["run_id"]

    async def run_and_reset():
        try:
            if dry_run:
                logger.info(f"Dry score run started (ID: {run_id})")
                await _run_dry_score(run_id)
            else:
                await run_score_cycle()
        except Exception as e:
            logger.error(f"Score run failed: {e}")
        finally:
            await _set_run_inactive()

    if background_tasks:
        background_tasks.add_task(run_and_reset)
    else:
        asyncio.create_task(run_and_reset())

    return {
        "success": True,
        "message": f"{'Dry ' if dry_run else ''}Score run started",
        "run_id": run_id,
        "dry_run": dry_run,
    }


@router.post("/run/cull")
async def trigger_cull_run(dry_run: bool = False, background_tasks: BackgroundTasks = None):
    """Manually trigger a cull run. If dry_run=True, returns which movies would be deleted without actually deleting."""
    conn = get_connection()
    settings = conn.execute("SELECT enabled FROM settings WHERE id = 1").fetchone()
    conn.close()

    if not settings or not settings["enabled"]:
        raise HTTPException(status_code=400, detail="Cullarr is disabled. Enable in Settings first.")

    acquired = await _set_run_active(str(uuid.uuid4()), "cull", dry_run=dry_run)
    if not acquired:
        raise HTTPException(
            status_code=409,
            detail=f"A {_active_run['run_type']} run is already in progress"
        )

    async def run_and_reset():
        try:
            await run_cull_cycle(dry_run=dry_run)
        except Exception as e:
            logger.error(f"Cull run failed: {e}")
        finally:
            await _set_run_inactive()

    if background_tasks:
        background_tasks.add_task(run_and_reset)
    else:
        asyncio.create_task(run_and_reset())

    return {
        "success": True,
        "message": "Cull run started",
        "run_id": _active_run["run_id"],
        "dry_run": dry_run,
    }


@router.get("/run/status")
async def get_run_status():
    """Get current run status including dry run results if available."""
    return {
        "is_running": _active_run["is_running"],
        "run_id": _active_run["run_id"],
        "run_type": _active_run["run_type"],
        "current": _active_run["current"],
        "total": _active_run["total"],
        "current_movie": _active_run["current_movie"],
        "cancelled": _active_run["cancelled"],
        "dry_run": _active_run["dry_run"],
        "dry_run_results": _active_run["dry_run_results"],
        "run_sequence": _active_run["run_sequence"], 
        "last_updated": _active_run["last_updated"], 
    }


@router.post("/run/{run_id}/cancel")
async def cancel_run(run_id: str):
    """Cancel a running run."""
    if not _active_run["is_running"]:
        raise HTTPException(status_code=400, detail="No active run")

    if _active_run["run_id"] != run_id:
        raise HTTPException(status_code=400, detail="Run ID mismatch")

    _active_run["cancelled"] = True
    logger.info(f"Run {run_id} cancellation requested")
    return {"success": True, "message": "Cancellation requested"}


@router.get("/run/next")
async def get_next_runs():
    """Get next scheduled run times."""
    return {
        "next_score_run": get_next_score_run(),
        "next_cull_run": get_next_cull_run(),
    }