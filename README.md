# BoringHannover

<p align="center">
  <img src="./.github/assets/BoringHannover.png" alt="Boring Hannover weekly events illustration" width="800" />
</p>

**Proving Hannover isn't THAT boring!**

Hannover gets a bad rap. [90% destroyed in WWII](https://schikimikki.wordpress.com/2018/04/02/hannover-the-most-boring-city-in-germany/), rebuilt with pragmatic post-war architecture, and known mainly for train connections and trade fairs, it's been called "[exceedingly dull](https://www.flyertalk.com/forum/germany/1322413-what-do-we-all-think-about-hannover.html)." Some say [the greatest risk is dying of boredom](https://www.flyertalk.com/forum/germany/1322413-what-do-we-all-think-about-hannover.html).

Yet the Goethe Institut calls it "[probably the most underrated city in the world](https://www.goethe.de/ins/us/en/m/kul/liv/22597458.html)." too much again, but yeah still not that bad!

**BoringHannover** aggregates cinema, concerts, and cultural events from across the city into a clean weekly digest. Because there's always something happening, you just need to know where to look.

## Current Sources

- **Cinema:** Astor Grand (OV) and Apollokino Hannover (OmU-Nachtstudio)
- **Concerts/events:** ZAG Arena, Swiss Life Hall, Capitol, Faust, Pavillon,
  MusikZentrum, Béi Chéz Heinz, Erhardt Café, Glocksee, Punkrock-Konzerte,
  Kulturpalast Linden, Broncos, Weltspiele (Weidendamm), Platzprojekt, LUX,
  SV Arminia, and Stumpf
- **Sports:** Hannover 96 home matches
- **City Occasions:** automatic discovery from Hannover's official festival
  calendar and selected city Christmas listings, looking 30 days ahead, with
  rich Maschseefest programme enrichment

City Occasions include Berlin today through today + 30 days, inclusive. Movies and
Radar keep their 14-day window. The full occasion index groups the month ahead by
next confirmed appointment; the homepage shows up to two eligible occasions and
replaces ended, cancelled, postponed or exhausted cards with remaining candidates.
Selection runs at build time for no-JS readers and refreshes in the browser each
minute and when the page becomes visible. A fresh backend scrape and frontend
publication are needed to add newly discovered occasions to the public site.

The sitemap lists canonical URLs without `lastmod`: export/check timestamps do
not establish significant content changes to individual pages. The export
timestamp still powers freshness validation and the visible update information.

Occasion details keep confirmed weekday openings and excluded dates, qualify
minimum entry prices as “from”, and offer longer schedules through native
disclosures that work without JavaScript. Unknown conditions stay source-labelled.
Details lead with the next supported date and offer one-date calendar downloads.
Dates without confirmed hours are labelled as date reminders; saved calendars do
not update automatically. Downloads expire when the listed hours end, or at the
next Berlin midnight when no end time is known.

## Development

**Backend (Python 3.15):**
```bash
uv sync
uv run boringhannover --local
```

**Frontend (Bun 1.4, Astro 7, Tailwind 4):**
```bash
cd web
bun install
bun run dev
```

## Contributing

Know a venue, gallery, theater, or club missing? **love your help!**

Add a new source in 3 steps:

1. Create `src/boringhannover/sources/concerts/your_venue.py` (or use the existing `cinema/`, `festivals/` or `sports/` directory)
2. Implement `BaseSource` with a `fetch()` method
3. Register with `@register_source("your_venue")`

Example:

```python
from datetime import datetime

from boringhannover.date_parsing import parse_event_start
from boringhannover.models import Event
from boringhannover.sources import BaseSource, register_source

@register_source("my_venue")
class MyVenueSource(BaseSource):
    source_name = "My Venue"
    source_type = "concert"

    def fetch(self, *, now: datetime) -> list[Event]:
        # Scrape, parse API, whatever works
        start = parse_event_start("Fr 13.02. | Beginn 20 Uhr", source_key="my_venue", now=now)
        return [Event(date=start.at, metadata={**start.metadata()}, ...)]
```

`date_parsing.py` reads the dates and start times. It returns `None` for an unreadable date
and no time when the venue states none, so don't add a fallback hour. `now` is the run's
clock; sources don't read their own.

That's it. No central registry, no config changes. See existing sources in `src/boringhannover/sources/` for inspiration.

**Don't code?** Open an issue with the venue name and website, i'll add it.

## Publication

Scraper runs take a nonblocking OS lock at `output/.run.lock` before fetching.
A competing local or production run using the same output directory exits with
failure without scraping or changing the exported data. The lock spans export,
carry-forward, backup and GitHub sync; process exit releases it, including after
a crash. Keep the lock file in place. This coordinates one shared filesystem,
not separate deployment containers or different publication writers.

Each scrape records source outcomes separately from event counts. Production preserves the
current publication when occasion discovery is incomplete or both the movie and Radar
inventories would be empty. A refused run writes local diagnostic output and fails before
backup or GitHub sync. Accepted production runs validate the prior manifest and its
referenced programmes at one Git commit, then preserve eligible known occasions omitted
by complete discovery. Invalid or unavailable prior state stops publication; local runs
skip this read. Newly fetched programme events join their carried occasion rather than
appearing twice in Radar and the programme. Carried facts retain their original checked
timestamp.

A venue whose fetch failed, stopped short or came back empty has not shown that its events
are gone. Its upcoming movie and Radar rows from the prior publication stay published, next
to whatever was read, for at most the 14-day window after it was last read. Rows name their
source (`sourceId`); rows published before that field existed are not carried. Carried rows
never make an otherwise empty run publishable.

A run lands as one commit on the revision it reconciled against: the manifest, its
programmes and the removal of programmes it no longer references. If another commit gets
there first, the run reconciles again on top of it. Nothing changed means no commit.

Ended occasion details remain available for seven following Berlin dates, noindex
and outside active discovery/sitemap. The export computes each occasion's deadlines
once (`src/boringhannover/deadlines.py`) and stores them on its record; the site build,
the browser and nginx compare a clock with those instants and derive no dates. The nginx
server clock enforces them even if a rebuild is missed:

| Routes | Next change on the server clock | Caching |
| --- | --- | --- |
| `/`, `/special/`, `/sitemap.xml` | the earliest `endedAt` of a listed occasion | `no-store` |
| `/special/<slug>/` | its `endedAt` (noindex), then `expiresAt` (404) | `no-store` |
| `/special/<slug>/calendar/<date>.ics` | its `calendar` instant (404) | `no-store` |
| `/occasion-posters/*`, other images and fonts | none; only a deployment | 30 days |
| `/assets/*` | none; content-hashed | 1 year, immutable |

Relaxing a `no-store` needs a lifetime that ends at the next change in its row. Remaining
production lifecycle acceptance is tracked in
[#26](https://github.com/BabakBar/BoringHannover/issues/26) and [#31](https://github.com/BabakBar/BoringHannover/issues/31).

### Deployment

Deployments require successful same-revision CI, including data-only changes and manual
runs. Scanned images are promoted only after a second CI/current-master check.

A fixable HIGH/CRITICAL image finding fails CI and Deploy. It only warns when nothing but
`web/output/` differs from the last revision that passed: in CI the last successful push,
in Deploy each component's last confirmed rollout. Event data is then not held back by an
advisory against code that was already accepted. The weekly Security Audit still fails.

`scripts/rollout.py` keeps a history per component in the GitHub environments
`rollout-backend` and `rollout-frontend`: built, requested (`in_progress`), confirmed
(`success`), accepted but unverified (`pending`) or `failure`. A push deploys every
component that changed since its last confirmed rollout, so a cancelled, superseded or
failed release is picked up by the next one.

- **Frontend:** confirmed when the public site serves this build's marker
  (`/release.json`) and this commit's data revision.
- **Backend:** it has no public address. Confirmed when Coolify reports the deployment
  finished and `latest` still names the scanned digest, which needs a `COOLIFY_TOKEN`
  with `read` permission. Without it the rollout stays `pending` until a scraper run
  reports the same release.

Coolify still pulls the `latest` tag rather than a digest
([#45](https://github.com/BabakBar/BoringHannover/issues/45)).

**Urgent fix while the data is stale.** Deploy refuses data older than ten days, which
also holds back a code fix. After its CI passed on master, run the Deploy workflow by
hand with `allow_stale_data`. It lifts only the age limit for that one build, and every
page then states when the listings were last updated. If only the backend needs the fix,
clear `deploy_frontend` instead; that build never reads the data. The next release with
fresh data removes the notice.

### Freshness

Every production run writes a receipt to the ref `refs/scraper/last-run`, when it starts
and when it ends: status, when the sources were read, when the content last changed, the
published revision and the image that ran. A run that finds nothing new makes no commit,
so only the receipt shows that it happened. It also names each degraded source (failed,
partial, or empty with rows carried over) and since when.

The Freshness workflow runs on GitHub, daily and after the Sunday run. It fails, and so
notifies its owner, when a scheduled run is missing, hung or failed, when the homepage is
unreachable, when it does not serve master's data, or when a source has been degraded for
more than three days (a newly degraded one is a warning). It fails again every day until the
cause is gone. Data older than seven days is a warning before Deploy refuses it at ten.
A change to the scraper's schedule in Coolify also belongs in
`scripts/check_freshness.py`.

## Philosophy

> "A side project that ships is worth more than a perfect system that never launches."

File-based. No database. Scheduled scrapes. Filters noise. Ships fast!!

---

**Web:** [boringhannover.de](https://www.boringhannover.de)
**License:** MIT
