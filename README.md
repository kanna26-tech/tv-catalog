# TV Catalog

Daily-updated catalog of movies, TV shows and episodes for a personal TV app.
Metadata comes from the IMDb non-commercial datasets, and posters, plots and air dates come from TMDB.
A GitHub Action rebuilds everything every day and publishes static JSON to GitHub Pages.

## One-time setup

1. Create a **public** GitHub repo named `tv-catalog` and push this folder to its `main` branch
   (scheduled workflows only run from the default branch).
2. Get a free TMDB **API Read Access Token** from themoviedb.org (Settings > API).
3. In the repo: **Settings > Secrets and variables > Actions > New repository secret**, name `TMDB_TOKEN`.
4. **Settings > Pages > Build and deployment > Source**: choose **GitHub Actions**.
5. **Actions > Daily catalog > Run workflow** for the first build. If TMDB does not finish within its
   time budget, the next run carries on where it stopped.
6. Put `https://<your-user>.github.io/tv-catalog` in `CATALOG_URL` in the TV app's `src/config.js`
   and rebuild the app.

A Pages site can be read by anyone who has the address. IMDb's datasets are licensed for personal,
non-commercial use, so check their terms before publishing.

## What gets published

| Path | Contents |
|---|---|
| `index.json` | Counts, page counts, build time, IMDb link template |
| `movies/1.json`, `movies/2.json`, ... | Movie cards, most popular first, 500 per page |
| `shows/1.json`, ... | TV show cards, same shape plus seasons, networks and status |
| `episodes/<show id>.json` | Every season and episode of one show |
| `search.json` | `[id, type, title, year]` for every title, for search on the TV |

A movie card looks like this (empty fields are left out):

```json
{
  "id": "tt0111161", "type": "movie", "title": "The Shawshank Redemption",
  "year": 1994, "release_date": "1994-09-23", "genres": ["Drama"],
  "runtime": 142, "rating": 9.3, "votes": 3000000,
  "overview": "...", "poster": "https://image.tmdb.org/t/p/w342/....jpg",
  "poster_large": "...", "backdrop": "...",
  "directors": "Frank Darabont", "writers": "...", "cast": "Tim Robbins, Morgan Freeman, ...",
  "language": "en"
}
```

## Using it in the TV app

The app builds its IMDb links from the templates in its own `src/config.js`.
`search.json` lists movies and then shows, each in the same order as their pages, so the n-th movie
in it (from 0) is on page `floor(n / page_size) + 1`. Keep that ordering if you change the export.

## Test build

**Actions > Daily catalog > Run workflow** with **subset** ticked publishes only movies released in the
last 60 days and shows that aired an episode in the last 30 (at least 50 IMDb votes). The next daily
run is the full catalog again, and TMDB data already fetched is kept.

## Tuning

Edit the flags in `.github/workflows/daily.yml`:

- `--movie-min-votes` / `--show-min-votes`: lower values include more obscure titles but make the site bigger
  (GitHub Pages sites are limited to 1 GB).
- `--movie-types movie,tvMovie`: include TV movies too.
- Leave out `--credits` for a faster build without directors and cast.
- `export --max-site-mb` (default 950) fails the run before an oversized site is deployed.

Titles that fall below a threshold are hidden, not deleted, so their TMDB data is kept.

## Running locally

```bash
pip install -r requirements.txt
python tv_catalog.py imdb --credits
TMDB_TOKEN=... python tv_catalog.py tmdb
python tv_catalog.py export --out site
python -m unittest discover -s tests
```

## Licensing

IMDb data is for personal, non-commercial use only. TMDB requires the attribution included in `index.json`.
