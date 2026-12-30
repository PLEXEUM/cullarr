import asyncio
import json
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Tuple
from app.db.database import get_connection
from app.core.radarr_client import RadarrClient
from app.core.plex_client import PlexClient
from app.core.scoring_engine import ScoringEngine
from app.utils.logger import get_logger
from app.core.run_state import _active_run

logger = get_logger()


async def acquire_run_lock(run_type: str) -> bool:
    """Acquire lock for a run. Returns True if acquired, False if already running."""
    conn = get_connection()
    try:
        state = conn.execute("SELECT is_running, started_at FROM run_state WHERE id = 1").fetchone()

        if state and state["is_running"]:
            if state["started_at"]:
                started = datetime.fromisoformat(state["started_at"])
                if datetime.now() - started > timedelta(hours=2):
                    logger.warning("Run lock timed out, forcing release")
                    conn.execute(
                        "UPDATE run_state SET is_running = 0, run_type = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = 1"
                    )
                    conn.commit()
                else:
                    logger.info(f"Run already in progress ({state['run_type']}), waiting...")
                    return False

        conn.execute(
            "UPDATE run_state SET is_running = 1, run_type = ?, started_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = 1",
            (run_type,)
        )
        conn.commit()
        return True
    finally:
        conn.close()


async def release_run_lock():
    """Release the run lock."""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE run_state SET is_running = 0, run_type = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = 1"
        )
        conn.commit()
    finally:
        conn.close()


# In run_engine.py, replace _apply_plex_collections and _remove_plex_collections:
async def _apply_plex_collections(
    plex_client: PlexClient,
    movies: list,
    library_map: dict
) -> Dict[int, str]:  # ← CHANGED: returns dict of movie_id -> rating_key
    """Add movies to Plex collection using Maintainerr-style tag writing."""
    
    rating_key_map = {}  # ← ADDED: store rating keys by movie_id
    collection_name = None
    collection_key = None
    
    conn = get_connection()
    try:
        plex_config = conn.execute("SELECT collection_key, url FROM plex_config WHERE id = 1").fetchone()
        collection_key = plex_config["collection_key"] if plex_config else None
        collection_name = None
    
        # If no collection key saved, use default name
        if not collection_key:
            collection_name = "Movies Leaving Soon"
            logger.info(f"No Plex collection selected, using default: '{collection_name}'")
        else:
            # Try to use saved collection
            from plexapi.server import PlexServer
            from plexapi.exceptions import NotFound
        
            server = PlexServer(plex_config["url"], plex_client.api_key)
        
            try:
                collection_obj = server.fetchItem(int(collection_key))
                collection_name = collection_obj.title
                logger.info(f"Using Plex collection: '{collection_name}' (key: {collection_key})")
            except NotFound:
                logger.warning(f"Collection key {collection_key} not found. Will attempt to find or create by name.")
                collection_key = None  # Reset so we fall back to name-based lookup
                collection_name = "Movies Leaving Soon"  # Default fallback
            except Exception as e:
                logger.error(f"Failed to fetch collection: {e}")
                collection_key = None
                collection_name = "Movies Leaving Soon"
    
        # If we don't have a valid key, ensure collection exists by name
        if not collection_key and collection_name:
            collection_key = await plex_client.ensure_collection(collection_name)
        
            if collection_key:
                # Save the key to database for next time
                conn.execute(
                    "UPDATE plex_config SET collection_key = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1",
                    (collection_key,)
                )
                conn.commit()
                logger.info(f"✅ Database updated with collection key: {collection_key}")
            else:
                logger.warning(f"❌ Failed to ensure collection '{collection_name}' exists. Skipping collection operations.")
                return rating_key_map
    
        # If we still don't have a key, skip
        if not collection_key:
            logger.warning("No valid Plex collection available")
            return rating_key_map
   
    finally:
        conn.close()

    if not collection_key or not collection_name:
        logger.warning("No valid Plex collection available")
        return rating_key_map
    
    # Flatten collections into individual movies
    flat_movies = []
    for movie in movies:
        if movie.get("is_collection"):
            flat_movies.extend(movie.get("movies", []))
        else:
            flat_movies.append(movie)

    logger.info(f"Attempting to add {len(flat_movies)} movies to collection")  # <--- ADD THIS DEBUG
    
    for movie in flat_movies:
        title = movie.get("movie_title")
        year = movie.get("movie_year")
        movie_id = movie.get("movie_id")
        tmdb_id = movie.get("tmdb_id")
    
        if not title or not year or not movie_id:
            logger.warning(f"Skipping movie - missing data: {title}|{year}|{movie_id}")
            continue
    
        # Primary: Try TMDb ID first
        rating_key = None
        if tmdb_id:
            logger.info(f"🔍 LOOKUP: Searching for TMDb key 'tmdb:{tmdb_id}' in library_map (type: {type(tmdb_id)})")
            logger.info(f"🔍 LOOKUP: library_map has {len(library_map)} keys")
            # Check if key exists (without actually getting it)
            key_exists = f"tmdb:{tmdb_id}" in library_map
            logger.info(f"🔍 LOOKUP: Key 'tmdb:{tmdb_id}' exists in map: {key_exists}")
            rating_key = library_map.get(f"tmdb:{tmdb_id}")
            if rating_key:
                logger.info(f"Found rating_key={rating_key} for '{title} ({year})' via TMDb ID: {tmdb_id}")
    
        # Fallback: Title|Year (unchanged)
        if not rating_key:
            key = f"{title.lower()}|{year}"
            rating_key = library_map.get(key)
            if rating_key:
                logger.info(f"Found rating_key={rating_key} for '{title} ({year})' via title|year fallback")
    
        if not rating_key:
            logger.debug(f"No Plex rating key for '{title} ({year})'")
            logger.error(f"❌ No Plex rating key for '{title} ({year})' - TMDb: {tmdb_id}, lookup key: '{key if 'key' in locals() else 'unknown'}'")
            similar = [k for k in list(library_map.keys())[:20] if title.lower() in k]
            if similar:
                logger.debug(f"   Similar keys found: {similar}")
            continue

        logger.info(f"Found rating_key={rating_key} for '{title} ({year})'")
        
        # Use the new sync method with collection NAME (string tag)
        success = await plex_client.sync_collection(
            item_rating_key=rating_key,
            collection_name=collection_name,
            should_be_in=True
        )
        
        if success:
            logger.info(f"Added '{title}' to Plex collection '{collection_name}'")
            rating_key_map[movie_id] = rating_key  # ← ADDED: store rating key
        else:
            logger.warning(f"Failed to add '{title}' to Plex collection")
            logger.error(f"❌ Failed to add '{title}' to Plex collection")  # <--- Already there but ensure it's there

        # Throttle: prevent Plex rate-limiting (returns 401 on burst)
        await asyncio.sleep(0.25)
    
    logger.info(f"Added {len(rating_key_map)} movies to Plex collection (out of {len(flat_movies)})")
    return rating_key_map


async def _remove_plex_collections(
    plex_client: PlexClient,
    movies: list,
    library_map: dict
) -> None:
    """Remove movies from Plex collection using Maintainerr-style tag removal."""
    
    conn = get_connection()
    try:
        plex_config = conn.execute("SELECT collection_key, url FROM plex_config WHERE id = 1").fetchone()
        collection_key = plex_config["collection_key"] if plex_config else None
        collection_name = None
    
        # If no collection key saved, use default name
        if not collection_key:
            collection_name = "Movies Leaving Soon"
            logger.info(f"No Plex collection selected, using default: '{collection_name}'")
        else:
            # Try to use saved collection
            from plexapi.server import PlexServer
            from plexapi.exceptions import NotFound
        
            server = PlexServer(plex_config["url"], plex_client.api_key)
        
            try:
                collection_obj = server.fetchItem(int(collection_key))
                collection_name = collection_obj.title
                logger.info(f"Using Plex collection: '{collection_name}' (key: {collection_key})")
            except NotFound:
                logger.warning(f"Collection key {collection_key} not found. Will attempt to find or create by name.")
                collection_key = None  # Reset so we fall back to name-based lookup
                collection_name = "Movies Leaving Soon"  # Default fallback
            except Exception as e:
                logger.error(f"Failed to fetch collection: {e}")
                collection_key = None
                collection_name = "Movies Leaving Soon"
    
        # If we don't have a valid key, ensure collection exists by name
        if not collection_key and collection_name:
            collection_key = await plex_client.ensure_collection(collection_name)
        
            if collection_key:
                # Save the key to database for next time
                conn.execute(
                    "UPDATE plex_config SET collection_key = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1",
                    (collection_key,)
                )
                conn.commit()
                logger.info(f"✅ Database updated with collection key: {collection_key}")
            else:
                logger.warning(f"❌ Failed to ensure collection '{collection_name}' exists. Skipping removal.")
                return
    
        # If we still don't have a key, skip
        if not collection_key:
            return
    
    finally:
        conn.close()
    
    flat_movies = []
    for movie in movies:
        if movie.get("is_collection"):
            flat_movies.extend(movie.get("movies", []))
        else:
            flat_movies.append(movie)
    
    for movie in flat_movies:
        title = movie.get("movie_title")
        year = movie.get("movie_year")
        tmdb_id = movie.get("tmdb_id")
    
        if not title or not year:
            continue
    
        # Primary: Try TMDb ID first
        rating_key = None
        if tmdb_id:
            rating_key = library_map.get(f"tmdb:{tmdb_id}")
    
        # Fallback: Title|Year (unchanged)
        if not rating_key:
            key = f"{title.lower()}|{year}"
            rating_key = library_map.get(key)
    
        if not rating_key:
            continue
    
        success = await plex_client.sync_collection(
            item_rating_key=rating_key,
            collection_name=collection_name,
            should_be_in=False
        )
        
        if success:
            logger.info(f"Removed '{title}' from Plex collection '{collection_name}'")

        # Throttle: prevent Plex rate-limiting (returns 401 on burst)
        await asyncio.sleep(0.25)


async def _build_plex_library_map(plex_client: PlexClient) -> dict:
    library_items = await plex_client.get_library_items()
    library_map = {}
    for item in library_items:
        rating_key = item.get("rating_key")
        if not rating_key:
            continue
            
        # Primary key: TMDb ID
        tmdb_id = item.get("tmdb_id")
        if tmdb_id:
            library_map[f"tmdb:{tmdb_id}"] = rating_key
            # Only log first 10 to avoid spam
            if len(library_map) < 10:
                logger.info(f"🔍 MAP: Added 'tmdb:{tmdb_id}' -> {rating_key}")
        
        # Fallback key: Title|Year (unchanged)
        title = item.get("title")
        year = item.get("year")
        if title and year:
            key = f"{title.lower()}|{year}"
            library_map[key] = rating_key
    
    logger.info(f"Built Plex library map with {len(library_map)} entries ({len([k for k in library_map if k.startswith('tmdb:')])} TMDb keys, {len([k for k in library_map if '|' in k])} title|year keys)")
    return library_map


async def run_score_cycle():
    """Score all movies and mark top N for deletion based on max_queued setting."""
    lock_acquired = await acquire_run_lock("score")
    if not lock_acquired:
        logger.info("Score run skipped - another run in progress")
        return

    try:
        conn = get_connection()

        # Load configs
        radarr_config = conn.execute("SELECT * FROM radarr_config WHERE id = 1").fetchone()
        plex_config = conn.execute("SELECT * FROM plex_config WHERE id = 1").fetchone()
        settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()

        # Helper function to construct poster URL
        def get_poster_url(movie_id):
            if not radarr_config or not radarr_config["url"] or not radarr_config["api_key"]:
                return None
            radarr_base = radarr_config["url"].rstrip("/")
            radarr_key = radarr_config["api_key"]
            return f"{radarr_base}/api/v3/MediaCover/{movie_id}/poster.jpg?apikey={radarr_key}"

        if not radarr_config or not radarr_config["url"] or not radarr_config["api_key"]:
            logger.error("Radarr not configured, cannot run score cycle")
            return

        # Check if Radarr is reachable
        radarr_client = RadarrClient(radarr_config["url"], radarr_config["api_key"])
        radarr_ok, radarr_msg = await radarr_client.test_connection()
        if not radarr_ok:
            logger.error(f"Radarr connection failed: {radarr_msg}")
            return

        # Get Plex client and data if enabled
        plex_client = None
        plex_play_counts = None
        plex_library_map = {}
        plex_enabled = bool(
            plex_config and plex_config["enabled"] and
            plex_config["url"] and plex_config["api_key"]
        )

        if plex_enabled:
            plex_client = PlexClient(plex_config["url"], plex_config["api_key"])
            plex_ok, plex_msg = await plex_client.test_connection()
            if plex_ok:
                plex_library_map, plex_play_counts = await asyncio.gather(
                    _build_plex_library_map(plex_client),
                    plex_client.get_play_counts_by_tmdb()
                )
                logger.info(f"Fetched Plex data: {len(plex_play_counts)} TMDb play counts")
            
                _active_run["current_movie"] = f"Fetched Plex watch history for {len(plex_play_counts)} movies"
                _active_run["current"] = 20
            else:
                logger.warning(f"Plex connection failed: {plex_msg}, continuing without watch data")
                plex_enabled = False

        # Fetch movies from Radarr
        movies = await radarr_client.get_movies()

        _active_run["current_movie"] = f"Fetched {len(movies)} movies from Radarr"
        _active_run["current"] = 10
        _active_run["total"] = 100

        # ===== CLEANUP: Remove stale cache entries for movies no longer in Radarr =====
        current_movie_ids = {movie["id"] for movie in movies if movie.get("id")}

        if current_movie_ids:
            # Get all movie IDs currently in cache
            cached_ids = conn.execute("SELECT movie_id FROM scored_movies_cache").fetchall()
            cached_id_set = {row["movie_id"] for row in cached_ids}
    
            # Find IDs that are in cache but not in Radarr
            stale_ids = cached_id_set - current_movie_ids
    
            if stale_ids:
                placeholders = ",".join("?" * len(stale_ids))
                conn.execute(
                    f"DELETE FROM scored_movies_cache WHERE movie_id IN ({placeholders})",
                    tuple(stale_ids)
                )
                logger.info(f"Cleaned {len(stale_ids)} stale entries from cache (movies no longer in Radarr)")

        # Score movies
        engine = ScoringEngine(conn)
        engine.reload_config()  # <-- ADD THIS LINE
        logger.info(f"DEBUG: size_max_gb = {engine.size_max_gb}, age_max_days = {engine.age_max_days}")  # <-- ADD THIS LINE
        
        # Stamp keep_forever from cache onto Radarr movie dicts so the scoring
        # engine forces raw_score = 0 for kept movies and their collections.
        kept_rows = conn.execute(
            "SELECT movie_id, collection_id FROM scored_movies_cache WHERE keep_forever = 1"
        ).fetchall()
        kept_movie_ids = {r["movie_id"] for r in kept_rows if r["movie_id"]}
        kept_collection_ids = {r["collection_id"] for r in kept_rows if r["collection_id"]}
        for movie in movies:
            if movie.get("id") in kept_movie_ids:
                movie["keep_forever"] = True
            elif movie.get("collection", {}).get("tmdbId") in kept_collection_ids if isinstance(movie.get("collection"), dict) else False:
                movie["keep_forever"] = True

        _active_run["current_movie"] = f"Scoring {len(movies)} movies..."
        _active_run["current"] = 30
        
        scored_movies = engine.get_scored_movies(movies, plex_play_counts, plex_enabled)

        _active_run["current_movie"] = f"Scored {len(scored_movies)} entries"
        _active_run["current"] = 60
        
        logger.info(f"Scored {len(scored_movies)} entries ({len(movies)} total movies)")

        # ===== STEP 1: Get existing scheduled movies (for Plex cleanup later) =====
        existing_scheduled = {}  # Keyed by movie_id OR collection_id
        existing_scheduled_movies = []
        existing = conn.execute(
            "SELECT movie_id, movie_title, movie_year, collection_id, scheduled_date FROM scored_movies_cache WHERE scheduled_for_deletion = 1 AND scheduled_date IS NOT NULL"
        ).fetchall()
        for row in existing:
            # Store by movie_id
            existing_scheduled[row["movie_id"]] = row["scheduled_date"]
            # Also store by collection_id if this is a collection member
            if row["collection_id"]:
                existing_scheduled[row["collection_id"]] = row["scheduled_date"]
            existing_scheduled_movies.append(dict(row))

        unique_collections = len(set(r["collection_id"] for r in existing if r["collection_id"]))
        unique_movies = len(set(r["movie_id"] for r in existing))
        logger.info(f"Found {unique_movies} currently scheduled movies (including {unique_collections} unique collections) - {len(existing_scheduled)} total keys in lookup dictionary")

        # ===== STEP 2: Clear existing scheduled flags and dates (keep manual entries) =====
        conn.execute("""
            UPDATE scored_movies_cache 
            SET scheduled_for_deletion = 0, scheduled_date = NULL 
            WHERE manual_for_deletion = 0
        """)
        
        # ===== STEP 3: Insert or update all scored movies in cache =====
        for entry in scored_movies:
            if entry.get("is_collection"):
                for member in entry.get("movies", []):
                    # Check if movie already exists to determine if it's manual
                    existing = conn.execute(
                        "SELECT manual_for_deletion, scheduled_date, keep_forever FROM scored_movies_cache WHERE movie_id = ?",
                        (member["movie_id"],)
                    ).fetchone()
        
                    if existing and existing[0] == 1:
                        # MANUAL MOVIE - Use UPDATE to preserve scheduled_date
                        poster_url = get_poster_url(member["movie_id"])
                        conn.execute("""
                            UPDATE scored_movies_cache 
                            SET movie_title = ?,
                                movie_year = ?,
                                tmdb_id = ?,
                                tmdb_rating = ?,
                                size_gb = ?,
                                age_days = ?,
                                quality = ?,
                                monitored = ?,
                                normalized_score = ?,
                                raw_score = ?,
                                factors = ?,
                                plex_play_count = ?,
                                collection_name = ?,
                                collection_id = ?,
                                is_collection = ?,
                                scheduled_for_deletion = 0,
                                cached_at = CURRENT_TIMESTAMP,
                                poster_url = ?
                            WHERE movie_id = ?
                        """, (
                            member["movie_title"],
                            member["movie_year"],
                            member.get("tmdb_id"),
                            member["tmdb_rating"],
                            member["size_gb"],
                            member["age_days"],
                            member["quality"],
                            1 if member["monitored"] else 0,
                            entry["normalized_score"],
                            entry["raw_score"],
                            json.dumps(member["factors"]),
                            member.get("plex_play_count", 0),
                            entry.get("collection_title"),
                            entry.get("collection_id"),
                            1,  # is_collection
                            poster_url,
                            member["movie_id"],
                        ))

                    else:
                        # AUTO MOVIE - Use INSERT OR REPLACE
                        manual_value = existing[0] if existing else 0
                        scheduled_date_value = existing[1] if existing else None
                        keep_value = existing[2] if existing else 0
            
                        poster_url = get_poster_url(member["movie_id"])
                        conn.execute("""
                            INSERT OR REPLACE INTO scored_movies_cache
                            (movie_id, movie_title, movie_year, tmdb_id, tmdb_rating,
                             size_gb, age_days, quality, monitored, normalized_score,
                             raw_score, factors, plex_play_count,
                             collection_name, collection_id, is_collection,
                             scheduled_for_deletion, scheduled_date, poster_url, cached_at, manual_for_deletion, keep_forever, individual_normalized_score, individual_raw_score)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?, ?, ?)
                        """, (
                            member["movie_id"],
                            member["movie_title"],
                            member["movie_year"],
                            member.get("tmdb_id"),
                            member["tmdb_rating"],
                            member["size_gb"],
                            member["age_days"],
                            member["quality"],
                            1 if member["monitored"] else 0,
                            entry["normalized_score"],
                            entry["raw_score"],
                            json.dumps(member["factors"]),
                            member.get("plex_play_count", 0),
                            entry.get("collection_title"),
                            entry.get("collection_id"),
                            1,  # is_collection
                            0,  # scheduled_for_deletion
                            scheduled_date_value,
                            poster_url,
                            manual_value,
                            keep_value,
                            member.get("score", 0),
                            member.get("raw_score", 0),
                        ))

            else:
                # Check if movie already exists to determine if it's manual
                existing = conn.execute(
                    "SELECT manual_for_deletion, scheduled_date, keep_forever FROM scored_movies_cache WHERE movie_id = ?",
                    (entry["movie_id"],)
                ).fetchone()
    
                if existing and existing[0] == 1:
                    # MANUAL MOVIE - Use UPDATE to preserve scheduled_date
                    poster_url = get_poster_url(entry["movie_id"])
                    conn.execute("""
                        UPDATE scored_movies_cache 
                        SET movie_title = ?,
                            movie_year = ?,
                            tmdb_id = ?,
                            tmdb_rating = ?,
                            size_gb = ?,
                            age_days = ?,
                            quality = ?,
                            monitored = ?,
                            normalized_score = ?,
                            raw_score = ?,
                            factors = ?,
                            plex_play_count = ?,
                            collection_name = ?,
                            collection_id = ?,
                            is_collection = ?,
                            scheduled_for_deletion = 0,
                            cached_at = CURRENT_TIMESTAMP,
                            poster_url = ?
                        WHERE movie_id = ?
                    """, (
                        entry["movie_title"],
                        entry["movie_year"],
                        entry.get("tmdb_id"),
                        entry["tmdb_rating"],
                        entry["size_gb"],
                        entry["age_days"],
                        entry["quality"],
                        1 if entry["monitored"] else 0,
                        entry["normalized_score"],
                        entry["raw_score"],
                        json.dumps(entry["factors"]),
                        entry.get("plex_play_count", 0),
                        None,  # collection_name
                        None,  # collection_id
                        0,  # is_collection
                        poster_url,
                        entry["movie_id"],
                    ))

                else:
                    # AUTO MOVIE - Use INSERT OR REPLACE
                    manual_value = existing[0] if existing else 0
                    scheduled_date_value = existing[1] if existing else None
                    keep_value = existing[2] if existing else 0
                    poster_url = get_poster_url(entry["movie_id"])
        
                    conn.execute("""
                        INSERT OR REPLACE INTO scored_movies_cache
                        (movie_id, movie_title, movie_year, tmdb_id, tmdb_rating,
                         size_gb, age_days, quality, monitored, normalized_score,
                         raw_score, factors, plex_play_count,
                         collection_name, collection_id, is_collection,
                         scheduled_for_deletion, scheduled_date, poster_url, cached_at, manual_for_deletion, keep_forever)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
                    """, (
                        entry["movie_id"],
                        entry["movie_title"],
                        entry["movie_year"],
                        entry.get("tmdb_id"),
                        entry["tmdb_rating"],
                        entry["size_gb"],
                        entry["age_days"],
                        entry["quality"],
                        1 if entry["monitored"] else 0,
                        entry["normalized_score"],
                        entry["raw_score"],
                        json.dumps(entry["factors"]),
                        entry.get("plex_play_count", 0),
                        None,
                        None,
                        0,  # is_collection
                        0,  # scheduled_for_deletion
                        scheduled_date_value,
                        poster_url,
                        manual_value,
                        keep_value,
                    ))
        
        conn.commit()
        logger.info(f"Updated scored_movies_cache with {len(scored_movies)} entries")

        # ===== STEP 4: Determine top N movies to schedule =====
        max_queued = settings["max_queued"] if settings else 20
        threshold = settings["min_score_threshold"] if settings else 0
        deletions_per_day = int(settings["deletions_per_day"]) if settings and settings["deletions_per_day"] is not None else 0
        base_delay_days = settings["delete_after_days"] if settings else 7

        # Count manually queued movies (they stay queued regardless)
        manual_count = conn.execute("""
            SELECT COUNT(*) as count 
            FROM scored_movies_cache 
            WHERE scheduled_for_deletion = 1 AND manual_for_deletion = 1
        """).fetchone()["count"]

        logger.info(f"Found {manual_count} manually queued movies (preserved, counted toward cap)")

        # ===== BLOCK-FILL LOGIC =====
        # Count SLOTS currently preserved (collections count as 1 slot, individuals as 1).
        # Uses existing_scheduled_movies (captured in STEP 1) because STEP 2 cleared flags.
        preserved_slot_keys = set()
        for row in existing_scheduled_movies:
            if row["collection_id"]:
                preserved_slot_keys.add(("coll", row["collection_id"]))
            else:
                preserved_slot_keys.add(("movie", row["movie_id"]))
        preserved_slots = len(preserved_slot_keys)

        currently_queued = preserved_slots + manual_count
        headroom = max_queued - currently_queued

        # Block-fill: only add in whole blocks of deletions_per_day.
        # deletions_per_day == 0 -> no blocking, fill all available headroom.
        if deletions_per_day > 0:
            fill_slots = (headroom // deletions_per_day) * deletions_per_day
            if fill_slots < 0:
                fill_slots = 0
        else:
            fill_slots = max(headroom, 0)

        logger.info(
            f"Block-fill: max_queued={max_queued}, preserved={preserved_slots}, "
            f"manual={manual_count}, headroom={headroom}, "
            f"deletions_per_day={deletions_per_day} -> fill_slots={fill_slots}"
        )

        # Diagnostic: surface over-cap state caused by manual entries
        if currently_queued > max_queued:
            pause_reason = (
                f"auto-fill paused until headroom >= {deletions_per_day}"
                if deletions_per_day > 0
                else "auto-fill limited to available headroom (unlimited mode)"
            )
            logger.info(
                f"Queue over cap ({currently_queued}/{max_queued}) due to manual entries — {pause_reason}"
            )

        # Get all movies sorted by normalized_score (highest first) - exclude manual and kept
        # For collections, use collection_id as the unique identifier (one slot per collection)
        all_movies = conn.execute("""
            SELECT 
                COALESCE(collection_id, movie_id) as movie_id,
                MAX(normalized_score) as normalized_score,
                MIN(scheduled_date) as scheduled_date
            FROM scored_movies_cache
            WHERE normalized_score > ? 
              AND manual_for_deletion = 0
              AND keep_forever = 0
              AND (collection_id IS NULL OR collection_id NOT IN (
                  SELECT DISTINCT collection_id FROM scored_movies_cache 
                  WHERE keep_forever = 1 AND collection_id IS NOT NULL
              ))
            GROUP BY COALESCE(collection_id, movie_id)
            ORDER BY MAX(normalized_score) DESC
        """, (threshold,)).fetchall()

        # Split into preserved (keep slot) and new candidates (fill blocks only)
        preserved_entries = [m for m in all_movies if m["movie_id"] in existing_scheduled]
        candidates = [m for m in all_movies if m["movie_id"] not in existing_scheduled]
        top_movies_new = candidates[:fill_slots]

        # top_movies = preserved + new block. STEP 5 re-marks preserved scheduled,
        # and staggers only the new ones (new_movie_index counts new only).
        top_movies = preserved_entries + top_movies_new

        logger.info(
            f"Scheduling {len(top_movies_new)} new slot(s) "
            f"(preserved: {len(preserved_entries)}, fill target: {fill_slots}, "
            f"eligible new candidates: {len(candidates)}, threshold: {threshold})"
        )
        
        # ===== STEP 5: Assign scheduled dates with staggering =====
        # NOTE: existing_scheduled was populated BEFORE we cleared the flags
        
        current_time = datetime.now()
        
        # ----- Compute start day for NEW movies (tail-append) -----
        # Preserved movies keep their dates. New movies append after the tail,
        # batched at deletions_per_day, never before today + base_delay_days.
        
        def _parse_date(value):
            """Safely parse a scheduled_date value. Returns None if unparseable."""
            if isinstance(value, datetime):
                return value
            try:
                return datetime.fromisoformat(value)
            except (ValueError, TypeError):
                return None
        
        if existing_scheduled:
            parsed_dates = [
                d for d in (_parse_date(v) for v in existing_scheduled.values())
                if d is not None
            ]
            if parsed_dates:
                tail_date = max(parsed_dates)
            else:
                # All values were unparseable — fall back to cold-start behavior
                logger.warning(
                    f"Could not parse any existing scheduled_date values "
                    f"({len(existing_scheduled)} entries). Falling back to cold-start tail."
                )
                tail_date = current_time + timedelta(days=base_delay_days - 1)
        else:
            tail_date = current_time + timedelta(days=base_delay_days - 1)
        
        if deletions_per_day > 0:
            start_day = max(
                tail_date + timedelta(days=1),
                current_time + timedelta(days=base_delay_days)
            )
        else:
            # deletions_per_day == 0: all new movies on one day
            start_day = max(
                tail_date + timedelta(days=1),
                current_time + timedelta(days=base_delay_days)
            )
        
        new_movie_index = 0  # counts NEW movies only, not preserved
        
        for idx, movie in enumerate(top_movies):
            group_id = movie["movie_id"]

            # Check if this group (movie or collection) was already scheduled
            if group_id in existing_scheduled:
                # Keep existing scheduled date
                original_date = existing_scheduled[group_id]
        
                # Check if this is a collection (has rows with this collection_id)
                is_collection = conn.execute(
                    "SELECT COUNT(*) as count FROM scored_movies_cache WHERE collection_id = ?",
                    (group_id,)
                ).fetchone()["count"] > 0
        
                if is_collection:
                    conn.execute(
                        "UPDATE scored_movies_cache SET scheduled_for_deletion = 1, scheduled_date = ? WHERE collection_id = ?",
                        (original_date, group_id)
                    )
                    logger.info(f"PRESERVED: Collection (ID: {group_id}) keeps existing scheduled date {original_date} (rank #{idx+1})")
                else:
                    conn.execute(
                        "UPDATE scored_movies_cache SET scheduled_for_deletion = 1, scheduled_date = ? WHERE movie_id = ?",
                        (original_date, group_id)
                    )
                    logger.info(f"PRESERVED: Movie (ID: {group_id}) keeps existing scheduled date {original_date} (rank #{idx+1})")
            else:
                # New movie entering top N — batch from start_day using new_movie_index
                if deletions_per_day > 0:
                    batch_number = new_movie_index // deletions_per_day
                    scheduled_date = start_day + timedelta(days=batch_number)
                else:
                    scheduled_date = start_day
        
                scheduled_date_str = scheduled_date.isoformat()
                new_movie_index += 1
        
                # Check if this is a collection
                is_collection = conn.execute(
                    "SELECT COUNT(*) as count FROM scored_movies_cache WHERE collection_id = ?",
                    (group_id,)
                ).fetchone()["count"] > 0
        
                if is_collection:
                    conn.execute("""
                        UPDATE scored_movies_cache 
                        SET scheduled_for_deletion = 1, scheduled_date = ?
                        WHERE collection_id = ?
                    """, (scheduled_date_str, group_id))
                    logger.info(f"SCHEDULED: New collection (ID: {group_id}) (rank #{idx+1}) for {scheduled_date_str}")
                else:
                    conn.execute("""
                        UPDATE scored_movies_cache 
                        SET scheduled_for_deletion = 1, scheduled_date = ?
                        WHERE movie_id = ?
                    """, (scheduled_date_str, group_id))
                    logger.info(f"SCHEDULED: New movie (rank #{idx+1}) for {scheduled_date_str}")
        
        # ===== STEP 6: Ensure all other movies are marked as not scheduled =====
        conn.execute("""
            UPDATE scored_movies_cache 
            SET scheduled_for_deletion = 0, scheduled_date = NULL
            WHERE (movie_id NOT IN (
                SELECT movie_id FROM scored_movies_cache 
                WHERE scheduled_for_deletion = 1
            )
            AND manual_for_deletion = 0)
            OR keep_forever = 1
        """)

        # ===== STEP 6a: Ensure manually queued movies remain scheduled =====
        conn.execute("""
            UPDATE scored_movies_cache 
            SET scheduled_for_deletion = 1 
            WHERE manual_for_deletion = 1
            AND keep_forever = 0
        """)
        logger.info(f"Preserved manually queued movies in schedule")
        
        conn.commit()
        
        # ===== STEP 6b: Get new scheduled movie IDs =====
        new_scheduled_ids = set()
        new_scheduled = conn.execute(
            "SELECT movie_id FROM scored_movies_cache WHERE scheduled_for_deletion = 1"
        ).fetchall()
        for row in new_scheduled:
            new_scheduled_ids.add(row["movie_id"])
        
        # ===== STEP 6c: Find movies that were removed from the schedule =====
        old_scheduled_ids = set(existing_scheduled.keys())
        removed_movie_ids = old_scheduled_ids - new_scheduled_ids
        
        # ===== STEP 6d: Remove removed movies from Plex collection =====
        if removed_movie_ids and plex_enabled and plex_client and plex_config and plex_config["collection_key"]:
            # Get full movie details for removed movies
            placeholders = ",".join("?" * len(removed_movie_ids))
            removed_movies_data = conn.execute(
                f"SELECT movie_id, movie_title, movie_year FROM scored_movies_cache WHERE movie_id IN ({placeholders})",
                tuple(removed_movie_ids)
            ).fetchall()
            
            if removed_movies_data:
                removed_movies_list = [dict(row) for row in removed_movies_data]
                logger.info(f"Removing {len(removed_movies_list)} movies from Plex collection (fell out of queue due to reranking)")
                await _remove_plex_collections(plex_client, removed_movies_list, plex_library_map)

        # ===== STEP 6e: Remove kept movies from Plex collection =====
        # Kept movies must not stay in "Movies Leaving Soon". This catches any
        # kept movie still in the collection that STEP 6d didn't already cover
        # (e.g., kept but not previously in existing_scheduled). Movies already
        # handled by STEP 6d are excluded to avoid duplicate Plex calls.
        if plex_enabled and plex_client and plex_config and plex_config["collection_key"]:
            kept_movies = conn.execute(
                "SELECT movie_id, movie_title, movie_year, tmdb_id FROM scored_movies_cache WHERE keep_forever = 1"
            ).fetchall()
            if kept_movies:
                already_removed = set(removed_movie_ids or set())
                kept_movies_to_remove = [
                    dict(m) for m in kept_movies if m["movie_id"] not in already_removed
                ]
                if kept_movies_to_remove:
                    logger.info(f"Removing {len(kept_movies_to_remove)} kept movies from Plex collection")
                    await _remove_plex_collections(
                        plex_client,
                        kept_movies_to_remove,
                        plex_library_map
                    )
        
        scheduled_count = conn.execute(
            "SELECT COUNT(*) as count FROM scored_movies_cache WHERE scheduled_for_deletion = 1"
        ).fetchone()["count"]

        manual_count_final = conn.execute(
            "SELECT COUNT(*) as count FROM scored_movies_cache WHERE scheduled_for_deletion = 1 AND manual_for_deletion = 1"
        ).fetchone()["count"]

        logger.info(f"Score cycle complete: {scheduled_count} movies scheduled (auto: {scheduled_count - manual_count_final}, manual: {manual_count_final}) - Slots filled: {preserved_slots + len(top_movies_new)}/{max_queued}")
          
        # ===== STEP 7: Sync with Plex collection if enabled (ONLY for newly scheduled movies) =====
        if plex_enabled and plex_client and plex_config and plex_config["collection_key"]:
            # Get movies that were newly scheduled in this run
            # These are movies that are now scheduled but were NOT in existing_scheduled
            newly_scheduled_ids = new_scheduled_ids - old_scheduled_ids
    
            if newly_scheduled_ids:
                placeholders = ",".join("?" * len(newly_scheduled_ids))
                newly_scheduled_movies = conn.execute(
                    f"SELECT movie_id, movie_title, movie_year, tmdb_id FROM scored_movies_cache WHERE movie_id IN ({placeholders})",
                    tuple(newly_scheduled_ids)
                ).fetchall()
        
                if newly_scheduled_movies:
                    # Build library map if not already done
                    if not plex_library_map:
                        plex_library_map = await _build_plex_library_map(plex_client)
            
                    rating_key_map = await _apply_plex_collections(
                        plex_client,
                        [dict(m) for m in newly_scheduled_movies],
                        plex_library_map
                    )
                    logger.info(f"Added {len(rating_key_map)} newly scheduled movies to Plex collection")
            else:
                logger.debug("No newly scheduled movies to add to Plex collection")

        # ===== STEP 8: Repair any scheduled movies missing from Plex collection =====
        # Sweeps the full scheduled queue every run so any movie that STEP 7 failed to
        # add (transient Plex error, library-map miss, Plex disabled at run time, etc.)
        # gets re-added on the next run. This is deliberate: a movie drops out of
        # "newly scheduled" after one run, so this full sweep is the only recovery path.
        #
        # Trade-off: N PUT requests per run where N = full queue size. Acceptable at
        # current queue caps; if max_queued grows large or Plex rate-limits, switch to
        # a diff-based repair (fetch collection members, PUT only missing entries).
        if plex_enabled and plex_client and plex_config and plex_config["collection_key"]:
            all_scheduled = conn.execute(
                "SELECT movie_id, movie_title, movie_year, tmdb_id FROM scored_movies_cache WHERE scheduled_for_deletion = 1"
            ).fetchall()
    
            if all_scheduled and len(all_scheduled) > 0:
                if not plex_library_map:
                    plex_library_map = await _build_plex_library_map(plex_client)
        
                logger.info(f"REPAIR: Verifying {len(all_scheduled)} scheduled movies are in Plex collection...")
                await _apply_plex_collections(
                    plex_client,
                    [dict(m) for m in all_scheduled],
                    plex_library_map
                )
        
        _active_run["current_movie"] = f"Score cycle complete: {scheduled_count} movies scheduled"
        _active_run["current"] = 100

    except Exception as e:
        logger.error(f"Score cycle failed: {e}")
        import traceback
        traceback.print_exc()
    finally:
        if 'conn' in locals():
            conn.close()
        await release_run_lock()


async def run_cull_cycle(dry_run: bool = False):
    """
    Delete movies that have passed their scheduled deletion date.
    If dry_run=True, returns the list of due movies without deleting anything.
    """
    lock_acquired = await acquire_run_lock("cull")
    if not lock_acquired:
        logger.info("Cull run skipped - another run in progress")
        return

    try:
        conn = get_connection()

        # Load configs
        radarr_config = conn.execute("SELECT * FROM radarr_config WHERE id = 1").fetchone()
        plex_config = conn.execute("SELECT * FROM plex_config WHERE id = 1").fetchone()

        if not radarr_config or not radarr_config["url"] or not radarr_config["api_key"]:
            logger.error("Radarr not configured, cannot run cull cycle")
            return

        # Get Plex client if enabled
        plex_client = None
        plex_library_map = {}
        plex_enabled = bool(
            plex_config and plex_config["enabled"] and
            plex_config["url"] and plex_config["api_key"]
        )

        if plex_enabled:
            plex_client = PlexClient(plex_config["url"], plex_config["api_key"])
            plex_ok, _ = await plex_client.test_connection()
            if plex_ok:
                plex_library_map = await _build_plex_library_map(plex_client)
            else:
                logger.warning("Plex connection failed, labels will not be removed")
                plex_enabled = False

        # Get due movies from scored_movies_cache
        now = datetime.now().isoformat()
        due_movies = conn.execute("""
            SELECT movie_id, movie_title, movie_year, size_gb, normalized_score as score,
                    scheduled_date, tmdb_id, age_days, quality, tmdb_rating
            FROM scored_movies_cache
            WHERE scheduled_for_deletion = 1 
            AND scheduled_date IS NOT NULL 
            AND scheduled_date <= ?
            AND keep_forever = 0
        """, (now,)).fetchall()

        if not due_movies:
            logger.info("No movies due for deletion")
            if dry_run:
                _active_run["dry_run_results"] = []
                _active_run["current_movie"] = "Dry run complete — no movies due for deletion"
            return

        logger.info(f"Found {len(due_movies)} movies due for deletion")

        # ===== PROGRESS UPDATE: Starting cull =====
        _active_run["total"] = 100
        _active_run["current"] = 0
        _active_run["current_movie"] = f"Preparing to delete {len(due_movies)} movies..."
        # ===== END PROGRESS UPDATE =====
        
        # If dry run, just return the list without deleting
        if dry_run:
            results = [dict(movie) for movie in due_movies]
            _active_run["dry_run_results"] = results
            _active_run["current_movie"] = f"Dry run complete — {len(results)} movies would be deleted"
            logger.info(f"Dry cull run complete: {len(results)} movies would be deleted")
            return

        # Normal deletion logic
        radarr_client = RadarrClient(radarr_config["url"], radarr_config["api_key"])

        deleted = 0
        failed = 0

        for movie in due_movies:
            logger.info(f"Deleting: {movie['movie_title']} (scheduled: {movie['scheduled_date']})")

            try:
                result = await radarr_client.delete_movie_entirely(movie["movie_id"])

                if result["success"]:
                    # Record in deletion history
                    conn.execute("""
                        INSERT INTO deletion_history
                        (movie_id, movie_title, movie_year, size_gb, score, status,
                         age_days, tmdb_rating, quality)
                        VALUES (?, ?, ?, ?, ?, 'deleted', ?, ?, ?)
                    """, (
                        movie["movie_id"],
                        movie["movie_title"],
                        movie["movie_year"],
                        movie["size_gb"],
                        movie["score"],
                        movie["age_days"],      # ← Direct access (None is fine)
                        movie["tmdb_rating"],   # ← Direct access
                        movie["quality"]        # ← Direct access
                    ))
                    
                    # Remove from cache (movie no longer exists)
                    conn.execute(
                        "DELETE FROM scored_movies_cache WHERE movie_id = ?",
                        (movie["movie_id"],)
                    )
                    
                    deleted += 1
                    logger.info(f"Deleted: {movie['movie_title']}")

                    # ===== PROGRESS UPDATE: Movie deleted =====
                    percent_complete = int(((deleted + failed) / len(due_movies)) * 100) if due_movies else 0
                    _active_run["current"] = percent_complete
                    _active_run["current_movie"] = f"Deleted: {movie['movie_title']} ({deleted + failed} of {len(due_movies)})"
                    # ===== END PROGRESS UPDATE =====

                    # Remove from Plex collection after successful deletion
                    if plex_enabled and plex_client and plex_config["collection_key"]:
                        await _remove_plex_collections(
                            plex_client,
                            [dict(movie)],
                            plex_library_map
                        )
                else:
                    logger.error(f"Delete failed for {movie['movie_title']}: {result['message']}")
                    conn.execute("""
                        INSERT INTO deletion_history
                        (movie_id, movie_title, movie_year, size_gb, score, status, error_message,
                         age_days, tmdb_rating, quality)
                        VALUES (?, ?, ?, ?, ?, 'failed', ?, ?, ?, ?)
                    """, (
                        movie["movie_id"],
                        movie["movie_title"],
                        movie["movie_year"],
                        movie["size_gb"],
                        movie["score"],
                        result["message"],
                        movie["age_days"],      # ← Change from .get() to direct access
                        movie["tmdb_rating"],   # ← Change from .get() to direct access
                        movie["quality"]        # ← Change from .get() to direct access
                    ))
                    
                    # Remove scheduled flag but keep in cache
                    conn.execute("""
                        UPDATE scored_movies_cache 
                        SET scheduled_for_deletion = 0, scheduled_date = NULL
                        WHERE movie_id = ?
                    """, (movie["movie_id"],))
                    
                    failed += 1

                    # ===== PROGRESS UPDATE: Movie failed =====
                    percent_complete = int(((deleted + failed) / len(due_movies)) * 100) if due_movies else 0
                    _active_run["current"] = percent_complete
                    _active_run["current_movie"] = f"Failed: {movie['movie_title']} ({deleted + failed} of {len(due_movies)})"
                    # ===== END PROGRESS UPDATE =====

                conn.commit()
                await asyncio.sleep(1)

            except Exception as e:
                logger.error(f"Error deleting {movie['movie_title']}: {e}")
                conn.execute("""
                    UPDATE scored_movies_cache 
                    SET scheduled_for_deletion = 0, scheduled_date = NULL
                    WHERE movie_id = ?
                """, (movie["movie_id"],))
                failed += 1
                conn.commit()

        logger.info(f"Cull cycle complete: deleted {deleted}, failed {failed}")

        # ===== PROGRESS UPDATE: Complete =====
        _active_run["current_movie"] = f"Cull cycle complete: deleted {deleted}, failed {failed}"
        _active_run["current"] = 100
        # ===== END PROGRESS UPDATE =====

    except Exception as e:
        logger.error(f"Cull cycle failed: {e}")
    finally:
        if 'conn' in locals():
            conn.close()
        await release_run_lock()