# audible_downloader/sync_logic.py

import json
import os
import sqlite3
import subprocess

import requests  # type: ignore

from . import CONFIG_DIR, DATABASE_DIR

# Import necessary components from our other modules
from .db import get_db_connection
from .logger import log
from .process_registry import process_registry

# Root of the final library, walked by the deep sync's filesystem scan. A module
# constant (not a literal inside the scan function) so tests can point it at a
# temp directory — same pattern as import_logic.DATA_DIR.
AUDIOBOOK_LIBRARY_PATH = "/data"


# --- Private Helper: Yields progress updates in the correct format ---
def _yield_progress(status_text, progress, stage_text=None):
    """
    A helper generator to format and yield progress updates.
    Optionally includes a stage_text for major phase updates.
    """
    payload = {
        "asin": "sync-job",  # A consistent fake ASIN for the UI to track the sync job
        "status_text": status_text,
        "progress": progress,
    }
    # NEW: If stage_text is provided, add it to the payload.
    if stage_text:
        payload["stage_text"] = stage_text

    yield f"EVENT_SYNC_UPDATE:{json.dumps(payload)}"


# --- Private Helper 1: Fetch and update books from Audible API ---
def _fetch_and_update_from_audible(job_id, sync_mode="DEEP"):
    """
    Generator that fetches the full library from Audible's API,
    processes covers, and inserts/updates book records in the database.
    Yields progress updates and returns the total number of books found.
    """
    # --- START: MODIFICATION ---
    # The stage text and progress calculations now depend on the sync mode.
    stage_text = "Phase 1/1: Fetching from Audible" if sync_mode == "FAST" else "Phase 1/3: Fetching from Audible"
    yield from _yield_progress("Fetching library from Audible...", 5, stage_text=stage_text)
    # --- END: MODIFICATION ---

    all_items = []
    page = 1
    page_size = 1000

    while True:
        try:
            endpoint = (
                f"/1.0/library?num_results={page_size}&page={page}"
                f"&response_groups=media,contributors,series,product_attrs,product_desc"
            )
            command = ["audible", "api", endpoint]
            env = os.environ.copy()
            env["HOME"] = DATABASE_DIR
            log.debug(f"SYNC-LOGIC ({job_id}): Fetching page {page}: {endpoint}")

            # --- CHANGED: Use Popen + Registry ---
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env
            )
            process_registry.register(job_id, process)
            stdout, stderr = process.communicate()
            process_registry.unregister(job_id, process)

            if process.returncode != 0:
                if process.returncode == -15:  # SIGTERM (Cancelled)
                    log.info(f"SYNC-LOGIC ({job_id}): API fetch cancelled.")
                    yield from _yield_progress("Cancelled", 100)
                    return 0  # Return 0 items to stop gracefully
                raise subprocess.CalledProcessError(process.returncode, command, stderr=stderr)

            response = json.loads(stdout)
            items_on_page = response.get("items", [])
            if not items_on_page:
                break
            all_items.extend(items_on_page)
            page += 1
        except (subprocess.CalledProcessError, json.JSONDecodeError, KeyError) as e:
            log.error(f"SYNC-LOGIC ({job_id}): API fetch failed: {e}")
            yield from _yield_progress("Error: API fetch failed", 100)
            raise RuntimeError("Could not fetch library from Audible API.")

    total_books = len(all_items)
    log.info(f"SYNC-LOGIC ({job_id}): Processing {total_books} total books from library.")
    COVERS_DIR = os.path.join(CONFIG_DIR, "covers")
    os.makedirs(COVERS_DIR, exist_ok=True)

    with get_db_connection() as con:
        cur = con.cursor()
        new_from_audible, updated_in_db, items_processed = 0, 0, 0
        for item in all_items:
            items_processed += 1
            # --- START: MODIFICATION ---
            # Progress range is adjusted based on whether this is the only step or the first of three.
            progress_range = 90 if sync_mode == "FAST" else 40
            progress = 5 + int((items_processed / total_books) * progress_range)
            if items_processed % 5 == 0 or items_processed == total_books:
                status_text = f"Processing book {items_processed}/{total_books}"
                yield from _yield_progress(status_text, progress, stage_text=stage_text)
            # --- END: MODIFICATION ---

            asin = item.get("asin")
            if not asin:
                continue

            cover_url = item.get("product_images", {}).get("500")
            original_cover_path = os.path.join(COVERS_DIR, f"{asin}_original.jpg")
            thumb_cover_path = os.path.join(COVERS_DIR, f"{asin}_thumb.jpg")
            if not os.path.exists(thumb_cover_path) and cover_url:
                try:
                    # (connect, read) timeout so a stalled CDN can't hang the whole sync job.
                    response = requests.get(cover_url, stream=True, timeout=(5, 30))
                    response.raise_for_status()
                    with open(original_cover_path, "wb") as f:
                        for chunk in response.iter_content(chunk_size=8192):
                            f.write(chunk)
                    ffmpeg_command = [
                        "ffmpeg",
                        "-y",
                        "-i",
                        original_cover_path,
                        "-vf",
                        "scale=200:200",
                        thumb_cover_path,
                    ]
                    # --- CHANGED: Popen + Registry for cover resize ---
                    p_cover = subprocess.Popen(ffmpeg_command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    process_registry.register(job_id, p_cover)
                    p_cover.communicate()
                    process_registry.unregister(job_id, p_cover)
                except (requests.exceptions.RequestException, subprocess.CalledProcessError) as e:
                    log.warning(f"SYNC-LOGIC ({job_id}): Could not process cover for {asin}: {e}")

            title = item.get("title", "N/A")
            authors_list = item.get("authors")
            author = authors_list[0].get("name", "N/A") if authors_list else "N/A"
            series_list = item.get("series")
            series = series_list[0].get("title", "N/A") if series_list else "N/A"
            series_sequence = series_list[0].get("sequence", "N/A") if series_list else "N/A"
            narrators_list = item.get("narrators")
            narrator = narrators_list[0].get("name", "N/A") if narrators_list else "N/A"
            runtime_min, release_date, publisher, language, purchase_date = (
                item.get("runtime_length_min", 0),
                item.get("release_date", "N/A"),
                item.get("publisher_name", "N/A"),
                item.get("language", "N/A"),
                item.get("purchase_date", "N/A"),
            )
            summary_raw = item.get("merchandising_summary") or ""
            summary = summary_raw.replace("</p>", "\n").replace("<p>", "").replace("<br />", "\n").strip()
            if not summary:
                summary = "N/A"
            date_added = item.get("library_status", {}).get("date_added", "N/A")

            cur.execute("SELECT COUNT(*) FROM audiobooks WHERE asin = ?", (asin,))
            exists = cur.fetchone()[0]
            if exists == 0:
                new_from_audible += 1
                cur.execute(
                    (
                        "INSERT INTO audiobooks (asin, author, title, status, series, series_sequence, narrator, "
                        "runtime_min, release_date, publisher, language, purchase_date, summary, date_added) "
                        "VALUES (?, ?, ?, 'NEW', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    ),
                    # Ruff E501: Break long tuple of arguments into multiple lines
                    (
                        asin,
                        author,
                        title,
                        series,
                        series_sequence,
                        narrator,
                        runtime_min,
                        release_date,
                        publisher,
                        language,
                        purchase_date,
                        summary,
                        date_added,
                    ),
                )
            else:
                updated_in_db += 1
                cur.execute(
                    (
                        "UPDATE audiobooks SET author = ?, title = ?, series = ?, series_sequence = ?, "
                        "narrator = ?, runtime_min = ?, "
                        "release_date = ?, publisher = ?, language = ?, purchase_date = ?, date_added = ?, "
                        "summary = CASE WHEN is_summary_full = 1 THEN summary ELSE ? END "
                        "WHERE asin = ?"
                    ),
                    # Ruff E501: Break long tuple of arguments into multiple lines
                    (
                        author,
                        title,
                        series,
                        series_sequence,
                        narrator,
                        runtime_min,
                        release_date,
                        publisher,
                        language,
                        purchase_date,
                        date_added,
                        summary,
                        asin,
                    ),
                )
        con.commit()
        log.info(f"SYNC-LOGIC ({job_id}): Found {new_from_audible} new. Updated {updated_in_db} existing.")

    return total_books


# --- Private Helper 2: Scan the local filesystem for .m4b/.mp3 files ---
def _scan_local_filesystem(job_id):
    """
    Generator that scans the /data directory for audiobook files (.m4b and
    .mp3), using a cache to speed up the process. Yields progress updates and
    returns a dictionary mapping each ASIN to the LIST of files carrying it, in
    sorted path order.

    The value is a list, not a single path, because one book can now own many
    files: a book split into per-chapter files stamps the same `asin` tag into
    every part. A single-file book simply gets a one-element list.
    """
    yield from _yield_progress("Scanning local files...", 50, stage_text="Phase 2/3: Scanning Filesystem")
    CACHE_FILE = os.path.join(CONFIG_DIR, ".file_scan_cache")
    cache = {}
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split("|", 2)
                if len(parts) == 3:
                    cache[parts[2]] = {"mtime": parts[0], "asin": parts[1]}

    found_files = {}
    new_cache_lines = []
    files_processed, cache_hits = 0, 0

    # Ruff E501: Rewrite long list comprehension as a standard loop for readability
    files_to_scan = []
    for r, _, fs in os.walk(AUDIOBOOK_LIBRARY_PATH):
        for f in fs:
            # MP3 output (Phase 5) produces .mp3 books, so the deep scan must
            # match them too or MP3 titles stay invisible to filesystem sync.
            if f.endswith((".m4b", ".mp3")):
                files_to_scan.append(os.path.join(r, f))

    # os.walk yields directory entries in whatever order the filesystem hands
    # back, which is neither sorted nor stable across runs. Sort once so the scan
    # is reproducible — the reconcile picks the FIRST file of an ASIN when a book
    # has several and no part rows, and that choice must not depend on the order
    # a directory happens to be stored in.
    files_to_scan.sort()

    total_files_to_scan = len(files_to_scan)

    for filepath in files_to_scan:
        files_processed += 1
        if total_files_to_scan > 0:
            # This is phase 2/3, so progress goes from 50% to 95%
            progress = 50 + int((files_processed / total_files_to_scan) * 45)
            if files_processed % 5 == 0 or files_processed == total_files_to_scan:
                status_text = f"Scanning local files... ({files_processed}/{total_files_to_scan})"
                yield from _yield_progress(status_text, progress, stage_text="Phase 2/3: Scanning Filesystem")
        try:
            current_mtime = str(int(os.path.getmtime(filepath)))
            if filepath in cache and cache[filepath]["mtime"] == current_mtime:
                log.debug(f"SYNC-LOGIC ({job_id}): Cache HIT for {filepath}")
                asin = cache[filepath]["asin"]
                cache_hits += 1
            else:
                log.debug(f"SYNC-LOGIC ({job_id}): Cache MISS for {filepath}. Running ffprobe...")
                ffprobe_cmd = [
                    "ffprobe",
                    "-v",
                    "quiet",
                    "-show_entries",
                    "format_tags=asin",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    filepath,
                ]

                # --- CHANGED: Use Popen + Registry ---
                process = subprocess.Popen(ffprobe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                process_registry.register(job_id, process)
                stdout, stderr = process.communicate()
                process_registry.unregister(job_id, process)

                if process.returncode != 0:
                    if process.returncode == -15:  # SIGTERM
                        log.info(f"SYNC-LOGIC ({job_id}): File scan cancelled.")
                        yield from _yield_progress("Cancelled", 100)
                        return found_files  # Return what we have so far
                    # Determine if this is a critical error or just a bad file
                    log.warning(f"SYNC-LOGIC ({job_id}): ffprobe failed for '{filepath}': {stderr}")
                    continue  # Skip this file

                asin = stdout.strip()
                # -------------------------------------

            if asin:
                # Append rather than assign: a split book's parts all carry the
                # same ASIN, and a plain assignment silently kept only the last
                # one seen. The cache line format stays per-file and unchanged.
                found_files.setdefault(asin, []).append(filepath)
                new_cache_lines.append(f"{current_mtime}|{asin}|{filepath}\n")
        except (OSError, subprocess.CalledProcessError) as e:
            log.warning(f"SYNC-LOGIC ({job_id}): Could not process file '{filepath}': {e}")

    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        f.writelines(new_cache_lines)
    log.info(f"SYNC-LOGIC ({job_id}): Scan complete. Processed {files_processed} files ({cache_hits} from cache).")

    return found_files


# --- Private Helper: Read a book's split-part paths through an open connection ---
def _tracked_part_paths(cur, asin):
    """
    The book's per-chapter file paths in playback order, or an empty list when
    the book isn't split. Presence of these rows IS the split flag, so this is
    what tells the reconcile pass whether `audiobooks.filepath` names a single
    audio file or the book's folder.

    Reads through the caller's cursor so the whole reconcile pass stays on one
    connection, and tolerates a database with no `book_files` table at all — a
    hand-restored library.db is a real thing and must not fail a sync.
    """
    try:
        rows = cur.execute("SELECT filepath FROM book_files WHERE asin = ? ORDER BY part_index", (asin,)).fetchall()
        return [row["filepath"] for row in rows if row["filepath"]]
    except sqlite3.Error as e:
        log.warning(f"SYNC-LOGIC: Could not read the per-chapter file rows for {asin}: {e}")
        return []


def _book_folder_from_parts(part_paths):
    """
    The folder that holds a split book's parts — the value `audiobooks.filepath`
    carries for a split book. Derived from the parts themselves so a restored
    book is never pointed at one individual part (the whole point of the repoint
    invariant below).

    Parts always land in one folder in practice. If a hand-edited database has
    them spread across several, we return the first of those folders rather than
    their common ancestor: the ancestor is guaranteed to be no part's own folder
    and could well be a directory holding OTHER books, which is then what the
    rename and the detail view would treat as this book's folder.
    """
    if not part_paths:
        return ""
    return sorted({os.path.dirname(path) for path in part_paths})[0]


def _relocated_part_paths(part_paths, found_paths):
    """
    Work out where a split book's parts moved to, or return None if the scan
    results don't unambiguously describe the same book at a new location.

    `part_paths` are the tracked (now stale) paths in `part_index` order and
    `found_paths` is every file on disk carrying this ASIN. The match has to be
    exact to be safe, so all three must hold: the same NUMBER of files (two
    copies of the book, i.e. 2N files, is not a move), all found files in ONE
    folder (scattered copies aren't either), and the same multiset of file NAMES.

    The returned list is aligned to `part_paths` BY NAME, never by directory
    order — the position of each path is the book's playback order, and file
    names within one book are unique because the chapter number is mandatory in
    the part-name template.
    """
    if not part_paths or len(found_paths) != len(part_paths):
        return None
    folders = {os.path.dirname(path) for path in found_paths}
    if len(folders) != 1:
        return None
    tracked_names = sorted(os.path.basename(path) for path in part_paths)
    if tracked_names != sorted(os.path.basename(path) for path in found_paths):
        return None
    folder = folders.pop()
    return [os.path.join(folder, os.path.basename(path)) for path in part_paths]


# --- Private Helper 3: Reconcile DB with filesystem scan ---
def _reconcile_database(job_id, found_files):
    """
    Generator that compares the DB state with the filesystem scan results.
    It marks books as MISSING if their file is gone, and marks them as
    DOWNLOADED if the file is found but the DB state is wrong.

    `found_files` maps an ASIN to the LIST of files carrying it (see
    _scan_local_filesystem). Split books are handled off their `book_files`
    rows rather than off that list: those rows are the authoritative record of
    which files the book is supposed to own.
    """
    yield from _yield_progress("Reconciling database...", 95, stage_text="Phase 3/3: Reconciling Database")
    marked_missing, fixed_untracked = 0, 0
    with get_db_connection() as con:
        cur = con.cursor()
        downloaded_books = cur.execute("SELECT asin, filepath FROM audiobooks WHERE status = 'DOWNLOADED'").fetchall()
        for book in downloaded_books:
            part_paths = _tracked_part_paths(cur, book["asin"])
            if part_paths:
                # Split book: `filepath` is the book's FOLDER, which happily
                # survives every part being deleted out of it — so existence of
                # that path proves nothing. The part SET is the real test, and
                # per D10 any missing part demotes the whole book to MISSING.
                missing_parts = [path for path in part_paths if not os.path.exists(path)]
                if not missing_parts:
                    continue
                log.info(
                    f"SYNC-LOGIC ({job_id}): {book['asin']} is missing "
                    f"{len(missing_parts)} of {len(part_paths)} parts; marking MISSING."
                )
            elif book["filepath"] and os.path.exists(book["filepath"]):
                continue
            # The `book_files` rows are deliberately KEPT: they record the set
            # this book is expected to own, so a later scan can restore it, and
            # they keep the import scanner from reporting the surviving parts as
            # untracked files. A re-download replaces them wholesale.
            cur.execute("UPDATE audiobooks SET status = 'MISSING', filepath = '' WHERE asin = ?", (book["asin"],))
            marked_missing += 1

        for asin_from_file, found_paths in found_files.items():
            db_status_row = cur.execute("SELECT status FROM audiobooks WHERE asin = ?", (asin_from_file,)).fetchone()
            if not db_status_row or db_status_row["status"] == "DOWNLOADED":
                continue

            part_paths = _tracked_part_paths(cur, asin_from_file)
            if part_paths:
                # INVARIANT: repointing never targets an individual part. A split
                # book is restored with its FOLDER as the filepath, exactly as a
                # fresh split download records it, or not at all — pointing
                # `filepath` at one chapter file would silently redefine a split
                # book as a single-file book holding one chapter.
                if all(os.path.exists(path) for path in part_paths):
                    correct_filepath = _book_folder_from_parts(part_paths)
                else:
                    # The tracked paths are (partly) gone, but the scan may have
                    # just found this book's files somewhere else: moving a folder
                    # in a file manager is the ordinary way a library gets
                    # reorganized, and healing that is the deep scan's whole job —
                    # single-file books have always been repointed this way. Only
                    # an exact, unambiguous match counts (see _relocated_part_paths).
                    relocated = _relocated_part_paths(part_paths, found_paths)
                    if relocated is None:
                        continue
                    correct_filepath = _book_folder_from_parts(relocated)
                    # Rewrite the part rows on the reconcile's own cursor, so the
                    # child rows and the status/filepath write below land in ONE
                    # transaction (D3/D10: the two must never be observed
                    # disagreeing). Matching on the OLD path rather than on
                    # `part_index` leaves the ordering column untouched, so each
                    # part keeps its playback position by construction.
                    for old_path, new_path in zip(part_paths, relocated):
                        cur.execute(
                            "UPDATE book_files SET filepath = ? WHERE asin = ? AND filepath = ?",
                            (new_path, asin_from_file, old_path),
                        )
                    log.info(
                        f"SYNC-LOGIC ({job_id}): Found all {len(relocated)} parts of {asin_from_file} "
                        f"at a new location; restoring it to '{correct_filepath}'."
                    )
            else:
                correct_filepath = found_paths[0]
                if len(found_paths) > 1:
                    # An untracked multi-file folder (e.g. someone's own split of
                    # an audiobook, dropped into /data). Adopting whole external
                    # folders is out of scope for this release, so we stay with
                    # today's single-file behavior and take the first file in the
                    # scan's sorted order — reproducible run to run, and logged so
                    # it isn't a silent choice.
                    log.warning(
                        f"SYNC-LOGIC ({job_id}): {len(found_paths)} untracked files carry ASIN {asin_from_file}; "
                        f"linking the book to '{correct_filepath}' only."
                    )
            # retry_count is reset for the same reason _finalize_success resets it:
            # the counter only means "how many times has the CURRENT attempt to get
            # this book failed", and the book is now downloaded. Leaving a stale
            # count behind would put a book that failed twice before being supplied
            # by hand permanently past the `retry_count <= 1` auto-retry gate the
            # moment a later Verify flags it ERROR again.
            # error_message is cleared for the same reason: the modal renders its
            # red block on any non-empty message regardless of status, so a book
            # healed back to DOWNLOADED would otherwise keep the "N of M parts
            # missing from disk" banner that flagged it in the first place.
            cur.execute(
                "UPDATE audiobooks SET status = 'DOWNLOADED', filepath = ?, error_message = '', "
                "error_code = NULL, retry_count = 0 WHERE asin = ?",
                (correct_filepath, asin_from_file),
            )
            fixed_untracked += 1
        con.commit()
    # Ruff E501: Break long f-string into multiple lines
    log.info(
        f"SYNC-LOGIC ({job_id}): Sync complete. Marked Missing: {marked_missing}, Untracked Fixed: {fixed_untracked}"
    )


# --- Main Public Function ---
def run_sync_logic(job_id, sync_mode="DEEP"):
    """
    A generator function that orchestrates the entire library sync process.

    Args:
        job_id (int): The ID of the current job for logging.
        sync_mode (str): The type of sync to perform. Can be "DEEP" or "FAST".
                         "DEEP" includes a full filesystem scan.
                         "FAST" only fetches updates from the Audible API.

    Yields:
        str: Real-time event and log lines from the helper generators.
    """
    log.info(f"SYNC-LOGIC ({job_id}): Starting Python-based sync process (Mode: {sync_mode}).")
    try:
        yield from _yield_progress("Initializing...", 2)

        # Pass the sync_mode to the helper.
        yield from _fetch_and_update_from_audible(job_id, sync_mode)

        # If this is just a FAST sync, our work is done.
        if sync_mode == "FAST":
            log.info(f"SYNC-LOGIC ({job_id}): Fast sync complete. Skipping filesystem scan.")
            # The helper has already yielded the final progress for a fast sync, so we just return.
            return True

        # For a DEEP sync, continue with the filesystem-intensive phases.
        found_files_map = yield from _scan_local_filesystem(job_id)

        yield from _reconcile_database(job_id, found_files_map)

        yield from _yield_progress("Finishing up...", 100, stage_text="Phase 3/3: Reconciling Database")
        return True

    except (RuntimeError, sqlite3.Error) as e:
        log.error(f"SYNC-LOGIC ({job_id}): A critical error occurred during sync: {e}", exc_info=True)
        yield from _yield_progress(f"Error: {e}", 100)
        return False
