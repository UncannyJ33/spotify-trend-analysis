"""tests/test_buylist.py — Stage 12's album buy list, on synthetic plays.

No network, no real data. A synthetic `plays` table in in-memory DuckDB and a
temp dir of Obsidian-style notes, fed through buylist.build exactly as main()
does. Covers edition folding, single detection, owned exclusion, recency
weighting and conservation of listening time.
"""
import sys
sys.path.insert(0, ".")
import datetime as dt
import pathlib
import tempfile

import duckdb

import buylist

failures = []
def check(label, got, want):
    ok = got == want
    if not ok:
        failures.append(f"{label}: got {got!r}, want {want!r}")
    print(f"  {'PASS' if ok else 'FAIL'}  {label}")

def close(a, b, tol=1e-9):
    return a is not None and b is not None and abs(a - b) <= tol

HORIZON = dt.date(2026, 12, 1)
def months_ago(n):
    y, m = divmod(HORIZON.year * 12 + HORIZON.month - 1 - n, 12)
    return dt.date(y, m + 1, 1)

H = 3600  # one hour of played_seconds

# (artist, album, track, hours, months_ago, estimated)
ROWS = [
    # edition fold: all five spellings are one Rodeo; Live / Sped Up are not
    ("Travis Scott", "Rodeo", "Antidote", 1, 0, False),
    ("Travis Scott", "Rodeo (Expanded Edition)", "Oh My Dis Side", 1, 0, False),
    ("Travis Scott", "Rodeo - Remastered 2020", "3500", 1, 0, False),
    ("Travis Scott", "Rodeo [Deluxe Version]", "Pick Up the Phone", 1, 0, False),
    ("Travis Scott", "Rodeo (Deluxe) - Chapter 2", "Maria I'm Drunk", 1, 0, False),
    ("Travis Scott", "Rodeo (Live)", "Antidote", 1, 0, False),
    ("Travis Scott", "Rodeo (Sped Up Version)", "Antidote", 1, 0, False),
    # titles that fold to "" must not merge
    ("Ed Sheeran", "?", "One", 1, 0, False),
    ("Ed Sheeran", "?", "Two", 1, 0, False),
    ("Ed Sheeran", "!", "Three", 1, 0, False),
    ("Ed Sheeran", "!", "Four", 1, 0, False),
    # single detection
    ("Solo", "Only One", "Only One", 1, 0, False),
    ("Remixer", "Song", "Song", 1, 0, False),
    ("Remixer", "Song", "Song - X Remix", 1, 0, False),
    ("Duo", "Two Songs Album", "Alpha", 1, 0, False),
    ("Duo", "Two Songs Album", "Beta", 1, 0, False),
    ("Band", "Paranoid", "Paranoid", 1, 0, False),
    ("Band", "Paranoid", "Iron Man", 1, 0, False),
    ("Band", "Paranoid", "War Pigs", 1, 0, False),
    ("Band", "Paranoid", "Hand of Doom", 1, 0, False),
    ("Band", "Paranoid", "Fairies Wear Boots", 1, 0, False),
    # owned: note names the base title, plays are the deluxe
    ("Kanye West", "Graduation (Deluxe)", "Stronger", 1, 0, False),
    ("Kanye West", "Graduation (Deluxe)", "Flashing Lights", 1, 0, False),
    ("Kanye West", "Graduation", "Champion", 1, 0, False),
    ("Daft Punk", "Discovery", "One More Time", 1, 0, False),
    ("Daft Punk", "Discovery", "Digital Love", 1, 0, False),
    # recency: equal all-time hours, one recent, one 24 months back
    ("Recent", "Now", "R1", 1, 0, False),
    ("Recent", "Now", "R2", 1, 0, False),
    ("Old", "Then", "O1", 1, 24, False),
    ("Old", "Then", "O2", 1, 24, False),
    # exact 12-month weighting and the last_12mo boundary
    ("Half", "Year", "Y1", 4, 12, False),
    ("Half", "Year", "Y2", 4, 11, False),
    # a polled play one month past the horizon weighs 1, moves nothing
    ("Polled", "Fresh", "P1", 1, -1, True),
    ("Polled", "Fresh", "P2", 1, 0, False),
]

def make_con():
    con = duckdb.connect()
    con.execute("""CREATE TABLE plays (artist_name VARCHAR, album_name VARCHAR,
                   track_name VARCHAR, played_seconds DOUBLE, month DATE,
                   ms_played_estimated BOOLEAN)""")
    con.executemany("INSERT INTO plays VALUES (?, ?, ?, ?, ?, ?)",
                    [(a, al, t, h * H, months_ago(m), est)
                     for a, al, t, h, m, est in ROWS])
    return con

def note(d, name, body):
    (d / name).write_text(body, encoding="utf-8")

notes = pathlib.Path(tempfile.mkdtemp())
note(notes, "Graduation.md",
     '---\ntype: album\nartist: "[[Kanye West]]"\ntitle: "Graduation"\n---\nx\n')
note(notes, "Graduation dup.md",  # a second note for the same album
     "---\ntype: album\nartist: Kanye West\ntitle: Graduation\n---\n")
note(notes, "Albums.md", "---\ntype: moc\nartist: Travis Scott\ntitle: Rodeo\n---\n")
note(notes, "Template.md", '---\ntype: album\nartist:\ntitle: "{{title}}"\n---\n')
(notes / "sub").mkdir()
note(notes / "sub", "Unlistened.md",
     "---\ntype: album\nartist: Nobody\ntitle: Never Played\n---\n")

owned = buylist.read_owned(notes)
check("owned: moc and {{title}} notes ignored, dup kept",
      sorted(owned), sorted([("Kanye West", "Graduation")] * 2
                            + [("Nobody", "Never Played")]))

con = make_con()
total_h = con.execute("SELECT sum(played_seconds) / 3600.0 FROM plays").fetchone()[0]
buylist.build(con, owned, ["daft punk"])

def row(artist, album=None):
    q = "SELECT * FROM buy_groups WHERE artist = ?"
    args = [artist]
    if album is not None:
        q += " AND album = ?"; args.append(album)
    cur = con.execute(q, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]

# --- edition folding -------------------------------------------------------
rodeo = row("Travis Scott", "Rodeo")
check("five Rodeo editions fold into one group", len(rodeo), 1)
check("folded group holds all five editions' hours",
      close(rodeo[0]["all_time_h"], 5.0), True)
check("editions column lists the raw spellings",
      rodeo[0]["editions"].count(" | "), 4)
check("Live and Sped Up Version stay separate",
      sorted(r["album"] for r in row("Travis Scott")),
      ["Rodeo", "Rodeo (Live)", "Rodeo (Sped Up Version)"])
check("'?' and '!' by one artist stay two groups",
      sorted(r["album"] for r in row("Ed Sheeran")), ["!", "?"])

# --- single detection ------------------------------------------------------
kind = lambda a, al: row(a, al)[0]["kind"]
check("one-song group is a single", kind("Solo", "Only One"), "single")
check("a song and its remix are one song: single", kind("Remixer", "Song"), "single")
check("two songs from a differently-named album is an album",
      kind("Duo", "Two Songs Album"), "album")
check("five songs with a title track is an album", kind("Band", "Paranoid"), "album")
check("distinct_tracks counts songs, not pressings",
      row("Remixer", "Song")[0]["distinct_tracks"], 1)

# --- owned / excluded ------------------------------------------------------
grad = row("Kanye West")
check("Graduation (Deluxe) and Graduation fold and are excluded once",
      [(r["kind"], round(r["all_time_h"], 6)) for r in grad], [("excluded", 3.0)])
check("--exclude-artist is case-folded",
      kind("Daft Punk", "Discovery"), "excluded")
check("excluded groups carry no rank",
      con.execute("SELECT count(*) FROM buy_groups WHERE kind <> 'album' "
                  "AND rank IS NOT NULL").fetchone()[0], 0)

# --- recency ---------------------------------------------------------------
rank = lambda a: row(a)[0]["rank"]
check("equal hours: the recent album outranks the old one",
      rank("Recent") < rank("Old"), True)
now_, then_ = row("Recent")[0], row("Old")[0]
check("equal all-time hours", close(now_["all_time_h"], then_["all_time_h"]), True)
check("24 months back weighs 0.25", close(then_["weighted_h"], 2 * 0.25), True)
half = row("Half")[0]
check("12 months back weighs 0.5; 11 months back weighs 0.5^(11/12)",
      close(half["weighted_h"], 4 * 0.5 + 4 * 0.5 ** (11 / 12)), True)
check("last_12mo_h: age 11 in, age 12 out", close(half["last_12mo_h"], 4.0), True)
check("last_12mo_h is 0, not NULL, with no recent plays",
      then_["last_12mo_h"], 0.0)
polled = row("Polled")[0]
check("a play past the horizon weighs 1, not more",
      close(polled["weighted_h"], 2.0), True)
check("horizon is the export's last month, not the polled one",
      con.execute(f"SELECT {buylist.config.ANALYSIS_HORIZON_SQL}").fetchone()[0],
      HORIZON)

# --- conservation ----------------------------------------------------------
cov = buylist.coverage(con)
check("album + single + excluded hours == input hours",
      close(sum(cov.values()), total_h), True)
check("excluded hours = Graduation 3 + Daft Punk 2", close(cov["excluded"], 5.0), True)

# conservation assert fires if a group goes missing
con.execute("DELETE FROM buy_groups WHERE artist = 'Solo'")
try:
    buylist.assert_conserved(con); raised = False
except SystemExit:
    raised = True
check("lost listening time refuses to write", raised, True)

# --- no owned notes and no excluded artists is valid ------------------------
con2 = make_con()
buylist.build(con2, [], [])
check("empty owned list and no excluded artists: nothing excluded",
      con2.execute("SELECT count(*) FROM buy_groups WHERE kind = 'excluded'"
                   ).fetchone()[0], 0)

# --- missing owned dir -----------------------------------------------------
try:
    buylist.read_owned(notes / "nope"); raised = False
except SystemExit:
    raised = True
check("missing owned dir is a SystemExit", raised, True)

if failures:
    print(f"{len(failures)} FAILURE(S)")
    for f in failures: print("  " + f)
    sys.exit(1)
print("all assertions passed")
