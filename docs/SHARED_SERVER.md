# Opt-In `AGY_ENABLE_SHARED_SERVER=1` & LS RSS Watchdog

Antigravity CLI **1.5.25+** supports an experimental shared Language Server mode via `AGY_ENABLE_SHARED_SERVER=1`. Rather than spawning a separate embedded server per terminal tab, CLI invocations attach to a shared background server instance.

## Why Opt In

- **Survives terminal closes:** Closing a terminal tab or SSH pane no longer tears down the Language Server state mid-flight.
- **Fixes `agy remote-control` DB visibility:** Keeping a single shared LS avoids split/locked conversation index views across concurrent `agy` sessions.
- **Cuts cold starts & multi-terminal RAM:** Subsequent `agy` CLI tabs reuse the warm server instead of paying repeated startup latency and duplicate per-tab LS memory footprints.

> **Default posture:** Opt-in only. `whitemagic-agy-kit` never forces `AGY_ENABLE_SHARED_SERVER=1` globally and never kills or signals running Antigravity IDE/LS sessions.

---

## Quick LAN Opt-In & Rollback

### Per-shell / ephemeral test

```bash
# Opt in for the current shell
export AGY_ENABLE_SHARED_SERVER=1

# Roll back immediately in the current shell
unset AGY_ENABLE_SHARED_SERVER
```

### Managed drop-in file (never mutates `~/.bashrc`)

`bin/wm-shared-server snippet` manages a dedicated drop-in file at `~/.config/whitemagic/agy_shared_server.env`:

```bash
# Print copy-pasteable opt-in, rollback, and 1-line source hook
bin/wm-shared-server snippet

# Preview drop-in write without touching disk
bin/wm-shared-server snippet --apply --dry-run

# Write ~/.config/whitemagic/agy_shared_server.env -> export AGY_ENABLE_SHARED_SERVER=1
bin/wm-shared-server snippet --apply

# Roll back ~/.config/whitemagic/agy_shared_server.env -> unset AGY_ENABLE_SHARED_SERVER
bin/wm-shared-server snippet --rollback
```

To load the managed drop-in automatically on new shells, add this single line to `~/.bashrc` or `~/.zshrc`:

```bash
[ -f "$HOME/.config/whitemagic/agy_shared_server.env" ] && . "$HOME/.config/whitemagic/agy_shared_server.env"
```

---

## RSS Watchdog & Diagnostics (`bin/wm-shared-server`)

Because a long-lived shared Language Server can accumulate resident memory across sessions, `whitemagic-agy-kit` provides a read-only `/proc` (Linux) and `ps` (macOS fallback) RSS watchdog:

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `WM_AGY_RSS_WARN_MB` | `2048` | Warn threshold (MiB) for total/max LS RSS |
| `WM_AGY_RSS_CRIT_MB` | `4096` | Critical threshold (MiB) for total/max LS RSS |

### CLI Commands

```bash
# Inspect env/profile opt-in, running LS / agy server processes, and RSS health
bin/wm-shared-server status [--json]

# Check `agy --version` (>= 1.5.25), env/profile status, and actionable recommendations
bin/wm-shared-server doctor [--json]

# Scriptable exit codes: 0 = ok, 1 = warn, 2 = critical
bin/wm-shared-server rss-check [--warn-mb 2048] [--crit-mb 4096] [--json]
```

### Hook Integration (Zero-Noise When Off & Healthy)

- **`plugin/hooks/session_start_brief.py`:** Scans `/proc` in `<15 ms` (fail-open). Adds **0 bytes** to Turn-0 output when `AGY_ENABLE_SHARED_SERVER` is off and LS RSS is below `WM_AGY_RSS_WARN_MB`. Surfaces `SharedLS: on (RSS X MiB)` when active, or `SharedLS RSS WARN: X MiB` when RSS exceeds the warn threshold.
- **`plugin/hooks/longevity_hud.py`:** Records `ls_rss_mb` and `shared_server_enabled` into `vitals.json` / `vitals_<san_id>.json` (`<10 ms`, fail-open), and appends `[LS RSS WARN: X MiB]` only when LS RSS reaches `WM_AGY_RSS_WARN_MB`.
