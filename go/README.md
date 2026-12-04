# Go tools

Standalone single-binary utilities that sit beside `magicd` and talk to it
over HTTP/SSE only (no SQLite writes, no Python). Zero external dependencies.

| Tool | What it does |
|------|--------------|
| `strm-doctor/` | Byte-for-byte port of the Python `strm_doctor` (`.strm`/`.nfo` health: `empty_strm`, `malformed_strm`, `missing_nfo`, `duplicates`; `--json`; exit 0/1/2). `parity.sh DIR` diffs it against Python. |
| `magic-ctl/` | `status`, `build` (submit `/hive/stream` + tail SSE, auto-resume from the last event id), `tail JOB_ID`, `watch --path DIR (--exec CMD \| --build SPEC)`. Reads `data/server_token.txt` (or `MAGIC_TOKEN`). Exit 0 ok, 1 failed, 2 usage, 3 unreachable. |
| `magic-gateway/` | SSE fan-out/reconnect gateway in front of magicd (`:8766` -> `:8765`). |

```sh
go test ./strm-doctor/... ./magic-ctl/... ./magic-gateway/...   # from go/, uses go.work
go/install.sh            # release builds (-s -w) into go/bin/ and ~/.local/bin/
```
