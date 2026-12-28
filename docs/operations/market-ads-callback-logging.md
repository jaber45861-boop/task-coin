# MARKET ads callback — access-logging exemption (deployment note)

Status: **documentation only.** No Nginx/VPS configuration is changed
by the MARKET pull requests. Apply the rule below on the production
host when (and only when) a MARKET ad network is enabled there.

## Why

`GET /api/market/ads/callback/adsun` authenticates with a shared
secret carried in the query string (`?key=...`, Adsun Reward URL
style — the same pattern the existing EGP callback
`/api/adsun/reward` uses). Standard access logs record the full
request line, which would persist the secret to disk on every
callback. The application itself never logs query strings or
presented secrets (stable rejection codes only); the serving layer
must do the same.

## Required rule (shape only — adapt to the actual server block)

Exclude this path prefix from access logging entirely. Example
shape for Nginx, to be merged into the existing server block
(upstream unchanged):

```nginx
location /api/market/ads/callback/ {
    access_log off;
    # existing proxy_pass / upstream settings stay as they are
}
```

For other servers use the equivalent: do not write an access-log
line for requests under `/api/market/ads/callback/`.

## Scope

- Only the callback prefix needs the exemption. The rest of
  `/api/market/*` (Mini App API, initData-authenticated) and all
  existing paths keep their current logging. In particular the
  existing Adsun EGP callback keeps its current handling — this
  note changes nothing about it.
- Error logging for the path may stay enabled: application log
  lines for this route carry stable codes/outcomes only, never
  query strings, secrets or signatures.
- Until the owner enables a MARKET ad network in production (admin
  enables the network row and configures its secret env var), no
  external traffic is expected on this path.
