//! Automailic desktop shell (spike).
//!
//! The shell does not reimplement anything. It finds the local Automailic server, starting
//! `automailic serve --no-browser` when nothing answers on the configured port, and shows the
//! existing web UI in a native window. Closing the window only hides it: the server keeps
//! watching mail and holding the approval queue, and the tray icon brings the window back.
//!
//! Server discovery mirrors the CLI (src/automailic/cli.py `default_root_dir`):
//! `AUTOMAILIC_HOME`, else `~/.automailic`, else the legacy `~/.autocomms`, then that home's
//! `config.json` for host, port and tenant.

use std::fs::{self, OpenOptions};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tauri::menu::{MenuBuilder, MenuItemBuilder};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent, State, Url, WindowEvent};
use tauri_plugin_opener::OpenerExt;

/// How long a freshly started server gets to answer before the shell reports a failure.
const START_TIMEOUT: Duration = Duration::from_secs(90);
/// The same, right after local mode installed it: the OS checks every new native library the
/// first time it loads (macOS XProtect, Windows Defender), which can make that start slow.
const FIRST_START_TIMEOUT: Duration = Duration::from_secs(300);
/// How long a quit waits for the server to stop after SIGTERM before killing it. uvicorn's
/// graceful shutdown waits for open connections, and the UI's alert event stream never closes
/// on its own, so without this bound quitting could hang.
const STOP_TIMEOUT: Duration = Duration::from_secs(5);

// ---------------------------------------------------------------------------------------
// Workspace config
// ---------------------------------------------------------------------------------------

#[derive(Clone, Debug, Serialize)]
struct ServerInfo {
    home: PathBuf,
    host: String,
    port: u16,
    tenant_id: String,
}

impl ServerInfo {
    fn origin(&self) -> String {
        // Automailic always serves HTTPS (cli.py ensure_https). IPv6 hosts need brackets.
        let host = if self.host.contains(':') { format!("[{}]", self.host) } else { self.host.clone() };
        format!("https://{}:{}", host, self.port)
    }

    fn health_url(&self) -> String {
        format!("{}/health", self.origin())
    }

    fn ui_url(&self) -> String {
        format!("{}/ui?tenantId={}", self.origin(), self.tenant_id)
    }

    fn log_path(&self) -> PathBuf {
        self.home.join("desktop-server.log")
    }
}

fn home_dir() -> PathBuf {
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}

fn expand_tilde(raw: &str) -> PathBuf {
    match raw.strip_prefix("~") {
        Some(rest) => home_dir().join(rest.trim_start_matches(['/', '\\'])),
        None => PathBuf::from(raw),
    }
}

/// The workspace home, resolved the same way the CLI resolves it.
fn workspace_home() -> PathBuf {
    if let Ok(raw) = std::env::var("AUTOMAILIC_HOME") {
        if !raw.trim().is_empty() {
            return expand_tilde(raw.trim());
        }
    }
    let current = home_dir().join(".automailic");
    let legacy = home_dir().join(".autocomms");
    if !current.exists() && legacy.exists() {
        legacy
    } else {
        current
    }
}

fn load_server_info() -> ServerInfo {
    let home = workspace_home();
    let config: serde_json::Value = fs::read_to_string(home.join("config.json"))
        .ok()
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or(serde_json::Value::Null);
    let host = config["host"].as_str().filter(|h| !h.is_empty()).unwrap_or("127.0.0.1");
    // Only loopback is supported by the desktop shell; a remote bind is a server deployment.
    let host = match host {
        "0.0.0.0" | "::" => "127.0.0.1",
        other => other,
    };
    ServerInfo {
        host: host.to_string(),
        port: config["port"].as_u64().and_then(|p| u16::try_from(p).ok()).unwrap_or(3000),
        tenant_id: config["tenant_id"].as_str().unwrap_or("local").to_string(),
        home,
    }
}

// ---------------------------------------------------------------------------------------
// Finding the `automailic` command
// ---------------------------------------------------------------------------------------

/// PATH as the user's login shell sets it. Apps started from Finder or the Dock get a bare
/// PATH without Homebrew, pyenv or a venv, so neither `automailic` nor the `npx` / `uvx`
/// launchers that MCP servers use would be found.
#[cfg(unix)]
fn login_shell_path() -> Option<String> {
    let shell = std::env::var("SHELL").unwrap_or_else(|_| "/bin/zsh".to_string());
    let output = Command::new(shell).args(["-l", "-c", "printf %s \"$PATH\""]).stdin(Stdio::null()).output().ok()?;
    let path = String::from_utf8(output.stdout).ok()?;
    (!path.trim().is_empty()).then(|| path.trim().to_string())
}

#[cfg(not(unix))]
fn login_shell_path() -> Option<String> {
    std::env::var("PATH").ok()
}

fn find_on_path(name: &str, path: &str) -> Option<PathBuf> {
    let candidates: Vec<String> = if cfg!(windows) {
        vec![format!("{name}.exe"), format!("{name}.cmd"), name.to_string()]
    } else {
        vec![name.to_string()]
    };
    std::env::split_paths(path)
        .flat_map(|dir| candidates.iter().map(move |c| dir.join(c)))
        .find(|candidate| candidate.is_file())
}

/// The server to run, without installing anything: `AUTOMAILIC_BIN`, else the frozen server
/// bundled with the app (desktop/sidecar), else the one local mode installed (desktop/runtime),
/// else `automailic` on the login shell's PATH (a developer's install).
fn find_automailic(app: &AppHandle, path: &str) -> Option<PathBuf> {
    explicit_or_bundled(app)
        .or_else(|| local_runtime(app).and_then(|runtime| runtime.installed()))
        .or_else(|| find_on_path("automailic", path))
}

fn explicit_or_bundled(app: &AppHandle) -> Option<PathBuf> {
    if let Ok(explicit) = std::env::var("AUTOMAILIC_BIN") {
        let explicit = expand_tilde(explicit.trim());
        if explicit.is_file() {
            return Some(explicit);
        }
    }
    bundled_server(app)
}

/// The frozen server shipped in the app's resources (`server/automailic/automailic[.exe]`).
fn bundled_server(app: &AppHandle) -> Option<PathBuf> {
    let name = if cfg!(windows) { "automailic.exe" } else { "automailic" };
    let bin = app.path().resource_dir().ok()?.join("server").join("automailic").join(name);
    bin.is_file().then_some(bin)
}

// ---------------------------------------------------------------------------------------
// Local mode: install the server on first launch (desktop/runtime/build.py)
// ---------------------------------------------------------------------------------------

/// `runtime/manifest.json` in the app's resources, written by desktop/runtime/build.py.
#[derive(Debug, Deserialize)]
struct RuntimeManifest {
    /// Changes whenever the wheel, the pinned dependencies or the Python version do.
    id: String,
    python: String,
    wheel: String,
    version: String,
}

/// The app ships uv, Automailic's wheel and its pinned, hashed dependencies; on first launch
/// uv downloads a Python and installs them under the app's local data folder:
///
/// ```text
/// runtime/python/        Pythons uv manages (none of them on PATH or in the registry)
/// runtime/cache/         uv's cache, reused by the next update
/// runtime/envs/<id>/     the server's environment; only the current id is kept
/// runtime/install.log    the last install's output
/// ```
struct LocalRuntime {
    resources: PathBuf,
    root: PathBuf,
    manifest: RuntimeManifest,
}

fn local_runtime(app: &AppHandle) -> Option<LocalRuntime> {
    let resources = app.path().resource_dir().ok()?.join("runtime");
    let manifest = serde_json::from_slice(&fs::read(resources.join("manifest.json")).ok()?).ok()?;
    let root = app.path().app_local_data_dir().ok()?.join("runtime");
    Some(LocalRuntime { resources, root, manifest })
}

impl LocalRuntime {
    fn uv(&self) -> PathBuf {
        self.resources.join(if cfg!(windows) { "uv.exe" } else { "uv" })
    }

    fn envs(&self) -> PathBuf {
        self.root.join("envs")
    }

    fn env(&self) -> PathBuf {
        self.envs().join(&self.manifest.id)
    }

    fn env_bin(&self, name: &str) -> PathBuf {
        if cfg!(windows) {
            self.env().join("Scripts").join(format!("{name}.exe"))
        } else {
            self.env().join("bin").join(name)
        }
    }

    /// Written last, so an install that was interrupted is never mistaken for a finished one.
    fn marker(&self) -> PathBuf {
        self.env().join(".automailic-installed")
    }

    fn log_path(&self) -> PathBuf {
        self.root.join("install.log")
    }

    fn installed(&self) -> Option<PathBuf> {
        let server = self.env_bin("automailic");
        (self.marker().is_file() && server.is_file()).then_some(server)
    }

    /// Whether an earlier version's environment is there (an update rather than a first run).
    fn updating(&self) -> bool {
        fs::read_dir(self.envs())
            .map(|entries| entries.flatten().any(|entry| entry.file_name() != self.manifest.id.as_str()))
            .unwrap_or(false)
    }
}

/// Why an install stopped: a message and detail for the status page, or `None` when the app
/// is quitting (it killed the installer).
type InstallError = Option<(String, Option<String>)>;

fn install_failed(message: impl Into<String>, detail: impl Into<Option<String>>) -> InstallError {
    Some((message.into(), detail.into()))
}

/// Install the server for this version of the app, reporting each step on the status page.
fn install_runtime(shell: &Shell, runtime: &LocalRuntime) -> Result<PathBuf, InstallError> {
    let python = &runtime.manifest.python;
    let env = runtime.env();
    let headline = if runtime.updating() {
        format!("Updating Automailic to {}", runtime.manifest.version)
    } else {
        "Getting Automailic ready for first use".to_string()
    };
    fs::create_dir_all(runtime.envs()).map_err(|e| install_failed("Couldn't create the app's data folder.", e.to_string()))?;
    // Left over from an install that didn't finish (the app quit or crashed mid-way).
    if env.exists() {
        fs::remove_dir_all(&env).map_err(|e| install_failed("Couldn't clear an unfinished install.", e.to_string()))?;
    }
    let log_path = runtime.log_path();
    let log = fs::File::create(&log_path).map_err(|e| install_failed("Couldn't write the install log.", e.to_string()))?;

    let steps: [(String, Vec<std::ffi::OsString>); 4] = [
        (
            format!("Downloading Python {python}…"),
            // --no-bin / --no-registry: this Python is the app's alone, not the user's.
            os_args(&["python", "install", python, "--no-bin", "--no-registry"]),
        ),
        ("Creating the server's environment…".into(), [os_args(&["venv", "--python", python]), vec![env.clone().into()]].concat()),
        (
            "Downloading Automailic's libraries…".into(),
            [
                os_args(&["pip", "install", "--python"]),
                vec![runtime.env_bin("python").into()],
                // Every pin carries hashes (build.py), and uv refuses anything that differs.
                // Compile bytecode now, while progress shows, not on the server's first start.
                // --no-build: never compile a package from source (there's no compiler).
                os_args(&["--require-hashes", "--no-build", "--compile-bytecode", "--requirement"]),
                vec![runtime.resources.join("requirements.txt").into()],
            ]
            .concat(),
        ),
        (
            format!("Installing Automailic {}…", runtime.manifest.version),
            [
                os_args(&["pip", "install", "--no-deps", "--compile-bytecode", "--python"]),
                vec![runtime.env_bin("python").into(), runtime.resources.join(&runtime.manifest.wheel).into()],
            ]
            .concat(),
        ),
    ];

    for (index, (label, args)) in steps.iter().enumerate() {
        let message = format!("{headline} (step {} of {}). {label}", index + 1, steps.len());
        shell.set("starting", &message, None);
        let start = fs::metadata(&log_path).map(|m| m.len()).unwrap_or(0);
        let mut command = Command::new(runtime.uv());
        command
            .args(args)
            .env("UV_PYTHON_INSTALL_DIR", runtime.root.join("python"))
            .env("UV_CACHE_DIR", runtime.root.join("cache"))
            // Never use (or change) a Python the user installed, nor their uv settings.
            .env("UV_PYTHON_PREFERENCE", "only-managed")
            .env("UV_NO_CONFIG", "1")
            .env("UV_NO_PROGRESS", "1")
            // Check downloads against the OS's certificates, as the user's browser does
            // (a company proxy that inspects TLS is trusted there).
            .env("UV_NATIVE_TLS", "1")
            .env_remove("VIRTUAL_ENV")
            .env_remove("CONDA_PREFIX")
            .stdin(Stdio::null())
            .stdout(log.try_clone().map_err(|e| install_failed("Couldn't write the install log.", e.to_string()))?)
            .stderr(log.try_clone().map_err(|e| install_failed("Couldn't write the install log.", e.to_string()))?);
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            command.creation_flags(CREATE_NO_WINDOW);
        }
        let child = command.spawn().map_err(|e| install_failed("Couldn't run the installer that ships with the app.", e.to_string()))?;
        *shell.installer.lock().unwrap() = Some(child);
        loop {
            let finished = {
                let mut guard = shell.installer.lock().unwrap();
                match guard.as_mut().map(|child| child.try_wait()) {
                    // quit() took the installer: the app is closing.
                    None => return Err(None),
                    Some(Ok(Some(status))) => {
                        guard.take();
                        Some(status)
                    }
                    Some(Err(err)) => {
                        guard.take();
                        return Err(install_failed("Lost track of the installer.", err.to_string()));
                    }
                    Some(Ok(None)) => None,
                }
            };
            if let Some(status) = finished {
                if !status.success() {
                    return Err(install_failed(
                        "Couldn't finish setting up Automailic. It needs an internet connection the first time.",
                        last_log_line(&log_path, start).map(|line| uv_reason(&line)),
                    ));
                }
                break;
            }
            // uv's latest line (what it is downloading) as the detail.
            shell.set("starting", &message, last_log_line(&log_path, start));
            thread::sleep(Duration::from_millis(250));
        }
    }

    fs::write(runtime.marker(), &runtime.manifest.id).map_err(|e| install_failed("Couldn't finish the install.", e.to_string()))?;
    // Earlier versions' environments. The cache stays, so the next update downloads less.
    if let Ok(entries) = fs::read_dir(runtime.envs()) {
        for entry in entries.flatten().filter(|entry| entry.path() != env) {
            let _ = fs::remove_dir_all(entry.path());
        }
    }
    runtime.installed().ok_or_else(|| install_failed("The install finished but the server isn't there.", None))
}

/// uv ends an error with its innermost cause (`  cause: dns error: …`): drop the label.
fn uv_reason(line: &str) -> String {
    let reason = line.trim().trim_start_matches("cause:").trim_start_matches("error:").trim();
    let mut chars = reason.chars();
    chars.next().map(|first| first.to_uppercase().chain(chars).collect()).unwrap_or_default()
}

fn os_args(args: &[&str]) -> Vec<std::ffi::OsString> {
    args.iter().map(|arg| arg.into()).collect()
}

// ---------------------------------------------------------------------------------------
// Probing the server
// ---------------------------------------------------------------------------------------

enum Probe {
    /// Answered over HTTPS with a certificate the OS trusts.
    Up,
    /// Answered, but the OS doesn't trust the certificate, so the webview would refuse it.
    Untrusted,
    /// Nothing usable is listening.
    Down,
}

fn probe(info: &ServerInfo) -> Probe {
    let client = match reqwest::blocking::Client::builder().timeout(Duration::from_secs(3)).build() {
        Ok(client) => client,
        Err(_) => return Probe::Down,
    };
    match client.get(info.health_url()).send() {
        Ok(_) => Probe::Up,
        Err(err) => {
            // A certificate failure still means something is listening. Confirm the server
            // is up by retrying without verification before blaming the certificate.
            let insecure = reqwest::blocking::Client::builder()
                .timeout(Duration::from_secs(3))
                .danger_accept_invalid_certs(true)
                .build();
            match insecure.map(|c| c.get(info.health_url()).send()) {
                Ok(Ok(response)) if response.status().is_success() && err.is_connect() => Probe::Untrusted,
                _ => Probe::Down,
            }
        }
    }
}

// ---------------------------------------------------------------------------------------
// Shared state
// ---------------------------------------------------------------------------------------

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct Status {
    /// starting | ready | untrusted | not_found | failed
    state: &'static str,
    message: String,
    detail: Option<String>,
    ui_url: String,
    log_path: String,
    /// Whether this app started the server (and so stops it on quit).
    owns_server: bool,
}

struct Shell {
    info: ServerInfo,
    path: String,
    status: Mutex<Status>,
    child: Mutex<Option<Child>>,
    /// uv, while local mode installs the server (killed if the app quits mid-install).
    installer: Mutex<Option<Child>>,
    /// The webview's own user agent, reported by the status page (see `report_user_agent`).
    default_user_agent: Mutex<Option<String>>,
}

impl Shell {
    fn set(&self, state: &'static str, message: impl Into<String>, detail: Option<String>) {
        let owns_server = self.child.lock().map(|c| c.is_some()).unwrap_or(false);
        let mut status = self.status.lock().unwrap();
        status.state = state;
        status.message = message.into();
        status.detail = detail;
        status.owns_server = owns_server;
    }

    /// The log "Open log" shows: the server's, or the installer's after a failed install.
    fn set_log(&self, path: &PathBuf) {
        self.status.lock().unwrap().log_path = path.display().to_string();
    }
}

// ---------------------------------------------------------------------------------------
// Supervisor
// ---------------------------------------------------------------------------------------

/// Suffix servers use to recognise the desktop app (and its version) from the user agent.
fn user_agent_suffix() -> String {
    format!("AutomailicDesktop/{}", env!("CARGO_PKG_VERSION"))
}

/// The default user agent the bundled status page reported, if it did within 3 s.
fn reported_user_agent(shell: &Shell) -> Option<String> {
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        if let Some(base) = shell.default_user_agent.lock().unwrap().clone() {
            return Some(base);
        }
        if Instant::now() >= deadline {
            return None;
        }
        thread::sleep(Duration::from_millis(50));
    }
}

/// Adds " AutomailicDesktop/<version>" to the webview's default user agent. Tauri can only
/// replace a user agent, so each platform finds its default first. The server's device sign-in
/// handoff relies on this suffix, so it must never be left off.
#[cfg(target_os = "macos")]
fn apply_user_agent(webview: tauri::webview::PlatformWebview, reported: Option<String>) {
    use objc2_foundation::NSString;
    use objc2_web_kit::WKWebView;
    // WKWebView's default is frozen by Apple (the macOS version reads 10_15_7 on every
    // release), so it is a safe fallback when the status page didn't report one.
    const WKWEBVIEW_DEFAULT: &str =
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)";
    let base = reported.unwrap_or_else(|| WKWEBVIEW_DEFAULT.to_string());
    let user_agent = format!("{base} {}", user_agent_suffix());
    // SAFETY: Tauri hands us its live WKWebView, and with_webview runs on the main thread.
    unsafe {
        let wk: &WKWebView = &*(webview.inner() as *const WKWebView);
        wk.setCustomUserAgent(Some(&NSString::from_str(&user_agent)));
    }
}

#[cfg(windows)]
fn apply_user_agent(webview: tauri::webview::PlatformWebview, _reported: Option<String>) {
    use webview2_com::Microsoft::Web::WebView2::Win32::ICoreWebView2Settings2;
    use windows::core::{Interface, HSTRING, PWSTR};
    // WebView2 reports its own default, so no fallback string is needed (it carries the
    // Edge/Chromium version, which changes with every runtime update).
    // SAFETY: plain COM calls on the live WebView2 controller, on the UI thread.
    unsafe {
        let Ok(settings) = webview.controller().CoreWebView2().and_then(|core| core.Settings()) else { return };
        let Ok(settings2) = settings.cast::<ICoreWebView2Settings2>() else { return };
        let mut current = PWSTR::null();
        if settings2.UserAgent(&mut current).is_err() {
            return;
        }
        let base = webview2_com::take_pwstr(current);
        if base.contains("AutomailicDesktop/") {
            return; // already set (a retry after the first navigation)
        }
        let _ = settings2.SetUserAgent(&HSTRING::from(format!("{base} {}", user_agent_suffix())));
    }
}

#[cfg(not(any(target_os = "macos", windows)))]
fn apply_user_agent(_webview: tauri::webview::PlatformWebview, _reported: Option<String>) {}

fn show_ui(app: &AppHandle) {
    let shell = app.state::<Shell>();
    let Some(window) = app.get_webview_window("main") else { return };
    // Set before navigating: both run on the main thread, in this order. Only macOS needs the
    // status page's report; Windows reads its default from WebView2 directly.
    let reported = if cfg!(target_os = "macos") { reported_user_agent(&shell) } else { None };
    let _ = window.with_webview(move |webview| apply_user_agent(webview, reported));
    if let Ok(url) = Url::parse(&shell.info.ui_url()) {
        let _ = window.navigate(url);
    }
}

fn spawn_server(shell: &Shell, bin: &PathBuf) -> std::io::Result<Child> {
    let _ = fs::create_dir_all(&shell.info.home);
    let log = OpenOptions::new().create(true).append(true).open(shell.info.log_path())?;
    let mut command = Command::new(bin);
    command
        .args(["serve", "--no-browser"])
        .env("PATH", &shell.path)
        .env("AUTOMAILIC_HOME", &shell.info.home)
        // The server stops itself once this process is gone, so a crash or force quit of the
        // app doesn't leave it running (servers that predate this ignore it).
        .env("AUTOMAILIC_PARENT_PID", std::process::id().to_string())
        .stdin(Stdio::null())
        .stdout(log.try_clone()?)
        .stderr(log);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    command.spawn()
}

/// The last non-empty line written to the log after byte `start`, shortened for the status page.
fn last_log_line(path: &PathBuf, start: u64) -> Option<String> {
    let bytes = fs::read(path).ok()?;
    let text = String::from_utf8_lossy(bytes.get(start as usize..)?);
    let line = text.lines().map(str::trim).filter(|l| !l.is_empty()).last()?;
    Some(line.chars().take(400).collect())
}

/// Whether the main window loads `url` itself: the bundled status page, and the server.
fn stays_in_window(url: &Url, server: Option<&Url>) -> bool {
    match url.scheme() {
        "tauri" | "asset" | "ipc" | "about" | "data" | "blob" => true,
        // Windows serves the bundled page from http(s)://tauri.localhost.
        "http" | "https" => {
            url.host_str() == Some("tauri.localhost") || server.is_some_and(|server| server.origin() == url.origin())
        }
        _ => false,
    }
}

/// Hand a page the window won't load to the system browser (or mail app). Anything else
/// (custom schemes, file:) is dropped rather than handed to whatever app claims it.
fn open_outside(app: &AppHandle, url: &Url) {
    if matches!(url.scheme(), "http" | "https" | "mailto") {
        let _ = app.opener().open_url(url.as_str(), None::<&str>);
    }
}

/// Attach to a running server, or start one and wait for it. Runs on its own thread.
fn supervise(app: AppHandle) {
    let shell = app.state::<Shell>();
    shell.set("starting", "Looking for Automailic…", None);
    match probe(&shell.info) {
        Probe::Up => {
            shell.set("ready", "Connected to the running Automailic server.", None);
            return show_ui(&app);
        }
        Probe::Untrusted => {
            return shell.set(
                "untrusted",
                "This computer doesn't trust Automailic's local certificate yet.",
                None,
            );
        }
        Probe::Down => {}
    }

    shell.set_log(&shell.info.log_path());
    let mut start_timeout = START_TIMEOUT;
    let bin = match explicit_or_bundled(&app) {
        Some(bin) => bin,
        None => match local_runtime(&app) {
            // Local mode: install the server on first launch (and after each update).
            Some(runtime) => match runtime.installed() {
                Some(bin) => bin,
                None => match install_runtime(&shell, &runtime) {
                    Ok(bin) => {
                        start_timeout = FIRST_START_TIMEOUT;
                        bin
                    }
                    Err(Some((message, detail))) => {
                        shell.set_log(&runtime.log_path());
                        return shell.set("failed", message, detail);
                    }
                    Err(None) => return,
                },
            },
            None => match find_on_path("automailic", &shell.path) {
                Some(bin) => bin,
                None => {
                    return shell.set(
                        "not_found",
                        "Couldn't find the automailic command.",
                        Some("Install it (pip install automailic) or set AUTOMAILIC_BIN to its full path, then retry.".into()),
                    )
                }
            },
        },
    };

    let starting = if start_timeout == FIRST_START_TIMEOUT {
        "Starting Automailic for the first time. This can take a minute…"
    } else {
        "Starting the Automailic server…"
    };
    shell.set("starting", starting, Some(bin.display().to_string()));
    // Where this run's output starts in the (appended) log, to show why it stopped if it does.
    let log_start = fs::metadata(shell.info.log_path()).map(|m| m.len()).unwrap_or(0);
    match spawn_server(&shell, &bin) {
        Ok(child) => *shell.child.lock().unwrap() = Some(child),
        Err(err) => return shell.set("failed", "Couldn't start the server.", Some(err.to_string())),
    }

    let deadline = Instant::now() + start_timeout;
    while Instant::now() < deadline {
        // Stop waiting as soon as the child exits: the log says why.
        let exited = {
            let mut guard = shell.child.lock().unwrap();
            match guard.as_mut().map(|child| child.try_wait()) {
                Some(Ok(Some(code))) => {
                    guard.take();
                    Some(code)
                }
                // None: quit() already took the child; stop supervising.
                None => return,
                _ => None,
            }
        };
        if let Some(code) = exited {
            // The CLI's own explanation (workspace in use, port taken, bad config) is its last line.
            let reason = last_log_line(&shell.info.log_path(), log_start);
            return shell.set("failed", format!("The server stopped during startup ({code})."), reason);
        }
        match probe(&shell.info) {
            Probe::Up => {
                shell.set("ready", "Automailic is running.", None);
                return show_ui(&app);
            }
            Probe::Untrusted => {
                return shell.set(
                    "untrusted",
                    "This computer doesn't trust Automailic's local certificate yet.",
                    None,
                );
            }
            Probe::Down => thread::sleep(Duration::from_millis(500)),
        }
    }
    shell.set("failed", format!("The server didn't answer within {} seconds.", start_timeout.as_secs()), None);
}

fn owns_server(app: &AppHandle) -> bool {
    app.state::<Shell>().child.lock().map(|c| c.is_some()).unwrap_or(false)
}

/// Quit the app, first stopping the server it started. Runs the shutdown off the main thread:
/// the webview has to process the navigation that closes its event streams while we wait.
fn quit(app: &AppHandle) {
    let app = app.clone();
    thread::spawn(move || {
        stop_owned_server(&app);
        app.exit(0);
    });
}

/// Stop the server this app started. A server the app merely attached to is left running.
fn stop_owned_server(app: &AppHandle) {
    let shell = app.state::<Shell>();
    // An unfinished install is cleared and redone on the next launch.
    if let Some(mut installer) = shell.installer.lock().unwrap().take() {
        let _ = installer.kill();
        let _ = installer.wait();
    }
    let Some(mut child) = shell.child.lock().unwrap().take() else { return };
    // Drop the UI's open event streams first so the server can finish its graceful shutdown.
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.eval("window.location.replace('about:blank')");
        thread::sleep(Duration::from_millis(300));
    }
    #[cfg(unix)]
    unsafe {
        libc::kill(child.id() as libc::pid_t, libc::SIGTERM);
    }
    let deadline = Instant::now() + STOP_TIMEOUT;
    while Instant::now() < deadline {
        if let Ok(Some(_)) = child.try_wait() {
            return;
        }
        thread::sleep(Duration::from_millis(100));
    }
    let _ = child.kill();
    let _ = child.wait();
}

fn show_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

// ---------------------------------------------------------------------------------------
// Commands for the bundled status page (desktop/ui/index.html)
// ---------------------------------------------------------------------------------------

#[tauri::command]
fn get_status(shell: State<'_, Shell>) -> Status {
    shell.status.lock().unwrap().clone()
}

/// The status page reports `navigator.userAgent` as soon as it loads, so the UI can be shown
/// with the real default plus our suffix.
#[tauri::command]
fn report_user_agent(shell: State<'_, Shell>, user_agent: String) {
    let user_agent = user_agent.trim();
    if !user_agent.is_empty() && !user_agent.contains("AutomailicDesktop/") {
        *shell.default_user_agent.lock().unwrap() = Some(user_agent.to_string());
    }
}

#[tauri::command]
fn retry(app: AppHandle) {
    thread::spawn(move || supervise(app));
}

/// Runs `automailic tls trust`, which asks for the user's password (macOS) or shows an
/// install dialog (Windows), then retries. The same step the web UI's trust banner offers.
#[tauri::command]
fn trust_certificate(app: AppHandle) -> Result<(), String> {
    let shell = app.state::<Shell>();
    let bin = find_automailic(&app, &shell.path).ok_or("Couldn't find the automailic command.")?;
    let output = Command::new(bin)
        .args(["tls", "trust"])
        .env("PATH", &shell.path)
        .env("AUTOMAILIC_HOME", &shell.info.home)
        .output()
        .map_err(|e| e.to_string())?;
    if !output.status.success() {
        return Err(String::from_utf8_lossy(&output.stderr).trim().to_string());
    }
    thread::spawn(move || supervise(app));
    Ok(())
}

#[tauri::command]
fn open_log(app: AppHandle) -> Result<(), String> {
    let path = app.state::<Shell>().status.lock().unwrap().log_path.clone();
    app.opener().open_path(path, None::<&str>).map_err(|e| e.to_string())
}

// ---------------------------------------------------------------------------------------
// App
// ---------------------------------------------------------------------------------------

pub fn run() {
    let info = load_server_info();
    let path = login_shell_path().or_else(|| std::env::var("PATH").ok()).unwrap_or_default();
    let shell = Shell {
        status: Mutex::new(Status {
            state: "starting",
            message: "Looking for Automailic…".into(),
            detail: None,
            ui_url: info.ui_url(),
            log_path: info.log_path().display().to_string(),
            owns_server: false,
        }),
        info,
        path,
        child: Mutex::new(None),
        installer: Mutex::new(None),
        default_user_agent: Mutex::new(None),
    };

    let app = tauri::Builder::default()
        // One copy at a time: a second launch shows this one's window and exits. Two copies
        // would supervise (and in local mode, install) the same server at once.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| show_window(app)))
        .plugin(tauri_plugin_opener::init())
        .manage(shell)
        .invoke_handler(tauri::generate_handler![get_status, report_user_agent, retry, trust_certificate, open_log])
        .setup(|app| {
            // The main window is built here (create: false in tauri.conf.json) so it can send
            // pages outside Automailic to the system browser: sign-in pages above all, since
            // Google refuses sign-in inside an embedded window and the web UI's popups don't
            // exist here. The server reports sign-in results to the UI by itself.
            let server = Url::parse(&app.state::<Shell>().info.origin()).ok();
            let (nav_app, popup_app) = (app.handle().clone(), app.handle().clone());
            let config = app.config().app.windows.first().cloned().expect("main window config");
            let server_for_popups = server.clone();
            tauri::WebviewWindowBuilder::from_config(app, &config)?
                .on_navigation(move |url| {
                    if stays_in_window(url, server.as_ref()) {
                        return true;
                    }
                    open_outside(&nav_app, url);
                    false
                })
                .on_new_window(move |url, _features| {
                    // target=_blank links and window.open: never a second webview.
                    if !stays_in_window(&url, server_for_popups.as_ref()) {
                        open_outside(&popup_app, &url);
                    }
                    tauri::webview::NewWindowResponse::Deny
                })
                .build()?;

            let open = MenuItemBuilder::with_id("open", "Open Automailic").build(app)?;
            let browser = MenuItemBuilder::with_id("browser", "Open in Browser").build(app)?;
            let quit_item = MenuItemBuilder::with_id("quit", "Quit Automailic").build(app)?;
            let menu = MenuBuilder::new(app).items(&[&open, &browser]).separator().items(&[&quit_item]).build()?;
            TrayIconBuilder::with_id("tray")
                .icon(app.default_window_icon().cloned().expect("bundle icon"))
                .tooltip("Automailic")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id().as_ref() {
                    "open" => show_window(app),
                    "browser" => {
                        let url = app.state::<Shell>().info.ui_url();
                        let _ = app.opener().open_url(url, None::<&str>);
                    }
                    "quit" => quit(app),
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                        show_window(tray.app_handle());
                    }
                })
                .build(app)?;

            // A logout, `kill`, or Ctrl+C in a terminal goes through the same quit path as the
            // tray's Quit, so the server this app started doesn't outlive it. (SIGKILL or a crash
            // still orphans it; see desktop/README.md.)
            #[cfg(unix)]
            {
                use signal_hook::consts::{SIGHUP, SIGINT, SIGTERM};
                let mut signals = signal_hook::iterator::Signals::new([SIGTERM, SIGINT, SIGHUP])?;
                let handle = app.handle().clone();
                thread::spawn(move || {
                    if signals.forever().next().is_some() {
                        quit(&handle);
                    }
                });
            }

            let handle = app.handle().clone();
            thread::spawn(move || supervise(handle));
            Ok(())
        })
        .on_window_event(|window, event| {
            // Closing the window hides it; the server keeps running behind the tray icon.
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building the Automailic desktop shell");

    app.run(|app, event| match event {
        #[cfg(target_os = "macos")]
        RunEvent::Reopen { .. } => show_window(app),
        // Cmd+Q / the app menu's Quit: hold the exit until our server has stopped. quit()
        // takes the child first, so its own app.exit(0) passes straight through here.
        RunEvent::ExitRequested { api, .. } if owns_server(app) => {
            api.prevent_exit();
            quit(app);
        }
        // Last resort if the event loop ends some other way.
        RunEvent::Exit => stop_owned_server(app),
        _ => {}
    });
}
