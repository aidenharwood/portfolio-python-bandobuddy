# bandobuddy

[![Test, build and push](https://github.com/aidenharwood/portfolio-python-bandobuddy/actions/workflows/deploy.yaml/badge.svg)](https://github.com/aidenharwood/portfolio-python-bandobuddy/actions/workflows/deploy.yaml)

An open-data map of likely-abandoned places across the UK, for urban explorers.

bandobuddy builds its own database of the whole country from **OpenStreetMap**, **Wikidata/Wikipedia** and the UK's **open national registers**. It works out what each place was and what state it's in, and keeps the data current in the background. The results appear on a phone-friendly map with category icons, the evidence in plain English, open street-level photos, directions, and GPS exports. It uses no proprietary APIs, needs no keys, and costs nothing to run.

## Features

- **Whole-UK coverage.** Reads the full Geofabrik UK extract (~2.6 GB) locally with pyosmium, the UK's Wikidata entries, and the open registers below.
- **Evidence, not scores.** Uses OpenStreetMap lifecycle tags (`abandoned:*`, `disused:*`, ruins, old mines, bunkers, dead railway tunnels), Wikidata state-of-use and closure dates, and wording in Wikipedia intros ("disused", "demolished", "converted to flats").
- **Fresh every day.** Each source is looked at daily and asked only for what's new: OpenStreetMap's change file for the day, Wikidata's latest edits, the day's photos on Geograph, or whether a register has changed at all. Places are flagged **NEW** when they appear and dropped when they disappear from the data.
- **Resumable.** Crawls survive restarts: downloads resume, and the Wikidata crawl remembers which areas are finished.
- **Made for phones.** A full-screen map with a draggable bottom sheet (a side panel on wider screens). It asks for your location when it opens (or tap the location button later) to show where you are and list places nearest first, then get directions (in Apple Maps, Google Maps, Waze or whichever app you choose, once or always) or share a link to a place. Your position is an arrow pointing the way you're facing, from the phone's compass (an iPhone asks first, from a tap of the location button), or the way you're heading while you're on the move; a dot when it can't tell. The location button always brings the map back to you; the floating layers button beside it holds the map style and the overlays. A finger anywhere on the sheet moves it, not just its handle: pushing up opens it before the list scrolls, pulling down from the top folds it away. Back closes whatever's open (a place, the filters, the menu) rather than leaving the app, and closing a place puts the map and the list back as they were, so you can look at one after another. In dark mode the street map goes dark too (there's a tick box for it in the layers card), and a phone on its side gets the side panel.
- **Live map.** Built with Leaflet and OpenStreetMap tiles, with category icons that group into counts when zoomed out and fill in while an update runs. It also has category and source filters (tap one kind to see only that), place search (via Nominatim: Enter goes to the town or postcode, unless you've typed a place's whole name; if your filters hide places where you searched, it says how many and shows them at a tap), [Panoramax](https://panoramax.fr) photos, and CSV/KML/GPX exports.
- **Says what it's leaving out.** It opens on derelict or empty *buildings*, about one place in a hundred, so the heading counts both ("10 of 254 best spots") and the rest are a tap away at the end of the list. That matters most for bunkers, tunnels and mines: they aren't buildings, so nearly all of them are among the rest. With nothing to show, or a server that isn't answering, it says which, and what to do.
- **Somewhere to start digging.** Each place lists the records it was built from, each linked to its page at the source: the OpenStreetMap object and its edit history, Wikidata and Wikipedia, the register entry, Historic England's official list entry, the planning application. The source's licence sits beside it, and each record gives the dates its source does: when the OpenStreetMap object or Wikidata item was last edited (and when Wikidata says it closed), when the school or care home closed, when the planning application was made and decided, the committee meeting, when the register entry was made and last updated, the survey or return it's from, and for the railway list, when the list was last changed. Under the place's name, *Last update* gives the latest that isn't still to come, and hovering a place on the map says it too. A *Dig deeper* list opens the same spot elsewhere: Ordnance Survey maps of 1888–1915 (National Library of Scotland), satellite imagery since 2014 (Esri Wayback), England's planning and listings map, Geograph and Mapillary photos, Wikipedia nearby, web and explorer-forum searches, the land registry for who owns it, and an OpenStreetMap note for reporting it gone. The grid reference the registers and old maps use is there to copy.
- **Two modes.** A personal mode with full update controls, and a read-only public mode for hosting.

## Architecture

```mermaid
flowchart LR
  subgraph Sources["Open data sources"]
    GF["Geofabrik UK extract<br/>+ daily change files"]
    WD["Wikidata SPARQL<br/>(0.5° boxes, split on timeout)"]
    WP["Wikipedia intros"]
    OD["Open registers<br/>(Historic England, Canmore, Coflein,<br/>brownfield, schools, Scottish land,<br/>Geograph's captions, old OS maps, PlanIt and<br/>committee reports if switched on)"]
  end
  subgraph App["bandobuddy container"]
    UP["Updater<br/>one thread per source,<br/>scheduled + resumable"]
    DB[("SQLite (WAL)<br/>raw items · crawls · tiles<br/>merged sites")]
    WEB["HTTP server<br/>(Python stdlib)"]
  end
  UI["Browser<br/>Leaflet map"]
  PX["Panoramax"]
  NM["Nominatim"]
  GF -->|pyosmium| UP
  WD --> UP
  WP --> UP
  UP --> DB
  DB --> WEB
  WEB <--> UI
  WEB -->|cached| PX
  WEB -->|cached, 1 req/s| NM
  OV["Overpass"]
  OV -->|where changed outlines are| UP
```

Some implementation details:

- **Daily changes, not daily downloads.** After the first run a day's refresh is a few MB. See [What a day's refresh asks for](#what-a-days-refresh-asks-for).
- **A whole country in 600 MB.** The full OpenStreetMap read (the first run, when the rules for what counts change, and every 90 days) filters objects in pyosmium's own code before Python sees them, then fetches only the nodes its outlines need. pyosmium's id filter takes 1.5 GB for ids scattered over the whole of OpenStreetMap, however few, so they're looked for a range at a time. It never runs at the same time as a rebuild of the map, which needs as much again, so both fit in the 2 GB the public site has.
- **Adaptive Wikidata crawl.** The UK is covered in half-degree boxes, the first time and once a month. Any box that times out or truncates its results is split into four, and the split layout is reused next time. In between, Wikidata's index of edit times says which of the UK's items have been edited, and only those are read.
- **Merging.** OSM elements and Wikidata items are merged into sites using a spatial grid, distance limits and name similarity. Sites are rebuilt from the raw items after every step, so changing the scoring rules never needs a re-crawl.
- **Hardened web server.** It checks every request's Host header against an allow-list (protecting local copies from DNS rebinding) and only accepts same-origin JSON on POST requests. On SIGTERM it pauses any running update so the next container carries on.
- **Tests.** An offline suite uses fakes for every upstream service, plus a hand-written OSM file read by the real pyosmium.

## Run it with Docker

```bash
docker compose up -d
```

Then open <http://localhost:8642>. On first start it builds the UK database in the background:

- **Wikidata:** about 30–60 minutes, with areas appearing on the map as they arrive.
- **OpenStreetMap:** a one-off 2.3 GB download, then 10–20 minutes to read it.

The data lives in the `bandobuddy-data` volume, so it survives rebuilds. Without Compose:

```bash
docker build -t bandobuddy .
docker run -d --name bandobuddy -p 8642:8642 -v bandobuddy-data:/data bandobuddy

# one-off jobs in the same image
docker run --rm -v bandobuddy-data:/data bandobuddy update --source wikidata
docker run --rm -v bandobuddy-data:/data -v "$PWD:/out" bandobuddy \
  export --near 51.34,-2.25 --radius 5 --format gpx -o /out/bradford.gpx

# run the tests inside the image
docker build --target test .
```

### Configuration

| Variable | Default (in the image) | Meaning |
|---|---|---|
| `BANDOBUDDY_DATA` | `/data` | Where the database and OSM extract are kept |
| `BANDOBUDDY_HOST` / `BANDOBUDDY_PORT` | `0.0.0.0` / `8642` | Listen address |
| `BANDOBUDDY_PUBLIC` | off | Read-only mode for visitors: update and settings controls are hidden and refused |
| `BANDOBUDDY_ALLOWED_HOSTS` | *(none)* | Comma-separated public hostnames the site is served on, e.g. `bandobuddy.example.org` (IP addresses and local names are always allowed) |
| `BANDOBUDDY_NO_AUTO_UPDATE` | off | Don't refresh the data on a schedule |
| `BANDOBUDDY_PLANIT` | off (on in `run.bat`) | Also ask UK PlanIt for planning applications (see below) |
| `BANDOBUDDY_COMMITTEES` | off (on in `run.bat`) | Also read councils' planning committee reports (see below) |
| `BANDOBUDDY_NHS_ESTATES` | off | Also read NHS England's estates return for empty NHS sites (see below: its file host asks robots to stay away) |

The refresh interval (a day by default) is set in the app's **Data** panel, or with `bandobuddy update` from any scheduler. `/healthz` returns `{"ok": true, ...}` for container and Kubernetes health checks.

## Deploying to the portfolio cluster

This follows the same GitOps flow as the other portfolio apps. A push to `main` runs the tests, builds and pushes `ghcr.io/aidenharwood/portfolio/bandobuddy:<run>` using the shared pipeline in `portfolio-games`, then updates the image tag in `portfolio-helm-website`, and Argo CD syncs it.

One-off setup:

1. Copy `deploy/k8s/templates/bandobuddy/` into `portfolio-helm-website/templates/bandobuddy/`. It contains a Deployment in read-only public mode with probes (and the PlanIt and committee-report sources switched on), a 15 Gi `local-path` disk claim, a Service and a Traefik Ingress for `bandobuddy.aidenharwood.uk`.
2. Point DNS for `bandobuddy.aidenharwood.uk` at the cluster, the same way as the other subdomains.
3. Make the `portfolio/bandobuddy` package public on GHCR after the first build, then re-run the failed job. The deploy needs no secrets; [portfolio-games](https://github.com/aidenharwood/portfolio-games#how-it-deploys-without-a-secret) explains how.

The Deployment runs a single replica with the `Recreate` strategy, because SQLite and the extract must only ever be written by one pod.

## Run it without Docker

Needs Python 3.9 or newer. On Windows, double-click `run.bat`. Anywhere else:

```bash
pip install -r requirements.txt
python -m bandobuddy          # opens http://127.0.0.1:8642 here, and serves your network
```

If it's already running, starting it again just opens the copy that's running: two would share the database and
both update it (and on Windows, both listen on the port, with the older one still answering). To restart it, after
an update say, close its window first.

### On your phone

bandobuddy is open to every device on your network, so a phone on the same Wi-Fi can use it too. It prints
the address to type in when it starts, e.g. `http://192.168.1.20:8642/`. That works for Docker too. To keep it to
this computer only, use `--host 127.0.0.1` (or `127.0.0.1:8642:8642` in `docker-compose.yml`). Add `--public` to
make it read-only for everyone.

It answers requests addressed to an IP address, a machine name or a home-network name (`.local`, `.lan`,
`.home.arpa`…). Public domain names need `--allowed-host`, which stops websites using DNS-rebinding tricks to
reach it.

### Install it as an app

bandobuddy is a progressive web app, so it installs from the browser without a store. On Android, Chrome offers
**Install** (there's a button in the menu too); on iPhone it's **Share → Add to Home Screen**. It then opens full
screen with its own icon.

Open the installed app once with a signal. (On iPhone that has to be the home-screen app itself: it keeps its own
storage, separate from Safari's, so what Safari kept doesn't carry over.) From then on it keeps working where the
signal doesn't:

- the page, its icons and Leaflet are cached, so it opens with no connection at all
- **every place, in brief** (name, where, what it was, how strong the evidence is): about 3 MB for the whole UK,
  fetched once and again only when the map has changed. So the map, the list, filters and search work offline
  anywhere, including places you've never looked at. The service worker answers the app's own requests from
  this copy the same way the server would (same filters, clusters and order): first, whenever it matches the
  server's map (in about 10 ms, against a few hundred for asking the server); with no signal; and after six
  seconds on a signal too weak to answer. The server says when its map last changed, and a rebuild that comes out
  the same (a restart, or an update that found nothing) doesn't count, so the copy stays current until something
  does change. It's then fetched again, at most every ten minutes while an update keeps changing things
- **everything about the places where you zoom in** (the evidence, what each source says, the ways in, the
  links): once the map settles at about town level, the details are fetched quietly in squares of a quarter of
  a degree, two at a time and each square once a week, holding off on data saver or a slow connection. A place
  you open, and every place that's been in your list at any zoom, is kept in full too. **Keep everything** in the menu adds the full details of every place in the UK
  (about 25 MB to download, about 130 MB on the phone) and carries on where it stopped if the signal drops
- **every map tile you look at** (up to 40,000, about 1 GB), in each map style and the mining overlays. Zoom in
  further than you ever looked and the map fills in from the nearest zoomed-out tile you did see, blurrier but
  still there. Only tiles you've actually viewed: OpenStreetMap's tile policy rules out bulk-downloading them.
  For a full offline map, download your saved places as GPX and open them in OsmAnd or Organic Maps
- "Getting there", street photos and town or postcode searches, once you've used them. A place's page, "Getting
  there" and the photos open from what's kept straight away, and are refreshed behind the scenes for next time;
  so is the app itself, so it opens at once and a new version is used from the next opening
- the screen stays awake while you're following your location, and sleeps as soon as you stop

Tiles and photos are fetched with CORS, so the phone's storage counts them at their real size (browsers count
each "opaque" response as several megabytes). The menu shows what's kept and how much space it takes, and
**Clear** removes it (saved places and notes stay). The app asks the browser to keep this storage when the
phone runs low on space; whether it agrees is up to the browser.

Updates and settings still need a connection, and the app tells you when you're offline. A place whose details
weren't kept still opens with what the brief copy knows (its name, what it was, the main reason, Directions).
A new version only takes over once it has everything the app needs to open, so an update that half-downloads
on a weak signal can't leave you with nothing offline. A new release retires the old caches automatically,
because the service worker is stamped with the version. And because the app opens from its kept copy, a newer
one is fetched behind it: when it differs, the app switches to it by itself, keeping the map where it was and
the place you had open. It waits while that would lose something (a note or a search half typed, a menu open, a
report still sending) and goes ahead when you're done or the app's put away. (If it's just done so and is told
again within a minute, it asks instead, so it can never go round in circles.)

**News of saved places.** Whenever the phone's copy of the map is refreshed, the app compares each saved place with
how it was when you last looked. It checks whether the condition has changed, whether a source has a newer date (a
planning decision, a closure, an edit) and whether a visitor has reported on it. A card on the list says how many
have news, and Saved shows what changed under each one; opening a place marks its news as seen. **Tell me when saved
places change** (in Saved) adds notifications. On Android, with the app installed, the browser lets it check in the
background now and then; iPhones don't allow that for web apps, so there it's when you open the app. All of this
happens on the phone, from its own copy of the map: your saved places are never sent anywhere.

Phones only share their location with HTTPS sites, so the locate button won't work at a plain `http://192.168…`
address. To try location locally, use Chrome's USB port forwarding (`chrome://inspect/#devices` → *Port forwarding*,
`8642` → `localhost:8642`) and open `http://localhost:8642` on the phone, or use the HTTPS deployment.

On Windows, if other devices can't connect, allow Python through Windows Firewall for private networks and check the
Wi-Fi is set to a *Private* network.

## Where the places come from

| Source | Covers | Licence | What it brings |
|---|---|---|---|
| [OpenStreetMap](https://www.openstreetmap.org/copyright) | UK | ODbL | Lifecycle tags (`abandoned:*`, `disused:*`, ruins), old mines, bunkers, dead railway tunnels |
| [Wikidata / Wikipedia](https://www.wikidata.org) | UK | CC0 / CC BY-SA | State of use, closure dates, barracks and airfields, and what the article says about a place |
| [Heritage at Risk](https://opendata-historicengland.hub.arcgis.com/) (Historic England) | England | OGL v3 | Listed buildings and scheduled monuments recorded as at risk |
| [Canmore](https://canmore.org.uk/) (Historic Environment Scotland) | Scotland | OGL v3 | Observation posts, pillboxes, collieries, quarries, mills and the rest of the national record |
| [Coflein](https://coflein.gov.uk/) (RCAHMW) | Wales | OGL v2 | The same for the National Monuments Record of Wales |
| [Brownfield registers](https://www.planning.data.gov.uk/dataset/brownfield-land) | England | OGL v3 | Vacant and derelict land councils have registered |
| [Get Information about Schools](https://www.get-information-schools.service.gov.uk/) (DfE) | England | OGL v3 | Schools that closed for good, and when |
| [Vacant and Derelict Land Survey](https://www.gov.scot/publications/the-scottish-vacant-and-derelict-land-survey-site-register/) | Scotland | OGL v3 | Derelict sites and empty buildings, what they used to be and since when |
| [Care Quality Commission](https://www.cqc.org.uk/about-us/transparency/using-cqc-data) closed locations | England | OGL v3 | Care homes and hospitals that closed, with nothing registered at the address since |
| [Historical Railways Estate](https://nationalhighways.co.uk/our-work/historical-railways-estate/about-the-hre/) (National Highways) | Great Britain | Published by National Highways | Tunnels and viaducts on railway lines closed long ago |
| [Buildings at Risk Register](https://www.buildingsatrisk.org.uk/) (Historic Environment Scotland) | Scotland | OGL v3 | Listed and other old buildings, mostly vacant, with their condition (as of 2024) |
| [Geograph](https://www.geograph.org.uk/) photo captions | UK | CC BY-SA 2.0 | Buildings photographed and captioned as derelict, abandoned, empty or burnt out; pillboxes, bunkers and airfields' battle headquarters |
| [Active Places](https://www.activeplacespower.com/) (Sport England) | England | CC BY 4.0 | Leisure centres, pools, sports halls and hotels with them that have closed, when, and often why |
| [Defence Heritage Record](https://admin.opendatani.gov.uk/dataset/ec7d7c68-6eba-48d3-9ce0-c109b17bc3fa) (Department for Communities) | Northern Ireland | OGL v3 | Pillboxes, air raid shelters, hangars and observer posts, and how much of each is left |
| [MOD disposals](https://www.gov.uk/government/publications/disposal-database-house-of-commons-report) | UK | OGL v3 | Barracks, airfields, ranges and depots the Ministry of Defence has given up or is giving up |
| [Old OS maps (GB1900)](https://www.visionofbritain.org.uk/data/#tabgb1900), via the [National Library of Scotland](https://maps.nls.uk/projects/os1900/) | Great Britain | CC BY-SA 4.0 | What the six-inch maps of 1888-1913 called old, disused or in ruins, and lime works, kilns, engine houses and chimneys |
| [NHS estates return (ERIC)](https://digital.nhs.uk/data-and-information/publications/statistical/estates-returns-information-collection) (optional, off by default) | England | OGL v3 | NHS sites standing wholly or mostly empty |
| [UK PlanIt](https://www.planit.org.uk/) (optional, off by default) | UK | Planning register data | Applications to demolish buildings described as derelict, empty or redundant; notices that one's to be knocked down; applications that call a building derelict or falling down; houses begun and never finished |
| Planning committee reports (optional, off by default) | 197 councils | Council papers, mostly OGL | A planning officer's own sentence saying the building on a site stands empty, unfinished or derelict |
| [Crown disclaimers](https://www.thegazette.co.uk/all-notices/notice?noticetypes=2603) in The Gazette | England and Wales | OGL v3 | Buildings that belonged to dissolved companies, which the Crown disclaimed: nobody owns them |

A national register saying a place exists isn't the same as saying it's abandoned, so most register
entries are weak leads. Military and underground records are the exception: an observation post or a
colliery shaft is disused by definition. Entries that land on top of a place already on the map join it
rather than doubling it up, and each place links back to the register that listed it.

Every register is fetched with its own updater, so one being slow or down never blocks the others, and
each can be refreshed or paused on its own from the **Data** panel. A complete update takes whatever it didn't
see as gone from the source, unless it saw nothing at all: that's an update gone wrong, not a source emptied
overnight, so nothing's taken as gone.

### What a day's refresh asks for

| Source | Each day | The whole again |
|---|---|---|
| OpenStreetMap | The day's change file (a few MB), and one Overpass query for where the changed outlines are | Every 90 days |
| Wikidata | What's been edited since, six hours at a time, then those items | Monthly |
| Geograph | The day's new and edited captions (about 100 KB) | Never |
| Heritage at Risk, brownfield, schools, railways, Scottish land, Active Places, Northern Ireland's defences | Whether it's changed: one or two requests, and the file only if it has | When it changes, or monthly |
| Canmore, Coflein | Records edited since | Monthly |
| CQC, MOD disposals | Which file is the latest | When there's a new one |
| Crown disclaimers | The latest page of notices | Never |
| PlanIt | Applications made and decided in the last fortnight, and a dozen houses looked up again | Monthly, for its short lists |
| Committee reports | One search per council, of the last few weeks' papers | Never |
| Buildings at Risk, old OS maps | Nothing: they aren't kept up. Looked at monthly and every 90 days | |

Everything's read whole once a month even where nothing's changed, because how good a lead is fades with time, and
again after an update to bandobuddy that changes how the registers are read.

**Closed schools.** The Department for Education's register lists every school in England, open or closed, in
one daily download (about 65 MB, read as it arrives rather than saved). A closed school only counts if it shut
for good: conversions to academies and changes of sponsor close a record but not the school, and anything with
an open school within 100 m is still a school. Infant and junior schools that closed on one site are one place,
named for the last to go. Recently closed schools are the ones most likely to be standing empty, so those closed
within five years are shown by default and older closures are weaker leads.

**Scotland's vacant and derelict land.** The Scottish Government's annual survey lists every vacant or derelict
site of 0.1 ha or more, with what it used to be and since when. Derelict sites and empty buildings are shown
(more so for old defence, mining, industrial, school, hospital and hotel sites); cleared vacant plots are weaker
leads. Owners aren't kept. The register's page asks that councils, who own the data, are asked before any use that
could infringe their copyright.

**Closed care homes and hospitals.** The Care Quality Commission publishes, monthly, every care home, hospital
and clinic it has stopped regulating (a 27 MB spreadsheet, read as it streams in), beside its directory of everything
registered now. A closure only counts if the building closed: a change of owner ends one registration and starts
another at the same address, so anything with a service registered there now is left out, and of several
registrations at one building only the last counts. Care homes with fewer than 20 beds, ordinary houses that go back
to being homes, are left out too. Recent closures are the strongest leads; a care home that closed more than twelve
years ago has usually been converted or knocked down, so it's a weak one. Day-service buildings count too: a
resource, day, training or respite centre whose last care service has gone, like Fiveways Resource Centre in Yeovil
(closed in 2019, its last service out in 2020, and still unsold in 2026). Councils take years to sell these, so they
stay good leads for ten years. GPs' medical centres and care agencies' offices are left out. That's about 2,950
places. The files are read again only when CQC publishes new ones.

**Closed railways' tunnels and viaducts.** National Highways looks after what's left of railway lines closed long
ago (the Historical Railways Estate) and publishes a list of the structures with grid references. Its tunnels and
viaducts are kept, about 150 and 90, but not the road bridges. Those on a line that's a cycle path now are weaker
leads. Many of the tunnels are sealed or partly filled in, and the list doesn't say which.

**Scotland's Buildings at Risk.** Historic Environment Scotland's register of listed and other old buildings that are
vacant and falling into disrepair: about 2,200, each with its condition, who's in it, and dated notes from inspections.
It was paused in 2024 and isn't kept up, so a building last noted more than five years ago counts for less, and more
than ten, less again. Vacant ones count as *Derelict or empty* while their last note is recent. Doocots, bridges and
tombs are weak leads, and those being restored are hidden as such.

**Closed sports and leisure centres.** Sport England keeps a record of every sports facility in England, 128,000 of them,
and of those that have closed: when, and often why. A site counts if everything there has closed and it had a building worth
the trip: a pool, a sports hall, a rink, courts. That takes in hotels, schools and police training colleges as well as
leisure centres. A gym alone is left out, as it was mostly a shop unit. So are places knocked down to be rebuilt, and those
where another centre is open on the same spot. Closures in the last five years are good leads, and weaker after that. So are
hotels, where only the leisure club is on record, and commercial health clubs, which are mostly units another takes on.

**Northern Ireland's defences.** The Defence Heritage Record lists 4,600 wartime and Cold War structures, each visited, with
how much is left. Those with something standing are kept, but not runways, dispersals and bare concrete. An airfield can
have a hundred, so those of one site within 150 m of each other are one place, named for the best of them. Ones on army bases
and working airports are weak leads, and so are huts and hangars on farms and industrial estates, which mostly have a use.

**Photos on Geograph.** Geograph has a photo of nearly every square kilometre of Britain and Ireland, 8.7 million, each
captioned and dated by the person who took it, usually placed to ten metres: "Derelict farmhouse, Kyre Green". No
register has most of those. bandobuddy reads the captions, which Geograph publishes for download (not the photos: each
place links to its photo, and names who took it), and keeps about 20,000 places whose caption calls a building derelict,
abandoned, empty, boarded up, burnt out or ruined. A caption says what was there that day, so photos from the last five
years are good leads and older ones weak. So are barns and roofless crofts, of which there are a great many, and places
where only a tag or the description says so: about one in three of those is of something in the background. The first run
reads about 600 MB, in a minute or two; after that it's each day's changes. Captions are CC BY-SA 2.0: credit Geograph
and the photographer, and share alike.

It also keeps the ones that name a wartime or Cold War structure, whatever they say of its state: battle headquarters,
bunkers, ROC posts, pillboxes, gun emplacements, air raid shelters and airfields' control towers, about 3,700 places. Most
aren't in any open register or on OpenStreetMap, and where OpenStreetMap has an unnamed bunker, the caption names it: that's
how the one in the woods opposite Moyles Court School is *RAF Ibsley: Battle Command Headquarters*. Captions where it's only
in the background ("View from the pillbox") are left out, and so are Nissen huts and radar stations, mostly still in use. The
fullest record of these, the Defence of Britain archive, isn't published for reuse, but you can import your own copy.

**The MOD's disposals.** The Ministry of Defence gives Parliament a list of the sites it's disposing of, each with the
year it's released: barracks, airfields, ranges, depots and officers' messes. The list has no positions, so each is
found by its name and town with Nominatim, a second apart, and only once. Bare land (fields, training areas, playing
fields) is left out. Sites already released are leads; those due to go in a later year are weak until then and show
as *Closing*. Wikidata's barracks and airfields are read too, as faint leads for their Wikipedia articles to settle.

**The old OS maps.** GB1900 is every word on the second edition of the Ordnance Survey's six-inch maps of Great
Britain, surveyed 1888-1913: 2.5 million labels, typed in by volunteers. bandobuddy asks the National Library of
Scotland's map server for the labels that could be a building or its ruins, about 28,000, and keeps about 8,700:
anything the map already called old, disused or in ruins ("Old Limekiln", "Corn Mill (Disused)", "Chapel (In
Ruins)", plain "Ruin"), and the works that leave lasting remains even if they were at work then (lime works, kilns,
engine houses, chimneys, furnaces). A gas works or a brickworks at work in 1900 is most likely long gone, and
"Kiln Lane" or "Old Mill Pond" is named after one, so those are left out. They're all weak leads: a century on, much
of it has gone. But it's the only open source for some places, such as Butser Hill Lime Works above Petersfield
("Butserhill Lime Works"), and it gives places already on the map their old name. Each links to the map on the
NLS site. The transcription is finished, so it's asked for again only every 90 days. GB1900 is CC BY-SA:
acknowledge the Great Britain Historical GIS, the GB1900 partners and volunteers, and share alike. Only this one
edition has had its words transcribed for all of Great Britain; the other OS editions exist only as scanned images.
It also finds quarries worked underground. A "Quarry" with an "Air Shaft" within 500 m was mined, not dug: that's
how Bethel Quarry, under Bradford-on-Avon, and the stone mines around Box and Corsham turn up, about 480 of them.
Mines have air shafts too, so a quarry with a mine's old shafts or levels near is left out. Underground quarries
are good leads, shown as *Underground*, and a place that's on the map already (Gripwood Quarry, from Wikidata)
takes that on. They stay separate from whatever's on the surface above them.

**Empty NHS sites, optional.** NHS England's yearly estates return lists every NHS site with how much of it is
unoccupied. Sites reported as wholly unoccupied, and those where at least half the floor (and 1,000 m² or more)
stands empty, are placed by postcode: about 50, old ones built before 1948 counting for more. The file is on
files.digital.nhs.uk, whose robots.txt asks every robot to stay away, so it's off unless you set
`BANDOBUDDY_NHS_ESTATES=1` or run `bandobuddy update --source nhs_estates` yourself. That's one download a year.

**Planning applications (UK PlanIt), optional.** PlanIt gathers planning applications from council websites. It's
one person's free service and asks for no more than a request a minute, so bandobuddy asks only for applications to
demolish something described as derelict, dilapidated, disused, vacant, redundant, fire damaged, abandoned, unsafe,
empty or former, and for any application that calls the building itself derelict, dilapidated, ruinous, fire damaged
or abandoned (a derelict chapel up for conversion is still standing): those made in the last fortnight, then
decisions in the last fortnight on any made earlier. That's usually one page each, a minute apart (longer if PlanIt
asks to wait), building up a picture rather than copying the archive. Separately, it asks (in full the first time and once
a month, and for the last fortnight's in between) for every application about a house begun and never finished, or never lived in ("partially built dwelling",
"never occupied"), or one that can't be lived in ("demolish existing uninhabitable house", "condemned as unfit for
habitation"): about 240 since 2000, a single page. It also asks for every application to live in a caravan on the plot
while the house is renovated, about 500 and two pages, leaving out holiday parks, Traveller sites and houses being
knocked down and replaced. And for buildings that have burned, in the last five years ("replacement of dwelling
destroyed by fire", "burnt out"), about 900: shown as *Fire damaged*, good leads until they're rebuilt, or weaker if the
application is to repair them. A burnt garage, roof or extension doesn't count. That's how 3 Segensworth Road, Titchfield turns up: a caravan "whilst the property is
being renovated" in 2018, empty since, and approved for demolition in 2024. Most such renovations are finished, so
these are weaker leads, fading like any approval, but a year and a half on each house (not one that was to be knocked down anyway) is looked up again, by where it
is, for anything applied for at the same address since. If someone has since applied to knock it down or replace it,
or to do it up all over again a year and a half on, the work never got done, and it becomes a good lead (a weaker one again if knocking it down
was approved more than three years ago). Those look-ups are a request a minute too: up to 90 a week, so a dozen a day, the newest
applications first, and each house again only every six months, with what's found kept in `planit_later.json` in the
data folder. Derelict barns up for conversion, of which there are a great
many, and unfinished houses (most are self-builds that were finished later) are weaker leads too. A description that
uses those words of a tree, the windows, a loft, an annexe or a shed is ignored. Each application is saved as it arrives, so stopping part-way keeps what came.
Garages, extensions and house replacements are ignored, and so are pre-application advice and lawful-development
certificates, which don't decide anything. An approved demolition shows as the place's condition; one approved more
than 18 months ago, or a follow-up to an earlier approval (discharging its conditions, an amendment), is a weak lead
because the building has probably gone or is going. `run.bat` switches it on; anywhere else it's off unless you set
`BANDOBUDDY_PLANIT=1` (the Docker image leaves it off; the public site's Deployment sets it), or run it by hand with
`bandobuddy update --source planit`. A pilot sweep found 43 leads in a fortnight across the UK.

It also asks for notices of demolition. Knocking a building down mostly needs only notice to the council, which seldom says
what state it's in, but it's going, so most likely nobody's in it. About 50 a month count: good leads where they say it was
a school, a pub, a church or the like, and weak ones for barns and for buildings on working sites such as power stations.
They don't stand long.

It also keeps every application to convert a house into flats, about 12,000 since 2000: all of them the first
time, in slices of dates small enough for PlanIt's 5,000 a search (a stopped run carries on where it was), then the
fortnight's new ones each run, kept in `planit_conversions.json` in the data folder. A house approved for conversion
into three or more flats, and applied for again a year and a half or more later, never had it done. Golden Hill, at
Belbins near Romsey, was built in 2004 and never lived in: approved for conversion in 2019 and in 2023, and applied
for again in 2025. People revise their plans for houses they still live in, so it's a weak lead on its own, a little
stronger when two approvals have lapsed. A house split in two, or a scheme sent in again a few months on, doesn't
count. These houses (a hundred or so) are looked up again like the ones being done up, in the same 90 a week: in 2026
came an application to knock Golden Hill down and build 57 homes, which makes it a good lead.

### Planning committee reports

Before a planning committee decides an application, an officer writes a report that describes the site, and says
plainly when the building on it stands empty, unfinished or falling down. Golden Hill, near Romsey "was built as a
substantial, single residence but has not been occupied since its construction in 2004"
([Test Valley, 22/00362/FULLS](https://testvalley.moderngov.co.uk/documents/s25119/22_00362_FULLS%20SAPC%20Report%202.pdf)).
No register records that; the report is the only place it's written down.

Most councils in England and Wales publish committee papers with ModernGov, which has a free-text search over every
document it holds. bandobuddy knows 197 councils whose ModernGov search answers (found by asking each of PlanIt's 455
planning authorities' likely ModernGov addresses, then searching each once; 33 more turn searches away and aren't
asked). For each, it asks for planning committee papers using the phrases officers use, such as "has not been occupied
since", "has stood empty", "vacant since", "has been redundant", "poor state of repair", "dilapidated", "boarded up",
"safety fencing" or "partially constructed dwelling", all in one search. It reads only the reports that match (a few hundred kilobytes each, with
[pypdf](https://pypi.org/project/pypdf/)), and keeps the sentence where the phrase is said of the site itself. A
sentence about a neighbour, about who may live there (agricultural ties, holiday lets), quoting a policy or a rule
("will only be permitted where... vacant for 12 months"), asked by a commenter, or saying the buildings have since
been demolished is passed over. Reports are laid out differently from council to council: some label the reference
("APPLICATION NO. 22/00362/FULLS"), others set it on a line of its own above the site and proposal. Where a report
gives the site's grid reference ("Map Ref (E) 480388 (N) 104217"), that places it to the metre; otherwise the place is
found from the site address (the house itself where OpenStreetMap knows it, else the middle of its postcode, from
[postcodes.io](https://postcodes.io)). Each links to the report, open at the page that says so. Burnes Shipyard in
Bosham came to light this way: OpenStreetMap only has its abandoned slipway, and its planning applications say no
more than "demolition of existing buildings", but Chichester's planning officer wrote that "the site has been
redundant for more than twenty years, with the buildings in a poor state of repair with the site enclosed with safety
fencing" (boat building until about 1990, car repairs until 1993).

The first run goes back to 2016, one search per planning committee. After that it asks for the last few weeks'
papers each day, one search per council. Councils are separate websites, so eight are asked at once, each a
request a second. Which reports it has read is kept in `committee_reports.json` in the data folder, so nothing is
read twice. A council that turns a request away is left alone for longer each time, up to four weeks, and the **Data** panel
says how many have: councils increasingly put a check for browsers in front of these sites, which bandobuddy doesn't try to get past.
When a report's address can't be found, what it said is kept and the address looked up again each run for two
months. Reports more than five years old
count for less, and more than ten years old are weak leads, as the building may have been done up or knocked down
since. An empty shop unit or a cleared site is a weak
lead too. Pilots on a dozen councils' last few years of papers found a handful of places each time, among them
Derry's Ebrington Square listed buildings ("vacant since 2002, are in a poor state of repair") and 7/9 London Road,
Widley ("in a state of disrepair and has been unoccupied for some time"). `run.bat` and the public site's Deployment
switch it on; anywhere else set `BANDOBUDDY_COMMITTEES=1`, or run it by hand with
`bandobuddy update --source committees`.

### Land of dissolved companies

When a company is dissolved, whatever it still owned passes to the Crown. Land and buildings nobody wants, the
Treasury Solicitor (or the Duchy of Lancaster's or Cornwall's) disclaims, in a notice in The Gazette giving the
company, its number, the title and the property: about 24,000 since 2008. bandobuddy asks for the freeholds whose
notice mentions a building worth a trip (a chapel, mill, pub, hotel, school, hall, works and the like), about
1,000, and reads each, ten seconds apart as the Gazette's robots.txt asks: about three hours the first time, newest
first, and only what's new after that. Each notice is read once, and its words are kept in `gazette_disclaimers.json` in the data
folder, so a change in how they're read or judged needs nothing asked again. A property is placed by its postcode
(postcodes.io), or failing one by its address (Nominatim, a second apart).

What counts is a building by its own name: "Ebridge Mill, Happisburgh Road, North Walsham", "St. John Rigby School,
Layhams Road, West Wickham". A disclaimed freehold belongs to nobody, so it's a good lead, shown as *Ownerless*.
Leases aren't asked for: a disclaimed lease goes back to the landlord, and is mostly an office suite or a hotel
that's still trading (the odd one that comes along anyway is a weak lead). Not kept: flats, units,
garages and parking spaces, strips of land, rent charges and petrol stations, and houses, since what a dissolved
landlord leaves behind is usually somebody's home. Nor a building word that's only the street's or the village's
("12 Church Street", "26 Swainby Road, Trimdon Station"). It's on by default, like the other registers; run it
by hand with `bandobuddy update --source disclaimers`.

The Land Registry's list of company-owned land (the CCOD), set against Companies House, would find more: land still
registered to a company that's since been dissolved, or that has spent years in liquidation or receivership. It
needs an account and a signed licence from HM Land Registry, and Companies House has no bulk list of dissolved
companies, so each would be confirmed through its API: not done yet.

### Mining overlays

The Mining Remediation Authority's record of **175,000 mine entries** (shafts and adits), past shallow coal
workings and surface mining is published as a map service rather than as data, so those can't be listed or
searched as places. They can be drawn on the map instead: switch them on with the layers button on the
map. Their pictures are only drawn down to zoom 14, and mine entries and surface mining only from zoom 13,
so zoomed in further the zoom-14 pictures are stretched, and zoomed out the app says to zoom in. Coal mining data © Mining Remediation Authority, under the Open Government Licence.

Actual mine and quarry *places* still come from OpenStreetMap, Canmore and Coflein, which do publish
their records as data.

### LiDAR relief

**LiDAR relief** (its own button on the map, above the layers button) shades the shape of the ground from airborne laser surveys, with trees and
buildings taken away, so filled shafts, spoil heaps, tramways, old railway cuttings and earthworks stand out,
including ones in woods. It comes with a **slider**: the map to the left of the line, the LiDAR to the right,
so you can sweep the shape of the ground against the roads and names. Drag the handle (or use the arrow keys on
it); it remembers where you left it. Whichever map style is chosen, layers stack the same way (map style, LiDAR,
then the mining overlays over both). It appears from village level (zoom 12), and tiles you've looked at are
kept for offline like any other.

| Where | From | How |
|---|---|---|
| England | [Environment Agency](https://environment.data.gov.uk/dataset/13787b9a-26a4-4775-8523-806d13af58fc) 1 m composite | Its map service draws the hillshade |
| Scotland | [Scottish Remote Sensing Portal](https://remotesensingdata.gov.scot/) (phases 1-6 and the National LiDAR Programme) | Its map service only colours heights, so it's sent a shading style with each request. Only where Scotland has been surveyed |
| Wales | [Welsh Government](https://datamap.gov.wales/maps/lidar-viewer/) 1 m terrain model, 2020-23 | Published only as one 48 GB cloud-optimised GeoTIFF with no map service, so bandobuddy draws the tiles itself (see below) |

All three are under the Open Government Licence. Northern Ireland isn't included.

**How sharp it gets.** England's finest published LiDAR is now 1 m: the Environment Agency has withdrawn its 50 cm
and 25 cm composites. Wales's is 1 m too. Scotland's is 50 cm in many places and 25 cm on the Outer Hebrides,
which are included, along with Orkney's survey. On phones' high-density screens the England and Scotland services
draw twice the pixels, so that detail isn't smudged, and they're asked for detail down to zoom 19. Welsh tiles
are drawn down to zoom 17 (about 0.7 m a pixel), blending neighbouring heights past the 1 m data so the shading
stays smooth rather than stepped.

**How the Welsh tiles are drawn.** `bandobuddy/lidar.py` reads only the parts of the Welsh Government's file a
map tile needs, with HTTP range requests (the file's zoomed-out copies mean a tile never needs more than a few
hundred kilobytes, however far out you are), shades them the same way as the other two (light from the
north-west at 45 degrees, relief doubled so low banks show), and serves ordinary map tiles at
`/lidar/wales/{z}/{x}/{y}.png`. Standard library only: the file is deflate-compressed 32-bit heights, and the
grid references are converted with Ordnance Survey's own formulas. A tile takes about half a second the first
time; tiles are then kept on disk (up to about 1 GB) and sent with a month's cache lifetime, so Cloudflare and
phones keep them too. Tiles over the sea or England come back empty without reading anything.

### Bring your own records

Not everything worth knowing is open data. The [Defence of Britain archive](https://archaeologydataservice.ac.uk/archives/view/dob/download.cfm)
(about 20,000 20th-century military sites, Royal Observer Corps monitoring posts among them) is a one-off
download rather than a service, and your own notes are your own. Import a file and those places join the map
like any other source:

```bash
bandobuddy import defence-of-britain.kmz          # CSV, GPX, GeoJSON, KML or KMZ
bandobuddy import my-spots.csv --label scouting   # name the set yourself
bandobuddy import --list                          # what's loaded
bandobuddy import --forget scouting               # take a set back out
```

CSV columns are matched by the usual names (`name`/`title`, `lat`/`latitude`, `lng`/`lon`/`longitude`, plus
optional `type`, `notes` and `url`). Records are read the same way as a register: an entry that says
"ROC monitoring post" is military, one that says "colliery" is underground. Imported places stay in your
copy of the database - bandobuddy never fetches or publishes them - so whatever licence came with them is
between you and whoever compiled it.

## How places are described

Each place gets an **icon for what it was** (bunkers and ROC posts, military, mines and quarries, tunnels and caves,
railways, industrial, churches, hospitals and schools, shops and leisure, ruins and castles, houses) and a **condition** taken from its strongest evidence:
*Abandoned*, *Ruin*, *Disused*, *Closed 1987*, *Old workings*, *Old military*, *Former*, *Reused*, and so on. The
evidence itself is shown in plain English, e.g. "OpenStreetMap lists it as a disused hospital" or "Wikipedia
describes it as disused".

Behind the scenes the evidence is weighed to decide which places are worth showing:

| Evidence | Source | Weight |
|---|---|---|
| Tagged abandoned, a ruined building, or an abandoned railway tunnel | OpenStreetMap | strong |
| Tagged disused, an old mine entrance/shaft/quarry, a bunker or pillbox, a former station, or described as "derelict" | OpenStreetMap | medium |
| A closed shop or pub mapped as a single point, or a cave entrance | OpenStreetMap | weak |
| Heritage ruins open to visitors, or brownfield land | OpenStreetMap | weak |
| Marked abandoned/disused/decommissioned, an old mine/quarry/tunnel, or closed on a known date | Wikidata | medium (less if OSM already has it) |
| The Wikipedia intro says disused (up), has a new use or is still in use (down), or was demolished (removed) | Wikipedia | adjusts |
| "Former", "derelict"… in the name, or an explorable building type | Name, type | small boost |

Places with only weak evidence are **weaker leads**: hidden unless you turn on *Show weaker leads* in the filters
(or pass `--include-weak` to `bandobuddy export`). Stronger places win when the map is zoomed out, and are marked
*Strong evidence*.

**Derelict or empty** is on by default under *Best spots only*. The map and list use
`best=1&vacancy=1`. At least one source must carry enough evidence on its own, before bonuses for
the name, building type or nearby records. A closed business, a planned closure, an old military
site or a disclaimed freehold alone won't qualify.

- OpenStreetMap can flag the building directly through lifecycle tags, building condition, use,
  vacancy or a description. A disused shop inside a building is insufficient.
- Wikidata can explicitly describe a site's state of use. Planning reports and applications can
  describe a derelict building. The Scottish survey distinguishes vacant buildings from vacant
  land, and NHS estates returns distinguish wholly unoccupied sites from partly empty ones. A Geograph
  caption can call a building derelict, and Scotland's Buildings at Risk Register says which are vacant.
- At rebuild time, evidence dated more than five years ago is left out of this filter. Undated
  evidence still counts. OpenStreetMap check or survey dates take priority over edit dates.
  A recent edit might just correct a spelling. No result confirms present occupancy.
- Signs of reuse or conflicting current use lower a site's ranking. Visitor reports of habitation,
  conversion or demolition exclude it from both filters while those reports count. Offline copies
  reflect the reports in their last synced index.

The server rebuilds existing records at startup. Refresh OpenStreetMap to pick up previously
skipped tags. Turn off *Derelict or empty* to include historical leads again.

**Best spots only** keeps the wider selection of disused, ruined, at-risk, closed and closing places,
old military sites, caves and underground quarries. It leaves out the following places.

- bare land: brownfield and cleared plots
- capped shafts, spoil heaps and quarry holes
- shop units and kiosks, phone boxes and book swaps
- car parks, pitches, playgrounds, information boards and the like
- unnamed places mapped only as "a structure" or "a ruin", with nothing to say what they are. An unnamed abandoned
  house, disused school or adit still counts, and so does an unnamed bunker, tunnel or military site

Turn it off to see everything again, including *Show weaker leads*. The rules are in `config.BEST`, and the phone's
copy of the map applies the same ones. Changing them counts as a change to the map, so phones fetch it again.

**Filtering by date.** Under *When* in the filters, *Dated* narrows places by their last update: *Last update (any)*, the latest date any of its sources gives (a closure, an edit, a planning decision...), or *Last update (incl. visitor reports)*. Then *within the last* or *more than ... ago*, in days, months or years: "last update more than 5 years ago" finds places no source has said anything about in that time. The phone's copy filters the same way offline.

**A place can have several ways in.** Cave entrances, adits and shafts that belong to a place are listed with it
rather than as pins of their own: one joins a place within 400 m that shares a distinctive part of its name (or of
one of its other names), and an unnamed one joins only what it's right beside. Open a place and each entrance is
on the map and in the list with its distance and direction; Directions goes to the nearest; GPX and KML exports
carry every entrance as its own waypoint. Whether a register record is an entrance comes from what it recorded,
not its name: "Meadow Shaft Lead Mine: Rock-Crusher House" is a building.

**Places answer to all their names.** OpenStreetMap's `alt_name` and `old_name`, Wikidata's aliases, Canmore's own
alternative names and an `alt_name` column in your imports all count, for merging (a record called Bethel Quarry
that says it's also Gripwood Quarry is Gripwood Quarry), for search, and under the name as "Also known as". Where
sources disagree the place takes the name most of them use, and a real name always beats a brownfield address.

**Museums and attractions are weaker leads too**, whatever the evidence says. A register saying a colliery was
there doesn't say it's now the National Mining Museum. So a place inside the outline of something OpenStreetMap
maps as a museum, gallery, visitor attraction, theme park, zoo or heritage railway station, or run by English
Heritage, the National Trust, Cadw or Historic Environment Scotland (or within 40 m of one mapped as a point),
is demoted and its condition says so. That's for houses, castles, gardens and visitor centres: the walking routes, woods,
commons, car parks and benches they also look after say nothing about a bunker in the trees. Wikidata items typed as museums count too. Outlines bigger than 1.5 km, like
a country park, are ignored: they say nothing about one building.

**So are places that have gone.** OpenStreetMap maps demolished things with `demolished:*`, `razed:*` and
`destroyed:*` tags, and building sites as `landuse=construction` or `building=construction`. A place inside one of
those outlines (or within 15 m of one mapped as a point, 40 m if it shares the name) is demoted, its condition is
*Demolished* or *Building site*, and the first reason says so.

## What visitors found

Anyone can say what they found at a place, from fixed choices only. There's no free text, so there's nothing to
moderate:

- **access difficulty**, from 1 (walk in) to 5 (very hard)
- **accessible** or **inaccessible**
- any of a fixed set of **tags**: well preserved, trashed, graffiti, stripped, fire damaged, partly collapsed,
  security on site, cameras, alarmed, sealed up, being demolished, being converted, lived in (`config.REPORT_TAGS`)

A place shows what its reports add up to: the average difficulty, how many of those who said found it accessible,
and for every tag how many of its reports gave it ("Trashed: 3 of 5"), each with a bar. Reports older than three years drop out (`config.REPORT_YEARS`). Hovering a
place gives it in brief ("access 2.7/5 · got in 4/5 · trashed 3/5"). Each time a place is marked accessible or
inaccessible it goes in its **access history** with the day, so you can see when it was last open and when it was
sealed up. The latest report counts towards the place's *Last update*. Places you've reported on carry a small
blue clipboard on their pin and in the list. The phone keeps its own list of them, and on opening asks the server
which places its id has reported on, which only that id can tell.

Each device has one report per place, which it can change or remove; removing it also takes its marks out of the
history. Devices aren't identified: the app gives itself a random id, and the server keeps a different hash of it for
each place, so one device's visits can't be linked. No addresses are kept. Reporting is the one thing a read-only
public copy (`BANDOBUDDY_PUBLIC`) accepts from visitors, at most 30 reports an hour from one address
(`config.REPORTS_PER_HOUR`).

## Data and credits

- Places come from © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors (ODbL), [Wikidata](https://www.wikidata.org) (CC0) and [Wikipedia](https://en.wikipedia.org) (CC BY-SA).
- Photos come from [Panoramax](https://panoramax.fr) (CC BY-SA). Search uses [Nominatim](https://nominatim.org).
- *Getting there* (the nearest public right of way, other paths, parking, and anything mapped as private right
  beside a place) is asked of OpenStreetMap's [Overpass API](https://overpass-api.de) for a few hundred metres
  around a place when someone opens it, one request at a time and cached for a week.
- Map tiles come from OpenStreetMap and OpenTopoMap, plus Esri imagery (free to use, not open data). LiDAR relief
  comes from the Environment Agency, the Scottish Government and the Welsh Government (Open Government Licence).
- Closed care homes and hospitals, the MOD's disposals and empty NHS sites contain public sector information
  from the Care Quality Commission, the Ministry of Defence and NHS England, licensed under the Open Government
  Licence v3.0. Photo captions are © Geograph Britain and Ireland's contributors, CC BY-SA 2.0. The Buildings at Risk
  Register contains Historic Environment Scotland and OS data © Historic Environment Scotland and Crown Copyright and
  database right, licensed under the Open Government Licence v3.0. The Historical Railways Estate list is published by National Highways.
- Planning committee reports are quoted a sentence at a time from councils' own papers, with a link to each.
  Postcodes are located with [postcodes.io](https://postcodes.io) (ONS data, OGL).
- The app queries these community services politely: one Wikidata query at a time with pauses, Nominatim at most once a second, and repeat look-ups cached.

## Limitations

- **Only as good as the open data.** A site nobody has tagged or described won't appear. Local registries and urbex forums know far more, but aren't open data.
- **Closed high-street units** from OpenStreetMap can be noise, so they're hidden as weaker leads unless you turn them on.
- **Busy upstream services.** Wikidata can be busy; the crawl pauses and resumes rather than failing.

## Development

```bash
python -m unittest discover -s tests -t .
```

Layout:

- `bandobuddy/osm.py` · `extract.py`: the OpenStreetMap extract, and each day's changes to it
- `bandobuddy/opendata.py` · `registers.py` · `geograph.py` · `committees.py` · `gazette.py`: the open registers, and how their records are judged
- `bandobuddy/seen.py`: what each source looked like last time, so a daily look is cheap
- `bandobuddy/wikidata.py`: the Wikidata crawl and Wikipedia intros
- `bandobuddy/sites.py` · `scoring.py`: merging and scoring
- `bandobuddy/updater.py`: scheduled, resumable updates
- `bandobuddy/store.py`: SQLite
- `bandobuddy/webapp.py` · `app.html`: the server and map UI

## Be sensible

A place being on this map doesn't mean you can go in. Check who owns it, stay off anything posted or secured, and don't go alone.
