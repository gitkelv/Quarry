# Quarry — the public site

Static. Deploys to Cloudflare Pages. No build step: what is in this folder is what ships.

```
site/
  index.html        the page
  static/           brand.css, logo.svg, logo-mono.svg
  _redirects        sends /app, /docs, /healthz to the Sprite
  _headers          caching and security headers
```

## Before you deploy

Open `_redirects` and replace `quarry-CHANGEME.sprites.app` with your own Sprite host
(`sprite info` prints it). Those six lines are the only place the Sprite URL appears, which
is why the HTML can keep using plain relative links.

## Deploy

```bash
npx wrangler pages deploy site --project-name=quarry
```

Or connect the repo in the Cloudflare dashboard: **Workers & Pages → Create → Pages →
Connect to Git**, build command empty, output directory `site`.

## Custom domain

Cloudflare dashboard → your Pages project → **Custom domains** → add the domain. If the
domain's nameservers are already on Cloudflare the DNS record is created for you and the
certificate is issued automatically.

## Why the dashboard is not here

Sprites connector calls carry no credentials of their own — the gateway authorises them by
recognising the calling Sprite. A request from Cloudflare's edge is not a Sprite, so it gets
a 401. The dashboard therefore has to run where the agent runs. The split is deliberate: a
fast static page anyone can reach, and a private working surface behind it.
