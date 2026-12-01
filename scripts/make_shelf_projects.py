#!/usr/bin/env python3
"""
make_shelf_projects.py - turn a student's request email into blank Unreal projects,
one per pack, ready for the Launcher's "Add to Project".

    python scripts/make_shelf_projects.py                # reads the email from your clipboard
    python scripts/make_shelf_projects.py request.txt    # or from a text file
    python scripts/make_shelf_projects.py requests/      # or every .txt file in a folder
    python scripts/make_shelf_projects.py --dry-run      # show what would happen, change nothing
    python scripts/make_shelf_projects.py --mark-ready   # AFTER the Launcher has finished: mark the
                                                         # email's packs ready and rebuild packs.json

How it works
- Finds every Fab listing link in the email and looks the pack up in data/packs.json.
- For each "Add to Project" pack, copies the template project and renames the folder,
  the .uproject file and the display name to a safe version of the pack name
  (e.g. "Apartment Tech Props" -> Apartment_Tech_Props).
- Skips packs already marked ready (on the shelf) and packs whose folder already exists.
- Lists Game Templates (use "Create Project" in the Launcher) and Tools/Plugins
  (usually "Install to Engine") separately, because they don't go into a blank project.

One-time setup: in the Launcher, create a BLANK, BLUEPRINT-ONLY 5.7 project called
ShelfTemplate in your Unreal Projects folder, open it once, then close it.
(Unreal project names can't start with an underscore.)
Change the two paths below if your folders are elsewhere.
"""

import argparse
import json
import re
import csv
import shutil
import subprocess
import sys
import uuid
from collections import Counter
from pathlib import Path

# ------------------------------------------------------------------ settings
UNREAL_PROJECTS = Path(r"D:\Unreal\Projects")  # where the copies are made
TEMPLATE = UNREAL_PROJECTS / "ShelfTemplate"  # your blank template project
MAX_NAME = 20  # Unreal's New Project dialog allows at most 20 characters

ROOT = Path(__file__).resolve().parent.parent
PACKS_JSON = ROOT / "data" / "packs.json"
CAPTURE_CSV = ROOT / "data" / "packs-capture.csv"
READY_VALUES = {"yes", "y", "x", "true", "1", "ready", "✓", "✔"}

UID_RE = re.compile(
    r"/listings/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I
)
SKIP_DIRS = {"Intermediate", "Saved", "DerivedDataCache", "Binaries", ".vs"}
NOT_ADD_TO_PROJECT = {
    "Game Template": "Create Project in the Launcher",
    "Tool/Plugin": "usually Install to Engine in the Launcher",
}


# ------------------------------------------------------------------ reading the request
def read_clipboard() -> str:
    try:
        import tkinter

        root = tkinter.Tk()
        root.withdraw()
        text = root.clipboard_get()
        root.destroy()
        return text
    except Exception:
        sys.exit(
            "Couldn't read the clipboard. Copy the email text first, or pass a text file."
        )


def read_request(source: str) -> str:
    if source is None:
        return read_clipboard()
    path = Path(source)
    if path.is_dir():
        return "\n".join(
            p.read_text(encoding="utf-8", errors="ignore")
            for p in sorted(path.glob("*.txt"))
        )
    if path.is_file():
        return path.read_text(encoding="utf-8", errors="ignore")
    sys.exit(f"Can't find {source}")


# ------------------------------------------------------------------ naming
def title_parts(name: str) -> list:
    """Split a Fab title into main title + subtitles, without bracketed extras.

    "Suburbs VOL.29 - MORE Around The House (Nanite and Low Poly)"
        -> ["Suburbs VOL.29", "MORE Around The House"]
    """
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", name)  # drop "(Nanite and Low Poly)", "[SCANS]"
    s = re.sub(r"['’]", "", s)  # 80's -> 80s
    parts = [x.strip() for x in re.split(r"\s+[-–—|]\s+|:\s+", s) if x.strip()]
    return parts or [name]


def fit(text: str) -> str:
    """Letters, numbers and underscores only, starting with a letter, at most MAX_NAME long,
    cut at a word break where possible."""
    s = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")
    if not s:
        return ""
    if not s[0].isalpha():
        s = "Pack_" + s
    if len(s) > MAX_NAME:
        cut = s[: MAX_NAME + 1]
        s = cut[: cut.rfind("_")] if cut.rfind("_") > 3 else s[:MAX_NAME]
    return s.rstrip("_")


STOPWORDS = {"and", "the", "of", "a", "an", "for", "with", "by", "in", "on"}
MIN_USEFUL = 8  # a main title shorter than this (e.g. "JOBSITE") gets its subtitle added


def compact(text: str) -> str:
    """A shorter form for when the plain name clashes or is too vague:
    drop filler words, then shorten the longest words to 4 letters until it fits.
    "Horror and Decay VOL.2" -> "Horror_Decay_VOL_2"."""
    words = [w for w in re.split(r"[^A-Za-z0-9]+", text) if w]
    kept = [w for w in words if w.lower() not in STOPWORDS] or words
    while len("_".join(kept)) > MAX_NAME:
        longest = max((w for w in kept if w.isalpha() and len(w) > 4), key=len, default=None)
        if not longest:
            break
        i = kept.index(longest)
        kept[i] = longest[:4]
    return fit(" ".join(kept))


def assign_names(packs: dict) -> dict:
    """Give every catalogue pack a unique project name (same result on every run).

    1. The main title, cut to 20 characters at a word break ("Suburbs_VOL_29").
       If that is very short and there is a subtitle, the subtitle is added.
    2. If two packs would share a name: main title + subtitle, then a compact form
       (filler words dropped, long words shortened).
    3. Last resort: a short code from the pack's Fab link.
    """
    candidates = {}
    for uid, p in sorted(packs.items()):
        parts = title_parts(p["name"])
        main = parts[0]
        first = fit(main)
        plain = re.sub(r"[^A-Za-z0-9]+", "_", main).strip("_")
        lost = plain[len(first):]  # words the 20-character cut removed
        if lost and (re.search(r"\d", lost) or len(first) < MIN_USEFUL):
            first = compact(main)  # keep "VOL_12" etc. by shortening words instead
        if len(first) < MIN_USEFUL and len(parts) > 1:
            first = fit(" ".join(parts[:2]))  # "JOBSITE" -> "JOBSITE_Movie_Ticket"
        options = [
            first,
            compact(main),
            fit(" ".join(parts[:2])),
            compact(" ".join(parts[:2])),
            compact(" ".join(parts)),
        ]
        candidates[uid] = [o for i, o in enumerate(options) if o and o not in options[:i]] or ["Pack"]

    names, pending = {}, set(candidates)
    for level in range(max(len(c) for c in candidates.values())):
        proposal = {u: candidates[u][min(level, len(candidates[u]) - 1)] for u in pending}
        counts = Counter(proposal.values())
        taken = set(names.values())
        for u, n in proposal.items():
            if counts[n] == 1 and n not in taken:
                names[u] = n
        pending -= set(names)
    for u in sorted(pending):  # last resort: short code from the Fab link
        base = fit(candidates[u][-1].replace("_", " ")[: MAX_NAME - 5])
        names[u] = f"{base}_{u[:4]}"
    return names


# ------------------------------------------------------------------ making a project
def check_template() -> Path:
    if not TEMPLATE.is_dir():
        sys.exit(
            f"Template not found: {TEMPLATE}\n"
            "Create a blank Blueprint 5.7 project called ShelfTemplate there first "
            "(or change TEMPLATE at the top of this script)."
        )
    uprojects = list(TEMPLATE.glob("*.uproject"))
    if len(uprojects) != 1:
        sys.exit(
            f"The template should contain exactly one .uproject file ({len(uprojects)} found)."
        )
    if (TEMPLATE / "Source").exists():
        sys.exit(
            "The template has a Source folder, so it's a C++ project. Renaming those breaks them -\n"
            "please make the template a Blueprint-only blank project."
        )
    return uprojects[0]


def make_project(template_uproject: Path, name: str) -> Path:
    dest = UNREAL_PROJECTS / name
    shutil.copytree(
        TEMPLATE, dest, ignore=lambda d, names: [n for n in names if n in SKIP_DIRS]
    )
    (dest / template_uproject.name).rename(dest / f"{name}.uproject")
    ini = dest / "Config" / "DefaultGame.ini"
    if ini.exists():
        text = ini.read_text(encoding="utf-8", errors="ignore")
        # display name, and a fresh unique ID so no two copies share the template's
        text = re.sub(r"^ProjectName=.*$", f"ProjectName={name}", text, flags=re.M)
        text = re.sub(
            r"^ProjectID=.*$", f"ProjectID={uuid.uuid4().hex.upper()}", text, flags=re.M
        )
        ini.write_text(text, encoding="utf-8")
    return dest


# ------------------------------------------------------------------ marking packs ready
def mark_ready(uids: list, packs: dict, dry_run: bool) -> None:
    """Set ready = yes for the email's packs in packs-capture.csv, then rebuild packs.json."""
    with CAPTURE_CSV.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
    if "ready" not in fieldnames:
        fieldnames.append("ready")

    wanted = set(uids)
    marked, already = [], []
    for row in rows:
        if (row.get("uid") or "").lower() not in wanted:
            continue
        if (row.get("ready") or "").strip().lower() in READY_VALUES:
            already.append(row["name"])
        else:
            row["ready"] = "yes"
            marked.append(row["name"])
    found = {(r.get("uid") or "").lower() for r in rows}
    missing = [u for u in uids if u not in found]

    def section(title, items):
        if items:
            print(f"\n{title} ({len(items)})")
            for i in items:
                print("  -", i)

    section("WOULD MARK ready" if dry_run else "Marked ready", marked)
    section("Already marked ready", already)
    section("Not in the spreadsheet - check these links",
            [f"https://www.fab.com/listings/{u}" for u in missing])
    if dry_run or not marked:
        return

    try:
        with CAPTURE_CSV.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore", restval="")
            writer.writeheader()
            writer.writerows(rows)
    except PermissionError:
        sys.exit(
            "\nCouldn't save packs-capture.csv - it's probably open in Excel.\n"
            "Close it there and run this again. Nothing was changed."
        )

    print("\nRebuilding packs.json...", flush=True)
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_packs.py")], check=False)
    print("\nCommit and push to update the live site.")


# ------------------------------------------------------------------ main
def main() -> None:
    ap = argparse.ArgumentParser(
        description="Create blank shelf projects from a request email."
    )
    ap.add_argument(
        "source",
        nargs="?",
        help="text file or folder of .txt files (default: clipboard)",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would happen without copying anything",
    )
    ap.add_argument(
        "--mark-ready",
        action="store_true",
        help="after the Launcher has finished: mark the email's packs ready and rebuild packs.json",
    )
    args = ap.parse_args()

    text = read_request(args.source)
    uids = list(dict.fromkeys(u.lower() for u in UID_RE.findall(text)))
    if not uids:
        sys.exit(
            "No Fab listing links found. Copy the whole email, including the links."
        )

    data = json.loads(PACKS_JSON.read_text(encoding="utf-8"))
    packs = {
        m.group(1).lower(): p
        for p in data["packs"]
        if (m := UID_RE.search(p.get("fabUrl", "")))
    }
    project_names = assign_names(packs)

    if args.mark_ready:
        mark_ready(uids, packs, args.dry_run)
        return

    template_uproject = check_template()

    created, exists, ready, other, unknown = [], [], [], [], []
    for uid in uids:
        pack = packs.get(uid)
        if not pack:
            unknown.append(f"https://www.fab.com/listings/{uid}")
            continue
        if pack.get("ready"):
            ready.append(pack["name"])
            continue
        if pack.get("type") in NOT_ADD_TO_PROJECT:
            other.append(f"{pack['name']}  ->  {NOT_ADD_TO_PROJECT[pack['type']]}")
            continue
        name = project_names[uid]
        if (UNREAL_PROJECTS / name).exists():
            exists.append(f"{pack['name']}  ->  {name}")
            continue
        if not args.dry_run:
            make_project(template_uproject, name)
        created.append(f"{pack['name']}  ->  {name}")

    def section(title, items):
        if items:
            print(f"\n{title} ({len(items)})")
            for i in items:
                print("  -", i)

    print(f"Request contains {len(uids)} packs.")
    section(
        (
            "WOULD CREATE"
            if args.dry_run
            else "Created - now Add to Project in the Launcher"
        ),
        created,
    )
    section("Folder already exists - just Add to Project (or already done)", exists)
    section("Already on the shelf (ready) - nothing to do", ready)
    section("Not Add to Project - handle in the Launcher", other)
    section("Not in the catalogue - check these links", unknown)
    if created and not args.dry_run:
        print(f"\nProjects are in: {UNREAL_PROJECTS}")
        print(
            "When the Launcher has finished, run this again with --mark-ready."
        )


if __name__ == "__main__":
    main()
