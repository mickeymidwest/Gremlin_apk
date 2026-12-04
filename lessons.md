# Stack Build & Deployment Lessons

## [jellyfin, dotnet] Jellyfin 10.11.11 / .NET 9 Plugin Rules
1. `PluginConfiguration` must inherit from `MediaBrowser.Model.Plugins.BasePluginConfiguration`.
2. Include `using Jellyfin.Data.Enums;` for `BaseItemKind`, and use `TaskTriggerInfoType.DailyTrigger` (never `TaskTriggerInfo.TypeDaily`).
3. Expose `public static <Plugin>? Instance { get; private set; }` initialized in the plugin constructor (`Instance = this;`) and read `Instance?.Configuration` dynamically on each run—never register `PluginConfiguration` as a static DI singleton.
4. Never copy `obj/.../ref/` reference assemblies; always copy compiled runtime DLLs from `bin/Release/.../` and delete any stale `meta.json` in the deployed plugin directory.
5. Embedded `Configuration/config.html` must be declared as `<EmbeddedResource>` in `.csproj`, match `IHasWebPages.GetPages()` namespace resource path (`$"{GetType().Namespace}.Configuration.config.html"`), use `data-role="page"` + `class="page type-interior pluginConfigurationPage"`, and bind to the exact plugin GUID via `ApiClient.getPluginConfiguration` / `ApiClient.updatePluginConfiguration`.
6. Respect `DryRun` before mutating `LinkedAlternateVersions` or calling `UpdateItemAsync` (including ghost `.strm` pruning), guard against self-triggered `ItemUpdated` infinite loops (event-driven + debounce + running flag), and always set `PrimaryVersionId` (`dup.SetPrimaryVersionId(primary.Id.ToString("N"))`) updating both primary and duplicate items when merging versions.

## [jellyfin, css] Jellyfin 10.11+ Theme & CSS Rules
1. **Where server-wide Custom CSS lives:** Jellyfin 10.11+ stores server-wide Custom CSS in `<jellyfin_config>/config/branding.xml` inside the `<CustomCss>` tag (UI path: **Dashboard → Branding → Custom CSS code**). Never guess paths—locate `branding.xml` on disk or via `docker inspect <jellyfin_container>` mounts first.
2. **Never guess CSS selectors:** Before writing or fixing a selector, search the live `jellyfin-web` bundle inside the running container (e.g., `docker exec <jellyfin> grep -oE '[a-zA-Z0-9_-]*(cardOverlay|headerTabs|itemProgress|emby-tab)[a-zA-Z0-9_-]*' /jellyfin/jellyfin-web/*.js /jellyfin/jellyfin-web/*.css | sort -u`) to confirm the exact class names used by the installed Jellyfin version.
3. **Prefer self-contained CSS over fragile `@import` URLs:** External GitHub raw `@import` themes break silently or get blocked by CSP/network issues. Write self-contained CSS with `:root` variables (e.g., `--blue-accent: #0071EB;`) and `!important` overrides where needed.
4. **Backup + XML safety:** Always copy `branding.xml` to `branding.xml.bak` before editing, properly XML-escape `<`, `>`, and `&` inside `<CustomCss>` if editing the file directly, and validate with `xmllint` or Python `xml.etree.ElementTree.parse()` before finishing.
5. **Known 10.11.11 mobile/web selectors:**
   - Top tabs & active underline: `.headerTabs .emby-tab-button`, `.headerTabs .emby-tab-button-active .emby-button-foreground`
   - Progress bar: `.itemProgressBar`, `.itemProgressBarForeground`
   - Card play buttons (desktop + mobile): `.cardOverlayButton`, `.cardOverlayButton-br`, `.cardOverlayFab-primary`
   - Backgrounds: `.backgroundContainer`, `.skinHeader`, `.mainDrawer`
   - Accents: `.button-submit`, `.mdl-slider-background-lower`, `.playedIndicator`, `.countIndicator`
6. **Client scope reminder:** Server Custom CSS applies to web, mobile web-view apps, and Jellyfin Media Player—native TV apps (Roku, Android TV) ignore it.

## [docker] Docker & Compose Runtime Rules
1. After rebuilding or deploying into a container mount, restart the target container (`docker restart <name>` or `docker compose up -d --build <service>`), wait briefly for initialization, and check `docker logs --tail 80 <container>` for `ERR`, `FTL`, exceptions, or plugin load failures before reporting success.
2. When deploying media stack containers (e.g., `robofuse-stack`), keep `.strm`/`.nfo` cloud workflows intact and never enable local bulk media downloads unless explicitly requested.

## [python] Python & Pytest Rules
1. Pass `py_compile` (and `ruff` fatal checks if installed) cleanly with zero undefined names or syntax errors.
2. Include `test_*.py` unit tests covering expected behavior and failure edge cases so `pytest -q` verifies real runtime behavior.

## [go] Go Build & Test Rules
1. Include a valid `go.mod` and idiomatic `_test.go` unit tests so `go build ./... && go test ./...` passes cleanly with zero unused imports or variables.

## [rust] Rust & Cargo Rules
1. Include `Cargo.toml` and `#[cfg(test)]` tests or integration tests so `cargo build && cargo test` passes cleanly.

## [c, cpp] C / C++ Build & Test Rules
1. Compile cleanly without undefined symbols, missing headers, or linker errors (`cmake --build`, `make`, or `gcc`/`g++`), and include assertions/tests returning non-zero exit codes on failure.
