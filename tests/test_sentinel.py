"""Hermetic tests: no real journal, systemd, disks or notifications. Run: python3 -m unittest -v"""

import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

import sys

os.environ["TZ"] = "UTC"
time.tzset()
sys.dont_write_bytecode = True  # the script has no .py suffix; do not litter a stray .pyc next to it

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_loader = importlib.machinery.SourceFileLoader("sentinel", os.path.join(ROOT, "sentinel"))
_spec = importlib.util.spec_from_loader("sentinel", _loader)
sentinel = importlib.util.module_from_spec(_spec)
_loader.exec_module(sentinel)

T0 = 1_800_000_000  # a fixed "now" (2027-01-15 08:00 UTC)
DAY, HOUR = 86400, 3600

TRACE_CS2 = """Process 415899 (cs2) of user 1000 dumped core.

Stack trace of thread 416082:
#0  0x00007f016e9119a0 n/a (n/a + 0x0)
#1  0x00007f017343e5d0 n/a (/run/host/usr/lib/libc.so.6 + 0x3e5d0)
#2  0x00007f0173425685 n/a (/run/host/usr/lib/libc.so.6 + 0x25685)
#3  0x00007f013a44b7bd n/a (/run/host/usr/lib/mangohud/libMangoHud.so + 0x4b7bd)
ELF object binary architecture: AMD x86-64

Stack trace of thread 416083:
#0  0x00007f0173498042 other_thread (libother.so + 0x98042)
"""

TRACE_HEARTH = """Process 1152592 (hearth) of user 1000 dumped core.

Stack trace of thread 1152592:
#0  0x00007fd70318bcec n/a (libgtk-4.so.1 + 0x58bcec)
#1  0x00007fd7030def58 n/a (libgtk-4.so.1 + 0x4def58)
#2  0x00007fd7028b675e n/a (libglib-2.0.so.0 + 0x6175e)
#3  0x00007fd7028bfdb5 g_main_context_iteration (libglib-2.0.so.0 + 0x6adb5)
#4  0x00005626567c41b8 _RNvCskncQKqJJPSN_6hearth4main (hearth + 0x1432c0)
"""

NVME_OK = {
    "model_name": "Fast NVMe 2TB", "serial_number": "S1",
    "smart_status": {"passed": True}, "temperature": {"current": 41}, "power_on_time": {"hours": 1200},
    "nvme_smart_health_information_log": {
        "critical_warning": 0, "available_spare": 100, "available_spare_threshold": 10,
        "percentage_used": 3, "media_errors": 0, "data_units_written": 1000},
}
ATA_BAD = {
    "model_name": "Old HDD 1TB", "smart_status": {"passed": True},
    "ata_smart_attributes": {"table": [
        {"id": 5, "name": "Reallocated_Sector_Ct", "value": 100, "when_failed": "", "raw": {"value": 8}},
        {"id": 197, "name": "Current_Pending_Sector", "value": 100, "when_failed": "", "raw": {"value": 0}},
        {"id": 199, "name": "UDMA_CRC_Error_Count", "value": 200, "when_failed": "", "raw": {"value": 4}},
    ]},
}
DENIED = {"smartctl": {"messages": [{"string": "Smartctl open device: /dev/sda failed: Permission denied",
                                     "severity": "error"}], "exit_status": 2}}


def crash_row(ts, exe, signal="SIGSEGV", message="", pid=100):
    return {"__REALTIME_TIMESTAMP": str(ts * 1_000_000), "COREDUMP_EXE": exe, "COREDUMP_SIGNAL_NAME": signal,
            "COREDUMP_PID": str(pid), "MESSAGE": message or "Process %d (x) of user 1000 dumped core." % pid}


class FakeSystem:
    """A machine made of dictionaries."""

    def __init__(self):
        self.t = T0
        self.host = "testbox"
        self.files = {
            "/proc/sys/kernel/random/boot_id": "boot-1\n",
            "/proc/uptime": "36000.00 1.00\n",
            "/proc/diskstats": "",
            "/proc/mounts": "",
        }
        self.dirs = {}
        self.links = {}
        self.mtimes = {}
        self.vfs = {}
        self.crashes = []
        self.kernel = []
        self.failed = {"system": [], "user": []}
        self.units_ok = {"system": True, "user": True}
        self.flood = {}  # emitter fields tuple -> lines
        self.samples = {}
        self.smart = {}
        self.smartctl_rc = 0
        self.notify_rc = 0
        self.command_rc = 0
        self.sent = []  # (channel, argv)
        self.calls = []

    # --- helpers for tests
    def add_disk(self, name, sectors, rotational=False, model="Disk", by_id=None, removable=False):
        self.dirs.setdefault("/sys/block", [])
        if name not in self.dirs["/sys/block"]:
            self.dirs["/sys/block"].append(name)
        self.files["/sys/block/%s/queue/rotational" % name] = "1\n" if rotational else "0\n"
        self.files["/sys/block/%s/removable" % name] = "1\n" if removable else "0\n"
        self.files["/sys/block/%s/device/model" % name] = model + "\n"
        self.files["/sys/block/%s/size" % name] = "2000000000\n"
        if by_id:
            self.dirs.setdefault("/dev/disk/by-id", []).append(by_id)
            self.links["/dev/disk/by-id/" + by_id] = "/dev/" + name
        self.set_sectors(name, sectors)

    def set_sectors(self, name, sectors):
        lines = [l for l in self.files["/proc/diskstats"].splitlines() if l.split()[2] != name]
        lines.append("   8  0 %s 1 2 3 4 5 6 %d 8 9 10 11" % (name, sectors))
        self.files["/proc/diskstats"] = "\n".join(lines) + "\n"

    def add_mount(self, source, mountpoint, fstype, size, used):
        self.files["/proc/mounts"] += "%s %s %s rw 0 0\n" % (source, mountpoint, fstype)
        self.set_used(mountpoint, size, used)

    def set_used(self, mountpoint, size, used):
        self.vfs[mountpoint] = (4096, size // 4096, (size - used) // 4096, (size - used) // 4096)

    def add_sensor(self, hw, chip, stem, milli, label=None, crit=None):
        base = "/sys/class/hwmon"
        if hw not in self.dirs.setdefault(base, []):
            self.dirs[base].append(hw)
        self.files["%s/%s/name" % (base, hw)] = chip + "\n"
        d = self.dirs.setdefault("%s/%s" % (base, hw), [])
        if stem + "_input" not in d:
            d.append(stem + "_input")
        self.files["%s/%s/%s_input" % (base, hw, stem)] = "%d\n" % milli
        if label:
            self.files["%s/%s/%s_label" % (base, hw, stem)] = label + "\n"
        if crit:
            self.files["%s/%s/%s_crit" % (base, hw, stem)] = "%d\n" % crit

    # --- System interface
    def now(self):
        return self.t

    def hostname(self):
        return self.host

    def read(self, path):
        return self.files.get(path)

    def listdir(self, path):
        return sorted(self.dirs.get(path, []))

    def realpath(self, path):
        return self.links.get(path, path)

    def mtime(self, path):
        return self.mtimes.get(path)

    def statvfs(self, path):
        if path not in self.vfs:
            raise OSError("no such mount")
        return self.vfs[path]

    def which(self, name):
        return "/usr/bin/" + name

    @staticmethod
    def _since(argv):
        for a in argv:
            if a.startswith("--since=@"):
                return int(a[9:])
        return 0

    def run(self, argv, timeout=30):
        self.calls.append(list(argv))
        prog = argv[0]
        if prog == "journalctl":
            since = self._since(argv)
            if any(a.startswith("MESSAGE_ID=") for a in argv):
                rows = [r for r in self.crashes if int(r["__REALTIME_TIMESTAMP"]) // 1_000_000 >= since]
                return 0, "\n".join(json.dumps(r) for r in rows), ""
            if "-p" in argv:
                rows = [{"__REALTIME_TIMESTAMP": str(ts * 1_000_000), "MESSAGE": msg, "SYSLOG_IDENTIFIER": ident}
                        for ts, msg, ident in self.kernel if ts >= since]
                return 0, "\n".join(json.dumps(r) for r in rows), ""
            if "cat" in argv:
                return 0, self.samples.get(argv[-1].split("=", 1)[1], "a sample line") + "\n", ""
            return 0, "", ""
        if prog == "systemctl":
            scope = "user" if "--user" in argv else "system"
            if not self.units_ok[scope]:
                return 1, "", "Failed to connect to bus"
            return 0, json.dumps([{"unit": u, "active": "failed", "description": u + " description"}
                                  for u in self.failed[scope]]), ""
        if prog == "smartctl":
            if self.smartctl_rc == 127:
                return 127, "", "not found"
            return 0, json.dumps(self.smart.get(os.path.basename(argv[-1]), DENIED)), ""
        if prog == "notify-send":
            self.sent.append(("desktop", list(argv)))
            return self.notify_rc, "", ""
        self.sent.append(("command", list(argv)))
        return self.command_rc, "", ""

    def run_lines(self, argv, timeout=120):
        self.calls.append(list(argv))
        out = []
        for (user_unit, unit, ident), n in self.flood.items():
            entry = "__CURSOR=x\n__REALTIME_TIMESTAMP=1\n_BOOT_ID=b\n"
            if ident:
                entry += "SYSLOG_IDENTIFIER=%s\n" % ident
            if unit:
                entry += "_SYSTEMD_UNIT=%s\n" % unit
            if user_unit:
                entry += "_SYSTEMD_USER_UNIT=%s\n" % user_unit
            out.extend([entry + "\n"] * n)
        return iter("".join(out).splitlines(keepends=True))


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.sys = FakeSystem()
        self.cfg, _ = sentinel.merge_config({})

    def run_check(self, advance=0, **kw):
        self.sys.t += advance
        return sentinel.run_check(self.sys, self.cfg, self.dir, **kw)

    def state(self):
        return sentinel.read_json(os.path.join(self.dir, "state.json"), {})

    def kinds(self, events):
        return [(e["kind"], e["level"]) for e in events]


class SignatureTests(unittest.TestCase):
    def test_first_trace_only_and_collapsed_modules(self):
        trace = sentinel.parse_trace(TRACE_CS2)
        self.assertEqual(len(trace), 4)
        self.assertEqual(sentinel.signature_frames(trace, 3), ["?", "libc.so", "libMangoHud.so"])

    def test_function_names_win_over_modules(self):
        frames = sentinel.signature_frames(sentinel.parse_trace(TRACE_HEARTH), 4)
        self.assertEqual(frames, ["libgtk-4.so", "libglib-2.0.so", "g_main_context_iteration", "_RNvC6hearth4main"])

    def test_signature_survives_offsets_and_version_bumps(self):
        a = sentinel.signature_id("/home/u/.config/discord/app-1.0.171/Discord", "SIGTRAP", ["Discord", "libglib-2.0.so"])
        b = sentinel.signature_id("/home/u/.config/discord/app-1.0.172/Discord", "SIGTRAP", ["Discord", "libglib-2.0.so"])
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("Discord-TRAP-"))
        moved = TRACE_CS2.replace("0x3e5d0", "0x4f000").replace("libc.so.6", "libc.so.7")
        self.assertEqual(sentinel.signature_frames(sentinel.parse_trace(moved), 3), ["?", "libc.so", "libMangoHud.so"])

    def test_deleted_library_is_the_same_library(self):
        line = "#2 0x00007fa5ea11975e n/a (/usr/lib/libglib-2.0.so.0.9000.1 (deleted) + 0x6175e)"
        self.assertEqual(sentinel.frame_label(line), "libglib-2.0.so")

    def test_versioned_library_names_do_not_split_a_signature(self):
        a = sentinel.signature_id("/usr/bin/x", "SIGABRT", ["abort", "libgallium-26.3.1-arch1.3.so"])
        b = sentinel.signature_id("/usr/bin/x", "SIGABRT", ["abort", "libgallium-26.3.2-arch1.1.so"])
        self.assertEqual(a, b)

    def test_different_signal_or_frames_differ(self):
        a = sentinel.signature_id("/usr/bin/x", "SIGSEGV", ["a"])
        self.assertNotEqual(a, sentinel.signature_id("/usr/bin/x", "SIGABRT", ["a"]))
        self.assertNotEqual(a, sentinel.signature_id("/usr/bin/x", "SIGSEGV", ["b"]))

    def test_no_trace(self):
        self.assertEqual(sentinel.parse_trace("Process 1 (x) terminated abnormally without generating a coredump."), [])


class CrashTests(Base):
    def test_first_run_is_one_summary_not_one_alert_per_old_dump(self):
        self.sys.crashes = [crash_row(T0 - 9 * DAY, "/usr/bin/zsh"), crash_row(T0 - 8 * DAY, "/usr/bin/zsh"),
                            crash_row(T0 - DAY, "/games/cs2", message=TRACE_CS2)]
        status, events, sent = self.run_check()
        self.assertEqual(self.kinds(events), [("seed", "info")])
        self.assertIn("3 dumps in 2 signatures", events[0]["detail"])
        self.assertIn("zsh SEGV ×2", events[0]["detail"])
        self.assertEqual(len(self.sys.sent), 1)
        self.assertEqual(status["crashes"]["dumps"], 3)
        self.assertFalse(any(s["new"] for s in status["crashes"]["signatures"]))
        self.assertEqual(status["summary"]["level"], "ok")

    def test_repeat_bumps_count_quietly_new_signature_alerts_once(self):
        self.sys.crashes = [crash_row(T0 - DAY, "/games/cs2", message=TRACE_CS2)]
        self.run_check()
        self.sys.sent.clear()
        self.sys.crashes.append(crash_row(T0 + 60, "/games/cs2", message=TRACE_CS2))
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(self.kinds(events), [("crash", "info")])
        self.assertTrue(events[0]["repeat"])
        self.assertEqual(self.sys.sent, [])
        self.assertEqual(status["crashes"]["signatures"][0]["count"], 2)

        self.sys.crashes.append(crash_row(T0 + 1000, "/usr/bin/hearth", message=TRACE_HEARTH))
        self.sys.crashes.append(crash_row(T0 + 1001, "/usr/bin/hearth", message=TRACE_HEARTH))
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(self.kinds(events), [("crash", "alarm")])
        self.assertIn("New crash: hearth SIGSEGV", events[0]["title"])
        self.assertEqual(len(self.sys.sent), 1)
        self.assertIn("New crash: hearth SIGSEGV", " ".join(self.sys.sent[0][1]))
        self.assertEqual(status["summary"]["level"], "alarm")
        new = [s for s in status["crashes"]["signatures"] if s["new"]]
        self.assertEqual([(s["name"], s["count"]) for s in new], [("hearth", 2)])

        # the same dumps are never counted twice, and nothing is sent again
        self.sys.sent.clear()
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(events, [])
        self.assertEqual(self.sys.sent, [])
        self.assertEqual(status["crashes"]["dumps"], 4)

    def test_ignore_exe(self):
        self.cfg["crashes"]["ignore_exe"] = ["/tmp/*"]
        self.run_check()
        self.sys.crashes.append(crash_row(T0 + 60, "/tmp/scratch/unload"))
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(events, [])
        self.assertEqual(status["crashes"]["dumps"], 0)

    def test_journal_unreadable(self):
        self.sys.run = lambda argv, timeout=30: (1, "", "No journal files were opened due to insufficient permissions.")
        status, _, _ = self.run_check()
        self.assertFalse(status["crashes"]["available"])
        self.assertIn("insufficient", status["crashes"]["error"])


class AckTests(Base):
    def ack(self, *argv):
        os.environ["SENTINEL_STATE_DIR"] = self.dir
        self.addCleanup(os.environ.pop, "SENTINEL_STATE_DIR", None)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = sentinel.main(list(argv))
        return rc, out.getvalue() + err.getvalue()

    def test_acked_signature_stays_silent(self):
        self.run_check()
        self.sys.crashes.append(crash_row(T0 + 60, "/usr/bin/hearth", message=TRACE_HEARTH))
        status, _, _ = self.run_check(advance=900)
        sid = status["crashes"]["signatures"][0]["id"]
        rc, text = self.ack("ack", "hearth-SEGV", "--note", "pad button, fixed upstream")
        self.assertEqual(rc, 0, text)
        status = sentinel.read_json(os.path.join(self.dir, "status.json"), {})
        self.assertTrue(status["crashes"]["signatures"][0]["acked"])
        self.assertEqual(status["summary"]["level"], "ok")
        self.sys.sent.clear()
        self.sys.crashes.append(crash_row(T0 + 2000, "/usr/bin/hearth", message=TRACE_HEARTH))
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(events, [])
        self.assertEqual(self.sys.sent, [])
        self.assertEqual(status["crashes"]["signatures"][0]["count"], 2)
        rc, _ = self.ack("unack", sid)
        self.assertEqual(rc, 0)
        self.assertFalse(self.state()["crashes"]["signatures"][sid].get("acked"))

    def test_ambiguous_prefix_needs_all(self):
        self.sys.crashes = [crash_row(T0 - 5, "/usr/bin/zsh", "SIGSEGV"), crash_row(T0 - 4, "/usr/bin/zsh", "SIGABRT")]
        self.run_check()
        rc, text = self.ack("ack", "zsh")
        self.assertEqual(rc, 1)
        self.assertIn("matches 2", text)
        rc, _ = self.ack("ack", "zsh", "--all")
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.state()["acked"]), 2)
        rc, _ = self.ack("ack", "nothing-like-this")
        self.assertEqual(rc, 1)

    def test_ack_a_problem_key(self):
        self.sys.flood = {("", "", "obs"): 20000}
        self.run_check()
        rc, _ = self.ack("ack", "journal:obs")
        self.assertEqual(rc, 0)
        status = sentinel.read_json(os.path.join(self.dir, "status.json"), {})
        self.assertEqual(status["summary"]["level"], "ok")
        self.assertTrue(status["problems"][0]["acked"])


class UnitTests(Base):
    def test_new_failure_then_recovery(self):
        self.sys.failed["system"] = ["old.service"]
        _, events, _ = self.run_check()
        self.assertEqual(self.kinds(events), [("seed", "info")])
        self.assertIn("old.service (system)", events[0]["detail"])
        self.sys.failed["user"] = ["backup.service"]
        status, events, _ = self.run_check(advance=900)
        self.assertEqual([e["title"] for e in events], ["Unit failed: backup.service (user)"])
        self.assertEqual(len(status["units"]["failed"]), 2)
        self.assertEqual(status["summary"]["level"], "warn")
        _, events, _ = self.run_check(advance=900)
        self.assertEqual(events, [])
        self.sys.failed["user"] = []
        _, events, _ = self.run_check(advance=900)
        self.assertEqual([e["title"] for e in events], ["Unit recovered: backup.service (user)"])

    def test_unit_failures_do_not_notify_unless_asked(self):
        self.run_check()
        self.sys.sent.clear()
        self.sys.failed["system"] = ["a.service"]
        self.run_check(advance=900)
        self.assertEqual(self.sys.sent, [])
        self.cfg["notify"]["alarm_kinds"].append("unit")
        self.sys.failed["system"] = ["a.service", "b.service"]
        self.run_check(advance=900)
        self.assertEqual(len(self.sys.sent), 1)
        self.assertIn("b.service", " ".join(self.sys.sent[0][1]))

    def test_bus_unreachable_keeps_what_we_knew(self):
        self.sys.failed["user"] = ["x.service"]
        self.run_check()
        self.sys.units_ok["user"] = False
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(events, [])
        self.assertFalse(status["units"]["available"]["user"])
        self.assertEqual([u["unit"] for u in status["units"]["failed"]], ["x.service"])

    def test_ignore(self):
        self.cfg["units"]["ignore"] = ["flaky-*.service"]
        self.sys.failed["system"] = ["flaky-thing.service"]
        status, _, _ = self.run_check()
        self.assertEqual(status["units"]["failed"], [])


class JournalTests(Base):
    def test_export_parser(self):
        text = "__CURSOR=a\nSYSLOG_IDENTIFIER=obs\n_SYSTEMD_UNIT=user@1000.service\n\n__CURSOR=b\n\n__CURSOR=c\n_COMM=x\n"
        rows = list(sentinel.export_entries(text.splitlines(keepends=True), sentinel.FLOOD_FIELDS))
        self.assertEqual(rows, [{"SYSLOG_IDENTIFIER": "obs", "_SYSTEMD_UNIT": "user@1000.service"}, {}, {"_COMM": "x"}])

    def test_emitter_prefers_service_units(self):
        f = sentinel.emitter_of
        self.assertEqual(f({"_SYSTEMD_USER_UNIT": "obs-bg.service", "_SYSTEMD_UNIT": "user@1000.service",
                            "SYSLOG_IDENTIFIER": "obs"}), ("obs-bg.service", "user-unit"))
        self.assertEqual(f({"_SYSTEMD_USER_UNIT": "app-x.scope", "_SYSTEMD_UNIT": "user@1000.service",
                            "SYSLOG_IDENTIFIER": "obs"}), ("obs", "identifier"))
        self.assertEqual(f({"_SYSTEMD_UNIT": "tailscaled.service", "SYSLOG_IDENTIFIER": "tailscaled"}),
                         ("tailscaled.service", "unit"))
        self.assertEqual(f({"_SYSTEMD_UNIT": "session-1.scope", "_COMM": "bash"}), ("bash", "identifier"))

    def test_flood_flagged_once_with_sample(self):
        self.run_check()
        self.sys.flood = {("", "user@1000.service", "obs"): 10000, ("", "sshd.service", "sshd"): 12}
        self.sys.samples["obs"] = "v4l2-input: /dev/video0: select timed out"
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(self.kinds(events), [("journal", "warn")])
        self.assertIn("40 000 lines/h", events[0]["detail"])
        self.assertIn("select timed out", events[0]["detail"])
        j = status["journal"]
        self.assertEqual(j["total_lines"], 10012)
        self.assertEqual([(r["emitter"], r["flagged"]) for r in j["top"]], [("obs", True), ("sshd.service", False)])
        self.assertEqual(self.sys.sent[1:], [])  # floods are digest material, not alerts
        _, events, _ = self.run_check(advance=900)
        self.assertEqual(events, [])  # still flooding: told once

    def test_short_window_keeps_previous_reading(self):
        self.sys.flood = {("", "", "obs"): 10000}
        self.run_check()
        calls = len([c for c in self.sys.calls if "export" in c])
        status, events, _ = self.run_check(advance=60)
        self.assertEqual(len([c for c in self.sys.calls if "export" in c]), calls)
        self.assertFalse(status["journal"]["fresh"])
        self.assertEqual(status["journal"]["flagged"][0]["emitter"], "obs")
        self.assertEqual(events, [])

    def test_flood_that_stops_clears_after_a_day(self):
        self.sys.flood = {("", "", "obs"): 10000}
        self.run_check()
        self.sys.flood = {}
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(status["summary"]["level"], "ok")
        self.assertEqual(events, [])
        _, events, _ = self.run_check(advance=DAY + 900)
        self.assertEqual([e["title"] for e in events], ["cleared: Journal flood: obs"])

    def test_ignore(self):
        self.cfg["journal"]["ignore"] = ["obs"]
        self.sys.flood = {("", "", "obs"): 10000}
        status, _, _ = self.run_check()
        self.assertEqual(status["journal"]["flagged"], [])


class SeriesTests(unittest.TestCase):
    def test_interpolation(self):
        s = [[0, 0], [100, 1000]]
        self.assertEqual(sentinel.series_at(s, 50), 500)
        self.assertEqual(sentinel.series_at(s, -5), 0)
        self.assertEqual(sentinel.series_at(s, 500), 1000)
        self.assertEqual(sentinel.series_span(s, 100, 40), (60, 600))
        self.assertEqual(sentinel.series_span(s, 100, 4000), (0, 0))

    def test_thinning_bounds_the_history(self):
        s, now = [], T0
        for i in range(60 * 96):  # 60 days of 15-minute samples
            now = T0 + i * 900
            sentinel.series_add(s, now, i, now)
        self.assertLess(len(s), 400)
        self.assertEqual(s[-1], [now, 60 * 96 - 1])
        self.assertGreater(now - s[0][0], 50 * DAY)


class DiskTests(Base):
    GB = 10 ** 9

    def sectors(self, gb):
        return int(gb * self.GB // 512)

    def test_parse_diskstats_and_mounts(self):
        self.assertEqual(sentinel.parse_diskstats(" 259 0 nvme0n1 10 0 20 5 30 0 4096 9 0 1 2\n"), {"nvme0n1": 4096})
        mounts = sentinel.parse_mounts(
            "/dev/nvme0n1p2 / ext4 rw 0 0\n"
            "/dev/nvme0n1p2 /home/u/bind ext4 rw 0 0\n"
            "systemd-1 /mnt/clips autofs rw 0 0\n"
            "//192.0.2.1/Clips /mnt/clips cifs rw 0 0\n"
            "tmpfs /tmp tmpfs rw 0 0\n"
            "/dev/sdb1 /srv/my\\040disk xfs rw 0 0\n")
        self.assertEqual(mounts, [("/dev/nvme0n1p2", "/", "ext4"), ("/dev/sdb1", "/srv/my disk", "xfs")])

    def test_first_sight_spreads_writes_since_boot_over_uptime(self):
        self.sys.files["/proc/uptime"] = "%d 0\n" % (2 * DAY)
        self.sys.add_disk("nvme0n1", self.sectors(400), by_id="nvme-Fast_2TB_S1")
        status, events, _ = self.run_check()
        d = status["disks"]["devices"][0]
        self.assertEqual(d["id"], "nvme-Fast_2TB_S1")
        self.assertAlmostEqual(d["written_24h_bytes"] / self.GB, 200, delta=1)
        self.assertFalse(d["write_flagged"])
        self.assertIn("200 GB written per day since boot", events[0]["detail"])

    def test_heavy_writes_alert_once_then_remind_weekly(self):
        self.sys.add_disk("nvme0n1", self.sectors(10))
        self.run_check()
        self.sys.sent.clear()
        written = 10
        for _ in range(3):  # 150 GB per 15 minutes
            written += 150
            self.sys.set_sectors("nvme0n1", self.sectors(written))
            status, events, _ = self.run_check(advance=900)
        self.assertTrue(status["disks"]["devices"][0]["write_flagged"])
        self.assertEqual(status["summary"]["level"], "alarm")
        self.assertEqual(len(self.sys.sent), 1)
        self.assertIn("Heavy writes: nvme0n1", " ".join(self.sys.sent[0][1]))
        self.assertIn("critical", self.sys.sent[0][1])
        for _ in range(8):  # keeps writing for a week: one reminder, not 8 alerts
            written += 400
            self.sys.set_sectors("nvme0n1", self.sectors(written))
            status, events, _ = self.run_check(advance=DAY)
        self.assertEqual(len(self.sys.sent), 2)
        self.assertIn("still there", " ".join(self.sys.sent[1][1]))

    def test_reboot_and_counter_reset(self):
        self.sys.add_disk("sda", self.sectors(100))
        self.run_check()
        self.sys.set_sectors("sda", self.sectors(110))
        self.run_check(advance=900)
        self.sys.files["/proc/sys/kernel/random/boot_id"] = "boot-2\n"
        self.sys.files["/proc/uptime"] = "300 0\n"
        self.sys.set_sectors("sda", self.sectors(5))  # counter restarted from zero
        status, _, _ = self.run_check(advance=900)
        total = status["disks"]["devices"][0]["written_total_tracked_bytes"]
        self.assertAlmostEqual(total / self.GB, 115, delta=0.01)
        self.sys.set_sectors("sda", self.sectors(1))  # reset without a reboot (replugged)
        status, _, _ = self.run_check(advance=900)
        self.assertAlmostEqual(status["disks"]["devices"][0]["written_total_tracked_bytes"] / self.GB, 116, delta=0.01)

    def test_spinning_disks_need_an_override(self):
        self.sys.add_disk("sdb", self.sectors(0), rotational=True)
        self.run_check()
        self.sys.set_sectors("sdb", self.sectors(900))
        status, _, _ = self.run_check(advance=900)
        self.assertFalse(status["disks"]["devices"][0]["write_flagged"])
        self.cfg["disks"]["write_warn_overrides"] = {"sdb": 500}
        status, _, _ = self.run_check(advance=900)
        self.assertTrue(status["disks"]["devices"][0]["write_flagged"])

    def test_ignored_and_stat_less_devices(self):
        self.sys.add_disk("zram0", 5)
        self.sys.add_disk("loop3", 5)
        status, _, _ = self.run_check()
        self.assertEqual(status["disks"]["devices"], [])

    def test_fill_forecast(self):
        size = 1000 * self.GB
        self.sys.add_mount("/dev/sda2", "/", "ext4", size, 500 * self.GB)
        status, _, _ = self.run_check()
        m = status["disks"]["mounts"][0]
        self.assertIsNone(m["days_to_full"])
        self.assertEqual(m["used_percent"], 50.0)
        used = 500
        for _ in range(4):  # +20 GB a day
            used += 20
            self.sys.set_used("/", size, used * self.GB)
            status, events, _ = self.run_check(advance=DAY)
        m = status["disks"]["mounts"][0]
        self.assertAlmostEqual(m["growth_bytes_per_day"] / self.GB, 20, delta=0.1)
        self.assertAlmostEqual(m["days_to_full"], 21, delta=0.2)
        self.assertFalse(m["flagged"])
        for _ in range(4):  # +50 GB a day: less than 14 days left
            used += 50
            self.sys.set_used("/", size, used * self.GB)
            status, events, _ = self.run_check(advance=DAY)
        m = status["disks"]["mounts"][0]
        self.assertTrue(m["flagged"])
        self.assertLess(m["days_to_full"], 14)
        alarms = [s for s in self.sys.sent[1:]]
        self.assertEqual(len(alarms), 1)
        self.assertIn("Disk filling: /", " ".join(alarms[0][1]))
        self.assertRegex(" ".join(alarms[0][1]), r"full in ~\d+ days at the [\d.]+-day rate \(\+30.0 GB/day\)")

    def test_fill_percent_and_overrides(self):
        size = 1000 * self.GB
        self.sys.add_mount("/dev/sdb1", "/srv/media", "ext4", size, 950 * self.GB)
        status, events, _ = self.run_check()
        self.assertTrue(status["disks"]["mounts"][0]["flagged"])
        self.assertIn("Disk filling: /srv/media: 95 % full", events[0]["detail"])
        self.cfg["disks"]["fill_overrides"] = {"/srv/media": {"percent": 98}}
        status, _, _ = self.run_check(advance=900)
        self.assertFalse(status["disks"]["mounts"][0]["flagged"])
        self.cfg["disks"]["ignore_mounts"] = ["/srv/*"]
        status, _, _ = self.run_check(advance=900)
        self.assertEqual(status["disks"]["mounts"], [])


class SmartTests(Base):
    def test_parse_nvme_ok(self):
        r = sentinel.parse_smart(NVME_OK)
        self.assertTrue(r["available"])
        self.assertEqual(r["problems"], [])
        self.assertEqual(r["attrs"]["wear_percent"], 3)
        self.assertEqual(r["attrs"]["temperature_c"], 41)

    def test_parse_nvme_trouble(self):
        doc = json.loads(json.dumps(NVME_OK))
        doc["smart_status"]["passed"] = False
        doc["nvme_smart_health_information_log"].update(critical_warning=4, media_errors=3, available_spare=5,
                                                        percentage_used=97)
        problems = sentinel.parse_smart(doc)["problems"]
        self.assertEqual(len(problems), 5)
        self.assertIn("SMART overall health FAILED", problems)

    def test_parse_ata(self):
        r = sentinel.parse_smart(ATA_BAD)
        self.assertEqual(r["problems"], ["reallocated 8"])  # CRC errors alone are history, not a problem
        self.assertEqual(r["attrs"]["crc_errors"], 4)

    def test_parse_denied_and_asleep(self):
        self.assertEqual(sentinel.parse_smart(DENIED), {"available": False, "reason": "smartctl needs root"})
        asleep = {"smartctl": {"messages": [{"string": "Device is in STANDBY mode, exit(2)"}]}}
        self.assertTrue(sentinel.parse_smart(asleep)["asleep"])

    def test_unavailable_is_said_once(self):
        self.sys.add_disk("sda", 0)
        self.sys.add_disk("sdb", 0)
        status, events, _ = self.run_check()
        self.assertIn("smartctl needs root", status["disks"]["smart_note"])
        self.assertIn("SMART unavailable", events[0]["detail"])
        self.assertEqual(len([c for c in self.sys.calls if c[0] == "smartctl"]), 1)  # no point asking per disk
        for _ in range(3):
            status, events, _ = self.run_check(advance=7 * HOUR)
            self.assertEqual(events, [])
        self.assertEqual(status["summary"]["level"], "ok")

    def test_not_installed(self):
        self.sys.add_disk("sda", 0)
        self.sys.smartctl_rc = 127
        status, _, _ = self.run_check()
        self.assertEqual(status["disks"]["smart_note"], "SMART unavailable: install smartmontools and enable smartd")

    def test_trouble_alerts_and_growth_alerts_again_next_day(self):
        self.sys.add_disk("sda", 0, model="Old HDD 1TB")
        self.sys.smart["sda"] = json.loads(json.dumps(ATA_BAD))
        self.sys.smart["sda"]["ata_smart_attributes"]["table"][0]["raw"]["value"] = 0
        status, _, _ = self.run_check()
        self.assertEqual(status["disks"]["smart_note"], "")
        self.assertTrue(status["disks"]["devices"][0]["smart"]["available"])
        self.sys.sent.clear()
        self.sys.smart["sda"]["ata_smart_attributes"]["table"][0]["raw"]["value"] = 8
        status, events, _ = self.run_check(advance=7 * HOUR)
        self.assertEqual([e["title"] for e in events], ["SMART trouble: sda"])
        self.assertIn("reallocated 8", events[0]["detail"])
        self.assertEqual(len(self.sys.sent), 1)
        self.sys.smart["sda"]["ata_smart_attributes"]["table"][0]["raw"]["value"] = 16
        status, events, _ = self.run_check(advance=7 * HOUR)  # worse, but he was told 7 h ago
        self.assertEqual([e["title"] for e in events], ["SMART getting worse: sda"])
        self.assertEqual(len(self.sys.sent), 1)
        self.sys.smart["sda"]["ata_smart_attributes"]["table"][0]["raw"]["value"] = 64
        status, events, _ = self.run_check(advance=DAY)
        self.assertIn("reallocated 16 → 64", events[0]["detail"])
        self.assertEqual(len(self.sys.sent), 2)

    def test_helper_dump_is_preferred(self):
        self.sys.add_disk("nvme0n1", 0)
        path = "/var/lib/sentinel/smart/nvme0n1.json"
        self.sys.files[path] = json.dumps(NVME_OK)
        self.sys.mtimes[path] = T0 - HOUR
        status, _, _ = self.run_check()
        smart = status["disks"]["devices"][0]["smart"]
        self.assertEqual((smart["available"], smart["source"]), (True, "helper"))
        self.assertEqual([c for c in self.sys.calls if c[0] == "smartctl"], [])
        self.assertEqual(status["disks"]["smart_note"], "")


class KernelTests(Base):
    def test_io_errors_alarm_everything_else_is_listed(self):
        self.sys.kernel = [(T0 - DAY, "virt/tdx: TDX not supported by the host platform", "kernel")]
        status, events, _ = self.run_check()
        self.assertEqual(status["summary"]["level"], "ok")
        self.assertEqual(status["kernel"]["other_errors"][0]["source"], "virt/tdx")
        self.sys.sent.clear()
        self.sys.kernel += [
            (T0 + 10, "blk_update_request: I/O error, dev sdb, sector 1234 op 0x0:(READ)", "kernel"),
            (T0 + 11, "Buffer I/O error on dev sdb1, logical block 5, async page read", "kernel"),
            (T0 + 12, "Out of memory: Killed process 4242 (main) total-vm:1kB", "kernel"),
            (T0 + 13, "usb usb6-port2: disabled by hub (EMI?), re-enabling...", "kernel"),
        ]
        status, events, _ = self.run_check(advance=900)
        got = {e["key"]: e["level"] for e in events}
        self.assertEqual(got, {"io:sdb": "alarm", "kernel:oom": "warn"})
        self.assertEqual({r["source"] for r in status["kernel"]["other_errors"]}, {"virt/tdx", "oom", "usb"})
        self.assertEqual(status["kernel"]["io_errors"][0]["count"], 2)
        self.assertEqual(len(self.sys.sent), 1)
        self.assertIn("I/O errors: sdb", " ".join(self.sys.sent[0][1]))
        keys = [p["key"] for p in status["problems"]]
        self.assertEqual(keys, ["io:sdb", "kernel:oom"])

        # more errors an hour later: logged, not re-sent; a day later: sent again
        self.sys.kernel.append((self.sys.t + 100, "blk_update_request: I/O error, dev sdb, sector 99", "kernel"))
        _, events, _ = self.run_check(advance=HOUR)
        self.assertEqual([e["title"] for e in events], ["More I/O errors: sdb"])
        self.assertEqual(len(self.sys.sent), 1)
        self.sys.kernel.append((self.sys.t + 100, "blk_update_request: I/O error, dev sdb, sector 100", "kernel"))
        self.run_check(advance=DAY)
        self.assertEqual(len(self.sys.sent), 2)

    def test_smartd_messages_count_as_io(self):
        self.run_check()
        self.sys.kernel.append((T0 + 5, "Device: /dev/sda [SAT], 8 Currently unreadable (pending) sectors", "smartd"))
        _, events, _ = self.run_check(advance=900)
        self.assertEqual([(e["key"], e["level"]) for e in events], [("io:sda", "alarm")])

    def test_io_problem_stays_listed_for_a_week(self):
        self.run_check()
        self.sys.kernel.append((T0 + 5, "nvme0n1: I/O error, dev nvme0n1, sector 5", "kernel"))
        self.run_check(advance=900)
        status, _, _ = self.run_check(advance=3 * DAY)
        self.assertEqual([p["key"] for p in status["problems"]], ["io:nvme0n1"])
        status, events, _ = self.run_check(advance=5 * DAY)
        self.assertEqual(status["problems"], [])


class ThermalTests(Base):
    def test_limits_and_bogus_inputs(self):
        self.sys.add_sensor("hwmon0", "k10temp", "temp1", 83250, label="Tctl")
        self.sys.add_sensor("hwmon1", "nvme", "temp1", 81000, label="Composite", crit=84850)
        self.sys.add_sensor("hwmon2", "nct6799", "temp1", 0, label="PCH")
        self.sys.add_sensor("hwmon2", "nct6799", "temp2", 255000, label="AUXTIN")
        self.sys.add_sensor("hwmon3", "spd5118", "temp1", 44000)
        self.sys.add_sensor("hwmon4", "spd5118", "temp1", 45000)
        status, _, _ = self.run_check()
        sensors = {s["sensor"]: s for s in status["thermals"]["sensors"]}
        self.assertEqual(sorted(sensors), ["k10temp/Tctl", "nvme/Composite", "spd5118/temp1", "spd5118/temp1#2"])
        self.assertEqual(sensors["k10temp/Tctl"]["limit_c"], 95)
        self.assertFalse(sensors["k10temp/Tctl"]["flagged"])
        self.assertAlmostEqual(sensors["nvme/Composite"]["limit_c"], 79.85)
        self.assertTrue(sensors["nvme/Composite"]["flagged"])
        self.assertEqual(status["summary"]["level"], "warn")

    def test_daily_max_and_overrides(self):
        self.cfg["thermals"]["warn_overrides"] = {"k10temp/*": 80}
        self.sys.add_sensor("hwmon0", "k10temp", "temp1", 60000, label="Tctl")
        self.run_check()
        self.sys.add_sensor("hwmon0", "k10temp", "temp1", 88000, label="Tctl")
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(self.kinds(events), [("thermal", "warn")])
        self.sys.add_sensor("hwmon0", "k10temp", "temp1", 55000, label="Tctl")
        status, events, _ = self.run_check(advance=900)
        s = status["thermals"]["sensors"][0]
        self.assertEqual((s["current_c"], s["max_today_c"], s["flagged"]), (55.0, 88.0, False))
        self.assertEqual(events, [])

    def test_disabled(self):
        self.cfg["thermals"]["enabled"] = False
        status, _, _ = self.run_check()
        self.assertEqual(status["thermals"], {"available": False, "enabled": False})


class NotifyTests(Base):
    def new_crash(self, n=1):
        self.sys.crashes.append(crash_row(self.sys.t + n, "/usr/bin/app%d" % n))

    def test_failed_delivery_is_retried(self):
        self.run_check()
        self.sys.sent.clear()
        self.sys.notify_rc = 1  # no notification daemon (not logged in yet)
        self.new_crash()
        status, _, _ = self.run_check(advance=900)
        self.assertEqual(status["notify_pending"], 1)
        self.sys.notify_rc = 0
        self.sys.sent.clear()
        status, events, _ = self.run_check(advance=900)
        self.assertEqual(events, [])
        self.assertEqual(len(self.sys.sent), 1)
        self.assertIn("New crash: app1", " ".join(self.sys.sent[0][1]))
        self.assertEqual(status["notify_pending"], 0)

    def test_command_channel_gets_one_message_per_run(self):
        self.cfg["notify"]["command"] = "/opt/bin/tell-me --quiet"
        self.run_check()
        self.assertEqual([c for c, _ in self.sys.sent], ["command"])  # the first-run summary
        self.assertEqual(self.sys.sent[0][1][:2], ["/opt/bin/tell-me", "--quiet"])
        self.assertTrue(self.sys.sent[0][1][2].startswith("sentinel@testbox: sentinel is watching testbox\n"))
        self.sys.sent.clear()
        self.new_crash(1)
        self.new_crash(2)
        self.sys.kernel.append((self.sys.t + 5, "I/O error, dev sdc, sector 1", "kernel"))
        self.run_check(advance=900)
        self.assertEqual(len(self.sys.sent), 1)
        text = self.sys.sent[0][1][-1]
        self.assertIn("3 new alarms", text)
        self.assertIn("app1", text)
        self.assertIn("app2", text)
        self.assertIn("I/O errors: sdc", text)

    def test_no_notify_flag_sends_nothing_and_does_not_queue(self):
        status, events, _ = self.run_check(send=False)
        self.assertEqual(self.sys.sent, [])
        self.assertEqual(status["notify_pending"], 0)
        self.run_check(advance=900)
        self.assertEqual(self.sys.sent, [])

    def test_desktop_body_is_markup_safe(self):
        self.run_check()
        self.sys.sent.clear()
        self.sys.crashes.append(crash_row(self.sys.t + 1, "/usr/bin/a<b>&c"))
        self.run_check(advance=900)
        argv = self.sys.sent[0][1]
        self.assertEqual(argv[:3], ["notify-send", "-a", "sentinel"])
        self.assertNotIn("<b>", argv[-1])


class DigestTests(Base):
    def digest(self):
        st = self.state()
        status = sentinel.read_json(os.path.join(self.dir, "status.json"), {})
        events = sentinel.read_events(self.dir, st.get("digest", {}).get("last", 0))
        return sentinel.build_digest(st, status, events, self.sys.t)

    def test_empty_after_seed_then_groups_changes(self):
        self.sys.failed["system"] = ["old.service"]
        self.sys.crashes = [crash_row(T0 - DAY, "/games/cs2", message=TRACE_CS2)]
        self.run_check()
        d = self.digest()
        self.assertTrue(d["empty"])
        for i in range(3):
            self.sys.crashes.append(crash_row(self.sys.t + 10, "/games/cs2", message=TRACE_CS2))
            self.run_check(advance=900)
        self.sys.crashes.append(crash_row(self.sys.t + 10, "/usr/bin/hearth", message=TRACE_HEARTH))
        self.sys.failed["system"] = []
        self.run_check(advance=900)
        d = self.digest()
        self.assertFalse(d["empty"])
        self.assertEqual([e["title"] for e in d["new"]], ["New crash: hearth SIGSEGV"])
        self.assertEqual([(r["count"]) for r in d["repeats"]], [3])
        self.assertEqual([e["title"] for e in d["cleared"]], ["Unit recovered: old.service (system)"])
        text = sentinel.render_digest(d, sentinel.Paint(False))
        self.assertIn("cs2 SIGSEGV crashed again ×3 (4 total)", text)
        self.assertNotIn("\033", text)

    def test_undelivered_digest_is_retried_by_the_next_check(self):
        self.run_check()
        self.sys.crashes.append(crash_row(self.sys.t + 10, "/usr/bin/hearth", message=TRACE_HEARTH))
        self.run_check(advance=900)
        st = self.state()
        st["digest"]["retry"] = True  # what `digest --notify` leaves behind when delivery fails
        sentinel.write_json(os.path.join(self.dir, "state.json"), st)
        self.sys.sent.clear()
        self.run_check(advance=900)
        self.assertEqual(len(self.sys.sent), 1)
        self.assertIn("daily digest", " ".join(self.sys.sent[0][1]))
        self.assertIn("New crash: hearth SIGSEGV", self.sys.sent[0][1][-1])
        self.assertFalse(self.state()["digest"]["retry"])
        self.assertTrue(self.digest()["empty"])

    def test_acked_events_leave_the_digest(self):
        self.run_check()
        self.sys.crashes.append(crash_row(self.sys.t + 10, "/usr/bin/hearth", message=TRACE_HEARTH))
        status, _, _ = self.run_check(advance=900)
        self.assertFalse(self.digest()["empty"])
        st = self.state()
        st["acked"] = {"crash:" + status["crashes"]["signatures"][0]["id"]: {"at": 1, "note": ""}}
        sentinel.write_json(os.path.join(self.dir, "state.json"), st)
        self.assertTrue(self.digest()["empty"])

    def test_ongoing_problems_do_not_make_a_digest(self):
        self.sys.flood = {("", "", "obs"): 10000}
        self.run_check()
        self.run_check(advance=900)
        d = self.digest()
        self.assertTrue(d["empty"])
        self.assertEqual([p["key"] for p in d["ongoing"]], ["journal:obs"])


class StatusTests(Base):
    def test_schema_keys_are_stable(self):
        self.sys.add_disk("nvme0n1", 1000, by_id="nvme-X")
        self.sys.add_mount("/dev/nvme0n1p2", "/", "ext4", 10 ** 12, 10 ** 11)
        self.sys.add_sensor("hwmon0", "k10temp", "temp1", 50000, label="Tctl")
        self.sys.crashes = [crash_row(T0 - 5, "/usr/bin/zsh", message=TRACE_CS2)]
        self.sys.flood = {("", "", "obs"): 10}
        status, _, _ = self.run_check()
        self.assertEqual(status["schema"], 1)
        for key in ("version", "host", "generated", "generated_iso", "boot_id", "uptime_s", "seeded_at",
                    "duration_s", "summary", "problems", "crashes", "units", "journal", "disks", "kernel",
                    "thermals", "digest", "notify_pending"):
            self.assertIn(key, status)
        self.assertEqual(set(status["summary"]), {"level", "alarms", "warnings", "headline"})
        self.assertEqual(set(status["crashes"]["signatures"][0]),
                         {"id", "name", "exe", "signal", "frames", "count", "first_seen", "last_seen", "new",
                          "acked", "ack_note", "unit", "last_pid", "core"})
        self.assertEqual(set(status["disks"]["devices"][0]) - {"smart"},
                         {"id", "name", "model", "size_bytes", "rotational", "removable", "written_24h_bytes",
                          "written_per_day_7d_bytes", "written_by_day", "written_total_tracked_bytes", "history_s",
                          "write_limit_bytes_per_day", "write_flagged", "acked"})
        self.assertEqual(set(status["disks"]["mounts"][0]),
                         {"mount", "source", "fstype", "device", "size_bytes", "used_bytes", "avail_bytes",
                          "used_percent", "growth_bytes_per_day", "growth_basis_days", "days_to_full", "flagged",
                          "acked"})
        on_disk = sentinel.read_json(os.path.join(self.dir, "status.json"), {})
        self.assertEqual(on_disk["crashes"], status["crashes"])

    def test_render_plain_and_coloured(self):
        self.sys.add_disk("nvme0n1", 1000)
        self.sys.add_mount("/dev/nvme0n1p2", "/", "ext4", 10 ** 12, 10 ** 11)
        self.sys.add_sensor("hwmon0", "k10temp", "temp1", 50000, label="Tctl")
        self.sys.failed["user"] = ["x.service"]
        self.sys.flood = {("", "", "obs"): 10000}
        self.sys.kernel = [(T0 - 5, "I/O error, dev sda, sector 1", "kernel")]
        self.sys.crashes = [crash_row(T0 - 5, "/usr/bin/zsh", message=TRACE_CS2)]
        status, _, _ = self.run_check()
        plain = sentinel.render_status(status, sentinel.Paint(False), show_all=True, now=T0)
        self.assertNotIn("\033", plain)
        for word in ("SENTINEL", "PROBLEMS", "CRASHES", "UNITS", "JOURNAL", "DISKS", "KERNEL", "THERMALS",
                     "x.service", "zsh SEGV", "io:sda"):
            self.assertIn(word, plain)
        coloured = sentinel.render_status(status, sentinel.Paint(True), now=T0)
        self.assertIn("\033[1;38;2;255;140;26mSENTINEL", coloured)

    def test_one_broken_check_does_not_stop_the_rest(self):
        self.sys.files["/proc/mounts"] = None
        self.sys.listdir = lambda path: (_ for _ in ()).throw(RuntimeError("boom")) if path == "/sys/block" else []
        err = io.StringIO()
        with redirect_stderr(err):
            status, _, _ = self.run_check()
        self.assertIn("RuntimeError", status["disks"]["error"])
        self.assertTrue(status["crashes"]["available"])
        self.assertIn("disks check failed", err.getvalue())


class ConfigTests(unittest.TestCase):
    def test_merge_and_unknown_keys(self):
        cfg, warnings = sentinel.merge_config({"journal": {"warn_lines_per_hour": 50}, "nope": {"a": 1},
                                               "disks": {"typo": 1}})
        self.assertEqual(cfg["journal"]["warn_lines_per_hour"], 50)
        self.assertEqual(cfg["journal"]["top"], sentinel.DEFAULTS["journal"]["top"])
        self.assertEqual(len(warnings), 2)
        self.assertEqual(sentinel.DEFAULTS["journal"]["warn_lines_per_hour"], 3000)  # defaults untouched

    def test_example_config_parses_and_has_no_unknown_keys(self):
        import tomllib
        with open(os.path.join(ROOT, "config.example.toml"), "rb") as f:
            user = tomllib.load(f)
        _, warnings = sentinel.merge_config(user)
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
