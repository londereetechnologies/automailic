# Castle & Compass Content Hub (hosted MCP server + OAuth 2.1)

The agency's **hosted CMS**: client-ready articles (a blurb per resort, first-timer tips,
when-to-go guidance, copy for every current offer), an image library, and a place to publish
finished documents. Unlike the stdio tools in `../servers/`, it stands in for a SaaS product
the agency signs into over the internet. It is an MCP server on streamable HTTP, protected
exactly as the [MCP Authorization spec](https://modelcontextprotocol.io/specification/2025-06-18/basic/authorization)
describes.

Its job in this repo is to let an MCP client's OAuth sign-in (automailic, Claude Code, the MCP
Inspector, the `mcp` SDK) be developed and tested end to end, offline. OpenID Connect and a
`whoami` tool let the client show *which account* is connected. Everything is in memory, so a
restart forgets clients, tokens and published documents, and generates a new signing key.
All content is fictional.

| file | what |
|---|---|
| `content_hub.py` | settings, HTTP routes, the `/mcp` bearer gate, the MCP tools, `create_app`, `serve_in_thread`, CLI |
| `oauth.py` | the authorization server, transport-free: clients, codes, grants, tokens, id_tokens, UserInfo |
| `../agency_tools/content_data.py` | seed articles, images (rendered from `illustrations.py`), search |

## Run it

```bash
.venv/bin/python demo/travel_agency/hosted/content_hub.py --port 8765                 # consent screen in the browser
.venv/bin/python demo/travel_agency/hosted/content_hub.py --port 8765 --auto-approve  # no clicks: redirect straight back
.venv/bin/python demo/travel_agency/hosted/content_hub.py --port 8765 --token-ttl 30  # exercise refresh quickly
.venv/bin/python demo/travel_agency/hosted/content_hub.py --port 8765 \
    --no-dcr --client-id automailic-dev --client-secret s3cret                        # "developer console" credentials only
```

Point the MCP client at **`http://127.0.0.1:8765/mcp`** and nothing else. It finds the rest
through the 401 challenge. Use `127.0.0.1`, not `localhost`: resource indicators are compared
exactly, and the server's canonical URI is the one printed at startup (`--public-url` changes it).

| flag | default | effect |
|---|---|---|
| `--host` / `--port` | `127.0.0.1` / `8765` | bind address; `--port 0` picks a free port |
| `--public-url URL` | `http://HOST:PORT` | externally visible base (issuer, resource, links), e.g. behind a tunnel |
| `--auto-approve` | off | skip the consent screen; `/authorize` redirects immediately with a code |
| `--token-ttl SECONDS` | `3600` | access-token lifetime |
| `--refresh-token-ttl SECONDS` | 30 days | refresh-token lifetime (`0` = never expires) |
| `--no-dcr` | off | no `/register` and no `registration_endpoint`; only the pre-registered client works |
| `--client-id` / `--client-secret` | none | a pre-registered client; with a secret it is confidential (accepts `client_secret_basic` **or** `client_secret_post`), without one it is public |
| `--client-name` | `Pre-registered app (<id>)` | its name on the consent screen |
| `--redirect-uri URI` (repeatable) | any loopback URI | its registered redirect URIs |
| `--no-rotate-refresh-tokens` | rotation on | refresh returns the *same* refresh token, which stays valid |
| `--log-level` | `info` | `info` shows requests plus OAuth events (registrations, grants, reuse detection) |

## Endpoints

| endpoint | spec | notes |
|---|---|---|
| `GET /.well-known/oauth-protected-resource/mcp` and `GET /.well-known/oauth-protected-resource` | RFC 9728 | `{"resource": "<base>/mcp", "authorization_servers": ["<base>"], "scopes_supported": ["content.read","content.write"], "bearer_methods_supported": ["header"], "resource_name": "Castle & Compass Content Hub"}` |
| `GET /.well-known/oauth-authorization-server` (alias `/.well-known/openid-configuration`) | RFC 8414 + OIDC Discovery | issuer = `<base>` (no trailing slash), `registration_endpoint` only with DCR on, `code_challenge_methods_supported: ["S256"]`, `authorization_response_iss_parameter_supported: true`, `scopes_supported: ["content.read","content.write","openid","email","profile"]`, `userinfo_endpoint`, `jwks_uri`, `id_token_signing_alg_values_supported: ["RS256"]`, `subject_types_supported: ["public"]`, `claims_supported` |
| `GET /.well-known/jwks.json` | RFC 7517 | the public half of the RS256 id_token key (`kid` = its RFC 7638 thumbprint) |
| `GET` or `POST /userinfo` | OIDC Core §5.3 | bearer token in the header; `{sub, email, email_verified, name}`, limited to the granted scopes |
| `POST /register` | RFC 7591 | JSON in; `201` with `client_id`, `client_id_issued_at` and the echoed metadata, plus `client_secret` + `client_secret_expires_at: 0` unless `token_endpoint_auth_method` is `none` |
| `GET /authorize` | OAuth 2.1 + PKCE + RFC 8707 + RFC 9207 | consent screen (or immediate redirect with `--auto-approve`) |
| `POST /authorize/decision` | | the consent form: `nonce` plus `decision` (`allow` or `deny`) |
| `POST /token` | RFC 6749 / OAuth 2.1 | `authorization_code` and `refresh_token` grants, form-encoded |
| `POST /revoke` | RFC 7009 | access or refresh tokens |
| `/mcp` (POST, GET, DELETE) | MCP streamable HTTP | requires `Authorization: Bearer …` on every request |
| `GET /assets/<asset_id>.jpg\|png` | | public image downloads (the `image_urls` of articles) |
| `GET /published/<doc_id>` | | public download of a published document |
| `GET /` | | a landing page listing the above |

### Authorization server behavior

- **Scopes:** `content.read` (search, articles, images) and `content.write` (publish).
  `content.write` implies `content.read`. The OpenID Connect scopes `openid`, `email` and
  `profile` are listed in the AS metadata only; the resource metadata keeps its own two. An
  authorization request without `scope` gets the client's registered `scope`, else
  `content.read`. A registered scope is a default, not a ceiling, because MCP step-up asks for
  more scope later.
- **Registration:** `redirect_uris` is required. Each must be `https`, or `http` on a loopback
  host (`127.0.0.1`, `[::1]`, `localhost`), with no fragment. Violations return `400
  invalid_redirect_uri`, and other bad metadata returns `400 invalid_client_metadata`.
  `token_endpoint_auth_method` defaults to `client_secret_basic` (RFC 7591), and `grant_types`
  defaults to both grants. The `mcp` SDK's client omits the method, so it gets a secret and
  uses HTTP Basic.
- **`/authorize`:** checks `client_id` and `redirect_uri` first. An unknown client or an
  unregistered redirect URI gets an **HTML error page (400), never a redirect**. Redirect URIs
  match exactly, except that loopback URIs may use any port (RFC 8252 §7.3). Every later
  problem redirects back with `error`, `error_description`, `state` and `iss`:
  `unsupported_response_type`, `invalid_request` (missing PKCE, a method other than `S256`,
  repeated parameters), `invalid_scope`, and `invalid_target` (`resource` missing or not
  exactly `<base>/mcp`). Success redirects to `redirect_uri?code=…&state=…&iss=<issuer>`, and
  Deny redirects with `error=access_denied`. The consent nonce is single-use and expires in 10
  minutes.
- **`/token`:**
  - **Codes** are single-use and expire after 60 seconds. They are bound to the client, the
    `redirect_uri` (which must be repeated if it was sent to `/authorize`), the PKCE
    challenge (S256) and the resource. `resource` is required on the code exchange.
    Redeeming a code twice fails and revokes the tokens the first redemption issued. Any
    redemption attempt uses up the code.
  - **Refresh tokens** rotate by default: the old one dies on use. Presenting a
    rotated-out refresh token is treated as theft and revokes the whole grant family
    (every access and refresh token from that consent), returning `invalid_grant`. On
    refresh, `resource` is optional but must match, and `scope` may only narrow the grant.
  - **Client authentication** must use the method the client registered: `none`,
    `client_secret_post` or `client_secret_basic`, and only one method per request.
  - **Errors** are RFC 6749 JSON with `Cache-Control: no-store`: `400 invalid_request`,
    `invalid_grant`, `invalid_target`, `invalid_scope`, `unsupported_grant_type` and
    `unauthorized_client`, and `401 invalid_client` with `WWW-Authenticate: Basic realm=…`.
- **Tokens** are opaque (`cch_at_…`, `cch_rt_…`), stored only as SHA-256 digests, and each is
  bound to its audience `<base>/mcp`.

### Resource server (`/mcp`) challenges

```text
no token                          401  WWW-Authenticate: Bearer resource_metadata="<base>/.well-known/oauth-protected-resource/mcp", scope="content.read"
unknown/expired/revoked/wrong aud 401  WWW-Authenticate: Bearer error="invalid_token", resource_metadata="<base>/.well-known/oauth-protected-resource/mcp", scope="content.read"
publish_document without write    403  WWW-Authenticate: Bearer error="insufficient_scope", scope="content.read content.write", resource_metadata="<base>/.well-known/oauth-protected-resource/mcp"
```

The JSON body carries `error` and a human-readable `error_description` (for example, "The
access token expired"). The 403 check peeks at the POST body for a JSON-RPC `tools/call`,
single or batched, of a write tool, then replays the body to the transport. Tools are listed
to every token, so a client finds out about write scope by trying and stepping up. MCP
sessions are bound to the OAuth client that created them. A different client's token on
that `Mcp-Session-Id` gets `404`, while a refreshed token for the same client keeps working.

### OpenID Connect: which account is connected

The demo identity is **Alex Rivera, `alex@castleandcompass.example`**, the user "signed in" on
the consent screen. Add `openid` (plus `email` and/or `profile`) to the authorization request's
`scope`, and optionally a `nonce`:

- **Consent screen:** adds the line "See your email address and name" next to the read and
  publish lines.
- **`id_token`:** the token response gets one on the code exchange and on every refresh whose
  scope still includes `openid`.
  - **Format:** an RS256 JWT with header `kid`, verifiable against `jwks_uri`.
  - **Always:** `iss` (the issuer), `sub` (stable: `usr_` plus a hash of the email), `aud`
    (the `client_id`), `iat`, `exp` (the access-token lifetime) and `auth_time` (the
    consent).
  - **When sent:** `nonce` is echoed from `/authorize` on the code exchange only. OIDC Core
    §12.2 says a refreshed id_token carries none.
  - **With `email`:** `email` and `email_verified: true`.
  - **With `profile`:** `name`.
  - **On refresh:** the same `iss`, `sub`, `aud` and `auth_time`, with a new `iat`.
- **`/userinfo`:** returns the same identity claims for the granted scopes.
  - It accepts any live access token this server issued that carries `openid`.
  - Without `openid`: `403` with `WWW-Authenticate: Bearer realm="Castle & Compass Content Hub", error="insufficient_scope", scope="openid"`.
  - No token or an invalid one: `401` (`error="invalid_token"` when a token was sent).
- **Without `openid`:** nothing changes. There is no `id_token` and the consent screen has no
  identity line.
- **Identity-only tokens:** a token granted only `openid email profile` works at `/userinfo`
  but gets `403 insufficient_scope` (`scope="content.read"`) at `/mcp`.
- **Key:** generated at startup and never persisted, so a restart invalidates cached JWKS.
- **Settings:** `HubSettings.user_email` and `user_name` change the identity, and
  `workspace` changes what `whoami` reports.

## Tools

| tool | scope | returns |
|---|---|---|
| `search_content(query, limit=5)` | read | matching articles with a snippet |
| `get_article(article_id)` | read | `body_markdown`, plus `image_urls`: absolute, public `<base>/assets/<id>.jpg` URLs (not embedded) |
| `list_assets()` | read | the image library with URLs and `used_in` |
| `get_asset(asset_id)` | read | the image as an MCP embedded-resource blob (`file_result`), so clients capture it as a file |
| `publish_document(title, filename, mime_type, document_base64)` | **write** | `{"published": {"doc_id", "url", "size_bytes", "sha256", …}}`; the input schema marks `document_base64` with `"contentEncoding": "base64"` |
| `list_published()` | read | published documents, newest first |
| `whoami()` | read | `{"account": {"email": "alex@castleandcompass.example", "name": "Alex Rivera", "workspace": "Castle & Compass Travel"}}`: the fallback for clients that don't use OIDC |

## In tests

```python
from hosted.content_hub import HubSettings, serve_in_thread   # with demo/travel_agency on sys.path

with serve_in_thread(auto_approve=True) as hub:     # HubSettings(port=0) + overrides; a free port on 127.0.0.1
    hub.base_url                                     # "http://127.0.0.1:54321"
    hub.mcp_url                                      # "http://127.0.0.1:54321/mcp"
    tokens = hub.mint_tokens("content.read content.write")   # skip the dance when you only need a bearer token
    oidc = hub.mint_tokens("content.read openid email profile", nonce="n-1")  # + id_token (aud = the internal client)
    ...                                              # stop() on exit (also callable directly)
```

- **Signature:** `serve_in_thread(settings: HubSettings | None = None, *, startup_timeout=10.0, **overrides) -> ContentHubServer`.
- **Overrides:** any `HubSettings` field, for example `auto_approve`, `access_token_ttl`,
  `refresh_token_ttl`, `authorization_code_ttl`, `dcr_enabled`, `client_id`,
  `client_secret`, `client_name`, `redirect_uris`, `rotate_refresh_tokens`, `public_url`,
  `user_email`, `user_name`, `workspace`, or `clock`, a zero-argument callable returning
  epoch seconds. Inject a fake clock to test expiry without sleeping. When verifying
  id_tokens with a JWT library, keep the real clock: libraries check `iat` and `exp`
  against wall-clock time.
- **Handle:** `.hub` is the live `ContentHub`: its `auth` (the `AuthorizationServer`) and
  the published documents.
- **App only:** `create_app(settings)` returns the Starlette app alone.

With `auto_approve=True`, a test "browser" is one GET: request the authorization URL without
following redirects, then read `code`, `state` and `iss` from the `Location` header.
For the account, authorize with `scope=content.read openid email profile` and a `nonce`. Then
verify the `id_token` against `/.well-known/jwks.json`, for example with PyJWT:
`jwt.decode(id_token, jwt.PyJWK(key).key, algorithms=["RS256"], audience=client_id,
issuer=hub.base_url)`. Or call `GET /userinfo` with the access token, or call the `whoami` tool.
`tests/test_demo_content_hub.py` covers every rule above. It also drives the `mcp` SDK's own
`OAuthClientProvider` from nothing but the MCP URL: discovery, registration, authorization,
token exchange, then a 403 step-up to `content.write`.
