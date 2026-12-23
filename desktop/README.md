# Automailic desktop app (spike)

A [Tauri 2](https://tauri.app) shell that turns the local Automailic server into a Mac (and,
untested, Windows) app. It reimplements nothing: it runs the same `automailic serve` and shows
the same web UI in a native window.

> **Status: spike.** Tested on macOS (Apple Silicon) only, against a throwaway workspace. It still
> needs `automailic` installed separately; a release would bundle the server (see "Not done yet").

## What it does

- **Finds or starts the server.** It reads the workspace the CLI uses (`AUTOMAILIC_HOME`, else
  `~/.automailic`, else the legacy `~/.autocomms`) and its `config.json` host, port and tenant.
  If a server already answers `/health` on that port, the app **attaches** to it. Otherwise it
  runs `automailic serve --no-browser`, logging to `<home>/desktop-server.log`, and waits up to 90 s.
- **Shows the UI** from `https://<host>:<port>/ui?tenantId=<tenant>` in a native webview
  (WKWebView on macOS, WebView2 on Windows). A small bundled status page (`ui/index.html`) covers
  startup, errors, and an untrusted certificate.
- **Lives in the tray / menu bar.** Closing the window hides it; the server keeps watching mail
  and holding approvals. The tray menu has Open Automailic, Open in Browser and Quit Automailic.
- **Stops only what it started.** Quit, Cmd+Q, SIGTERM, SIGINT and SIGHUP all stop a server the app
  started: it first moves the window to `about:blank` to drop the UI's alert event stream, then
  sends SIGTERM, then kills after 5 s. A server it attached to is left running.
- **Checks certificate trust the way the webview will.** The health probe uses the OS trust store
  (`native-tls`). If the server answers but its local certificate isn't trusted, the status page
  offers **Trust Automailic on this computer**, which runs `automailic tls trust`.
- **Finds tools a Finder-launched app can't.** Apps started from Finder or the Dock get a bare
  `PATH`. The app reads your login shell's `PATH` and passes it to the server, so `automailic`,
  and the `npx` / `uvx` / `node` launchers MCP servers use, are found.
- **Identifies itself to the server.** The window's user agent is the webview's own default plus
  `AutomailicDesktop/<version>`, so the server can tell desktop clients apart. Tauri can only
  replace a user agent, so the shell reads the default first (WebView2 reports it directly; on
  macOS the status page reports it) and appends to it.
- **Gives the remote UI no native access.** The Automailic UI loads from the server's https origin,
  and no capability grants Tauri IPC to remote URLs. Only the bundled status page can call the
  shell's commands.

## Run it

Needs Rust (`brew install rustup && rustup default stable`), Node 20+, and an `automailic` you can
run.

```bash
cd desktop
npm install
```

```bash
npm run dev
```

If `automailic` isn't on your login shell's `PATH` (for example, it lives in a venv), point at it:

```bash
AUTOMAILIC_BIN=/path/to/.venv/bin/automailic npm run dev
```

To try it against a separate workspace instead of your real one:

```bash
AUTOMAILIC_HOME=~/.automailic-demo AUTOMAILIC_BIN=/path/to/automailic npm run dev
```

Build an app bundle (unsigned) that uses your installed `automailic`:

```bash
npm run build -- --debug --bundles app
```

### Local mode: install the server on first launch (what users would get)

The app ships uv, Automailic's own wheel and a pinned list of its dependencies, not Python
itself. On first launch the shell has uv download Python 3.13 and install everything into the
app's data folder (`~/Library/Application Support/com.londereetechnologies.automailic/runtime/`,
`%LOCALAPPDATA%\com.londereetechnologies.automailic\runtime\`), showing each step on the
status page, then starts the server from there. Nothing touches the user's own Python, `PATH`
or uv settings. Prepare the files (on each platform you build for, with uv installed), then
build the app with them:

```bash
npm run build:runtime
npm run build:local -- --debug --bundles app
```

`runtime/build.py` writes `src-tauri/runtime/` (gitignored): the `uv` binary, the wheel (built
from the repo, so the prebuilt UI must be current), `requirements.txt` with hashes (the install
refuses anything that doesn't match), and `manifest.json`, whose `id` changes whenever any of
those does. The requirements are resolved for the platform you build on (or `TARGET_PLATFORM`,
such as `x86_64-apple-darwin`) and only from prebuilt wheels, and the install never compiles:
users have no compiler, and a version with wheels for one platform can lack them on another
(fastavro 1.14.0 has none for macOS). Windows on ARM can't be built yet: no allowed
`cryptography` version has wheels for it. An app update with a new `id` installs a fresh
environment (mostly from uv's cache) and deletes the old one. An install interrupted by a quit
or crash is cleared and redone on the next launch, and a failed one (offline, say) shows uv's
last line with Try again and Open log. Only one copy of the app runs: a second launch shows the
first one's window.

`runtime/smoke_test.py` drives a built app through a first-launch install, the server
answering, quit, and a relaunch; CI runs it on macOS and Windows (`.github/workflows/desktop.yml`).

The shell runs the first of: `AUTOMAILIC_BIN`, a frozen server bundled with the app (below),
the local-mode install, `automailic` on the login shell's `PATH`.

### Or: the server frozen into the app

The alternative ships the server inside the app, frozen with PyInstaller: no download on first
launch, but a bigger app, every library to sign, and freezing problems to chase. Freeze it with a Python 3.13 environment holding PyInstaller and a regular (not
editable) install of the repo:

```bash
python3.13 -m venv .venv-freeze
.venv-freeze/bin/pip install pyinstaller ..
.venv-freeze/bin/python sidecar/build.py
```

That writes `src-tauri/server/automailic/` (gitignored). Then build the app with it:

```bash
npm run build:bundled -- --debug --bundles app
```

The freeze is one folder, not one file: a one-file build unpacks itself to a temp folder on
every launch, which is slow and trips Windows antivirus. `sidecar/automailic_server.py` turns off
logfire's pydantic plugin in case logfire is installed (the full pydantic-ai package used to pull
it in): it reads source code a frozen app doesn't have and would crash the server on startup. PyInstaller can't cross-compile:
build the Windows server on Windows.

Icons come from `src-tauri/icons/source.png` (a placeholder); regenerate them with `npm run icons`.

## What was verified (macOS on Apple Silicon unless noted)

| Path | Result |
|---|---|
| No server running | App started `automailic serve`, the window loaded `/ui`, its assets and the alert stream over trusted HTTPS |
| Server already running | App attached (started nothing) and left that server running after quitting |
| Quit (SIGTERM, same code path as tray Quit and Cmd+Q) | Server shut down gracefully ("Application shutdown complete") in 3.5 s, under the 5 s kill limit |
| Shell killed with SIGKILL / crash | Server is orphaned unless it has londereetechnologies/automailic#16, which stops it within about 2 s via `AUTOMAILIC_PARENT_PID` |
| User agent | The UI request carried `Mozilla/5.0 (Macintosh; …) AppleWebKit/605.1.15 (KHTML, like Gecko) AutomailicDesktop/0.1.0` |
| Bundled server (`npm run build:bundled`) | With no `AUTOMAILIC_BIN`, the app started the frozen server from its own resources; it answered 3.9 s after launch, the window loaded the UI, and it shut down 0.6 s after Quit. The frozen server alone, with no Python on `PATH`, answered in 2.2 s. Size: 215 MB frozen (106 MB compressed); the debug app 283 MB |
| Local mode (`npm run build:local`) | Clean first launch: uv installed Python and the server in 33 s, which answered 13 s later and the window loaded the UI. Next launch: 3 s. Simulated update (new `id`): 18 s from uv's cache, old environment removed. Quit during the install: uv stopped, and the next launch cleared the partial install and finished. Offline (`UV_OFFLINE=1`): failed with uv's reason and the app stayed up. Sizes: app 69 MB (debug; uv is 28 MB of it), install about 70 MB Python + 500 MB environment + 440 MB cache as `du` counts them (APFS clones share much of the environment with the cache). After trimming the dependencies (89 packages instead of 162): a clean first launch installed in 19 s, the server answered 17 s later, relaunch 4 s; 230 MB environment + 173 MB cache. Not seen: the status page during the install (checked through its logs) |
| Local mode on Windows (CI, `windows-latest`) | Fresh machine: install 84 s, server answering 6 s later, UI page served. Killing the app (Windows has no gentle quit signal) stopped the server in 1.5 s through `AUTOMAILIC_PARENT_PID`. Relaunch: 9 s. The same job on `macos-latest`: install 29 s, then 4 s. The window itself stops at the certificate screen there, since nothing trusts the CI machine's local CA |
| Pages outside the server | A `window.open` and a navigation to another address both opened in the system browser; the window stayed on its page |
| Windows | Type-checks (`cargo check --target x86_64-pc-windows-msvc`); not built or run |

Not verified: running on Windows, the tray menu clicked by hand, the untrusted-certificate page, and
"Automailic not found".

## Not done yet (what a release needs)

1. **Ship local mode.** Build signed release bundles per platform in CI (the smoke test builds
   unsigned debug ones); offer an offline installer built
   on the frozen server; and consider a lock file in the repo so releases pin what CI tested
   (today build.py resolves the newest versions pyproject.toml allows).
2. **Server-side lifecycle**: londereetechnologies/automailic#16 adds a workspace lock (the CLI
   and the app can't both serve one workspace), a clear error when the port is taken, and
   `AUTOMAILIC_PARENT_PID`, which the shell sets so a crashed app doesn't orphan its server.
   `timeout_graceful_shutdown` already landed with the cloud deployment work. When a server
   the app started exits during startup, the status page shows the last line it logged, which is
   where those errors go.
3. **Sign-in outside the window.** The shell sends every page outside the server (navigations,
   `window.open`, `target=_blank` links) to the system browser and keeps the window where it was
   (`stays_in_window` in `src-tauri/src/lib.rs`; checked on macOS: both went to Chrome and the
   window kept running). The MCP sign-in side is a separate change: in the desktop app the UI
   navigates to the provider instead of opening a popup, and learns the result by asking the
   server about the sign-in attempt, which also helps installed PWAs whose popup loses
   `window.opener`. Cell mode will need more: the system browser has no Automailic session, which
   the callback page requires when sessions are enforced.
4. **Native notifications** through the `notify(alert)` adapter in `frontend/src/lib/notify.ts`.
5. **Launch at login, signing and notarization** (Apple Developer ID; a Windows code-signing
   certificate), plus the Tauri updater with a signed feed.
6. **Keychain by default.** Set `AUTOMAILIC_KEY_PROVIDER=keychain` for app-started servers.
   Keychain access is tied to the code signature, so unsigned builds re-prompt after each update.
7. **Connect to a hosted server ("cell" mode)** instead of only a local one, with sign-in handed
   from the app to its window. The server routes are agreed but not merged (branch
   `claude/objective-curran-98c726`, commit `28c7b3f`):
   1. The app signs in in the system browser and posts the provider's access token to
      `POST /api/auth/oauth/{provider}` with `X-Tenant-Id`, `remember_device: true`,
      `device_platform: "desktop"`, `device_name` and `return_token: true`, and no `Origin`
      header. It keeps the returned device token in the OS keychain.
   2. For each window load, it calls `POST /api/auth/devices/exchange-code` with
      `Authorization: Bearer <token>` (no cookie, no `Origin`). That gives a single-use, 60-second
      code and a `path`.
   3. It opens `<origin><path>` in the window. The server sets the window's session cookie and
      redirects to `/ui`.

   A 401 means sign in again. Signing out in the window revokes the app's token too.

   - **The user-agent suffix is now load-bearing.** Since commit `9939159`, the exchange page
     signs the window in straight away only when its user agent contains
     `AutomailicDesktop/<version>`; any other browser gets a "Continue as <email>?" page, which
     blocks login CSRF. The shell always adds the suffix (`apply_user_agent` in
     `src-tauri/src/lib.rs`): Windows reads WebView2's own default, and macOS falls back to
     WKWebView's fixed default if the status page doesn't report one.
   - **Step 1: the app's own sign-in clients come from the descriptor.** The app runs its own
     native OAuth in the system browser (authorization code + PKCE, loopback redirect to
     `http://127.0.0.1:<any port>`). `GET /api/auth/descriptor` now returns its clients under
     `desktop.providers`, for example:

     ```json
     {"desktop": {"providers": {
       "microsoft": {"client_id": "…", "tenant_id": "…", "authority": "https://login.microsoftonline.com/<tenant>",
                     "scopes": ["openid", "profile", "email", "User.Read"]},
       "google": {"client_id": "…", "client_secret": "…", "scopes": ["openid", "email", "profile"]}}}}
     ```

     The server operator sets them with environment variables:

     | Variable | Meaning |
     |---|---|
     | `AUTOMAILIC_DESKTOP_MICROSOFT_CLIENT_ID` | Entra app registered with the "Mobile and desktop applications" platform and redirect `http://localhost` |
     | `AUTOMAILIC_DESKTOP_MICROSOFT_TENANT_ID` | Its directory ID. Defaults to the web sign-in's directory (`AUTOMAILIC_ENTRA_TENANT_ID`), then `common`. With `common`, only personal Microsoft accounts get in; every work or school account is refused. Don't use `organizations`: it pins no directory, so it refuses work and personal accounts alike |
     | `AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_ID` | Google OAuth client of type "Desktop app" |
     | `AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_SECRET` | That client's secret. It is published without sign-in, which is fine only for a "Desktop app" client (Google treats those secrets as public). Never use a Web application client's secret |

     A provider without a client ID is left out. Microsoft sign-ins are only accepted from trusted
     Entra apps (added by PR #5), and the desktop client is on that list, pinned to the directory
     above. Google sign-in isn't pinned to a client yet; when it is, the desktop client ID must be
     added. The app doesn't read this block yet; that comes with cell mode. All settings are in
     `docker/automailic.env.example`.

