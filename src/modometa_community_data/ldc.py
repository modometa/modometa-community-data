"""Legacy Data Collection (LDC) Google Sheet data puller and normalizer."""

import argparse
import csv
import datetime
import io
import json
import logging
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import requests
import yaml
from bs4 import BeautifulSoup

from modometa_community_data.common import DEFAULT_USER_AGENT
from modometa_community_data.common import REPO_ROOT
from modometa_community_data.common import REQUIRED_CHALLENGE_KEYS
from modometa_community_data.common import SCORE_RE
from modometa_community_data.common import USER_AGENT
from modometa_community_data.common import deduce_swiss_rounds
from modometa_community_data.common import (
    dump_challenges_yaml as dump_challenges_yaml_base,
)
from modometa_community_data.common import fetch_sheet_csv
from modometa_community_data.common import parse_date
from modometa_community_data.common import parse_match_result
from modometa_community_data.mtgo import MTGO_CALENDAR_URL
from modometa_community_data.mtgo import fetch_mtgo_calendar_challenges
from modometa_community_data.mtgo import fetch_mtgo_decklist_players


__all__ = [
    "DEFAULT_LDC_TAB",
    "DEFAULT_USER_AGENT",
    "DRIVE_EMBEDDED_FOLDER_URL",
    "LDC_DRIVE_ROOT_FOLDER_ID",
    "MTGO_CALENDAR_URL",
    "REPO_ROOT",
    "REQUIRED_CHALLENGE_KEYS",
    "ROUND_HEADER_RE",
    "SCORE_RE",
    "USER_AGENT",
    "deduce_swiss_rounds",
    "dump_challenges_yaml",
    "extract_ldc_sheet_players_and_completeness",
    "fetch_ldc_drive_sheets",
    "fetch_mtgo_calendar_challenges",
    "fetch_mtgo_decklist_players",
    "fetch_sheet_csv",
    "list_drive_folder",
    "main",
    "match_challenges_to_drive_sheets",
    "parse_date",
    "parse_drive_sheet_date",
    "parse_ldc_sheet_csv",
    "parse_match_result",
    "process_challenge",
    "update_yaml_for_year",
    "validate_all_legacy_challenges_yamls",
    "validate_legacy_challenges_yaml",
]

logger = logging.getLogger(__name__)

# Public Legacy Data Collection Project (LDCP) Google Drive root folder.
LDC_DRIVE_ROOT_FOLDER_ID = "1eX3hYT_iou09-xgrhScFvdz2ShIlS3EJ"

# NOTE: Google Drive's `embeddedfolderview` endpoint is undocumented and not part
# of an official Google Drive API. Its HTML format or availability could change
# without notice. We use it so `pull-ldc` can discover public sheets with zero
# API keys or OAuth setup.
DRIVE_EMBEDDED_FOLDER_URL = (
    "https://drive.google.com/embeddedfolderview?id={folder_id}#list"
)

DEFAULT_LDC_TAB = "Match Up Input"
ROUND_HEADER_RE = re.compile(r"(?i)^round\s*(\d+)")
DRIVE_YEAR_FOLDER_RE = re.compile(r"^\d{4}$")
DRIVE_SHEET_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2,4})")
DRIVE_SHEET_HREF_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]+)")
DRIVE_FOLDER_HREF_RE = re.compile(r"/folders/([a-zA-Z0-9_-]+)")

# Player verification thresholds when matching Drive sheets to MTGO challenges.
# True matches typically show ~100% overlap while same-day non-matches are <=15%.
MIN_PLAYER_OVERLAP_RATIO = 0.85
MIN_MTGO_PLAYERS_FOR_MATCH = 8


def parse_drive_sheet_date(name: str) -> datetime.date | None:
    """Parse an M/D/YYYY (or M/D/YY) date from an LDC Google Drive sheet title."""
    match = DRIVE_SHEET_DATE_RE.search(name)
    if not match:
        return None
    month, day, year = (int(g) for g in match.groups())
    if year < 100:
        year += 2000
    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None


def list_drive_folder(
    folder_id: str,
    session: requests.Session | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """List direct child folders and Google Sheets in a public Google Drive folder.

    Uses Google Drive's undocumented ``embeddedfolderview`` HTML endpoint so no
    API credentials are required. Returns ``(folders, sheets)`` where each item
    is ``{"id": str, "name": str}``.
    """
    session = session or requests.Session()
    session.headers.setdefault("User-Agent", USER_AGENT)

    url = DRIVE_EMBEDDED_FOLDER_URL.format(folder_id=folder_id)
    logger.debug("Listing public Google Drive folder via embeddedfolderview: %s", url)
    resp = session.get(url, timeout=30)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    folders: list[dict[str, str]] = []
    sheets: list[dict[str, str]] = []
    seen_folders: set[str] = set()
    seen_sheets: set[str] = set()

    for anchor in soup.select("a"):
        href = str(anchor.get("href") or "")
        name = anchor.get_text(strip=True)
        if not href or not name:
            continue

        sheet_match = DRIVE_SHEET_HREF_RE.search(href)
        if sheet_match:
            sid = sheet_match.group(1)
            if sid not in seen_sheets:
                seen_sheets.add(sid)
                sheets.append({"id": sid, "name": name})
            continue

        folder_match = DRIVE_FOLDER_HREF_RE.search(href)
        if folder_match:
            fid = folder_match.group(1)
            if fid not in seen_folders:
                seen_folders.add(fid)
                folders.append({"id": fid, "name": name})

    return folders, sheets


def fetch_ldc_drive_sheets(
    year: int,
    session: requests.Session | None = None,
    root_folder_id: str = LDC_DRIVE_ROOT_FOLDER_ID,
    include_prev_year_december: bool = False,
) -> list[dict[str, Any]]:
    """Crawl the public LDC Drive folder to discover sheets for ``year``.

    Only traverses 4-digit year folders (e.g. ``2025``, ``2026``, ``2027``)
    under the LDC root folder and ignores all other top-level folders (such as
    ``Archived Documents``, ``Paper Events``, or ``Weekly Data Sheets``).
    Recurses into subfolders inside the year folder (such as monthly folders and
    nested ``Pre-Ban`` / ``Pre Oops Ban`` folders).

    Note: Relies on Google Drive's undocumented ``embeddedfolderview`` endpoint.
    """
    session = session or requests.Session()
    session.headers.setdefault("User-Agent", USER_AGENT)

    logger.info(
        "Crawling LDC Google Drive folder for %d (root=%s)...",
        year,
        root_folder_id,
    )
    root_folders, _ = list_drive_folder(root_folder_id, session=session)

    # Strictly restrict root traversal to 4-digit year folders (2025, 2026, 2027, ...).
    year_folders = {
        f["name"].strip(): f["id"]
        for f in root_folders
        if DRIVE_YEAR_FOLDER_RE.fullmatch(f["name"].strip())
    }

    target_year_str = str(year)
    if target_year_str not in year_folders:
        logger.warning(
            "Year folder '%s' not found in LDC Google Drive root folder %s",
            target_year_str,
            root_folder_id,
        )
        return []

    discovered: list[dict[str, Any]] = []
    seen_sheet_ids: set[str] = set()
    visited_folders: set[str] = set()

    def _walk(fid: str, rel_path: str) -> None:
        if fid in visited_folders:
            return
        visited_folders.add(fid)
        subfolders, sheets = list_drive_folder(fid, session=session)
        for sheet in sheets:
            sid = sheet["id"]
            if sid in seen_sheet_ids:
                continue
            seen_sheet_ids.add(sid)
            discovered.append(
                {
                    "sheet_id": sid,
                    "name": sheet["name"],
                    "folder": rel_path,
                    "date": parse_drive_sheet_date(sheet["name"]),
                }
            )
        for sub in subfolders:
            sub_path = f"{rel_path}/{sub['name']}" if rel_path else sub["name"]
            _walk(sub["id"], sub_path)

    _walk(year_folders[target_year_str], target_year_str)

    # Handle year-boundary UTC rollover (Dec 31 US evening -> Jan 1 UTC) while
    # still staying strictly within 4-digit year folders.
    prev_year_str = str(year - 1)
    if include_prev_year_december and prev_year_str in year_folders:
        prev_subfolders, _ = list_drive_folder(
            year_folders[prev_year_str], session=session
        )
        for sub in prev_subfolders:
            sub_low = sub["name"].lower()
            if "december" in sub_low or sub_low.startswith("12 "):
                _walk(sub["id"], f"{prev_year_str}/{sub['name']}")

    logger.info(
        "Discovered %d Google Sheet(s) under LDC Drive folder '%s'",
        len(discovered),
        target_year_str,
    )
    return discovered


def extract_ldc_sheet_players_and_completeness(
    sheet_id: str,
    tab: str = DEFAULT_LDC_TAB,
    session: requests.Session | None = None,
) -> tuple[set[str], bool, str]:
    """Fetch an LDC sheet's match tab and return ``(players_lower, is_complete, reason)``.

    Rejects sheets that appear empty or partially filled (e.g. missing matches
    or fewer recorded rounds than expected Swiss rounds).
    """
    csv_text = fetch_sheet_csv(sheet_id, tab=tab, session=session)
    rounds, players, _ = parse_ldc_sheet_csv(csv_text)
    sheet_players = {
        p["Player"].strip().lower() for p in players if p.get("Player", "").strip()
    }

    if not sheet_players:
        return set(), False, "no players found in sheet"

    total_matches = sum(len(r["Matches"]) for r in rounds)
    if total_matches == 0:
        return sheet_players, False, "no matches recorded in sheet"

    expected_swiss = deduce_swiss_rounds(len(sheet_players))
    if len(rounds) < expected_swiss:
        return (
            sheet_players,
            False,
            f"only {len(rounds)} round(s) recorded (expected at least {expected_swiss} Swiss rounds)",
        )

    if total_matches < len(sheet_players):
        return (
            sheet_players,
            False,
            f"too few matches ({total_matches}) for {len(sheet_players)} players",
        )

    return sheet_players, True, ""


def _is_candidate_sheet_for_date(
    sheet: dict[str, Any],
    mtgo_date: datetime.date,
) -> bool:
    """Return True if a Drive sheet falls within the date window for an MTGO event.

    Allows ``mtgo_date - drive_date in {-1, 0, +1}`` days to account for
    Friday-evening US challenges rolling over to Saturday UTC on MTGO (``+1``)
    and minor 1-day human date typos (``-1``). If a sheet title lacks a
    parseable date, falls back to matching its monthly folder prefix.
    """
    sheet_date = sheet.get("date")
    if isinstance(sheet_date, datetime.date):
        return (mtgo_date - sheet_date).days in (-1, 0, 1)

    folder = str(sheet.get("folder") or "")
    month_name = mtgo_date.strftime("%B").lower()
    month_prefix = f"{mtgo_date.month} -"
    return month_name in folder.lower() or month_prefix in folder


def match_challenges_to_drive_sheets(
    events: dict[str, dict[str, Any]],
    drive_sheets: list[dict[str, Any]],
    session: requests.Session | None = None,
) -> int:
    """Match unmapped MTGO events to LDC Drive sheets verified by player overlap.

    Always verifies candidate sheets against official MTGO results by comparing
    the player roster on the MTGO decklist page against the players in the sheet.
    Fails closed: if MTGO cannot be fetched after retries, if a sheet appears
    partially filled, if players do not match, or if matching is ambiguous, logs
    a warning and leaves ``sheet_id`` as ``None``.

    Returns:
        Number of newly matched events.
    """
    session = session or requests.Session()
    session.headers.setdefault("User-Agent", USER_AGENT)

    used_sheet_ids = {
        str(meta["sheet_id"]) for meta in events.values() if meta.get("sheet_id")
    }
    available_sheets = [s for s in drive_sheets if s["sheet_id"] not in used_sheet_ids]

    unmapped_slugs = [slug for slug, meta in events.items() if not meta.get("sheet_id")]
    if not unmapped_slugs or not available_sheets:
        return 0

    # Cache fetched sheet rosters so a sheet shared across multiple same-day
    # candidate checks is only downloaded once.
    sheet_cache: dict[str, tuple[set[str], bool, str] | None] = {}
    proposed: dict[str, tuple[str, str, float]] = {}

    for slug in unmapped_slugs:
        meta = events[slug]
        mtgo_date = parse_date(meta.get("date"))
        if mtgo_date is None:
            continue

        candidates = [
            s for s in available_sheets if _is_candidate_sheet_for_date(s, mtgo_date)
        ]
        if not candidates:
            continue

        uri = str(meta.get("uri") or "")
        if not uri:
            logger.warning("Skipping %s: missing MTGO uri for verification", slug)
            continue

        mtgo_players = fetch_mtgo_decklist_players(uri, session=session, max_retries=2)
        if mtgo_players is None:
            # Warning already logged by fetch_mtgo_decklist_players.
            continue

        if len(mtgo_players) < MIN_MTGO_PLAYERS_FOR_MATCH:
            logger.warning(
                "MTGO page for %s has only %d player(s) (minimum %d required to verify); "
                "leaving sheet_id as null",
                slug,
                len(mtgo_players),
                MIN_MTGO_PLAYERS_FOR_MATCH,
            )
            continue

        tab = str(meta.get("tab") or DEFAULT_LDC_TAB)
        verified_matches: list[tuple[float, dict[str, Any]]] = []
        rejected_partial: list[tuple[float, dict[str, Any], str]] = []
        best_nonmatch_ratio = 0.0
        best_nonmatch_name = ""

        for sheet in candidates:
            sid = sheet["sheet_id"]
            if sid not in sheet_cache:
                try:
                    sheet_cache[sid] = extract_ldc_sheet_players_and_completeness(
                        sid, tab=tab, session=session
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to inspect candidate LDC sheet '%s' (%s) for %s: %s",
                        sheet["name"],
                        sid,
                        slug,
                        exc,
                    )
                    sheet_cache[sid] = None

            cached = sheet_cache[sid]
            if cached is None:
                continue

            sheet_players, is_complete, reason = cached
            overlap = len(mtgo_players & sheet_players)
            ratio = overlap / len(mtgo_players)

            if ratio >= MIN_PLAYER_OVERLAP_RATIO:
                if not is_complete:
                    rejected_partial.append((ratio, sheet, reason))
                else:
                    verified_matches.append((ratio, sheet))
            elif ratio > best_nonmatch_ratio:
                best_nonmatch_ratio = ratio
                best_nonmatch_name = sheet["name"]

        if len(verified_matches) == 1:
            ratio, sheet = verified_matches[0]
            proposed[slug] = (sheet["sheet_id"], sheet["name"], ratio)
        elif len(verified_matches) > 1:
            names = ", ".join(
                f"'{s['name']}' ({s['sheet_id']}, {r:.0%})" for r, s in verified_matches
            )
            logger.warning(
                "Multiple LDC sheets matched players for %s (%s); leaving sheet_id as null",
                slug,
                names,
            )
        elif rejected_partial:
            ratio, sheet, reason = max(rejected_partial, key=lambda x: x[0])
            logger.warning(
                "Candidate LDC sheet '%s' (%s) matched players for %s (%.0f%% overlap) "
                "but was rejected as partially filled (%s); leaving sheet_id as null",
                sheet["name"],
                sheet["sheet_id"],
                slug,
                ratio * 100,
                reason,
            )
        else:
            logger.warning(
                "No LDC sheet matched official MTGO players for %s among %d candidate(s) "
                "(best overlap: %.0f%% with '%s'); leaving sheet_id as null",
                slug,
                len(candidates),
                best_nonmatch_ratio * 100,
                best_nonmatch_name or "none",
            )

    # Enforce strict 1-to-1 assignment across events (fail closed on collisions).
    sheet_to_slugs: dict[str, list[str]] = defaultdict(list)
    for slug, (sid, _, _) in proposed.items():
        sheet_to_slugs[sid].append(slug)

    matched_count = 0
    for slug, (sid, sname, ratio) in proposed.items():
        if len(sheet_to_slugs[sid]) > 1:
            logger.warning(
                "LDC sheet '%s' (%s) matched multiple MTGO events (%s); "
                "leaving sheet_id as null",
                sname,
                sid,
                ", ".join(sorted(sheet_to_slugs[sid])),
            )
            continue
        events[slug]["sheet_id"] = sid
        matched_count += 1
        logger.info(
            "Matched %s -> '%s' (%s, %.0f%% player overlap)",
            slug,
            sname,
            sid,
            ratio * 100,
        )

    return matched_count


def parse_ldc_sheet_csv(
    csv_content: str,
    swiss_rounds: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[str]]:
    """Parse LDC 'Match Up Input' CSV into list of rounds, players, and warnings.

    Args:
        csv_content: Raw CSV string from the Google Sheet tab.
        swiss_rounds: Explicit number of Swiss rounds. If None, deduced from data.

    Returns:
        rounds: list of {"RoundName": str, "RoundType": str, "Matches": [...]}
        players: list of {"Player": str, "Archetype": str}
        warnings: list of warning strings for discrepancies

    Note:
        Uses index-based `csv.reader` instead of `csv.DictReader` because LDC
        sheets use paired columns where score columns have empty headers ('').
        `csv.DictReader` would collide duplicate empty keys and overwrite scores
        across rounds.
    """
    reader = csv.reader(io.StringIO(csv_content))
    raw_header = next(reader, None)
    if not raw_header:
        return [], [], ["Empty CSV content"]

    header = [h.strip() for h in raw_header]

    # Discover round columns: pairs of (opponent_col, score_col)
    round_col_pairs: list[tuple[int, str, int, int]] = []
    for col_idx in range(2, len(header), 2):
        col_title = header[col_idx]
        match = ROUND_HEADER_RE.match(col_title)
        if match:
            r_num = int(match.group(1))
            round_col_pairs.append((r_num, f"Round {r_num}", col_idx, col_idx + 1))

    if not round_col_pairs:
        return [], [], ["No round columns found matching 'Round <N>' in CSV header"]

    reports: dict[tuple[str, int], tuple[str, str, int, int, int]] = {}
    players: list[dict[str, str]] = []
    seen_players: set[str] = set()
    rows = list(reader)

    for row in rows:
        if not row:
            continue
        p1 = row[0].strip()
        if not p1:
            continue

        p1_lower = p1.lower()
        if p1_lower not in seen_players:
            seen_players.add(p1_lower)
            archetype = row[1].strip() if len(row) > 1 else ""
            players.append({"Player": p1, "Archetype": archetype})

        for r_num, _, opp_col, score_col in round_col_pairs:
            if opp_col >= len(row):
                continue
            opp = row[opp_col].strip()
            score = row[score_col].strip() if score_col < len(row) else ""
            if not opp or opp.lower() in {"bye", "none", "drop"}:
                continue

            parsed = parse_match_result(score)
            if not parsed:
                continue

            w1, w2, draws = parsed
            reports[(p1.lower(), r_num)] = (p1, opp, w1, w2, draws)

    # Reconcile and deduplicate matches
    rounds_dict: dict[int, list[dict[str, Any]]] = defaultdict(list)
    seen_pairs: set[tuple[tuple[str, str], int]] = set()
    warnings: list[str] = []

    for (p1_lower, r_num), (p1, opp, w1, w2, draws) in reports.items():
        opp_lower = opp.lower()
        pair_key = (tuple(sorted([p1_lower, opp_lower])), r_num)
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)

        # Check reciprocal report from opponent
        reciprocal = reports.get((opp_lower, r_num))
        if reciprocal:
            rec_p, rec_opp, rec_w1, rec_w2, rec_d = reciprocal
            if rec_opp.lower() != p1_lower:
                msg = (
                    f"Round {r_num} pairing mismatch: {p1} reported playing {opp}, "
                    f"but {opp} reported playing {rec_opp}. Skipping matchup."
                )
                warnings.append(msg)
                logger.warning(msg)
                seen_pairs.add((tuple(sorted([opp_lower, rec_opp.lower()])), r_num))
                continue

            if (rec_w1 != w2) or (rec_w2 != w1) or (rec_d != draws):
                msg = (
                    f"Round {r_num} score disagreement: {p1} reported {w1}-{w2}-{draws}, "
                    f"but {opp} reported {rec_w1}-{rec_w2}-{rec_d}. Skipping matchup."
                )
                warnings.append(msg)
                logger.warning(msg)
                continue

        rounds_dict[r_num].append(
            {
                "Player1": p1,
                "Player2": opp,
                "Result": f"{w1}-{w2}-{draws}",
            }
        )

    # Append any opponents from matches who didn't have their own row
    for r_num in sorted(rounds_dict.keys()):
        for m in rounds_dict[r_num]:
            for p in (m["Player1"], m["Player2"]):
                p_lower = p.lower()
                if p_lower not in seen_players:
                    seen_players.add(p_lower)
                    players.append({"Player": p, "Archetype": ""})

    # Determine Swiss rounds cutoff if not explicitly provided
    if swiss_rounds is not None:
        cutoff = swiss_rounds
    else:
        sorted_rnums = sorted(rounds_dict.keys())
        # Check if last 3 rounds represent a Top 8 playoff (QF <= 4 matches, SF <= 2 matches, Finals <= 1 match)
        if (
            len(sorted_rnums) >= 4
            and len(rounds_dict[sorted_rnums[-1]]) <= 1
            and len(rounds_dict[sorted_rnums[-2]]) <= 2
            and len(rounds_dict[sorted_rnums[-3]]) <= 4
            and len(rounds_dict[sorted_rnums[-4]]) > 4
        ):
            cutoff = sorted_rnums[-4]
        else:
            cutoff = deduce_swiss_rounds(len(players) if players else None)

    # Build sorted rounds list
    rounds: list[dict[str, Any]] = []
    for r_num in sorted(rounds_dict.keys()):
        matches = rounds_dict[r_num]
        matches.sort(key=lambda m: (m["Player1"].lower(), m["Player2"].lower()))
        round_type = "Swiss" if r_num <= cutoff else "Top8"
        rounds.append(
            {
                "RoundName": f"Round {r_num}",
                "RoundType": round_type,
                "Matches": matches,
            }
        )

    return rounds, players, warnings


def process_challenge(
    slug: str,
    meta: dict[str, Any],
    dry_run: bool = False,
    force: bool = False,
) -> bool:
    """Process a single challenge entry from YAML mapping."""
    sheet_id = meta.get("sheet_id")
    if not sheet_id:
        logger.debug("Skipping %s: no sheet_id provided", slug)
        return False

    name = meta.get("name")
    if not name:
        logger.warning("Skipping %s: missing name in metadata", slug)
        return False

    date_str = str(meta.get("date") or "")
    if not date_str:
        logger.error("Skipping %s: missing date in metadata", slug)
        return False

    year = date_str[:4]
    month = date_str[5:7] if len(date_str) >= 7 else "00"
    out_dir = REPO_ROOT / "datasources" / "legacy-data-collection" / year / month
    out_file = out_dir / f"{slug}.json"

    if out_file.exists() and not force and not dry_run:
        logger.debug(
            "Skipping %s: already exists at %s (use --force to overwrite)",
            slug,
            out_file,
        )
        return True

    tab = meta.get("tab") or "Match Up Input"

    logger.info(
        "Processing %s (sheet_id=%s)...",
        slug,
        sheet_id,
    )

    try:
        csv_text = fetch_sheet_csv(sheet_id, tab)
    except Exception as exc:
        logger.error("Could not fetch sheet for %s: %s", slug, exc)
        return False

    rounds, players, warnings = parse_ldc_sheet_csv(csv_text)
    player_count = len(players) if players else None

    total_matches = sum(len(r["Matches"]) for r in rounds)

    if total_matches == 0:
        logger.warning("No valid matches extracted for %s", slug)
        return False

    payload = {
        "Tournament": {
            "Id": slug,
            "Date": date_str,
            "Name": name,
            "PlayerCount": player_count,
            "Source": "legacy-data-collection",
            "SheetId": sheet_id,
        },
        "Players": players,
        "Rounds": rounds,
    }

    if dry_run:
        logger.info(
            "[DRY-RUN] Extracted %d players, %d rounds and %d matches for %s (warnings: %d)",
            len(players),
            len(rounds),
            total_matches,
            slug,
            len(warnings),
        )
        return True

    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_file, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, indent=2)
        fp.write("\n")

    logger.info(
        "Successfully saved %d players, %d matches across %d rounds to %s",
        len(players),
        total_matches,
        len(rounds),
        out_file,
    )
    return True


def dump_challenges_yaml(challenges: dict[str, dict[str, Any]], year: int) -> str:
    """Format challenges mapping as clean YAML matching repository conventions."""
    lines = [
        f"# Legacy Challenges {year} - LDC Google Sheet Mapping",
        "# Generated from official MTGO tournament calendar and LDC Google Drive.",
        "#",
        "# Schema per entry:",
        "#   date: Tournament date (YYYY-MM-DD)",
        "#   name: Tournament name",
        "#   uri: Official MTGO tournament decklist URL",
        "#   sheet_id: Google Sheet ID (from docs.google.com/spreadsheets/d/<ID>/...) or null",
        '#   tab: Tab name in the Google Sheet (defaults to "Match Up Input")',
        "",
    ]
    return dump_challenges_yaml_base(
        challenges, header_lines=lines, default_tab=DEFAULT_LDC_TAB
    )


def update_yaml_for_year(year: int) -> Path:
    """Create or update legacy_challenges.yaml for year from MTGO calendar and LDC Drive."""
    yaml_path = (
        REPO_ROOT
        / "datasources"
        / "legacy-data-collection"
        / str(year)
        / "legacy_challenges.yaml"
    )
    existing: dict[str, Any] = {}
    if yaml_path.exists():
        with open(yaml_path, "r", encoding="utf-8") as fp:
            existing = yaml.safe_load(fp) or {}

    session = requests.Session()
    session.headers.setdefault("User-Agent", USER_AGENT)

    calendar_events = fetch_mtgo_calendar_challenges(year, session=session)

    new_count = 0
    for slug, data in calendar_events.items():
        if slug not in existing:
            existing[slug] = data
            new_count += 1
        else:
            meta = existing[slug]
            for k in ("date", "name", "uri"):
                if not meta.get(k):
                    meta[k] = data[k]
            if "sheet_id" not in meta:
                meta["sheet_id"] = None
            if "tab" not in meta:
                meta["tab"] = DEFAULT_LDC_TAB

    matched_count = 0
    unmapped = [m for m in existing.values() if not m.get("sheet_id")]
    if unmapped:
        has_jan1_unmapped = any(
            str(m.get("date") or "") == f"{year}-01-01" for m in unmapped
        )
        try:
            drive_sheets = fetch_ldc_drive_sheets(
                year,
                session=session,
                include_prev_year_december=has_jan1_unmapped,
            )
            matched_count = match_challenges_to_drive_sheets(
                existing, drive_sheets, session=session
            )
        except Exception as exc:
            logger.warning(
                "Could not fetch or match LDC Drive sheets for %d: %s", year, exc
            )

    sorted_slugs = sorted(
        existing.keys(),
        key=lambda s: (str(existing[s].get("date") or ""), s),
    )
    sorted_challenges = {s: existing[s] for s in sorted_slugs}

    yaml_path.parent.mkdir(parents=True, exist_ok=True)
    content = dump_challenges_yaml(sorted_challenges, year)
    yaml_path.write_text(content, encoding="utf-8")

    logger.info(
        "Saved %d challenges to %s (%d newly added, %d newly matched)",
        len(sorted_challenges),
        yaml_path,
        new_count,
        matched_count,
    )
    return yaml_path


def validate_legacy_challenges_yaml(yaml_path: Path) -> list[str]:
    """Validate a legacy_challenges.yaml file to ensure all entries have required keys.

    Required keys per entry: ('date', 'name', 'uri').

    Args:
        yaml_path: Path to the YAML file to validate.

    Returns:
        A list of error message strings, or an empty list if validation succeeds.
    """
    if not yaml_path.is_file():
        return [f"{yaml_path}: File not found"]

    try:
        with open(yaml_path, "r", encoding="utf-8") as fp:
            data = yaml.safe_load(fp)
    except Exception as exc:
        return [f"{yaml_path}: Failed to parse YAML: {exc}"]

    if data is None:
        return [f"{yaml_path}: File is empty"]

    if not isinstance(data, dict):
        return [f"{yaml_path}: Top-level content must be a mapping of slugs to entries"]

    errors: list[str] = []
    for slug, entry in data.items():
        if not isinstance(entry, dict):
            errors.append(
                f"{yaml_path}: Entry '{slug}' must be a mapping, got {type(entry).__name__}"
            )
            continue

        for key in REQUIRED_CHALLENGE_KEYS:
            if key not in entry:
                errors.append(
                    f"{yaml_path}: Entry '{slug}' is missing required key '{key}'"
                )
            elif entry[key] is None or (
                isinstance(entry[key], str) and not entry[key].strip()
            ):
                errors.append(
                    f"{yaml_path}: Entry '{slug}' has empty required key '{key}'"
                )

    return errors


def validate_all_legacy_challenges_yamls(
    base_dir: Path | None = None,
) -> tuple[int, list[str]]:
    """Find and validate all datasources/legacy-data-collection/$YEAR/legacy_challenges.yaml files.

    Args:
        base_dir: Base directory for legacy-data-collection. Defaults to
            REPO_ROOT / 'datasources' / 'legacy-data-collection'.

    Returns:
        A tuple of (total_entries_validated, errors_list).
    """
    if base_dir is None:
        base_dir = REPO_ROOT / "datasources" / "legacy-data-collection"

    yaml_paths = [
        p
        for p in sorted(base_dir.glob("*/legacy_challenges.yaml"))
        if p.parent.name.isdigit()
    ]

    if not yaml_paths:
        return 0, [
            f"No legacy_challenges.yaml files found matching {base_dir}/$YEAR/legacy_challenges.yaml"
        ]

    all_errors: list[str] = []
    total_entries = 0

    for ypath in yaml_paths:
        errors = validate_legacy_challenges_yaml(ypath)
        all_errors.extend(errors)
        if not errors:
            with open(ypath, "r", encoding="utf-8") as fp:
                data = yaml.safe_load(fp)
                if isinstance(data, dict):
                    total_entries += len(data)

    return total_entries, all_errors


def main() -> None:
    """CLI entrypoint for pulling Legacy Data Collection sheets."""
    parser = argparse.ArgumentParser(
        description="Pull and convert Legacy Data Collection Google Sheets into standard match JSON."
    )
    parser.add_argument(
        "--update-yaml",
        type=int,
        metavar="YEAR",
        help="Create or update legacy_challenges.yaml for the specified YEAR from the MTGO calendar and LDC Google Drive",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate all legacy_challenges.yaml files for required keys ('date', 'name', 'uri')",
    )
    parser.add_argument(
        "--start-date",
        type=str,
        default=None,
        metavar="YYYY-MM-DD",
        help="Only process tournaments on or after this date (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--slug", type=str, default=None, help="Process a single tournament slug"
    )
    parser.add_argument(
        "--force", action="store_true", help="Overwrite existing output JSON files"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Preview output without writing files"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose debug logging"
    )

    args = parser.parse_args()

    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(level=log_level, format="%(levelname)s: %(message)s")

    start_date: datetime.date | None = None
    if args.start_date:
        start_date = parse_date(args.start_date)
        if start_date is None:
            parser.error(
                f"Invalid --start-date '{args.start_date}': must be in YYYY-MM-DD format."
            )

    if args.validate:
        total_entries, errors = validate_all_legacy_challenges_yamls()
        if errors:
            for err in errors:
                logger.error(err)
            logger.error(
                "Validation failed with %d error(s) across legacy_challenges.yaml files",
                len(errors),
            )
            sys.exit(1)
        logger.info(
            "Successfully validated %d entries across legacy_challenges.yaml files",
            total_entries,
        )
        return

    if args.update_yaml:
        update_yaml_for_year(args.update_yaml)
        return

    ldc_dir = REPO_ROOT / "datasources" / "legacy-data-collection"
    yaml_paths = sorted(ldc_dir.glob("**/legacy_challenges.yaml"))

    if not yaml_paths:
        logger.error("No legacy_challenges.yaml mapping files found in %s", ldc_dir)
        sys.exit(1)

    challenges_map: dict[str, Any] = {}
    for ypath in yaml_paths:
        with open(ypath, "r", encoding="utf-8") as fp:
            data = yaml.safe_load(fp) or {}
            challenges_map.update(data)

    if args.slug:
        if args.slug not in challenges_map:
            logger.error("Slug '%s' not found in any mapping file", args.slug)
            sys.exit(1)
        meta = challenges_map[args.slug]
        if start_date:
            tourney_date = parse_date(meta.get("date"))
            if tourney_date is not None and tourney_date < start_date:
                logger.info(
                    "Skipping %s: tournament date %s is before start date %s",
                    args.slug,
                    tourney_date,
                    start_date,
                )
                sys.exit(0)
        success = process_challenge(
            args.slug,
            meta,
            dry_run=args.dry_run,
            force=args.force,
        )
        sys.exit(0 if success else 1)

    # Process all entries with a sheet_id
    mapped_count = 0
    success_count = 0
    for slug, meta in challenges_map.items():
        if start_date:
            tourney_date = parse_date(meta.get("date"))
            if tourney_date is None:
                logger.warning(
                    "Skipping %s: invalid or missing date '%s' with --start-date active",
                    slug,
                    meta.get("date"),
                )
                continue
            if tourney_date < start_date:
                continue

        if meta.get("sheet_id"):
            mapped_count += 1
            if process_challenge(
                slug,
                meta,
                dry_run=args.dry_run,
                force=args.force,
            ):
                success_count += 1

    logger.info(
        "Done. Processed %d/%d mapped challenges across %d mapping file(s).",
        success_count,
        mapped_count,
        len(yaml_paths),
    )


if __name__ == "__main__":
    main()
