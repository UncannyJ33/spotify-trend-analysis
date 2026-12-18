# Stage 12 — ranked album buy list (`buylist.py`)

SJ is dropping Spotify Premium and buying CDs of what he actually listens to. This
stage ranks albums to buy, in order. Local only: reads `data/plays.parquet` (Stage 1)
and the Obsidian album notes. No network, no other stage.

Stage 1 was re-run 2026-12-18 on the new export (2019-07-31 → 2026-12-14): 97,051
plays, 4,158 h, 6,214 distinct (artist_name, album_name) pairs, 0 NULL album_name,
0 polled rows kept. 2019–2025 match the old export row-for-row. Horizon month
(`ANALYSIS_HORIZON_SQL`) = 2026-12, a partial month (to the 14th).

## Decisions

1. **Unit = album artist + album, folded.** Group key is
   `(norm_name(artist_name), edition_key(album_name))`. Hours = `sum(played_seconds)/3600`.
   - `norm_name` = `enrich.normalise`, registered via `playlists.register_norm_name`
     (already exists — reuse, do not re-spell).
   - Display artist / album = the spelling with the most `played_seconds` in the group
     (tie → lexicographically smallest, so it is deterministic).
   - `distinct_tracks` = `count(DISTINCT song_key(track_name))` — songs, not URIs, so
     a song's remaster/remix/feat. pressings count once (the same key the single rule
     uses).
   - CSV also carries `editions`: the distinct raw `album_name` values folded in,
     sorted, joined with `" | "`.

2. **Edition fold (`edition_key`).** Reuse `running.version_key` — it already drops
   remaster (with/without year), explicit, clean, mono/stereo, feat./with notes and
   folds case/punctuation. It does NOT know deluxe/expanded/anniversary, and
   `config.RUN_PRESSING_NOTE_RE` must not be widened (that changes Stage 10). So
   `buylist` adds ONE album-only regex, `config.BUY_EDITION_NOTE_RE`, applied first,
   then `version_key`:
   - **Truncate** the title at the FIRST bracket group `(`/`[` or ` - `/` – `/` — `
     segment whose text contains a keyword (word-bounded on the left, case-insensitive),
     dropping that segment and everything after it. Keywords: `deluxe`, `expanded`,
     `anniversary`, `edition`, `bonus`, `special`, `collector`, `platinum`, `complete`,
     `remaster`, `reissue`. Shape (Python `re`, no SQL twin needed):
     `(?i)\s*(?:[(\[]|\s[-–—]\s)[^()\[\]]*?\b(?:<keywords>).*$`
   - Truncate rather than strip-the-trailing-group: Spotify writes
     `Eternal Atake (Deluxe) - LUV vs. The World 2` (14.2 h) beside `Eternal Atake`
     (5.9 h); a trailing-only rule leaves the biggest edition split in the library unfolded.
   - NOT `version` (dropped from the first draft): it would strip `(Sped Up Version)`,
     `(Live Version)`, `(Acoustic Version)`, `(Instrumental Version)` and contradict the
     rule below. `Deluxe Version` / `Bonus Track Version` still fold via their other word.
     Cost, accepted: `Red (Taylor's Version)` stays apart from `Red` (a re-recording is
     a different record anyway).
   - `bonus`, not `bonus track`: catches `Dreamland - + Bonus Levels`.
   - Must NOT strip `(Live)`, `(Live at …)`, `Vol. 2`, `Pt. 2`, `(Sped Up)`,
     `(Slowed)`, `(Remixes)`, `(Instrumental)`: those are different records.
   - Empty-key fallback: `version_key(stripped) or version_key(album) or album.lower()`.
     `version_key`'s own fallback still folds, so `?` (XXXTENTACION, 5.2 h), `+`, `!`
     fold to `""` and one artist's `+`/`=`/`-` would merge; the last term prevents it.
   - Implement as a Python function `edition_key(album)` registered as a DuckDB UDF
     with `playlists._register_udf` (the UDF IS the definition).
   - Importing `running` is offline-safe (no module-level I/O or network, no `.env`
     needed) but drags in `consolidate`/`playlists`/`recommend`/`report` → pandas,
     requests, plotly: ~0.3 s. Accepted — the existing tests import it the same way.
   - `playlists._title_key` was considered and rejected: it drops every suffix, so a
     live album would fold into the studio album and inflate it.
   - Checked on the real data (with `version_key`): 42 multi-edition groups fold, all
     correctly except `Random Access Memories (Drumless Edition)` (a different record;
     Daft Punk is excluded anyway, so accepted). Dropping `version` also un-folds
     `Random Album Title (Unmixed Extended Versions)`, which the draft wrongly merged.
     Known residual under-folds, accepted (≤0.4 h): colon-form notes
     (`Strange Pleasures: 10th Anniversary Edition`, `Teenage Dream: The Complete
     Confection`), `Northsbest - Extended` (base edition 0.0 h). Do not add `:` as a
     separator: `TRON: Legacy - The Complete Edition` would truncate to `TRON`.

3. **Recency weighting.** Anchor = `config.ANALYSIS_HORIZON_SQL` (the export's last
   month; the repo's invariant — never `max(month) FROM plays`). It reads a view named
   `plays` with `month` and `ms_played_estimated`, so `build` and the test's synthetic
   table must provide both.
   `age_months = greatest(0, datediff('month', month, horizon))` (clamped so a polled
   play past the horizon weighs 1, not >1).
   `weight = pow(0.5, age_months / 12.0)` with the 12 from `config.BUY_HALF_LIFE_MONTHS`
   (write the division as float).
   Columns: `weighted_h = sum(played_seconds*weight)/3600`,
   `last_12mo_h` = plays with `age_months < 12` (horizon month + 11 before; 0, not NULL,
   when none), `all_time_h`. Rank on `weighted_h DESC`, tie-break
   `all_time_h DESC, artist_key, album_key` (total order; repo invariant). Include all
   plays.parquet rows (polled rows too — currently 0).

4. **Single detection.** Export has no album type. A group is a `single` when it has
   exactly 1 distinct song played (`song_key(track_name)` via
   `playlists.register_song_key` — reuse). `song_key` drops every ` - `/`(`/`[` suffix,
   so `Heat Waves` + `Heat Waves - Diplo Remix` is one song and the group is a single.
   - The draft's second rule ("album named after one of its tracks AND ≤3 songs played")
     is **dropped**. On the real data it caught 48 groups / 41.6 h, mostly real albums
     with a title track — Paranoid, Kamikaze, Positions, 24K Magic, Clarity, GINGER,
     The Search, Blue Slide Park — while `Tha Carter III` with 2 songs played stayed an
     album. It is arbitrary in exactly the cases it decides.
   - Known cost, accepted: an album from which only one song was ever played is treated
     as a single (HNDRXX 10 h, Beautiful Thugger Girls 7 h). For a CD buy list that is
     the right call; it is visible in the CSV.
   - report() splits the single bucket in two so "how detected" is honest:
     *named after its only song* (`song_key(album_name) = song_key(track_name)`;
     real data ≈ 3,337 groups / 1,345 h) vs *one song from a differently-named album*
     (≈ 2,044 groups / 599 h). Both are `kind = 'single'`; the split is report-only.

5. **Owned exclusion.**
   - Notes: every `*.md` under `config.OWNED_ALBUMS_DIR` (recursive), default
     `Path.home() / "ObsidianVault/Life/Hobbies/Music/Albums"`, env-overridable via
     `_path_from_env("SPOTIFY_OWNED_ALBUMS_DIR", ...)` (every config path env var is
     `SPOTIFY_`-prefixed; config is the only place for paths; do not hardcode `/Users/sj`).
     Parse frontmatter (between the first two `---` lines) with a small parser:
     `key: value`, strip surrounding quotes, strip `[[...]]` wiki-link brackets and any
     `|alias`. No new dependency (pyyaml is not in requirements). Only notes with
     `type: album` count; others (`Albums.md` is `type: moc`) are ignored. A note with
     `type: album` but blank artist or title → printed as a warning and skipped
     (the template `System/Templates/Album Note.md` writes `title: "{{title}}"` and a
     blank `artist:`; `{{...}}` placeholders count as blank).
   - Match on `(normalise(artist), edition_key(title))` against the group key, as a
     semi-join (`EXISTS`/`IN`), never a join: two notes for one album must not
     double its hours (the conservation assert would catch it, but don't create it).
   - `--exclude-artist NAME`, repeatable, matched on `normalise`. Never hardcoded.
   - Missing `OWNED_ALBUMS_DIR` → `SystemExit` with a clear message (no silent
     fallback). An empty dir / zero album notes is fine.
   - Report every owned note and every `--exclude-artist` that matched no listened
     group (catches typos).
   - Precedence: excluded (owned or excluded artist) beats single beats album.

6. **Outputs** (`config.BUY_LIST_CSV = OUTPUT_DIR / "buy_list.csv"`,
   `config.BUY_LIST_MD = OUTPUT_DIR / "buy_list.md"`, `config.BUY_LIST_TOP = 50`;
   `output/` is gitignored). No `--top` flag — nobody asked for it.
   - CSV: every group, columns `rank` (albums only, NULL otherwise), `kind`
     (`album`/`single`/`excluded`), `artist`, `album`, `weighted_h`, `last_12mo_h`,
     `all_time_h`, `distinct_tracks`, `editions`. Hours rounded to 2 dp. Order: albums
     by rank, then singles, then excluded, each by weighted_h DESC + key tie-break.
     Write via DuckDB `COPY ... (HEADER)`.
   - MD: `# Buy List`, a 3-line preamble (export date range from `min/max(ts)`;
     half-life and the 12-month window as months, e.g. `2026-01 → 2026-12 (to the
     14th)`; what was excluded and how singles were detected), then the top
     `BUY_LIST_TOP` albums as a table: Rank | Artist | Album | Weighted h | 12-mo h |
     All-time h | Tracks played. Hours 1 dp. Escape `|` in names as `\|`.
   - Byte-identical re-runs: `SET threads = 1` (float sums), total ORDER BY.

7. **report()** prints: anchor month, plays/hours read, owned notes read / matched /
   unmatched, excluded artists (and any that matched nothing), group counts per kind,
   the single split from decision 4, and **coverage**: hours and % of total listening on
   ranked albums vs singles vs excluded. Assert (raise, refuse to write) that the three
   buckets sum to `sum(played_seconds)` measured **directly from `plays`** (not from the
   grouped table, which would be tautological) within 1e-6 h — the repo's
   time-conservation habit. Then the top 20.
   - One more section, **album names split across artists**: the export's artist field is
     the track's lead artist on collaborations and soundtracks, so one album lands in
     several groups. Print the top 10 album keys that appear under ≥2 artist keys with
     ≥2 of those groups NOT named after one of their own songs, with each member's hours
     and kind. Report-only; the unit stays artist + album as SJ specified. Real data:
     79 keys / 199 h, led by `Without Warning` (21 Savage 11.7 h album + Offset 8.7 h
     "single"), `VULTURES 1` (¥$ 9.7 h + Kanye West 2.7 h), and soundtracks split one
     singer per group (Black Panther, Spider-Verse, Bollywood OSTs). Some hits are
     coincidental names (`Justice`); a human reads the list.

## Files

Order: `config.py` → `buylist.py` → `tests/test_buylist.py` → `CLAUDE.md`.

- `config.py`: `OWNED_ALBUMS_DIR`, `BUY_LIST_CSV`, `BUY_LIST_MD`, `BUY_LIST_TOP`,
  `BUY_HALF_LIFE_MONTHS`, `BUY_EDITION_NOTE_RE`.
- `buylist.py`: `main()` (argparse: `--exclude-artist` repeatable),
  `read_owned(dir) -> list[(artist, title)]`, `edition_key`, `build(con, owned,
  exclude_artists)` over a `plays` view (so the test can feed synthetic rows),
  `write_outputs`, `report`.
- `tests/test_buylist.py`: standalone, offline, `sys.path.insert(0, ".")`, synthetic
  `plays` table in in-memory DuckDB (columns `artist_name`, `album_name`, `track_name`,
  `played_seconds`, `month`, `ms_played_estimated`) + temp dir of notes. Cases:
  - edition fold: `Rodeo`, `Rodeo (Expanded Edition)`, `Rodeo - Remastered 2020`,
    `Rodeo [Deluxe Version]`, `Rodeo (Deluxe) - Chapter 2` → one group with all their
    hours; `Rodeo (Live)` and `Rodeo (Sped Up Version)` stay separate; `?` and `!` by
    one artist stay two groups.
  - single: one-song group → single; a group whose two tracks are one song
    (`Song`, `Song - X Remix`) → single; a 2-song album named after neither → album;
    a 5-song album with a title track → album.
  - owned: note `type: album`, `artist: "[[Kanye West]]"`, `title: "Graduation"` excludes
    plays of `Graduation (Deluxe)`; a `type: moc` note is ignored; a `{{title}}`
    album note is skipped; two notes for one album exclude it once (hours unchanged);
    `--exclude-artist "daft punk"` (case-folded) excludes Daft Punk.
  - recency: two albums with equal all-time hours, one in the horizon month, one 24
    months earlier → recent ranks first; weighted_h of a play exactly 12 months back
    = 0.5 × its hours; `last_12mo_h` boundary (age 11 in, age 12 out); an
    `ms_played_estimated` row one month past the horizon weighs 1 and does not move
    the horizon.
  - coverage: album + single + excluded hours == `sum(played_seconds)` of the input.
  - missing owned dir → SystemExit.
- `CLAUDE.md`: add the Stage 12 command line, its dependency (Stage 1 only), and one
  invariant paragraph (edition fold reuses `version_key` + album-only truncating regex,
  no bare `version`; single = one distinct song; anchor on `ANALYSIS_HORIZON_SQL`;
  collaborations/soundtracks split by lead artist and are reported, not merged).

## After green

Run `.venv/bin/python buylist.py --exclude-artist "Daft Punk"`, read the report. Sanity
target from the review's dry query (Daft Punk excluded, rules above): coverage ≈ albums
52.0% / singles 46.7% / excluded 1.3%; top 3 ≈ mgk *Tickets To My Downfall*, REAPER
*DISRUPTOR LP*, John Summit *Comfort In Chaos*. A large departure means a rule drifted.
Then copy `output/buy_list.md` to `~/ObsidianVault/Life/Hobbies/Music/Buy List.md` and
set the Phase 1 Results line `- Buy list (link):` → `- Buy list (link): [[Buy List]]` in
`Owned Music Library.md` (currently line 74, unique), touching nothing else.
