# Stack Build & Deployment Lessons

## [jellyfin, dotnet] Jellyfin 10.11.11 / .NET 9 Plugin Rules
1. `PluginConfiguration` must inherit from `MediaBrowser.Model.Plugins.BasePluginConfiguration`.
2. Include `using Jellyfin.Data.Enums;` for `BaseItemKind`, and use `TaskTriggerInfoType.DailyTrigger` (never `TaskTriggerInfo.TypeDaily`).
3. Expose `public static <Plugin>? Instance { get; private set; }` initialized in the plugin constructor (`Instance = this;`) and read `Instance?.Configuration` dynamically on each run—never register `PluginConfiguration` as a static DI singleton.
4. Never copy `obj/.../ref/` reference assemblies; always copy compiled runtime DLLs from `bin/Release/.../` and delete any stale `meta.json` in the deployed plugin directory.
5. Embedded `Configuration/config.html` must be declared as `<EmbeddedResource>` in `.csproj`, match `IHasWebPages.GetPages()` namespace resource path (`$"{GetType().Namespace}.Configuration.config.html"`), use `data-role="page"` + `class="page type-interior pluginConfigurationPage"`, and bind to the exact plugin GUID via `ApiClient.getPluginConfiguration` / `ApiClient.updatePluginConfiguration`.
6. Respect `DryRun` before mutating `LinkedAlternateVersions` or calling `UpdateItemAsync` (including ghost `.strm` pruning), guard against self-triggered `ItemUpdated` infinite loops (event-driven + debounce + running flag), and always set `PrimaryVersionId` (`dup.SetPrimaryVersionId(primary.Id.ToString("N"))`) updating both primary and duplicate items when merging versions.

## [docker] Docker & Compose Runtime Rules
1. After rebuilding or deploying into a container mount, restart the target container (`docker restart <name>` or `docker compose up -d --build <service>`), wait briefly for initialization, and check `docker logs --tail 80 <container>` for `ERR`, `FTL`, exceptions, or plugin load failures before reporting success.
2. When deploying media stack containers (e.g., `robofuse-stack`), keep `.strm`/`.nfo` cloud workflows intact and never enable local bulk media downloads unless explicitly requested.
