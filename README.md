# NFL Matchup Predictor

A static site (`public/index.html`) that reads `public/data.json`. A GitHub Action rebuilds
`data.json` from ESPN's public JSON every Tuesday and Wednesday morning, and Cloudflare Pages
redeploys when the file changes.

```
public/index.html            the site
public/data.json             the data the site loads
scripts/update_data.py       builds data.json (standard library only)
scripts/cache/games.json     box scores already downloaded, so each run only fetches new games
.github/workflows/update-data.yml
```

## Set up

1. Create a GitHub repo and push this folder to it.
2. In the repo: Settings, Actions, General, Workflow permissions, choose "Read and write permissions".
3. In Cloudflare: Workers & Pages, Create, Pages, Connect to Git, pick the repo.
   Framework preset: None. Build command: leave empty. Build output directory: `public`.
4. In the repo's Actions tab, run "Update NFL data" once by hand to confirm it works.

From then on it refreshes itself. Each commit to `main` triggers a new Cloudflare deploy.

## If the first run fails

ESPN's endpoints are public but undocumented, so field names can change. Run this locally to see
exactly what ESPN returns, then compare it with the names the script expects:

    python scripts/update_data.py --probe

The script refuses to write anything if the numbers do not add up (league points scored must equal
points allowed, and so on), so a bad run leaves the last good `data.json` in place.

Other commands:

    python scripts/update_data.py --dry-run   # compute and check, write nothing
    python scripts/update_data.py --season 2026

## Notes

- GitHub pauses scheduled workflows in a repo with no activity for 60 days. In the off-season,
  re-enable it from the Actions tab when the next season starts.
- "Through Week N" counts only weeks where every game is final, so a Thursday game in the next week
  never makes the stats uneven.
