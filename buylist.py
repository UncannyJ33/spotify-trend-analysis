"""Stage 12 — ranked album buy list.

Reads data/plays.parquet (Stage 1) and the Obsidian album notes; no network.
The unit is album artist + album, editions folded. Albums are ranked on
recency-weighted listening time; singles (one-song "albums") and anything
already owned are kept out of the ranking but stay in the CSV.

    .venv/bin/python buylist.py --exclude-artist "Daft Punk"
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import duckdb

import config
from enrich import normalise
from playlists import _register_udf, register_norm_name, register_song_key
from running import version_key

KINDS = ("album", "single", "excluded")  # also the output order
CONSERVATION_TOL_H = 1e-6


# --------------------------------------------------------------------------
# Keys
# --------------------------------------------------------------------------

def edition_key(album: str) -> str:
    """The album an edition belongs to: edition notes truncated away, then
    running.version_key's pressing-note and case/punctuation fold.

    A title that folds to "" ("?", "+", "!") falls back to the unfolded
    lower-cased title, so one artist's `+` and `=` stay two albums.
    """
    a = album or ""
    stripped = re.sub(config.BUY_EDITION_NOTE_RE, "", a)
    return version_key(stripped) or version_key(a) or a.lower()


def register_edition_key(con: duckdb.DuckDBPyConnection) -> None:
    """edition_key(album) in SQL — the Python function itself."""
    _register_udf(con, "edition_key", edition_key)


# --------------------------------------------------------------------------
# Owned albums (Obsidian notes)
# --------------------------------------------------------------------------

def _frontmatter(text: str) -> dict[str, str]:
    """`key: value` pairs between the first two `---` lines; quotes, [[ ]]
    wiki-link brackets and a `|alias` stripped from values."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, sep, value = line.partition(":")
        if not sep:
            continue
        v = value.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1].strip()  # matching quotes only: "Rock 'n'" keeps its '
        v = re.sub(r"\[\[([^\]|]*)(?:\|[^\]]*)?\]\]", r"\1", v).strip()
        out[key.strip().lower()] = v
    return out


def read_owned(directory: Path) -> list[tuple[str, str]]:
    """(artist, title) of every `type: album` note under `directory`."""
    if not directory.is_dir():
        raise SystemExit(f"owned albums dir not found: {directory} "
                         "(set SPOTIFY_OWNED_ALBUMS_DIR)")
    owned = []
    for note in sorted(directory.rglob("*.md")):
        fm = _frontmatter(note.read_text(encoding="utf-8"))
        if fm.get("type") != "album":
            continue
        artist, title = fm.get("artist", ""), fm.get("title", "")
        if not artist or not title or "{{" in artist or "{{" in title:
            print(f"  warning: {note.name} is type: album but has no usable "
                  f"artist/title; skipped")
            continue
        owned.append((artist, title))
    return owned


# --------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------

def build(con: duckdb.DuckDBPyConnection, owned: list[tuple[str, str]],
          exclude_artists: list[str]) -> None:
    """Create `buy_groups` from the `plays` view: one row per folded album.

    Needs `plays` with artist_name, album_name, track_name, played_seconds,
    month and ms_played_estimated. Raises if listening time is created or lost.
    """
    con.execute("SET threads = 1")  # float sums add in thread order otherwise
    register_norm_name(con)
    register_song_key(con)
    register_edition_key(con)

    con.execute("CREATE OR REPLACE TEMP TABLE buy_owned "
                "(artist_key VARCHAR, album_key VARCHAR)")
    # executemany refuses an empty list, and no owned notes yet is valid.
    for a, t in owned:
        con.execute("INSERT INTO buy_owned VALUES (?, ?)",
                    [normalise(a), edition_key(t)])
    con.execute("CREATE OR REPLACE TEMP TABLE buy_excluded_artists "
                "(artist_key VARCHAR)")
    for a in exclude_artists:
        con.execute("INSERT INTO buy_excluded_artists VALUES (?)",
                    [normalise(a)])

    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE buy_plays AS
        SELECT norm_name(artist_name) AS artist_key,
               edition_key(album_name) AS album_key,
               artist_name, album_name,
               song_key(track_name) AS song,
               song_key(album_name) AS album_song,
               played_seconds,
               greatest(0, datediff('month', month, {config.ANALYSIS_HORIZON_SQL})) AS age_months
        FROM plays""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE buy_spellings AS
        SELECT artist_key, album_key, artist_name, album_name,
               sum(played_seconds) AS secs
        FROM buy_plays GROUP BY ALL""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE buy_names AS
        SELECT artist_key, album_key,
               first(artist_name ORDER BY secs DESC, artist_name) AS artist,
               first(album_name  ORDER BY secs DESC, album_name)  AS album
        FROM buy_spellings GROUP BY artist_key, album_key""")

    hl = float(config.BUY_HALF_LIFE_MONTHS)
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE buy_agg AS
        SELECT artist_key, album_key,
               sum(played_seconds) / 3600.0 AS all_time_h,
               sum(played_seconds * pow(0.5, age_months / {hl})) / 3600.0
                   AS weighted_h,
               coalesce(sum(played_seconds) FILTER (WHERE age_months < {config.BUY_RECENT_MONTHS}), 0)
                   / 3600.0 AS last_12mo_h,
               count(DISTINCT song) AS distinct_tracks,
               bool_or(album_song = song) AS named_after_song,
               string_agg(DISTINCT album_name, ' | ' ORDER BY album_name)
                   AS editions
        FROM buy_plays GROUP BY artist_key, album_key""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE buy_groups AS
        WITH g AS (
            SELECT n.artist, n.album, a.*,
                   (EXISTS (SELECT 1 FROM buy_owned o
                            WHERE o.artist_key = a.artist_key
                              AND o.album_key = a.album_key)
                    OR a.artist_key IN
                        (SELECT artist_key FROM buy_excluded_artists))
                   AS is_excluded
            FROM buy_agg a JOIN buy_names n USING (artist_key, album_key)
        ), k AS (
            SELECT *, CASE WHEN is_excluded THEN 'excluded'
                           WHEN distinct_tracks = 1 THEN 'single'
                           ELSE 'album' END AS kind
            FROM g
        )
        SELECT CASE WHEN kind = 'album' THEN row_number() OVER (
                        PARTITION BY kind
                        ORDER BY weighted_h DESC, all_time_h DESC,
                                 artist_key, album_key) END AS rank,
               * EXCLUDE (is_excluded)
        FROM k""")
    assert_conserved(con)


def assert_conserved(con: duckdb.DuckDBPyConnection) -> None:
    """The groups hold exactly the listening time `plays` does — measured from
    `plays` itself, not from anything derived."""
    want = con.execute("SELECT coalesce(sum(played_seconds), 0) / 3600.0 "
                       "FROM plays").fetchone()[0]
    got = con.execute("SELECT coalesce(sum(all_time_h), 0) FROM buy_groups"
                      ).fetchone()[0]
    if abs(want - got) > CONSERVATION_TOL_H:
        raise SystemExit(f"listening time not conserved: plays {want:.6f} h, "
                         f"buy list {got:.6f} h; refusing to write")


# --------------------------------------------------------------------------
# Outputs
# --------------------------------------------------------------------------

def _md_cell(s: str) -> str:
    return s.replace("|", "\\|")


def write_outputs(con: duckdb.DuckDBPyConnection, exclude_artists: list[str],
                  n_owned: int) -> None:
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    csv = str(config.BUY_LIST_CSV).replace("'", "''")
    con.execute(f"""
        COPY (
          SELECT rank, kind, artist, album,
                 round(weighted_h, 2) AS weighted_h,
                 round(last_12mo_h, 2) AS last_12mo_h,
                 round(all_time_h, 2) AS all_time_h,
                 distinct_tracks, editions
          FROM buy_groups
          ORDER BY CASE kind WHEN 'album' THEN 0 WHEN 'single' THEN 1
                             ELSE 2 END,
                   weighted_h DESC, all_time_h DESC, artist_key, album_key
        ) TO '{csv}' (HEADER)""")

    first, last, horizon = con.execute(
        f"SELECT min(ts)::DATE, max(ts)::DATE, {config.ANALYSIS_HORIZON_SQL} "
        "FROM plays").fetchone()
    start = con.execute("SELECT strftime(? - INTERVAL (" + str(config.BUY_RECENT_MONTHS - 1) + ") MONTH, '%Y-%m')",
                        [horizon]).fetchone()[0]
    top = con.execute("""
        SELECT rank, artist, album, weighted_h, last_12mo_h, all_time_h,
               distinct_tracks
        FROM buy_groups WHERE kind = 'album' ORDER BY rank LIMIT ?""",
                      [config.BUY_LIST_TOP]).fetchall()
    excl = [f"{n_owned} owned albums (Obsidian notes)"]
    if exclude_artists:
        excl.append("artists: " + ", ".join(exclude_artists))
    lines = [
        "# Buy List", "",
        f"Spotify Extended Streaming History, {first} → {last}. Ranked by "
        f"listening time, recency-weighted with a "
        f"{config.BUY_HALF_LIFE_MONTHS}-month half-life; the 12-mo column is "
        f"{start} → {horizon:%Y-%m} (the last month is partial, to {last}).",
        f"Excluded: {'; '.join(excl)}.",
        "Singles are albums of which only one distinct song was ever played "
        "(the export has no album type); they are left out of this list and "
        "kept in buy_list.csv.", "",
        "| Rank | Artist | Album | Weighted h | 12-mo h | All-time h "
        "| Tracks played |",
        "|---:|---|---|---:|---:|---:|---:|",
    ]
    for r, artist, album, w, l12, at, n in top:
        lines.append(f"| {r} | {_md_cell(artist)} | {_md_cell(album)} | "
                     f"{w:.1f} | {l12:.1f} | {at:.1f} | {n} |")
    config.BUY_LIST_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def coverage(con: duckdb.DuckDBPyConnection) -> dict[str, float]:
    """Hours per kind. The three sum to the total, which assert_conserved
    already pinned to `plays`."""
    got = dict(con.execute("SELECT kind, sum(all_time_h) FROM buy_groups "
                           "GROUP BY kind").fetchall())
    return {k: got.get(k, 0.0) for k in KINDS}


def report(con: duckdb.DuckDBPyConnection, owned: list[tuple[str, str]],
           exclude_artists: list[str]) -> None:
    n_plays, hours, horizon = con.execute(
        f"SELECT count(*), sum(played_seconds) / 3600.0, "
        f"{config.ANALYSIS_HORIZON_SQL} FROM plays").fetchone()
    print(f"plays read: {n_plays:,} ({hours:,.1f} h); anchor month {horizon:%Y-%m}")

    # Owned notes / excluded artists that matched no listened group.
    keys = set(con.execute("SELECT artist_key, album_key FROM buy_groups"
                           ).fetchall())
    unmatched = [(a, t) for a, t in owned
                 if (normalise(a), edition_key(t)) not in keys]
    print(f"owned notes: {len(owned)} read, {len(owned) - len(unmatched)} "
          f"matched, {len(unmatched)} unmatched")
    for a, t in unmatched:
        print(f"  unmatched owned note: {a} - {t}")
    artist_keys = {k for k, in con.execute(
        "SELECT DISTINCT artist_key FROM buy_groups").fetchall()}
    for name in exclude_artists:
        n = con.execute("SELECT count(*) FROM buy_groups WHERE artist_key = ?",
                        [normalise(name)]).fetchone()[0]
        print(f"excluded artist {name!r}: {n} albums"
              + ("" if normalise(name) in artist_keys
                 else "  <- matched nothing, check the spelling"))

    counts = dict(con.execute("SELECT kind, count(*) FROM buy_groups "
                              "GROUP BY kind").fetchall())
    print("groups: " + ", ".join(f"{counts.get(k, 0):,} {k}" for k in KINDS))
    named, other = con.execute("""
        SELECT count(*) FILTER (WHERE named_after_song),
               count(*) FILTER (WHERE NOT named_after_song)
        FROM buy_groups WHERE kind = 'single'""").fetchone()
    nh, oh = con.execute("""
        SELECT coalesce(sum(all_time_h) FILTER (WHERE named_after_song), 0),
               coalesce(sum(all_time_h) FILTER (WHERE NOT named_after_song), 0)
        FROM buy_groups WHERE kind = 'single'""").fetchone()
    print("singles = one distinct song played: "
          f"{named:,} named after their only song ({nh:,.1f} h), "
          f"{other:,} one song from a differently-named album ({oh:,.1f} h)")

    cov = coverage(con)
    total = sum(cov.values())
    print("coverage of listening time:")
    for k in KINDS:
        print(f"  {k:<9} {cov[k]:>9,.1f} h  "
              f"{100 * cov[k] / total if total else 0.0:5.1f}%")

    print("album names split across artists (top 10; report only):")
    rows = con.execute("""
        WITH s AS (
            SELECT album_key, sum(all_time_h) AS h,
                   count(DISTINCT artist_key) AS n_artists,
                   count(*) FILTER (WHERE NOT named_after_song) AS n_free,
                   string_agg(artist || ' ' || round(all_time_h, 1) || ' h '
                              || kind, '; ' ORDER BY all_time_h DESC, artist_key)
                       AS members,
                   first(album ORDER BY all_time_h DESC, artist_key) AS album
            FROM buy_groups GROUP BY album_key
        )
        SELECT album, round(h, 1), members FROM s
        WHERE n_artists >= 2 AND n_free >= 2
        ORDER BY h DESC, album_key LIMIT 10""").fetchall()
    for album, h, members in rows:
        print(f"  {album} ({h} h): {members}")

    print("top 20:")
    for r, artist, album, w, l12, at, n in con.execute("""
            SELECT rank, artist, album, weighted_h, last_12mo_h, all_time_h,
                   distinct_tracks
            FROM buy_groups WHERE kind = 'album' ORDER BY rank LIMIT 20"""
                                                       ).fetchall():
        print(f"  {r:>2}. {artist} - {album}: weighted {w:.1f} h, "
              f"12-mo {l12:.1f} h, all-time {at:.1f} h, {n} tracks")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--exclude-artist", action="append", default=[],
                    metavar="NAME",
                    help="leave this album artist out of the ranking "
                         "(repeatable)")
    args = ap.parse_args()

    owned = read_owned(config.OWNED_ALBUMS_DIR)
    con = duckdb.connect()
    plays = str(config.PLAYS_PARQUET).replace("'", "''")
    con.execute(f"CREATE VIEW plays AS SELECT * FROM read_parquet('{plays}')")
    build(con, owned, args.exclude_artist)
    write_outputs(con, args.exclude_artist, len(owned))
    report(con, owned, args.exclude_artist)
    print(f"wrote {config.BUY_LIST_CSV} and {config.BUY_LIST_MD}")


if __name__ == "__main__":
    main()
