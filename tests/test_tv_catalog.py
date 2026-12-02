import gzip
import json
import os
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tv_catalog as tc  # noqa: E402

N = "\\N"
BASICS = ["tconst", "titleType", "primaryTitle", "originalTitle", "isAdult",
          "startYear", "endYear", "runtimeMinutes", "genres"]


def tsv(name, header, rows):
    with gzip.open(tc.DATA / name, "wt", encoding="utf-8") as f:
        f.write("\t".join(header) + "\n")
        f.writelines("\t".join(map(str, r)) + "\n" for r in rows)


def basics(tconst, kind, title, adult=0):
    return [tconst, kind, title, title, adult, 2020, N, 100, "Drama"]


def datasets(movie_votes=5000, episode_title="Episode #1.1", episodes=("tt10",)):
    titles = [basics("tt1", "movie", "NA"), basics("tt2", "movie", 'The "Quoted'),
              basics("tt3", "movie", "Adult", 1), basics("tt4", "tvSeries", "Show")]
    titles += [basics(e, "tvEpisode", episode_title) for e in episodes]
    tsv("title.basics.tsv.gz", BASICS, titles)
    tsv("title.ratings.tsv.gz", ["tconst", "averageRating", "numVotes"],
        [["tt1", 7.0, movie_votes], ["tt2", 6.0, 2000], ["tt3", 5.0, 9000], ["tt4", 8.0, 3000]])
    tsv("title.episode.tsv.gz", ["tconst", "parentTconst", "seasonNumber", "episodeNumber"],
        [[e, "tt4", 1, i + 1] for i, e in enumerate(episodes)])


def db_run(sql):
    con = tc.db()
    with con:
        con.execute(sql)
    con.close()


IMDB_ARGS = Namespace(movie_types="movie", show_types="tvSeries,tvMiniSeries", include_adult=False,
                      movie_min_votes=1000, show_min_votes=2000, credits=False, cast_size=5, only_ids=None)


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.out = root / "site"
        patches = [mock.patch.object(tc, "DATA", root / "data"),
                   mock.patch.object(tc, "DB_PATH", root / "data" / "catalog.sqlite"),
                   mock.patch("builtins.print")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        tc.DATA.mkdir()

    def load(self, **kw):
        datasets(**kw)
        tc.cmd_imdb(IMDB_ARGS)

    def export(self, max_mb=950):
        tc.cmd_export(Namespace(out=str(self.out), page_size=500, max_site_mb=max_mb))
        return lambda name: json.loads((self.out / name).read_text())

    def test_keeps_awkward_titles_and_drops_adult(self):
        self.load()
        titles = [c["title"] for c in self.export()("movies/1.json")]
        self.assertEqual(titles, ["NA", 'The "Quoted'])

    def test_title_below_threshold_leaves_the_export_but_keeps_tmdb_fields(self):
        self.load()
        db_run("UPDATE titles SET overview='kept' WHERE tconst='tt1'")
        self.load(movie_votes=10)
        self.assertNotIn("tt1", [r[0] for r in self.export()("search.json")])
        self.load()
        self.assertEqual(self.export()("movies/1.json")[0]["overview"], "kept")

    def test_imdb_refresh_keeps_the_tmdb_episode_name(self):
        self.load()
        db_run("UPDATE episodes SET title='Pilot' WHERE tconst='tt10'")
        self.load()
        season = self.export()("episodes/tt4.json")["seasons"][0]
        self.assertEqual(season["episodes"][0]["title"], "Pilot")

    def test_episode_removed_by_imdb_is_removed(self):
        self.load(episodes=("tt10", "tt11"))
        self.load(episodes=("tt10",))
        season = self.export()("episodes/tt4.json")["seasons"][0]
        self.assertEqual([e["id"] for e in season["episodes"]], ["tt10"])

    def test_empty_dataset_does_not_empty_the_catalog(self):
        self.load()
        tsv("title.basics.tsv.gz", BASICS, [])
        with self.assertRaises(SystemExit):
            tc.cmd_imdb(IMDB_ARGS)
        self.assertEqual(len(self.export()("search.json")), 3)

    def test_export_fails_when_the_site_is_too_big(self):
        self.load()
        with self.assertRaises(SystemExit):
            self.export(max_mb=0)

    def test_rejected_token_stops_the_run_and_marks_nothing(self):
        self.load()
        session = mock.Mock()
        session.get.return_value = mock.Mock(status_code=401)
        args = Namespace(workers=2, limit=-1, max_minutes=0, refresh_days=7, language="en-US")
        with mock.patch.dict(os.environ, {"TMDB_TOKEN": "bad"}), \
                mock.patch.object(tc, "http", return_value=session):
            with self.assertRaises(SystemExit):
                tc.cmd_tmdb(args)
        con = tc.db()
        self.assertEqual(con.execute("SELECT COUNT(*) FROM titles WHERE tmdb_status IS NOT NULL").fetchone()[0], 0)
        con.close()

    def test_tmdb_fills_cards_and_episode_names(self):
        self.load()

        def fake(path, **params):
            if path == "/find/tt4":
                return {"tv_results": [{"id": 9}]}
            if path.startswith("/find/"):
                return {"movie_results": [{"id": 1, "poster_path": "/p.jpg", "release_date": "2020-01-02"}]}
            if path == "/tv/9" and "append_to_response" in params:
                return {"season/1": {"episodes": [{"episode_number": 1, "name": "Pilot", "still_path": "/s.jpg"}]}}
            return {"status": "Ended", "seasons": [{"season_number": 1}]} if path == "/tv/9" else {}

        args = Namespace(workers=2, limit=-1, max_minutes=0, refresh_days=7, language="en-US")
        with mock.patch.dict(os.environ, {"TMDB_TOKEN": "t"}), mock.patch.object(tc, "tmdb_get", fake):
            tc.cmd_tmdb(args)
        read = self.export()
        self.assertEqual(read("movies/1.json")[0]["poster"], "https://image.tmdb.org/t/p/w342/p.jpg")
        ep = read("episodes/tt4.json")["seasons"][0]["episodes"][0]
        self.assertEqual((ep["title"], ep["still"]), ("Pilot", "https://image.tmdb.org/t/p/w300/s.jpg"))

    def test_recent_lists_imdb_ids_for_both_date_windows(self):
        asked = {}

        def fake(path, **params):
            if path.startswith("/discover/"):
                asked[path] = params
                page = params["page"]
                ids = {"/discover/movie": [[1], [2]], "/discover/tv": [[9]]}[path]
                return {"total_pages": len(ids), "results": [{"id": i} for i in ids[page - 1]]}
            return {"/movie/1/external_ids": {"imdb_id": "tt1"}, "/movie/2/external_ids": {"imdb_id": None},
                    "/tv/9/external_ids": {"imdb_id": "tt4"}}[path]

        out = tc.DATA / "ids.txt"
        args = Namespace(movie_days=60, show_days=30, workers=2, out=str(out), today="2026-12-03")
        with mock.patch.dict(os.environ, {"TMDB_TOKEN": "t"}), mock.patch.object(tc, "tmdb_get", fake):
            tc.cmd_recent(args)
        self.assertEqual(out.read_text().split(), ["tt1", "tt4"])
        movie, show = asked["/discover/movie"], asked["/discover/tv"]
        self.assertEqual((movie["primary_release_date.gte"], movie["primary_release_date.lte"]),
                         ("2026-10-04", "2026-12-03"))
        self.assertEqual((show["air_date.gte"], show["air_date.lte"]), ("2026-11-03", "2026-12-03"))

    def test_imdb_can_be_limited_to_listed_ids(self):
        datasets()
        ids = tc.DATA / "ids.txt"
        ids.write_text("tt1\ntt4\n")
        tc.cmd_imdb(Namespace(**{**vars(IMDB_ARGS), "only_ids": str(ids)}))
        self.assertEqual([r[0] for r in self.export()("search.json")], ["tt1", "tt4"])


if __name__ == "__main__":
    unittest.main()
