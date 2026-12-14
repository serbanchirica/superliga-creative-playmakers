"""Collect player season totals from the rendered SuperLiga leaderboards."""

import argparse
import json
import os
import re
import shutil
import sys
import time
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path
from urllib.robotparser import RobotFileParser
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd
from playwright.sync_api import Error as BrowserError, sync_playwright


SITE = "https://www.superliga.ro"
BASE = SITE + "/statistici/jucatori/"
BOARDS = {
    "Minutes": ("minute-pe-teren", "Minute pe teren", "minutes.csv"),
    "Key Passes": ("pase-cheie", "Pase-cheie", "key_passes.csv"),
    "Assists": ("pase-decisive", "Pase decisive", "assists.csv"),
}
KEY = ["Season", "Profile URL", "Club URL"]
DATA = Path(__file__).resolve().parent / "data"
ROWS = "table tbody tr"
READ_ROWS = """rows => rows.map(row => ({
    cells: Array.from(row.cells, cell => cell.innerText.trim()),
    player: row.cells[1]?.querySelector('a')?.href,
    club: row.cells[2]?.querySelector('a')?.href
}))"""


def check_robots(context):
    response = context.request.get(SITE + "/robots.txt")
    if response.status != 200 or "user-agent:" not in response.text().lower():
        raise ValueError(f"Could not verify robots.txt (HTTP {response.status})")
    rules = RobotFileParser()
    rules.parse(response.text().splitlines())
    for slug, _, _ in BOARDS.values():
        if not rules.can_fetch("*", BASE + slug):
            raise ValueError(f"robots.txt disallows {slug}")
    return max(1.5, rules.crawl_delay("*") or 0)


def number(raw):
    if raw in ("", "-", "–", "—"):
        return None
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError(f"Unexpected season total {raw!r}")
    return int(raw)


def scrape(context, metric, delay):
    """Yield one validated page at a time. Resuming the iterator clicks Next once."""
    slug, title, _ = BOARDS[metric]
    page = context.new_page()
    blocked = []

    def observe(response):
        if response.status in (401, 403, 429) and response.request.resource_type in (
            "document", "xhr", "fetch"
        ) and response.url.split("/")[2].split(":")[0].endswith("superliga.ro"):
            blocked.append(response.status)

    page.on("response", observe)
    identities = set()
    previous_rank = previous_value = None
    try:
        response = page.goto(BASE + slug, wait_until="domcontentloaded")
        if not response or not response.ok or page.url != BASE + slug:
            raise ValueError(f"Could not open {slug} at its expected URL")
        props = json.loads(page.locator("#__NEXT_DATA__").text_content())["props"]["pageProps"]
        season = props.get("seasonName")
        if (season != "Superliga 26/27" or props.get("permalink") != slug or props.get("statName") != title):
            raise ValueError(f"Unexpected season or metric metadata for {slug}: {props}")
        page.get_by_role("heading", name=title, exact=True).wait_for()
        if page.locator("table thead th").all_inner_texts() != ["LOC", "JUCĂTOR", "ECHIPĂ", "STATISTICĂ"]:
            raise ValueError(f"Unexpected columns for {slug}")
        rows = page.locator(ROWS)
        next_button = page.locator("button:visible:has(i.fa-chevron-right)")
        previous_button = page.locator("button:visible:has(i.fa-chevron-left)")
        rows.first.locator('a[href^="/jucatori/"]').wait_for()
        if not previous_button.is_disabled():
            raise ValueError(f"{slug} did not open on its first page")
        decline = page.get_by_role("button", name="Decline cookies")
        if decline.is_visible():
            decline.click()

        for page_no in range(1, 1001):
            if blocked:
                raise ValueError(f"Access restricted (HTTP {blocked[0]})")
            source = rows.evaluate_all(READ_ROWS)
            records = []
            for entry in source:
                rank, player, team, raw = entry["cells"]
                profile, club = entry.get("player") or "", entry.get("club") or ""
                profile_slug = profile.removeprefix(SITE + "/jucatori/").strip("/")
                if (not player or not profile.startswith(SITE + "/jucatori/")
                        or profile_slug.lower() in ("", "undefined", "null")):
                    raise ValueError(f"Incomplete player identity at rank {rank}: {entry}")
                if not club.startswith(SITE + "/cluburi/") or club.rstrip("/").rsplit("/", 1)[-1].lower() in (
                    "undefined", "null", "cluburi"
                ):
                    club = None
                if team.lower() in ("", "undefined", "null", "-", "–", "—"):
                    team = None
                if club is None or team is None:
                    print(f"{metric}, page {page_no}, rank {rank}: incomplete club for "
                          f"{player} ({profile}); retaining row", file=sys.stderr, flush=True)
                identity = (profile, club)
                if identity in identities:
                    raise ValueError(f"Duplicate player/club identity on page {page_no}: {identity}")
                identities.add(identity)
                value = number(raw)
                if metric == "Minutes" and value is None:
                    raise ValueError(f"Cannot verify descending minutes at {player}, page {page_no}")
                rank = int(rank)
                if rank not in (previous_rank, len(identities)) or (
                    value is not None and previous_value is not None
                    and (value > previous_value or (value == previous_value) != (rank == previous_rank))
                ):
                    raise ValueError(f"Unexpected rank or total at {player}, page {page_no}")
                previous_rank, previous_value = rank, value
                records.append({"Player": player, "Team": team, "Profile URL": profile,
                                "Club URL": club, "Season": season, "Page": page_no,
                                "Rank": rank, metric: raw})
            if not records:
                raise ValueError("Empty page before the leaderboard ended")
            if page_no <= 2:
                # The accessibility-facing text is an independent check on the cell mapping.
                visible = rows.all_inner_texts()
                expected = [" ".join(entry["cells"]) for entry in source]
                if [" ".join(line.split()) for line in visible] != [" ".join(line.split()) for line in expected]:
                    raise ValueError(f"Extracted fields disagree with the visible table on page {page_no}")
            last = next_button.is_disabled()
            print(f"{metric}, page {page_no}: {len(records)} players", flush=True)
            yield records, last
            if last:
                return
            time.sleep(delay)
            next_button.click()
            page.wait_for_function(
                """old => {
                    const link = document.querySelector('table tbody tr td:nth-child(2) a');
                    return link && (link.href !== old[0] ||
                        (link.closest('tr').cells[2].querySelector('a')?.href ?? null) !== old[1]);
                }""", arg=[source[0]["player"], source[0].get("club")])
        raise ValueError("Pagination exceeded the safety limit")
    except (ValueError, BrowserError, KeyError) as exc:
        raise ValueError(f"{metric}, failed extraction: {exc}") from exc
    finally:
        page.close()


def merge(frames, complete, date):
    # Attacking boards have already been restricted to the eligible minutes identities.
    labels = pd.concat([frame[KEY + ["Player"]] for frame in frames.values()])
    labels = labels.drop_duplicates()
    if labels.duplicated(KEY).any():
        raise ValueError(f"Conflicting identity labels:\n{labels[labels.duplicated(KEY, keep=False)]}")
    result = frames["Minutes"][KEY + ["Player", "Team"]].copy()
    for metric, frame in frames.items():
        source = frame[KEY + [metric]].copy()
        source[metric] = pd.array([number(x) for x in source[metric]], dtype="Int64")
        result = result.merge(source, on=KEY, how="left", validate="one_to_one", indicator=True)
        status = pd.Series("observed", index=result.index)
        status[result[metric].isna()] = "missing statistic"
        status[result["_merge"] == "left_only"] = "not listed" if complete[metric] else "outside sample"
        result[metric + " status"] = status
        result = result.drop(columns="_merge")
    minutes = result["Minutes"].where(result["Minutes"] > 0)
    for metric in ("Key Passes", "Assists"):
        result[metric + " per 90"] = 90 * result[metric] / minutes
    result["Data retrieval date"] = date
    columns = ["Player", "Team", "Profile URL", "Season", "Minutes", "Key Passes", "Assists",
               "Key Passes per 90", "Assists per 90", "Data retrieval date", "Club URL"]
    return result[columns + [metric + " status" for metric in BOARDS]]


def publish(files, destination):
    """Stage every CSV first and roll back replacements if a file is locked."""
    destination.mkdir(parents=True, exist_ok=True)
    lock = destination / ".publishing"
    lock.mkdir()
    try:
        with ExitStack() as cleanup:
            # Inherit the project directory's Windows ACL for the published CSVs.
            staged = destination / (".stage-" + uuid4().hex)
            staged.mkdir()
            cleanup.callback(shutil.rmtree, staged)
            written = []
            for name, frame in files.items():
                frame.to_csv(staged / name, index=False, encoding="utf-8-sig")
                if (destination / name).exists():
                    shutil.copy2(destination / name, staged / (name + ".bak"))
            try:
                for name in files:
                    os.replace(staged / name, destination / name)
                    written.append(name)
            except BaseException:
                for name in reversed(written):
                    backup = staged / (name + ".bak")
                    if backup.exists():
                        os.replace(backup, destination / name)
                    else:
                        (destination / name).unlink()
                raise
    finally:
        lock.rmdir()


def run(full, edge):
    records = {metric: [] for metric in BOARDS}
    complete = {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if edge else None)
        context = browser.new_context(viewport={"width": 1440, "height": 1000}, locale="ro-RO")
        context.set_default_timeout(30000)
        delay = check_robots(context)
        eligible = set()
        for metric in BOARDS:
            remaining = eligible.copy()
            with closing(scrape(context, metric, delay)) as pages:
                for page_no, (batch, last) in enumerate(pages, 1):
                    for row in batch:
                        identity = (row["Profile URL"], row["Club URL"])
                        if metric == "Minutes":
                            if number(row[metric]) < 500:
                                continue
                            eligible.add(identity)
                        elif identity in remaining:
                            remaining.remove(identity)
                        else:
                            continue
                        records[metric].append(row)
                    if metric == "Minutes":
                        # scrape() has checked descending order across every row so far.
                        complete[metric] = last or number(batch[-1][metric]) < 500
                    else:
                        complete[metric] = last or not remaining
                    if complete[metric] or (not full and page_no == 2):
                        break
            time.sleep(delay)
        browser.close()

    columns = ["Player", "Team", *KEY, "Page", "Rank"]
    frames = {metric: pd.DataFrame(rows, columns=columns + [metric])
              for metric, rows in records.items()}
    date = datetime.now(ZoneInfo("Europe/Bucharest")).date().isoformat()
    result = merge(frames, complete, date)
    statuses = [metric + " status" for metric in BOARDS]
    unmatched = result.loc[result[statuses].ne("observed").any(axis=1)]
    multiple_clubs = result.loc[result.duplicated(["Season", "Profile URL"], keep=False)]
    files = {BOARDS[metric][2]: frame for metric, frame in frames.items()}
    files.update({"superliga_creators.csv": result, "unmatched.csv": unmatched,
                  "multiple_clubs.csv": multiple_clubs})
    destination = DATA if full else DATA / "preview"
    publish(files, destination)
    print(f"{len(result)} player/club records, {len(result)-len(unmatched)} with all three values, "
          f"{len(multiple_clubs)} multiple-club rows. Saved to {destination}")
    for metric in BOARDS:
        print(metric, result[metric + " status"].value_counts().to_dict())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true",
                        help="collect all qualifying players for the 500-minute export")
    parser.add_argument("--edge", action="store_true", help="use installed Microsoft Edge (Chromium)")
    args = parser.parse_args()
    try:
        run(args.full, args.edge)
    except (BrowserError, ValueError, OSError, StopIteration) as error:
        sys.exit(f"Refresh failed: {error}")
