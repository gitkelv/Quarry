<p align="center">
  <img src="docs/logo-animated.gif" alt="Quarry" width="700" />
</p>

# Quarry

**A creator's personal agent that lives on a Fly.io Sprite.**
Your audience already told you what to make. Quarry reads it back, ranked, with receipts — then
rewrites your hook into the shapes that are working in your niche this week.

Built for **Fly.io Hacksgiving 2026** (Nov 23–29).

| | |
|---|---|
| Site | the Sprite's URL, `/` |
| Dashboard | `/app` |
| API docs | `/docs` |
| Health + connector proof | `/healthz` |
| Public try-it | `POST /try` — no auth, rate limited |

---

## What it looks like

The public page, and the try-it panel running a real paste — eighteen comments from a
fitness channel, grouped into the four videos the audience actually asked for.

![Quarry — the public page](docs/01-hero.png)

![Quarry — a real run](docs/02-try-it.png)

Every row traces back to the comments it came from, so the label can be checked against
the evidence rather than taken on trust.

![What Quarry does](docs/03-bento.png)

![No credentials on the machine](docs/04-zero-keys.png)

---

## What it does

**The demand queue (the product).** Scrapes the comments on your channels *and* your closest rivals', groups them by what they are actually asking for — not by keyword, so "how do you cut this fast" and "whats your editing workflow" land in the same request — and ranks the groups by how many *distinct people* asked. Each row carries the quotes that prove the request is real, so nothing is taken on the model's word.

**Hook Lab (the edge).** Derives the recurring *structural* patterns behind hooks that performed in your niche — a number dropped early, a flat contradiction, a diagnosis — then rewrites your draft into each one and scores all of them against a fixed rubric.

The Sprite's disk is the agent's memory. A comment is embedded once, ever. The second run of the day scrapes nothing new and spends nothing on embeddings, and a request that resurfaces next month rejoins the group it joined before instead of being presented as new.

## How it meets the hackathon requirements

| Requirement | How |
|---|---|
| Runs on a Sprite | A `sprite-env` service on port 8080. Sleeps when idle; the proxy wakes it in 1–2s on the next request. State lives in SQLite on the Sprite's durable filesystem. |
| Uses ≥1 Sprites connector | **Two.** **Ollama Cloud** for reasoning and embeddings, **Apify** for the scrapes. |
| Built during Hacksgiving week | Nov 23–29, 2026. |

### Zero credentials on the machine

Every provider call goes to:

```
https://api.sprites.dev/v1/gateway/<provider>/<connection_id>/<path>
```

with **no `Authorization` header**. The gateway identifies the calling Sprite from Fly.io's request signature, checks the connector's deny-by-default access policy, and attaches the stored credential before forwarding. The agent only ever knows a connection ID and a URL.

`GET /healthz` reports `auth_header_sent: false` and `credentials_on_disk: false` next to a live gateway call, so the claim is checkable rather than asserted.

Connection IDs are **discovered at boot** from `GET /v1/gateway/list`, which returns each connected provider's `gateway_base_url`. Nothing is hardcoded, so rotating a connector or changing a provider slug does not touch the code. Pin `OLLAMA_CONNECTION_ID` / `APIFY_CONNECTION_ID` only to skip discovery.

One consequence worth knowing: **gateway calls only work from inside a running Sprite.** The same call from a laptop or from CI returns 401. That is the design working, not a bug.

---

## Anyone can test it

`POST /try` lets a visitor paste their own comments and run the real pipeline — the same
grouping, scoring and receipts the owner's queue uses. It is open on purpose and safe to
leave open:

- **No scraping.** The input is the paste, so no Apify actor runs and no platform rate limits
  are touched. The only cost is one embedding batch and one labelling call.
- **No storage.** It never opens the owner's database. The run is in memory and is discarded,
  so visitors cannot see each other's pastes or pollute your queue.
- **Capped three ways.** Per visitor per hour, globally per hour, and globally per day. The
  daily ceiling is the one that bounds the bill; tune all three in `.env`.

Turn it off entirely with `PUBLIC_TRY_ENABLED=0`. Watch usage at `GET /try/status`.

What it is *not* is multi-tenancy: there are no accounts, and the scraping side still belongs
to whoever owns the Sprite. A visitor brings their own comments rather than their own channel.

## Brand

One place to change the look: `app/web/brand.css`. Warm limestone paper, graphite ink, and a
single mineral accent — the seam. Lora for display, Inter for UI, JetBrains Mono for data, each
with a system fallback so the pages still read correctly if the font CDN is unreachable. The mark is a speech bubble cut away to show rock strata, with the seam running through what
the audience is saying, in `site/static/logo.svg` (`logo-mono.svg` inherits `currentColor`
for dark backgrounds, and `docs/logo-mark.png` is the square version). The mark animates itself
on — the outline draws, then the strata slide out from the left — rendered to
`docs/logo-animated.gif` and `docs/logo-mark-animated.gif` from the `LogoAnim` compositions in
the film project.

## Hosting

Two pieces, deliberately split:

| Piece | Where | Why |
|---|---|---|
| `site/` — the public page | Cloudflare Pages | Static, fast, free, custom domain |
| `app/` — dashboard, API, `/try` | the Sprite | Connector calls are only authorised from inside a Sprite |

A request from Cloudflare's edge is not a Sprite, so the gateway would answer it with a 401.
That is why the working surface stays on the Sprite and only the marketing page moves.

**The Sprite URL appears in exactly two places**, and both need editing once:

1. `site/_redirects` — sends `/app`, `/docs`, `/healthz` to the Sprite
2. `site/index.html` — the `quarry-api` meta tag, which the try-it panel calls directly

The meta tag is separate from the redirects because a CORS preflight cannot follow a redirect,
so that one call has to go straight to the origin. Add your Pages domain to `CORS_ORIGINS` in
`.env` or the browser will refuse the response.

See `site/README.md` for the deploy command.

## Setup

### 1. Create the Sprite

```bash
curl -fsSL https://sprites.dev/install.sh | sh
sprite login
sprite create quarry
sprite use quarry
```

### 2. Add the connectors

Fly dashboard → your org → **Connectors** → **Add connection**:

- **Ollama Cloud** — paste an API key from `ollama.com`. (This is Ollama *Cloud*, not a server on your laptop.)
- **Apify** — paste a token with access to the actors and datasets you need.

Then on each connector's page, under **Access Configuration**, set **Name Prefix** to `quarry`. Connectors are **deny-by-default**: one with no policy refuses every Sprite, including yours.

### 3. Deploy

```bash
sprite exec -- git clone <your-repo-url> /root/quarry
sprite exec -- bash -c "cd /root/quarry && bash scripts/bootstrap.sh"
sprite exec -- bash -c "cd /root/quarry && nano .env"     # set channels, niche, token
sprite exec -- bash -c "cd /root/quarry && bash scripts/service.sh"
sprite config update --url-auth public
sprite info                                               # your public URL
```

`bootstrap.sh` installs dependencies and prints the gateway listing so you can confirm both connectors resolved before you start.

### 4. Use it

Open the Sprite URL. Paste your `AGENT_OWNER_TOKEN` when prompted, hit **Run the mine**, then **Relearn patterns**.

---

## Configuration

Copy `.env.example` to `.env`. **No provider API keys belong in it** — the gateway holds those. Set these:

| Variable | What it is |
|---|---|
| `OWN_CHANNELS` | Your channel/profile URLs, comma-separated |
| `RIVAL_CHANNELS` | The creators you're measured against |
| `NICHE` | e.g. `short-form video editing` — steers labelling and pattern extraction |
| `AGENT_OWNER_TOKEN` | Guards every write route. Change it. |
| `APIFY_COMMENTS_ACTOR` | Apify Store actor for your platform's comments |
| `APIFY_TOPPOSTS_ACTOR` | Apify Store actor for top posts in the niche |
| `CLUSTER_THRESHOLD` | Cosine threshold for "same request". `0.72` suits real embeddings |
| `MOCK_SCRAPE` | `1` serves `fixtures/` instead of calling Apify |
| `MOCK_LLM` | `1` runs clustering offline, output marked `[offline]` |

### Picking Apify actors

The defaults are placeholders. Choose one actor per platform from the Apify Store and set the two actor variables. `agent/scrape.py` normalises the common field names (`text`/`comment`/`commentText`, `likes`/`likeCount`/`voteCount`, …) so swapping actors does not mean touching the pipeline. If your actor needs a different input shape, `_actor_input()` in `mine.py` and `hooklab.py` is the only place to change.

Actors cost money per run and have rate limits. Everything scraped is cached in SQLite, so re-demoing costs nothing.

### Demo-safe modes

`MOCK_SCRAPE=1` and `MOCK_LLM=1` let the whole pipeline run with no network at all — useful on a laptop, where gateway calls correctly 401, and as insurance if a provider is slow mid-demo. Offline labels are prefixed `[offline]` so stand-in output is never mistaken for model output. The offline embedder is lexical, not semantic, so it needs a much lower `CLUSTER_THRESHOLD` (≈`0.18`) and will occasionally merge unrelated comments. That is the stand-in's limitation; real embeddings at `0.72` group cleanly.

---

## API

| Route | Auth | What |
|---|---|---|
| `GET /` | — | Dashboard |
| `GET /healthz` | — | Liveness, connector status, the no-credentials proof |
| `GET /connectors` | — | What the gateway resolved, and how |
| `GET /mine/queue` | — | Ranked demand queue with receipts |
| `GET /mine/queue/{id}` | — | Every comment in one group |
| `GET /hooklab/patterns` | — | Current winning hook shapes |
| `GET /state` | — | Counts and recent events |
| `POST /mine/run` | token | Scrape → embed new only → cluster → label |
| `POST /mine/rebuild` | token | Re-cluster what's stored. No scraping, no embedding spend |
| `PATCH /mine/queue/{id}` | token | `open` / `queued` / `done` / `ignored` |
| `POST /hooklab/refresh` | token | Scrape top posts, re-derive patterns |
| `POST /hooklab/rewrite` | token | Draft in; three rewrites and scores out |

Write routes take the token in an `X-Agent-Token` header. One job runs at a time; a second concurrent request gets `409`.

Interactive docs at `/docs`.

---

## Layout

```
app/
  main.py        FastAPI surface, owner-token guard, single-job lock
  config.py      environment only; no secrets
  web/index.html the public site  (served at /)
  web/app.html   the dashboard    (served at /app)
  web/brand.css  the Quarry design system, shared by both
  web/logo.svg   the mark
agent/
  connectors.py  gateway discovery + calling. No Authorization header, ever
  llm.py         Ollama Cloud: chat, JSON chat, embeddings
  scrape.py      Apify actor runs + per-platform field normalisation
  store.py       SQLite: comments, clusters, posts, patterns, events
  vectors.py     cosine + centroid, dependency-free
  mine.py        Comment Mine pipeline
  hooklab.py     Hook Lab pipeline
  offline.py     stand-ins used when MOCK_LLM=1
scripts/
  bootstrap.sh   install deps, verify connectors
  service.sh     register the sprite-env service
  demo.sh        exercise every route
fixtures/        synthetic data for MOCK_SCRAPE=1
```

## Scheduling

A Sprite asleep runs no timers, so an in-process scheduler only fires while the Sprite happens to be awake. For a dependable daily mine, poke the URL from outside — a GitHub Actions cron hitting `POST /mine/run` with the owner token is enough, and the request itself wakes the Sprite.

## Known limits

- Clustering is greedy single-pass, so comment order has a small effect on group boundaries. Good enough at this scale; k-means on the stored vectors would be the upgrade.
- When a new comment joins a group from an earlier run, the centroid is recomputed from the new members only, so long-lived groups drift slowly.
- Only the top `MAX_LABELLED_CLUSTERS` groups get a model-written title. The rest are scored and stored but unlabelled, which is what keeps cost flat as the archive grows.
- Hook Lab scores are model judgements against a fixed rubric. They are useful for comparing rewrites in one run, not as an absolute measure.

## Credits

Built by [@gitkelv](https://github.com/gitkelv) for Fly.io Hacksgiving 2026.
