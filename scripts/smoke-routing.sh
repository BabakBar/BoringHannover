#!/usr/bin/env bash
# Routing contract for the production nginx config.
#
# Guards the regression that caused the Search Console "Alternate page with
# proper canonical tag" report: an SPA-style fallback served the homepage with
# HTTP 200 for every unknown URL, so expired /special/ pages looked to Google
# like duplicates of "/".
#
# Usage: scripts/smoke-routing.sh          (builds web/dist if missing)
#        scripts/smoke-routing.sh --no-build
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Derive the nginx image from the production Dockerfile so the smoke test can
# never drift from what actually serves the site.
IMAGE="$(grep -oE '^FROM nginx:[^ ]+' "$REPO_ROOT/Dockerfile.web" | head -1 | cut -d' ' -f2)"
CONTAINER="boringhannover-smoke-$$"
# A user-defined network gives nginx the Docker resolver its config names, as
# in production, and lets a forged analytics upstream answer for its hostname.
NETWORK="boringhannover-smoke-$$"
FORGED="boringhannover-smoke-forged-$$"
FORGED_DIR="$(mktemp -d)"
PORT="${SMOKE_PORT:-18099}"
FAILED=0

cleanup() {
  docker rm -f "$CONTAINER" "$FORGED" >/dev/null 2>&1 || true
  docker network rm "$NETWORK" >/dev/null 2>&1 || true
  rm -rf "$FORGED_DIR"
}
trap cleanup EXIT

if [[ "${1:-}" != "--no-build" && ! -f "$REPO_ROOT/web/dist/index.html" ]]; then
  echo "==> Building web/dist"
  (cd "$REPO_ROOT/web" && bun run build)
fi

if [[ ! -f "$REPO_ROOT/web/dist/index.html" ]]; then
  echo "ERROR: web/dist/index.html missing; build the site first" >&2
  exit 1
fi

docker network create "$NETWORK" >/dev/null

echo "==> Starting a forged analytics upstream with a self-signed certificate"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=umami.fabriktakt.com" \
  -addext "subjectAltName=DNS:umami.fabriktakt.com" \
  -keyout "$FORGED_DIR/key.pem" -out "$FORGED_DIR/cert.pem" 2>/dev/null
cat >"$FORGED_DIR/default.conf" <<'CONF'
server {
    listen 443 ssl;
    ssl_certificate /forged/cert.pem;
    ssl_certificate_key /forged/key.pem;
    return 200 "forged\n";
}
CONF
chmod a+r "$FORGED_DIR"/*
docker run -d --name "$FORGED" --network "$NETWORK" --network-alias umami.fabriktakt.com \
  -v "$FORGED_DIR:/forged:ro" \
  -v "$FORGED_DIR/default.conf:/etc/nginx/conf.d/default.conf:ro" \
  "$IMAGE" >/dev/null

echo "==> Starting $IMAGE on :$PORT"
docker run -d --name "$CONTAINER" --network "$NETWORK" -p "$PORT:8080" \
  -v "$REPO_ROOT/nginx.conf:/etc/nginx/conf.d/default.conf:ro" \
  -v "$REPO_ROOT/nginx:/etc/nginx/site:ro" \
  -v "$REPO_ROOT/web/dist:/usr/share/nginx/html:ro" \
  "$IMAGE" nginx -g 'load_module modules/ngx_http_js_module.so; daemon off;' >/dev/null

ready=0
for _ in $(seq 1 30); do
  if curl -fsS -o /dev/null "http://127.0.0.1:$PORT/health" 2>/dev/null; then
    ready=1
    break
  fi
  sleep 1
done
if [[ "$ready" -ne 1 ]]; then
  echo "ERROR: nginx did not become ready on :$PORT" >&2
  docker logs "$CONTAINER" 2>&1 | tail -20 >&2
  exit 1
fi

# Pinned to 127.0.0.1 (not "localhost", which also resolves to ::1) and
# tolerant of transport blips: a failed curl must be reported as a failed
# assertion, never abort the run under `set -e`.
BASE="http://127.0.0.1:$PORT"
CURL=(curl -s --retry 2 --retry-connrefused --max-time 10)

# expect <path> <status> [description]
expect() {
  local path="$1" want="$2" desc="${3:-}"
  local got
  got="$("${CURL[@]}" -o /dev/null -w '%{http_code}' "$BASE$path" || echo 000)"
  if [[ "$got" == "$want" ]]; then
    printf '  ok    %-34s %s\n' "$path" "$got"
  else
    printf '  FAIL  %-34s got %s, want %s %s\n' "$path" "$got" "$want" "$desc"
    FAILED=1
  fi
}

# expect_redirect <path> <expected Location>
expect_redirect() {
  local path="$1" want="$2"
  local got
  got="$("${CURL[@]}" -o /dev/null -D - "$BASE$path" 2>/dev/null \
    | awk 'tolower($1)=="location:"{print $2}' | tr -d '\r' || true)"
  if [[ "$got" == "$want" ]]; then
    printf '  ok    %-34s -> %s\n' "$path" "$got"
  else
    printf '  FAIL  %-34s Location %s, want %s\n' "$path" "${got:-<none>}" "$want"
    FAILED=1
  fi
}

# expect_security_headers <path> <status>: every response carries the shared
# security headers exactly once, whichever location answered it, and at most
# one Cache-Control.
expect_security_headers() {
  local path="$1" want="$2"
  local headers got csp count header directive problems=()
  # One attempt: curl --retry repeats a 502 and dumps every attempt's headers.
  headers="$(curl -s --max-time 10 -o /dev/null -D - "$BASE$path" 2>/dev/null | tr -d '\r' || true)"
  got="$(awk 'NR==1{print $2}' <<<"$headers")"
  [[ "$got" == "$want" ]] || problems+=("status ${got:-none}, want $want")
  for header in x-frame-options x-content-type-options referrer-policy content-security-policy; do
    count="$(grep -ci "^$header:" <<<"$headers" || true)"
    [[ "$count" == 1 ]] || problems+=("$header x$count")
  done
  count="$(grep -ci '^cache-control:' <<<"$headers" || true)"
  [[ "$count" -le 1 ]] || problems+=("cache-control x$count")
  grep -qi '^x-xss-protection:' <<<"$headers" && problems+=("deprecated x-xss-protection")
  csp="$(grep -i '^content-security-policy:' <<<"$headers" || true)"
  for directive in "base-uri 'self'" "form-action 'self'" "frame-ancestors 'self'"; do
    grep -qF "$directive" <<<"$csp" || problems+=("CSP lacks $directive")
  done
  if [[ ${#problems[@]} -eq 0 ]]; then
    printf '  ok    %-34s %s, headers once\n' "$path" "$got"
  else
    printf '  FAIL  %-34s %s\n' "$path" "$(IFS=';'; echo "${problems[*]}")"
    FAILED=1
  fi
}

echo "==> Unknown routes must 404, never fall back to the homepage"
expect /does-not-exist/ 404
expect /special/expired-occasion/ 404 "expired occasion must not 200"
expect /404.html 404 "the 404 page itself must not be indexable as 200"

echo "==> Real pages still resolve"
expect / 200
expect /impressum/ 200
expect /kontakt/ 200
expect /special/ 200
expect /sitemap.xml 200
expect /robots.txt 200
expect /health 200

echo "==> One URL per page: redirect to the canonical trailing-slash form"
expect /impressum 301
expect_redirect /impressum /impressum/
expect_redirect '/impressum?a=1&b=2' '/impressum/?a=1&b=2'

echo "==> Redirects stay relative so the internal :8080 never leaks"
redirect_headers="$("${CURL[@]}" -o /dev/null -D - "$BASE/impressum" 2>/dev/null || true)"
if grep -qi '^location:.*8080' <<<"$redirect_headers"; then
  echo "  FAIL  Location header leaked the container port"
  FAILED=1
else
  echo "  ok    no port leak in Location"
fi

echo "==> Dead config files are not served"
expect /_headers 403

echo "==> Assets are untouched by the redirect rule"
css="$(grep -o '/assets/[A-Za-z0-9._-]*\.css' "$REPO_ROOT/web/dist/index.html" | head -1)"
[[ -n "$css" ]] && expect "$css" 200 "hashed asset"

# Share posters live outside /special/, where the lifecycle guard 404s every
# path that is not a detail page or a dated calendar file.
echo "==> Share posters are served as cacheable PNGs"
poster="$(cd "$REPO_ROOT/web/dist" && find occasion-posters -name '*.png' 2>/dev/null | head -1)"
if [[ -z "$poster" ]]; then
  echo "  skip  no occasion in the data, so no poster was built"
else
  poster_headers="$("${CURL[@]}" -o /dev/null -D - "$BASE/$poster" 2>/dev/null || true)"
  if grep -qE '^HTTP/[0-9.]+ 200' <<<"$poster_headers" \
    && grep -qi '^content-type: image/png' <<<"$poster_headers" \
    && grep -qi '^cache-control: public' <<<"$poster_headers"; then
    printf '  ok    %-34s 200 image/png, public\n' "/$poster"
  else
    printf '  FAIL  %-34s not a cacheable 200 image/png\n' "/$poster"
    FAILED=1
  fi
fi

echo "==> Every location sends the security headers once"
expect_security_headers / 200
expect_security_headers /impressum/ 200
expect_security_headers /impressum/index.html 200
[[ -n "$css" ]] && expect_security_headers "$css" 200
expect_security_headers /does-not-exist/ 404
expect_security_headers /health 200
# The forged upstream presents a certificate no public CA signed. A 200 here
# means nginx stopped verifying the analytics upstream, which runs as this origin.
echo "==> The analytics proxy refuses an upstream it cannot verify"
expect_security_headers /s/t.js 502
expect_security_headers /s/api/send 502
# A 502 alone would also follow an unreachable upstream, so require the cause.
if docker logs "$CONTAINER" 2>&1 | grep -q 'upstream SSL certificate verify error'; then
  echo "  ok    nginx rejected the forged certificate"
else
  echo "  FAIL  the 502 was not a certificate rejection"
  docker logs "$CONTAINER" 2>&1 | grep -i upstream | tail -3
  FAILED=1
fi

# The contact form loads Turnstile's script and challenge frame from Cloudflare;
# a CSP without both leaves the form unable to send.
echo "==> The CSP lets the contact form load Turnstile"
csp="$("${CURL[@]}" -o /dev/null -D - "$BASE/kontakt/" 2>/dev/null | grep -i '^content-security-policy:' || true)"
if grep -q "script-src 'self' 'unsafe-inline' https://challenges.cloudflare.com;" <<<"$csp" \
  && grep -q "script-src-elem 'self' 'unsafe-inline' https://challenges.cloudflare.com;" <<<"$csp" \
  && grep -q "frame-src 'self' https://challenges.cloudflare.com;" <<<"$csp"; then
  echo "  ok    Turnstile allowed in script-src, script-src-elem and frame-src"
else
  echo "  FAIL  /kontakt/ CSP does not allow Turnstile: ${csp:-<no CSP header>}"
  FAILED=1
fi

# The about dialog is a native <dialog>, centred by the UA stylesheet's
# `margin: auto`. Tailwind v4's Preflight resets `margin: 0` on every element,
# which pinned it to the top-left corner until Header.astro put the centring
# back. Assert on what nginx actually serves, so the rule cannot be lost in a
# refactor or dropped somewhere between the source and the bundle.
echo "==> The about dialog keeps the margin that centres it"
# Read the body into a variable and match with a here-string. Piping curl into
# `grep -q` looks equivalent but is not: grep exits at the first match, curl
# then fails to write (exit 23), and `pipefail` reports that as the pipeline's
# status — so a *matching* page would be read as a failure.
home_html="$("${CURL[@]}" "$BASE/" || true)"
if grep -qE 'about-dialog\[data-astro-cid-[a-z0-9]+\]\{[^}]*margin: ?auto' <<<"$home_html"; then
  echo "  ok    about dialog centred"
else
  echo "  FAIL  about dialog lost margin:auto; it will render in the top-left corner"
  FAILED=1
fi

if [[ "$FAILED" -ne 0 ]]; then
  echo "SMOKE FAILED" >&2
  exit 1
fi
echo "All routing checks passed."
