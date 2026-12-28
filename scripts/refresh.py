"""Download the newest readings from every agency and check them before anything is built.

    .uvenv/bin/python scripts/refresh.py              # all sources
    .uvenv/bin/python scripts/refresh.py --no-fetch   # only check what is in data/processed now

Agencies run side by side; the scripts of one agency run one after the other. A source that
fails, or takes longer than its limit, keeps its last good files, and the run goes on.

After the downloads each gauge is compared with the version in git (the last one published):
  - Gauges in KEEP (Canada and Brazil) keep days that dropped out of the publisher's recent feed,
    with the quality label they had.
  - Any other gauge that lost more than MAX_LOST days goes back to its last version, because a
    publisher that withdraws months of data needs a person to look.
  - A gauge with a new reading far outside its record goes back to its last version too.
Everything held back is listed in data/build/refresh.json, which weekly.sh shows to Eric.
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
PROC = ROOT / "data/processed"
REPORT = ROOT / "data/build/refresh.json"
LOGS = ROOT / "logs/fetch"
CWMS = ["mississippi-stlouis", "mississippi-memphis", "mississippi-helena", "mississippi-vicksburg",
        "ohio-louisville", "ohio-cairo", "missouri-hermann"]
# one list per agency: (script, arguments, limit in minutes)
AGENCIES = [
    [("hyd1d_pegelonline", ["--refresh"], 10)],
    [("rws_lobith", ["--recent"], 15), ("flow_rws", ["--recent"], 15)],
    [("gkd_bayern", ["--refresh"], 12), ("flow_gkd", ["--refresh"], 12)],
    [("ehyd", ["--refresh"], 10), ("flow_ehyd", ["--refresh"], 10)],
    [("hubeau", ["--refresh"], 10), ("flow_hubeau", ["--refresh"], 10)],
    [("usgs", ["--refresh"], 10), ("flow_usgs", ["--refresh"], 10)],
    # one gauge at a time, so a series the Corps renames does not stop the others
    [("cwms", ["--refresh", "--only", g], 10) for g in CWMS] + [("flow_cwms", ["--refresh"], 10)],
    [("rise", ["--refresh"], 10), ("flow_rise", ["--refresh"], 10)],
    [("eccc", ["--refresh"], 10), ("flow_eccc", ["--refresh"], 10)],
    [("ana", ["--recent"], 30), ("flow_ana", ["--refresh"], 15)],
    [("ina", ["--refresh"], 15), ("flow_ina", ["--refresh"], 15)],
    [("bom", ["--refresh"], 10), ("flow_bom", ["--refresh"], 15)],
    [("dmh", ["--recent"], 30)],
]
# flow_arcticgro is left out: the Russian record is updated about once a year. Run it by hand.
# Gauges whose earlier days are kept when a publisher stops listing them, and how many at most.
# Canada's recent feed covers about 18 months, and its reviewed record lags behind that. Brazil's
# historic record can list a new month with most days still blank, which pushes out live readings.
KEEP = {"fraser-": 10_000, "amazon-": 62, "paraguay-ladario": 62}
MAX_LOST = 5
ROOM = 0.25  # a new reading may pass the record by this share of the record's range


def fetch_one(name: str, args: list[str], minutes: int) -> str | None:
    label = " ".join([name] + [a for a in args if not a.startswith("--")])
    log = LOGS / f"{label.replace(' ', '_')}.log"
    try:
        r = subprocess.run([sys.executable, f"scripts/fetch/{name}.py", *args], cwd=ROOT, timeout=minutes * 60,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except subprocess.TimeoutExpired:
        log.write_text(f"stopped after {minutes} minutes\n")
        return f"{label}: no answer in {minutes} minutes"
    log.write_text(r.stdout)
    if r.returncode:
        last = (r.stdout.strip().splitlines() or ["no message"])[-1]
        return f"{label}: {last[:160]}"
    return None


def fetch_all() -> list[str]:
    LOGS.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(len(AGENCIES)) as pool:
        out = pool.map(lambda jobs: [fetch_one(*j) for j in jobs], AGENCIES)
    return [e for errs in out for e in errs if e]


def published(rel: str) -> str | None:
    r = subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=ROOT, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def put_back(path: Path) -> None:
    for p in (path, path.with_suffix(".json")):
        old = published(str(p.relative_to(ROOT)))
        if old is not None:
            p.write_text(old)


def check(path: Path) -> tuple[str | None, str | None]:
    """Returns (held back and why, days kept) for one gauge file."""
    rel = str(path.relative_to(ROOT))
    before = published(rel)
    if before is None or before == path.read_text():
        return None, None
    name = str(path.relative_to(PROC))[:-4]
    old, new = pd.read_csv(io.StringIO(before)), pd.read_csv(path)
    v = old.columns[1]
    lost = old[~old["date"].isin(new["date"])]
    kept = None
    if 0 < len(lost) <= next((n for k, n in KEEP.items() if path.stem.startswith(k)), 0):
        text = {r.split(",", 1)[0]: r for r in before.splitlines()[1:]}
        text = {d: text[d] for d in lost["date"]} | {r.split(",", 1)[0]: r for r in path.read_text().splitlines()[1:]}
        path.write_text("\n".join([before.splitlines()[0]] + [text[d] for d in sorted(text)]) + "\n")
        meta = json.loads(path.with_suffix(".json").read_text())
        n = len(text)
        meta["first_date"], meta["last_date"], meta["n_days"] = min(text), max(text), n
        note = "Recent days that the publisher no longer lists are kept from our earlier downloads."
        meta["notes"] = [x for x in meta.get("notes", []) if x != note] + [note]
        path.with_suffix(".json").write_text(json.dumps(meta, indent=1, ensure_ascii=False) + "\n")
        kept = f"{name}: {len(lost)} days kept"
        new = pd.read_csv(path)
    elif len(lost) > MAX_LOST:
        put_back(path)
        return (f"{name}: the publisher no longer lists {len(lost)} days ({lost['date'].min()} to "
                f"{lost['date'].max()})"), None
    fresh = new[~new["date"].isin(old["date"])]
    room = ROOM * (old[v].max() - old[v].min())
    odd = fresh[(fresh[v] < old[v].min() - room) | (fresh[v] > old[v].max() + room)]
    if len(odd):
        put_back(path)
        return f"{name}: reading of {odd[v].iloc[0]:g} on {odd['date'].iloc[0]} is far outside its record", None
    return None, kept


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--no-fetch", action="store_true")
    failed = [] if ap.parse_args().no_fetch else fetch_all()
    held, kept, stale = [], [], []
    today = dt.date.today()
    for p in sorted(PROC.glob("*.csv")) + sorted((PROC / "flow").glob("*.csv")):
        if p.stem.startswith("mekong"):
            continue
        h, k = check(p)
        held += [h] if h else []
        kept += [k] if k else []
    for p in sorted(PROC.glob("*.csv")):
        last = pd.read_csv(p)["date"].iloc[-1]
        if (today - dt.date.fromisoformat(last)).days > 21 and not p.stem.startswith("mekong"):
            stale.append(f"{p.stem}: {last}")
    REPORT.write_text(json.dumps({"run": today.isoformat(), "failed": failed, "held_back": held, "days_kept": kept,
                                  "older_than_3_weeks": stale}, indent=1, ensure_ascii=False) + "\n")
    print(REPORT.read_text())
    # the post is about these three: without them there is nothing to update
    if any(f.startswith(("hyd1d_pegelonline:", "rise:")) for f in failed):
        raise SystemExit("Kaub or the Colorado lakes could not be downloaded")


if __name__ == "__main__":
    main()
