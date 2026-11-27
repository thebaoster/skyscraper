# Skyscraper for Unraid, with a web UI

This folder adds an Unraid container to the [Gemba/skyscraper](https://github.com/Gemba/skyscraper) fork.
Skyscraper itself is unchanged; everything here lives in `unraid/` so upstream merges stay clean.

The image builds Skyscraper from this repository's source and adds a small web UI (FastAPI + one HTML page) that runs the stock binary and shows:

- per system: games, games with a cover, games missing art, games ScreenScraper did not find, last run
- the live run: system, phase (scraping / writing media), progress, ETA, threads, found and not found, the latest covers
- ScreenScraper requests left today (as reported during the last run)
- recent runs, the not-found list per system, and the Skyscraper log

## How a scrape runs

For each queued system:

1. **Gather**: `Skyscraper -p <platform> -s screenscraper --includefrom <list> --flags unattend,nosubdirs,onlymissing`.
   By default the list holds only the ROMs that have no cover yet, so a run spends requests on missing art only.
2. **Generate**: `Skyscraper -p <platform> -f esde -o /media/<system> -g /config/gamelists/<system>` from the cache (no requests).

`artwork.xml` is set to raw outputs (cover, screenshot, marquee = wheel, backcover, fanart), which is what ES-DE expects; ES-DE builds its own miximages.
ES-DE folder names map to Skyscraper platforms (`genesis` -> `megadrive`, `sfc` -> `snes`, ...); add your own in `/config/webui/systems.json` as `{"folder": "platform"}`.
Switch folders count base games only (TitleID ending in `000`); updates and DLC are skipped, and `.nsz`/`.xcz` are added as extensions.

## The ScreenScraper login

Entered in the web UI and held in the web UI's memory only.
For each run it is written to a `0600` file in `/dev/shm` (RAM), passed with `-c`, and deleted when the run ends.
It never appears on a command line and is never written to `/config`.
After a container restart, enter it again.

## Install on Unraid

Copy [templates/skyscraper.xml](templates/skyscraper.xml) to `/boot/config/plugins/dockerMan/templates-user/my-skyscraper.xml`, then Docker > Add Container > pick `skyscraper`, set the ROMs and Media paths, Apply.
Open the web UI from the container's icon (port 8097).

The web UI has no login of its own. Keep it on the LAN; do not publish it through a tunnel or reverse proxy.

## Image

`ghcr.io/thebaoster/skyscraper:latest`, built by [.github/workflows/unraid-image.yml](../.github/workflows/unraid-image.yml) on every push to `master` that touches `src/`, `skyscraper.pro` or `unraid/`.
