#!/usr/bin/env python3
"""
TV catalog builder: movies, TV shows and every episode, keyed by IMDb id (tconst).

Sources
  IMDb non-commercial datasets (datasets.imdbws.com): ids, titles, years, genres,
  runtime, rating, votes, season and episode numbers, directors, writers, cast.
  TMDB API (free key): posters, backdrops, episode stills, plot overviews, full
  release and air dates, networks. IMDb's datasets contain no images or plots.

Commands
  python tv_catalog.py recent [--movie-days 60] [--show-days 30]   needs TMDB_TOKEN
  python tv_catalog.py imdb   [--movie-min-votes 1000] [--show-min-votes 2000] [--credits]
  python tv_catalog.py tmdb   [--workers 8] [--max-minutes 240]   needs TMDB_TOKEN or TMDB_API_KEY
  python tv_catalog.py export [--out site] [--page-size 500]

State lives in data/catalog.sqlite. Every command is safe to re-run daily:
  imdb    refreshes IMDb fields, adds new titles and episodes, keeps TMDB fields
  tmdb    fetches titles not done yet, retries errors, re-checks shows still airing
  export  writes static JSON for the TV app (see README.md)
"""
import argparse
import json
import math
import os
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path

import pandas as pd
import requests

DATA = Path("data")
DB_PATH = DATA / "catalog.sqlite"
IMDB_BASE = "https://datasets.imdbws.com/"
TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMG = "https://image.tmdb.org/t/p/"
IMDB_TITLE_URL = "https://www.imdb.com/title/{id}/"

SCHEMA = """
CREATE TABLE IF NOT EXISTS titles (
  tconst TEXT PRIMARY KEY,
  kind TEXT, title_type TEXT,
  title TEXT, original_title TEXT,
  start_year INTEGER, end_year INTEGER,
  runtime_minutes INTEGER, genres TEXT, is_adult INTEGER,
  rating REAL, votes INTEGER,
  directors TEXT, writers TEXT, cast_names TEXT,
  tmdb_id INTEGER, tmdb_status TEXT, tmdb_fetched_at TEXT,
  overview TEXT, release_date TEXT, original_language TEXT,
  poster_path TEXT, backdrop_path TEXT,
  number_of_seasons INTEGER, networks TEXT, show_status TEXT,
  in_scope INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS episodes (
  tconst TEXT PRIMARY KEY,
  parent_tconst TEXT, season INTEGER, episode INTEGER,
  title TEXT, start_year INTEGER, runtime_minutes INTEGER, genres TEXT,
  rating REAL, votes INTEGER,
  overview TEXT, air_date TEXT, still_path TEXT
);
CREATE INDEX IF NOT EXISTS ep_parent ON episodes(parent_tconst, season, episode);
CREATE INDEX IF NOT EXISTS titles_kind ON titles(kind, votes);
"""


# ------------------------------------------------------------------ helpers
def db():
    DATA.mkdir(exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    return con


def download(name):
    DATA.mkdir(exist_ok=True)
    dest = DATA / name
    if dest.exists() and time.time() - dest.stat().st_mtime < 20 * 3600:
        return dest
    print(f"downloading {name}", flush=True)
    tmp = dest.with_suffix(".part")
    with requests.get(IMDB_BASE + name, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            shutil.copyfileobj(r.raw, f, 1 << 20)
    tmp.replace(dest)
    return dest


def read_tsv(name, chunksize=None, **kw):
    return pd.read_csv(download(name), sep="\t", na_values="\\N", keep_default_na=False,
                       quoting=3, dtype=str, compression="gzip", chunksize=chunksize, **kw)


def read_filtered(name, keep, **kw):
    """Stream a big IMDb file in chunks and keep only the rows we need."""
    return pd.concat([keep(c) for c in read_tsv(name, chunksize=1_000_000, **kw)],
                     ignore_index=True)


def to_int(s):
    return pd.to_numeric(s, errors="coerce").astype("Int64")


def clean(v):
    if v is None or v is pd.NA:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    return v.item() if hasattr(v, "item") else v


def upsert(con, table, df, cols, overrides=None):
    overrides = overrides or {}
    sets = ",".join(f"{c}={overrides.get(c, 'excluded.' + c)}" for c in cols if c != "tconst")
    sql = (f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
           f"ON CONFLICT(tconst) DO UPDATE SET {sets}")
    rows = (tuple(clean(v) for v in row) for row in df[cols].itertuples(index=False, name=None))
    con.executemany(sql, rows)


# ---------------------------------------------------------------- imdb step
def remove_dropped_episodes(con, show_ids, episode_ids):
    """Delete episodes IMDb no longer lists for shows that are still in scope."""
    stale = [(ep,) for ep, parent in con.execute("SELECT tconst, parent_tconst FROM episodes")
             if parent in show_ids and ep not in episode_ids]
    con.executemany("DELETE FROM episodes WHERE tconst=?", stale)


def add_credits(titles, cast_size):
    keep = set(titles.tconst)
    print("reading credits", flush=True)
    crew = read_filtered("title.crew.tsv.gz", lambda c: c[c.tconst.isin(keep)])
    cast = read_filtered(
        "title.principals.tsv.gz",
        lambda c: c[c.tconst.isin(keep) & c.category.isin(["actor", "actress", "self"])],
        usecols=["tconst", "ordering", "nconst", "category"])
    cast["ordering"] = pd.to_numeric(cast.ordering, errors="coerce")
    cast = cast.sort_values(["tconst", "ordering"]).groupby("tconst").head(cast_size)

    needed = set(cast.nconst)
    for col in ("directors", "writers"):
        needed |= {n for s in crew[col].dropna() for n in s.split(",")[:3]}
    names = {}
    for c in read_tsv("name.basics.tsv.gz", chunksize=1_000_000, usecols=["nconst", "primaryName"]):
        c = c[c.nconst.isin(needed)]
        names.update(zip(c.nconst, c.primaryName))

    def join(ids):
        return ", ".join(names[n] for n in ids if n in names) or None

    for col in ("directors", "writers"):
        crew[col] = crew[col].map(lambda s: join(s.split(",")[:3]) if isinstance(s, str) else None)
    cast_names = cast.groupby("tconst").nconst.agg(lambda s: join(list(s))).rename("cast_names")
    return (titles.merge(crew[["tconst", "directors", "writers"]], on="tconst", how="left")
                  .merge(cast_names, left_on="tconst", right_index=True, how="left"))


def cmd_imdb(a):
    movie_types = set(a.movie_types.split(","))
    show_types = set(a.show_types.split(","))

    ratings = read_tsv("title.ratings.tsv.gz")
    ratings["averageRating"] = pd.to_numeric(ratings.averageRating, errors="coerce")
    ratings["numVotes"] = pd.to_numeric(ratings.numVotes, errors="coerce").fillna(0).astype(int)

    print("reading titles", flush=True)
    titles = read_filtered(
        "title.basics.tsv.gz", lambda c: c[c.titleType.isin(movie_types | show_types)],
        usecols=["tconst", "titleType", "primaryTitle", "originalTitle", "isAdult",
                 "startYear", "endYear", "runtimeMinutes", "genres"])
    if not a.include_adult:
        titles = titles[titles.isAdult != "1"]
    titles = titles.merge(ratings, on="tconst", how="left")
    titles["numVotes"] = titles.numVotes.fillna(0).astype(int)
    is_movie = titles.titleType.isin(movie_types)
    titles = titles[(is_movie & (titles.numVotes >= a.movie_min_votes)) |
                    (~is_movie & (titles.numVotes >= a.show_min_votes))].copy()
    titles["kind"] = titles.titleType.map(lambda t: "movie" if t in movie_types else "show")
    if a.only_ids:
        titles = titles[titles.tconst.isin(set(Path(a.only_ids).read_text().split()))].copy()
    show_ids = set(titles.loc[titles.kind == "show", "tconst"])

    print("reading episodes", flush=True)
    eps = read_filtered("title.episode.tsv.gz", lambda c: c[c.parentTconst.isin(show_ids)])
    ep_ids = set(eps.tconst)
    ep_basics = read_filtered(
        "title.basics.tsv.gz", lambda c: c[c.tconst.isin(ep_ids)],
        usecols=["tconst", "primaryTitle", "startYear", "runtimeMinutes", "genres"])
    eps = eps.merge(ep_basics, on="tconst", how="left").merge(ratings, on="tconst", how="left")

    title_cols = ["tconst", "kind", "title_type", "title", "original_title", "start_year",
                  "end_year", "runtime_minutes", "genres", "is_adult", "rating", "votes"]
    if a.credits:
        titles = add_credits(titles, a.cast_size)
        title_cols += ["directors", "writers", "cast_names"]

    titles = titles.rename(columns={
        "titleType": "title_type", "primaryTitle": "title", "originalTitle": "original_title",
        "startYear": "start_year", "endYear": "end_year", "runtimeMinutes": "runtime_minutes",
        "isAdult": "is_adult", "averageRating": "rating", "numVotes": "votes"})
    for c in ("start_year", "end_year", "runtime_minutes", "is_adult"):
        titles[c] = to_int(titles[c])

    eps = eps.rename(columns={
        "parentTconst": "parent_tconst", "seasonNumber": "season", "episodeNumber": "episode",
        "primaryTitle": "title", "startYear": "start_year", "runtimeMinutes": "runtime_minutes",
        "averageRating": "rating", "numVotes": "votes"})
    for c in ("season", "episode", "start_year", "runtime_minutes", "votes"):
        eps[c] = to_int(eps[c])

    # An empty result means a broken download or format change, never a real catalog.
    if titles.empty or eps.empty:
        raise SystemExit("imdb: the datasets produced no titles or episodes; database left unchanged")

    con = db()
    # Titles that fell out of scope are hidden, not deleted, so their TMDB fields survive a comeback.
    con.execute("UPDATE titles SET in_scope=0")
    titles["in_scope"] = 1
    title_cols.append("in_scope")
    upsert(con, "titles", titles, title_cols)
    # keep a real TMDB episode name instead of IMDb's "Episode #1.3" placeholder
    upsert(con, "episodes", eps,
           ["tconst", "parent_tconst", "season", "episode", "title", "start_year",
            "runtime_minutes", "genres", "rating", "votes"],
           overrides={"title": "CASE WHEN excluded.title LIKE 'Episode #%' AND episodes.title "
                               "IS NOT NULL THEN episodes.title ELSE excluded.title END"})
    remove_dropped_episodes(con, show_ids, set(eps.tconst))
    con.commit()
    n_m, n_s = (titles.kind == "movie").sum(), (titles.kind == "show").sum()
    print(f"imdb: {n_m:,} movies, {n_s:,} shows, {len(eps):,} episodes", flush=True)
    con.close()


# ---------------------------------------------------------------- tmdb step
_local = threading.local()


def http():
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers["accept"] = "application/json"
        if os.environ.get("TMDB_TOKEN"):
            s.headers["Authorization"] = f"Bearer {os.environ['TMDB_TOKEN']}"
        else:
            s.params = {"api_key": os.environ["TMDB_API_KEY"]}
        _local.s = s
    return s


class TmdbAuthError(Exception):
    """The token is wrong: every request would fail, so stop instead of marking titles."""


def tmdb_get(path, **params):
    for attempt in range(6):
        try:
            r = http().get(TMDB_BASE + path, params=params, timeout=30)
        except requests.RequestException:
            time.sleep(2 ** attempt)
            continue
        if r.status_code in (401, 403):
            raise TmdbAuthError(f"TMDB rejected the token (HTTP {r.status_code})")
        if r.status_code == 404:
            return None
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(float(r.headers.get("Retry-After", 2 ** attempt)))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"TMDB kept failing on {path}")


def fetch_movie(tconst, lang):
    f = tmdb_get(f"/find/{tconst}", external_source="imdb_id", language=lang) or {}
    hits = f.get("movie_results") or f.get("tv_results") or []
    if not hits:
        return {"tmdb_status": "notfound"}, []
    h = hits[0]
    return {"tmdb_status": "ok", "tmdb_id": h["id"],
            "overview": h.get("overview") or None,
            "release_date": h.get("release_date") or h.get("first_air_date") or None,
            "original_language": h.get("original_language"),
            "poster_path": h.get("poster_path"),
            "backdrop_path": h.get("backdrop_path")}, []


def fetch_show(tconst, lang):
    f = tmdb_get(f"/find/{tconst}", external_source="imdb_id", language=lang) or {}
    hits = f.get("tv_results") or []
    if not hits:
        return {"tmdb_status": "notfound"}, []
    tid = hits[0]["id"]
    d = tmdb_get(f"/tv/{tid}", language=lang) or {}
    row = {"tmdb_status": "ok", "tmdb_id": tid,
           "overview": d.get("overview") or None,
           "release_date": d.get("first_air_date") or None,
           "original_language": d.get("original_language"),
           "poster_path": d.get("poster_path"),
           "backdrop_path": d.get("backdrop_path"),
           "number_of_seasons": d.get("number_of_seasons"),
           "networks": ", ".join(n["name"] for n in d.get("networks", [])) or None,
           "show_status": d.get("status")}
    seasons = [s["season_number"] for s in d.get("seasons", []) if s.get("season_number") is not None]
    eps = []
    for i in range(0, len(seasons), 20):  # TMDB lets you append up to 20 seasons per call
        batch = seasons[i:i + 20]
        sd = tmdb_get(f"/tv/{tid}", language=lang,
                      append_to_response=",".join(f"season/{n}" for n in batch)) or {}
        for n in batch:
            for e in (sd.get(f"season/{n}") or {}).get("episodes", []):
                eps.append((e.get("name") or None, e.get("overview") or None,
                            e.get("air_date") or None, e.get("still_path"),
                            tconst, n, e.get("episode_number")))
    return row, eps


def fetch(tconst, kind, lang):
    try:
        row, eps = (fetch_show if kind == "show" else fetch_movie)(tconst, lang)
    except TmdbAuthError:
        raise
    except Exception as e:
        print(f"  {tconst}: {e}", flush=True)
        row, eps = {"tmdb_status": "error"}, []
    row["tmdb_fetched_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return tconst, row, eps


EP_UPDATE = """
UPDATE episodes SET
  title = CASE WHEN ? IS NOT NULL AND (title IS NULL OR title LIKE 'Episode #%') THEN ? ELSE title END,
  overview = COALESCE(?, overview),
  air_date = COALESCE(?, air_date),
  still_path = COALESCE(?, still_path)
WHERE parent_tconst = ? AND season = ? AND episode = ?
"""


def cmd_tmdb(a):
    if not (os.environ.get("TMDB_TOKEN") or os.environ.get("TMDB_API_KEY")):
        raise SystemExit("Set TMDB_TOKEN (v4 read access token) or TMDB_API_KEY.")
    try:
        tmdb_get("/configuration")  # fail fast on a bad token
    except TmdbAuthError as e:
        raise SystemExit(str(e))
    con = db()
    todo = con.execute("""
        SELECT tconst, kind FROM titles
        WHERE in_scope = 1 AND (tmdb_status IS NULL OR tmdb_status = 'error'
           OR (tmdb_status = 'notfound' AND tmdb_fetched_at < date('now', '-30 days'))
           OR (kind = 'show' AND show_status IN ('Returning Series', 'In Production')
               AND tmdb_fetched_at < date('now', ?)))
        ORDER BY tmdb_status IS NOT NULL, votes DESC
        LIMIT ?""", (f"-{a.refresh_days} days", a.limit)).fetchall()
    print(f"tmdb: {len(todo):,} titles to fetch", flush=True)

    deadline = time.time() + a.max_minutes * 60 if a.max_minutes else None
    ex = ThreadPoolExecutor(a.workers)
    futures = [ex.submit(fetch, t, k, a.language) for t, k in todo]
    done = 0
    try:
        for fut in as_completed(futures):
            tconst, row, eps = fut.result()
            cols = list(row)
            con.execute(f"UPDATE titles SET {', '.join(c + '=?' for c in cols)} WHERE tconst=?",
                        [row[c] for c in cols] + [tconst])
            if eps:
                con.executemany(EP_UPDATE, [(e[0], e[0], *e[1:]) for e in eps])
            done += 1
            if done % 200 == 0:
                con.commit()
                print(f"  {done:,}/{len(todo):,}", flush=True)
            if deadline and time.time() > deadline:
                print("time budget reached; the rest continues on the next run", flush=True)
                break
    finally:
        ex.shutdown(wait=True, cancel_futures=True)
        con.commit()
    print(f"tmdb: saved {done:,}", flush=True)
    con.close()


# -------------------------------------------------------------- recent step
def discover(kind, **filters):
    """TMDB ids of every title matching the filters (TMDB serves at most 500 pages)."""
    ids, page, pages = [], 1, 1
    while page <= min(pages, 500):
        found = tmdb_get(f"/discover/{kind}", page=page, **filters) or {}
        ids += [hit["id"] for hit in found.get("results", [])]
        pages = found.get("total_pages", 0)
        page += 1
    return ids


def cmd_recent(a):
    """List the IMDb ids of recent movies and recently aired shows, for a small test catalog."""
    if not (os.environ.get("TMDB_TOKEN") or os.environ.get("TMDB_API_KEY")):
        raise SystemExit("Set TMDB_TOKEN (v4 read access token) or TMDB_API_KEY.")
    today = date.fromisoformat(a.today) if a.today else date.today()

    def since(days):
        return (today - timedelta(days=days)).isoformat()

    try:
        movies = discover("movie", **{"primary_release_date.gte": since(a.movie_days),
                                      "primary_release_date.lte": today.isoformat()})
        shows = discover("tv", **{"air_date.gte": since(a.show_days), "air_date.lte": today.isoformat()})
        paths = [f"/movie/{i}/external_ids" for i in movies] + [f"/tv/{i}/external_ids" for i in shows]
        with ThreadPoolExecutor(a.workers) as ex:
            found = ex.map(lambda path: (tmdb_get(path) or {}).get("imdb_id"), paths)
            ids = sorted({i for i in found if i})
    except TmdbAuthError as e:
        raise SystemExit(str(e))
    if not ids:
        raise SystemExit("recent: TMDB returned no titles")
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(ids) + "\n")
    print(f"recent: {len(movies):,} movies and {len(shows):,} shows on TMDB, {len(ids):,} IMDb ids -> {out}")


# -------------------------------------------------------------- export step
def img(path, size):
    return f"{TMDB_IMG}{size}{path}" if path else None


def compact(d):
    return {k: v for k, v in d.items() if v not in (None, "", [])}


def title_card(r, episode_count=None):
    card = {
        "id": r["tconst"], "type": r["kind"], "title": r["title"],
        "original_title": r["original_title"] if r["original_title"] != r["title"] else None,
        "year": r["start_year"], "release_date": r["release_date"],
        "genres": r["genres"].split(",") if r["genres"] else [],
        "runtime": r["runtime_minutes"], "rating": r["rating"], "votes": r["votes"],
        "overview": r["overview"],
        "poster": img(r["poster_path"], "w342"),
        "poster_large": img(r["poster_path"], "w780"),
        "backdrop": img(r["backdrop_path"], "w1280"),
        "directors": r["directors"], "writers": r["writers"], "cast": r["cast_names"],
        "language": r["original_language"],
    }
    if r["kind"] == "show":
        card.update(end_year=r["end_year"], seasons=r["number_of_seasons"],
                    episode_count=episode_count, networks=r["networks"], status=r["show_status"])
    return compact(card)


def cmd_export(a):
    con = db()
    con.row_factory = sqlite3.Row
    out = Path(a.out)
    if out.exists():
        shutil.rmtree(out)

    def dump(path, obj):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    ep_counts = dict(con.execute("SELECT parent_tconst, COUNT(*) FROM episodes GROUP BY parent_tconst"))
    index = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "page_size": a.page_size,
        "imdb_title_url": IMDB_TITLE_URL,
        "attribution": "Data from IMDb non-commercial datasets and TMDB. "
                       "This product uses the TMDB API but is not endorsed or certified by TMDB.",
    }
    search = []
    for kind, folder in (("movie", "movies"), ("show", "shows")):
        cards = []
        for r in con.execute("SELECT * FROM titles WHERE kind=? AND in_scope=1 ORDER BY votes DESC, tconst", (kind,)):
            cards.append(title_card(r, ep_counts.get(r["tconst"], 0)))
            search.append([r["tconst"], kind, r["title"], r["start_year"]])
        pages = math.ceil(len(cards) / a.page_size)
        for p in range(pages):
            dump(out / folder / f"{p + 1}.json", cards[p * a.page_size:(p + 1) * a.page_size])
        index[folder] = {"count": len(cards), "pages": pages}
    dump(out / "search.json", search)

    rows = con.execute("""SELECT * FROM episodes
        WHERE parent_tconst IN (SELECT tconst FROM titles WHERE kind='show' AND in_scope=1)
        ORDER BY parent_tconst, season IS NULL, season, episode""")
    for parent, group in groupby(rows, key=lambda r: r["parent_tconst"]):
        seasons = {}
        for e in group:
            seasons.setdefault(e["season"], []).append(compact({
                "id": e["tconst"], "episode": e["episode"], "title": e["title"],
                "air_date": e["air_date"], "year": e["start_year"],
                "runtime": e["runtime_minutes"], "rating": e["rating"], "votes": e["votes"],
                "overview": e["overview"], "still": img(e["still_path"], "w300")}))
        dump(out / "episodes" / f"{parent}.json",
             {"show_id": parent,
              "seasons": [{"season": s, "episodes": eps} for s, eps in seasons.items()]})

    dump(out / "index.json", index)
    (out / ".nojekyll").write_text("")
    size_mb = sum(f.stat().st_size for f in out.rglob("*") if f.is_file()) / 1_000_000
    if size_mb > a.max_site_mb:
        raise SystemExit(f"export: site is {size_mb:,.0f} MB, over the {a.max_site_mb} MB limit; "
                         "raise the vote thresholds")
    print(f"export: site size {size_mb:,.0f} MB")
    print(f"export: {index['movies']['count']:,} movies, {index['shows']['count']:,} shows -> {out}/")
    con.close()


# --------------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("imdb", help="load ids and metadata from IMDb datasets")
    s.add_argument("--movie-types", default="movie", help="e.g. movie,tvMovie")
    s.add_argument("--show-types", default="tvSeries,tvMiniSeries")
    s.add_argument("--movie-min-votes", type=int, default=1000)
    s.add_argument("--show-min-votes", type=int, default=2000)
    s.add_argument("--include-adult", action="store_true")
    s.add_argument("--credits", action="store_true", help="add directors, writers and top cast")
    s.add_argument("--cast-size", type=int, default=5)
    s.add_argument("--only-ids", help="file of IMDb ids to limit the catalog to")
    s.set_defaults(func=cmd_imdb)

    s = sub.add_parser("recent", help="list ids of recent titles, for a test catalog")
    s.add_argument("--movie-days", type=int, default=60)
    s.add_argument("--show-days", type=int, default=30)
    s.add_argument("--workers", type=int, default=8)
    s.add_argument("--out", default="data/recent_ids.txt")
    s.add_argument("--today", help="YYYY-MM-DD (defaults to today)")
    s.set_defaults(func=cmd_recent)

    s = sub.add_parser("tmdb", help="add posters, plots, dates and episode details from TMDB")
    s.add_argument("--workers", type=int, default=8)
    s.add_argument("--limit", type=int, default=-1, help="max titles this run (-1 = all)")
    s.add_argument("--max-minutes", type=int, default=0, help="stop after N minutes (0 = no limit)")
    s.add_argument("--refresh-days", type=int, default=7, help="re-check airing shows this often")
    s.add_argument("--language", default="en-US")
    s.set_defaults(func=cmd_tmdb)

    s = sub.add_parser("export", help="write static JSON for the TV app")
    s.add_argument("--out", default="site")
    s.add_argument("--page-size", type=int, default=500)
    s.add_argument("--max-site-mb", type=int, default=950, help="fail above this (Pages limit is 1 GB)")
    s.set_defaults(func=cmd_export)

    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
