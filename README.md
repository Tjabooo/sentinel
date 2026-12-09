# sentinel

[![CI](https://github.com/Tjabooo/sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/Tjabooo/sentinel/actions/workflows/ci.yml) [![Release](https://img.shields.io/github/v/release/Tjabooo/sentinel?include_prereleases&sort=semver)](https://github.com/Tjabooo/sentinel/releases) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A small per-machine health watcher for Linux that notices slow-burning trouble and tells you once, not every time.

Some failures never page anyone: a game that segfaults on every quit, a recorder that writes a
terabyte a day to your only SSD, a service that logs 800,000 lines a day, a disk that dies with no
warning because nothing was reading SMART. Each one is visible in the journal or in `/proc` for
weeks. sentinel reads those places every 15 minutes, groups what it finds, and notifies you the
first time something new shows up. Repeats only bump a counter.

```
SENTINEL desk  ● 1 alarms, 2 warnings  · checked 4 min ago in 0.21 s

PROBLEMS  silence one with: sentinel ack KEY
  ✗ Heavy writes: nvme0n1  disk_write:nvme-FAST_2TB_S1
      1.2 TB written in 24 h (limit 300 GB/day), FAST 2TB
  ! Journal flood: obs  journal:obs
      42 976 lines/h (limit 3 000): "error: v4l2-input: /dev/video0: failed to log status"
  ! Kernel errors: oom  kernel:oom
      3 this week, latest: Out of memory: Killed process 2272791 (main)

CRASHES  702 dumps · 108 signatures · 3 acked
  NEW launcher SEGV                 ×2 12-09          libgtk-4.so ← libglib-2.0.so ← g_main_context_iteration
      launcher-SEGV-5d0c1f2a
      game SEGV                    ×16 11-03 → 12-08  ? ← libc.so ← libMangoHud.so
  ack shell SEGV                  ×239 10-30 → 12-07  libc.so ← zsh

UNITS  none failed

JOURNAL  14 390 lines in 15 min · limit 3 000/h
  obs                                   42 976/h  "error: v4l2-input: /dev/video0: failed to log status"
  tailscaled.service                     1 436/h

DISKS  SMART unavailable: smartctl needs root, install the root helper (README: SMART)
  nvme0n1   FAST 2TB                      24 h 1.2 TB · 1.5 TB/day avg
  /                                       69 % of 2.0 TB · 571 GB free · +21.3 GB/day · full in ~27 days

KERNEL  last 7 days · no I/O errors
  ! oom              ×3  12-09 02:54  Out of memory: Killed process 2272791 (main)

THERMALS  now / max today / limit
  k10temp/Tctl                        62° /  89° / 95°
```

## Features

- **Crashes.** Every core dump systemd-coredump recorded, grouped into signatures: executable +
  signal + the top frames of the crashing thread. A new signature notifies once; repeats only raise
  its count and show up in the digest. `sentinel ack` silences a known one for good.
- **Units.** Failed system and user units, new failures only, and a note when one recovers.
- **Journal floods.** Lines per hour per unit (or per syslog identifier for things started outside
  a service), the top emitters, and a flag with a sample line for anything above the limit.
- **Disk writes.** Bytes written per day per block device from `/proc/diskstats`, surviving
  reboots and counter resets, keyed by `/dev/disk/by-id` so `sda`/`sdb` swapping does not mix
  disks up. Alarm when an SSD takes more than the limit in 24 hours.
- **Fill forecast.** Per mount: "full in ~23 days at the 7-day rate". Alarm when that drops under
  two weeks or the mount passes 92 %.
- **SMART / NVMe health.** Reallocated, pending and uncorrectable sectors, NVMe critical warnings,
  media errors, spare and wear. Alarm on trouble and again when a counter grows. Where SMART cannot
  be read, sentinel says so once and moves on.
- **Kernel I/O errors.** Error-level kernel messages that look like disk trouble are alarms.
  OOM kills, GPU resets and machine checks are warnings. Other kernel errors are just listed.
- **Thermals.** hwmon temperatures: current, today's maximum, 7-day maximum, flag above a limit.
- **One message per run.** Everything a check wants to say goes out as a single notification:
  a desktop notification, or any command you configure on a headless box. Undelivered messages are
  retried on the next run.
- **Daily digest.** What changed since the last one; sent only when there is something in it.
- **Cheap.** One short Python process every 15 minutes at `Nice=19` / idle I/O: about 0.2 s on a
  desktop logging 60,000 lines an hour, 0.06 s on a quiet server.
- **Machine-readable.** `sentinel status --json` and `~/.local/state/sentinel/status.json` follow
  a stable schema (below), meant for dashboards and status bars.

## Install

Needs Linux with systemd and Python 3.11 or newer. No other dependencies, no root.

```sh
git clone https://github.com/Tjabooo/sentinel
cd sentinel
./install.sh
```

That copies `sentinel` to `~/.local/bin`, writes a default config to
`~/.config/sentinel/config.toml`, runs the first check and enables two user timers:
`sentinel.timer` (every 15 minutes) and `sentinel-digest.timer` (daily at 12:00).

Options: `--digest-at HH:MM`, `--interval 15min`, `--quiet-first-run`, `--no-enable`,
`--root-helper`, `--uninstall`.

On a server, enable lingering once so user timers run without a login session:
`loginctl enable-linger $USER`. To read the journal and other users' crashes your user must be in
the `systemd-journal`, `adm` or `wheel` group.

### The first run

The first check has no baseline, so it does not alert on history: every past crash, failed unit
and current condition becomes the baseline and you get **one summary** instead:

```
sentinel is watching desk
Crash history: 702 dumps in 108 signatures since 10-30. Most frequent: zsh SEGV ×241, dunst SEGV ×77, …
Crashed in the last 7 days: launcher, SignalRgb, node, cs2, rofi, Discord.
Failed units: none.
Journal floods: obs 42 976 lines/h, gamemoded.service 9 760 lines/h.
nvme0n1 (FAST 2TB): 1.5 TB written per day since boot (over the limit).
Mounts: / 69 %, /boot 37 %.
SMART unavailable: smartctl needs root, install the root helper (README: SMART).
Everything above is now the baseline: only new trouble notifies. `sentinel status` shows it all.
```

## Usage

```sh
sentinel status            # what the last check saw (colours on a terminal)
sentinel status --all      # every crash signature, emitter and sensor
sentinel status --json     # the same as JSON (schema below)
sentinel digest            # what changed since the last digest, and mark it read
sentinel digest --peek     # look without marking it read
sentinel show cs2-SEGV     # one crash signature: frames of the latest dump, coredumpctl hint
sentinel ack cs2-SEGV-3fa2c1d0 --note "vulkan layer, fixed"   # silence a known crash
sentinel ack journal:obs   # silence any problem by the key shown in `status`
sentinel unack cs2-SEGV-3fa2c1d0
sentinel run               # check now (the timer does this)
sentinel run --no-notify --timing
```

`ack` and `show` accept a unique prefix; `ack --all` applies to every match. `status --exit-code`
exits 1 on warnings and 2 on alarms, for scripts.

## Configuration

`~/.config/sentinel/config.toml`; every key is optional. [`config.example.toml`](config.example.toml)
lists them all with their defaults. The ones you are most likely to touch:

```toml
[notify]
desktop = "auto"                 # notify-send, unless a command is set
command = "~/bin/send-to-phone"  # headless: the message is appended as the last argument
alarm_kinds = ["crash", "disk_write", "disk_fill", "smart", "io"]   # add "unit" on a server
renotify_days = 7                # remind about a problem that is still there (0 = never)

[journal]
warn_lines_per_hour = 3000
ignore = ["my-chatty.service"]

[disks]
write_warn_gb_per_day = 300      # SSDs; spinning disks only with an override
write_warn_overrides = { "nvme1n1" = 1500, "sdb" = 0 }
fill_overrides = { "/srv/media" = { percent = 98 } }

[thermals]
warn_overrides = { "k10temp/*" = 92 }
```

What interrupts you is decided by `alarm_kinds`. Everything else is still recorded, shown by
`status` and included in the digest.

| Kind | Fires when | Default |
| --- | --- | --- |
| `crash` | a crash signature is seen for the first time | notify |
| `disk_write` | an SSD takes more than the limit in 24 h | notify |
| `disk_fill` | a mount will be full within 14 days, or is over 92 % | notify |
| `smart` | SMART reports trouble, or a bad-sector counter grows | notify |
| `io` | the kernel logs disk I/O errors (or smartd complains) | notify |
| `unit` | a unit enters the failed state | digest |
| `journal` | an emitter logs more than the limit | digest |
| `kernel` | OOM kill, GPU reset, machine check, swap write error | digest |
| `thermal` | a sensor is over its limit | digest |

A problem notifies when it appears. If it is still there `renotify_days` later it notifies again;
SMART and I/O trouble that keeps getting worse may notify once a day.

### SMART

`smartctl` needs root, sentinel does not run as root. Two ways to connect them, both optional:

1. **The root helper** (recommended). `./install.sh --root-helper` prints the commands: they install
   a copy of sentinel to `/usr/local/bin` and a system timer that runs `sentinel smart-dump` every
   6 hours, which saves `smartctl -j` for each disk to `/var/lib/sentinel/smart/`. The user-level
   check reads those files. Disks in standby are not woken (`-n standby`).
2. **smartd.** If `smartd` runs, its warnings land in the journal and sentinel raises them as `io`
   alarms. No attribute values in `status`, but no helper either.

Without either, `status` shows "SMART unavailable" and the first-run summary says so once.

## How it works

`sentinel run` is one short process. It asks the machine a handful of questions, compares the
answers with `state.json`, and writes what it concluded.

| Check | Source | Cost control |
| --- | --- | --- |
| Crashes | `journalctl MESSAGE_ID=fc2e22bc…` (the records `coredumpctl` reads, including the stack trace systemd-coredump stored) | only entries newer than the last one seen |
| Units | `systemctl --failed --output=json`, system and `--user` | |
| Journal | `journalctl -o export` with four fields, since the last check | stops counting at `max_lines`; skipped when the window is under 10 minutes |
| Disk writes | `/proc/diskstats`, `/sys/block`, `/dev/disk/by-id` | |
| Fill | `statvfs` on local filesystems from `/proc/mounts` (network and automounts are never touched) | |
| SMART | helper dumps, else `smartctl -j -n standby` | direct calls at most every 6 hours |
| Kernel | `journalctl -p err` for kernel and smartd messages | only newer entries |
| Thermals | `/sys/class/hwmon/*/temp*_input` | |

**Crash signatures.** The id is `name-SIGNAL-hash`, e.g. `cs2-SEGV-3fa2c1d0`. The hash covers the
executable path (version numbers in it are wildcarded, so `app-1.0.171` and `app-1.0.172` are one
program), the signal, and the first three frames of the crashing thread. A frame is its function
name when the dump has symbols, otherwise the library it is in, with no offsets, and runs of the
same label collapse. So a library update does not create a new signature, and "crashed in
MangoHud called from libc" is told apart from "crashed in GTK". Dumps without a stack trace are
grouped by executable and signal.

**Disk history.** Per device sentinel keeps a running total of bytes written (deltas of the
kernel counter; after a reboot or reset the counter restarts and the new value is added whole) and
a thinned series of samples: every check for 26 hours, hourly for 8 days, daily for 60. "24 h",
"7-day average" and the per-day numbers are read off that series. Fill forecasts use the same
series of used bytes per mount. A device seen for the first time gets its writes since boot spread
evenly over the uptime, so the first report is already useful. Writes between the last check and a
shutdown (at most one interval) are not counted.

**Told once.** Every condition is a latch in `state.json`. It fires an event when it turns on,
stays quiet while it is on, and is forgotten after it has been off for a day (a week for errors),
so a flapping condition does not re-alert. Events go to `events.jsonl`; a notification is sent only
for the kinds in `alarm_kinds`, at most one message per run, and is queued for the next run if it
cannot be delivered (no notification daemon yet, command failed).

**Thermals are samples.** A reading every 15 minutes is not a true maximum; a spike between two
checks is missed. Good enough to see a machine that runs hot for hours, which is the point.

## Files

| Path | What |
| --- | --- |
| `~/.config/sentinel/config.toml` | configuration |
| `~/.local/state/sentinel/status.json` | last check, the public schema below; rewritten every run |
| `~/.local/state/sentinel/events.jsonl` | one JSON object per event: `ts, kind, level, key, title, detail` |
| `~/.local/state/sentinel/state.json` | internal bookkeeping; format may change between versions |

Override with `SENTINEL_CONFIG` and `SENTINEL_STATE_DIR`.

## JSON schema (version 1)

`sentinel status --json` prints `status.json`. Timestamps are Unix seconds, sizes are bytes,
temperatures are °C. Fields are only ever added within a schema version; a breaking change bumps
`schema`. Read `summary` for a status bar, `problems` for a list, the sections for detail.

```jsonc
{
  "schema": 1,
  "version": "0.1.0",
  "host": "desk",
  "generated": 1796850000,            // when the check ran
  "generated_iso": "2026-12-09T21:00:00Z",
  "boot_id": "ad2f6d64-…",
  "uptime_s": 68350,
  "seeded_at": 1796849000,            // first run; history before it is baseline
  "duration_s": 0.21,
  "timings_s": { "crashes": 0.006, "journal": 0.11 },
  "notify_pending": 0,                // messages waiting for a working channel

  "summary": {
    "level": "alarm",                 // "ok" | "warn" | "alarm" (acked problems do not count)
    "alarms": 1,
    "warnings": 2,
    "headline": "Heavy writes: nvme0n1 (+2 more)"
  },

  "problems": [                       // what is wrong right now, most serious first
    {
      "kind": "disk_write",           // crash | unit | journal | disk_write | disk_fill | smart | io | kernel | thermal
      "level": "alarm",               // "alarm" | "warn"
      "key": "disk_write:nvme-FAST_2TB_S1",   // pass to `sentinel ack`
      "title": "Heavy writes: nvme0n1",
      "detail": "1.2 TB written in 24 h (limit 300 GB/day), FAST 2TB",
      "since": 1796849000,
      "last_seen": 1796850000,        // latch-based kinds only
      "acked": false
    }
  ],

  "crashes": {
    "available": true,                // false: journal not readable ("error" says why)
    "dumps": 702,
    "signatures_total": 108,
    "acked": 3,
    "dumps_24h_signatures": 4,        // signatures that crashed in the last 24 h
    "signatures": [                   // newest crash first
      {
        "id": "cs2-SEGV-3fa2c1d0",
        "name": "cs2",
        "exe": "/games/cs2/bin/cs2",
        "signal": "SIGSEGV",
        "frames": ["?", "libc.so", "libMangoHud.so"],
        "count": 16,
        "first_seen": 1793653760,
        "last_seen": 1796760000,
        "new": false,                 // first seen after the baseline, under 7 days ago, not acked
        "acked": false,
        "ack_note": "",
        "unit": "session-1.scope",
        "last_pid": 415899,
        "core": true                  // a core file was written for the latest dump
      }
    ]
  },

  "units": {
    "available": { "system": true, "user": true },
    "failed": [ { "unit": "backup.service", "scope": "user", "since": 1796840000, "description": "…" } ]
  },

  "journal": {
    "available": true,
    "fresh": true,                    // false: window too short, this is the previous reading
    "since": 1796849100, "until": 1796850000, "window_s": 900,
    "total_lines": 14390,
    "truncated": false,               // counting stopped at max_lines
    "threshold_lines_per_hour": 3000,
    "top": [                          // busiest emitters, plus every flagged one
      {
        "emitter": "obs",
        "source": "identifier",       // "unit" | "user-unit" | "identifier"
        "lines": 10744, "lines_per_hour": 42976,
        "lines_today": 310000, "lines_yesterday": 790000,
        "flagged": true, "acked": false,
        "sample": "error: v4l2-input: /dev/video0: failed to log status",   // flagged only
        "detail": "42 976 lines/h (limit 3 000): …"                          // flagged only
      }
    ],
    "flagged": [ /* the flagged rows of "top" */ ]
  },

  "disks": {
    "smart_note": "",                 // non-empty when SMART cannot be read, with what to do
    "devices": [
      {
        "id": "nvme-FAST_2TB_S1",     // /dev/disk/by-id name; stable across reboots
        "name": "nvme0n1",            // kernel name right now
        "model": "FAST 2TB",
        "size_bytes": 2000398934016,
        "rotational": false,
        "removable": false,
        "written_24h_bytes": 1200000000000,
        "written_per_day_7d_bytes": 1500000000000,   // null until there is an hour of history
        "written_by_day": { "2026-12-09": 900000000000, "2026-12-08": 1300000000000 },  // local days, up to 7
        "written_total_tracked_bytes": 9000000000000, // since sentinel first saw the device
        "history_s": 68350,           // how much history backs the numbers above
        "write_limit_bytes_per_day": 300000000000,    // null: not checked
        "write_flagged": true,
        "acked": false,
        "smart": {                    // absent for removable devices or with smart = false
          "available": true,
          "reason": "",               // why not, when unavailable
          "source": "helper",         // "helper" | "direct"
          "checked": 1796840000,
          "passed": true,
          "problems": [],             // human-readable; non-empty means alarm
          "attrs": {                  // whichever the device reports
            "temperature_c": 41, "power_on_hours": 1200, "wear_percent": 3,
            "available_spare": 100, "media_errors": 0, "critical_warning": 0,
            "lifetime_written_bytes": 512000000,
            "reallocated": 0, "pending": 0, "offline_uncorrectable": 0,
            "reported_uncorrect": 0, "crc_errors": 0
          }
        }
      }
    ],
    "mounts": [
      {
        "mount": "/", "source": "/dev/nvme0n1p2", "fstype": "ext4", "device": "nvme0n1",
        "size_bytes": 1967000000000, "used_bytes": 1290000000000, "avail_bytes": 571000000000,
        "used_percent": 69.3,
        "growth_bytes_per_day": 21300000000,   // null until 6 h of history; can be negative
        "growth_basis_days": 7.0,              // how many days the rate is measured over
        "days_to_full": 26.8,                  // null when not growing
        "flagged": false, "acked": false
      }
    ]
  },

  "kernel": {
    "available": true,
    "window_days": 7,
    "io_errors": [                    // alarm material, by device
      { "source": "sdb", "count": 12, "first": 1796700000, "last": 1796800000, "sample": "…", "notable": false }
    ],
    "other_errors": [                 // everything else at error level, by subsystem
      { "source": "oom", "count": 3, "first": 1796700000, "last": 1796800000, "sample": "…", "notable": true }
    ]
  },

  "thermals": {
    "enabled": true,
    "sensors": [
      {
        "sensor": "k10temp/Tctl", "chip": "k10temp", "label": "Tctl",
        "current_c": 62.0, "max_today_c": 89.0, "max_7d_c": 91.5,
        "limit_c": 95.0, "flagged": false, "acked": false
      }
    ]
  },

  "digest": { "last": 1796800000 }    // when the digest was last read
}
```

A section whose check is turned off is `{"available": false, "enabled": false}`; one that crashed
is `{"available": false, "error": "…"}` and the other sections are unaffected.

`sentinel digest --json` prints `{schema, host, since, until, empty, new[], repeats[], cleared[],
ongoing[], numbers[]}`, where `new` and `cleared` hold events, `repeats` holds
`{key, title, count, detail}` and `ongoing` holds problems that were already there.

## Development

```sh
python3 -m unittest discover -s tests -v
```

The tests replace the machine with a dictionary-backed fake: no journal, no systemd, no disks, no
notifications.

## License

MIT
