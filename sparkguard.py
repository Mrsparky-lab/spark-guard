#!/usr/bin/env python3
"""Spark Guard: lowers the GPU clock limit when a DGX Spark / GB10 runs hot.

This tool CHANGES something: the GPU clock limit, through nvidia-smi. With the
optional CPU step it also limits the big CPU cores, through sparkguard-cpu.
Standard library only (Python 3.11+).

  sparkguard.py show             print every temperature sensor (changes nothing)
  sparkguard.py run --dry-run    log what it would do (changes nothing)
  sparkguard.py run              do it
  sparkguard.py reset            put the clocks back to normal
  sparkguard.py sudoers          print the narrow sudo rule it needs
"""
import argparse
import fcntl
import getpass
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path

SMI = "/usr/bin/nvidia-smi"
CPU_TOOL = "/usr/local/sbin/sparkguard-cpu"
CPU_ZONES, GPU_ZONE = ("TS0E", "TS0P", "TS1E", "TS1P"), "TGPU"  # TSOC only repeats the highest
ZONES = Path("/sys/class/thermal")
DEFAULT_CONFIG = "~/.config/sparkguard/config.toml"
STATE_DIR = "~/.local/state/sparkguard"
DEFAULTS = {
    "check_seconds": 5,
    "down_c": 90, "down_checks": 3,
    "up_c": 82, "up_seconds": 120, "cold_c": 60,
    "max_up_seconds": 1800, "settle_seconds": 900,
    "emergency_c": 98, "blind_checks": 12,
    "steps_mhz": [2600, 2400, 2200, 2000, 1800, 1600],
    "max_mhz": 0,
    "emergency_stop_units": [],
    "cpu_step": False, "cpu_margin_c": 3,
}


class ConfigError(Exception):
    pass


def check_config(raw):
    unknown = set(raw) - set(DEFAULTS)
    if unknown:
        raise ConfigError("unknown setting: " + ", ".join(sorted(unknown)))
    c = {**DEFAULTS, **raw}
    whole = lambda v: isinstance(v, int) and not isinstance(v, bool)
    for k, v in c.items():
        if k not in ("steps_mhz", "emergency_stop_units", "cpu_step") and (not whole(v) or v < (0 if k == "max_mhz" else 1)):
            raise ConfigError(f"{k} must be a whole number above 0")
    if not c["cold_c"] < c["up_c"] < c["down_c"] < c["emergency_c"]:
        raise ConfigError("temperatures must go cold_c < up_c < down_c < emergency_c")
    if not isinstance(c["cpu_step"], bool):
        raise ConfigError("cpu_step must be true or false")
    steps = c["steps_mhz"]
    if not isinstance(steps, list) or not steps or not all(whole(s) and 300 <= s <= 4000 for s in steps) \
            or steps != sorted(set(steps), reverse=True):
        raise ConfigError("steps_mhz must be a list of clocks, highest first")
    units = c["emergency_stop_units"]
    if not isinstance(units, list) or not all(isinstance(u, str) and re.fullmatch(r"[A-Za-z0-9][\w.@:-]*\.service", u) for u in units):
        raise ConfigError("emergency_stop_units must be full names ending in .service, without wildcards")
    # Level 0 is the top: normal clocks, or max_mhz if the user wants a permanent limit.
    c["levels"] = [c["max_mhz"]] + [s for s in steps if not c["max_mhz"] or s < c["max_mhz"]]
    return c


def load_config(path=None):
    p = Path(path or DEFAULT_CONFIG).expanduser()
    if not p.exists():
        if path:
            raise ConfigError(f"no config at {p}")
        return check_config({})
    try:
        return check_config(tomllib.loads(p.read_text("utf-8")))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"{p}: {e}") from None


label = lambda mhz: f"{mhz} MHz" if mhz else "normal"


class Guard:
    """The rules, with no hardware in them, so they can be tested with made-up temperatures."""

    def __init__(self, cfg, level=0, cpu=None):
        # cpu: None = no CPU step, False = available, True = the big cores are limited now
        self.cfg, self.level, self.cpu = cfg, level, cpu
        self.hot = self.blind = 0
        self.cool_since = self.cold_since = self.last_up = None
        self.wait = cfg["up_seconds"]

    def decide(self, temp, complete, now, cpu_hot=False):
        """temp is None when nothing could be read. complete is False when some
        sensors are missing: then we may slow down, but never speed up.
        cpu_hot is True when the CPU side is clearly the hottest part.
        Returns (state, action): a new GPU level, "cpu limit", "cpu restore" or None."""
        c, lowest = self.cfg, len(self.cfg["levels"]) - 1
        if temp is None or not complete or temp > c["cold_c"]:
            self.cold_since = None
        elif self.cold_since is None:
            self.cold_since = now
        if self.last_up is not None and now - self.last_up >= c["settle_seconds"]:
            self.last_up, self.wait = None, c["up_seconds"]  # the last step up held
        if temp is None:
            self.cool_since = None
            self.blind += 1
            return "blind", lowest if self.blind >= c["blind_checks"] and self.level < lowest else None
        self.blind = 0
        if temp >= c["emergency_c"]:
            self.cool_since = None
            return "emergency", lowest if self.level < lowest else None
        if temp >= c["down_c"]:
            self.cool_since = None
            self.hot += 1
            if self.hot >= c["down_checks"] and cpu_hot and self.cpu is False:
                return "hot", "cpu limit"  # the GPU is only slowed if this is not enough
            return "hot", self.level + 1 if self.hot >= c["down_checks"] and self.level < lowest else None
        self.hot = 0
        if temp > c["up_c"] or not complete:
            self.cool_since = None
            return "ok" if complete else "sensors missing", None
        if self.cool_since is None:
            self.cool_since = now
        # The longer wait is for a machine under load. Once it is properly cold, the normal one will do.
        ready = now - self.cool_since >= self.wait or (self.cold_since is not None and now - self.cold_since >= c["up_seconds"])
        if not ready:
            return "ok", None
        return "ok", self.level - 1 if self.level > 0 else "cpu restore" if self.cpu else None

    def applied(self, action, now):
        """Call only after the clock really changed. If it failed, the same
        decision comes back at the next check."""
        if action == "cpu restore" or (isinstance(action, int) and action < self.level):
            self.last_up = now
        elif self.last_up is not None:
            # Too hot again soon after speeding up: wait twice as long next time.
            self.wait = min(self.wait * 2, self.cfg["max_up_seconds"])
            self.last_up = None
        if isinstance(action, int):
            self.level = action
        else:
            self.cpu = action == "cpu limit"
        self.hot, self.cool_since, self.cold_since = 0, None, None


# ---------------------------------------------------------------- hardware

def read_zones(base=ZONES):
    """[(name, celsius or None)]. The name comes from the firmware when it gives one."""
    out = []
    for z in sorted(base.glob("thermal_zone*"), key=lambda p: (len(p.name), p.name)):
        def text(name):
            try:
                return (z / name).read_text().strip()
            except (OSError, UnicodeDecodeError):
                return ""
        name = text("device/path").rsplit(".", 1)[-1].rsplit("\\", 1)[-1] or text("type") or z.name
        try:
            c = int(text("temp")) / 1000
        except ValueError:
            c = None
        out.append((name, c if c is not None and 0 < c < 200 else None))
    return out


def read_gpu(run=subprocess.run):
    """(temperature, clock), None for whatever could not be read."""
    try:
        r = run([SMI, "--query-gpu=temperature.gpu,clocks.sm", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5)
        parts = r.stdout.strip().split(",") if r.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        parts = []
    vals = [int(p) if p.strip().isdigit() else None for p in parts[:2]]
    return tuple((vals + [None, None])[:2])


def clock_args(mhz):
    return [SMI, "-lgc", f"0,{mhz}"] if mhz else [SMI, "-rgc"]


def set_clock(mhz, run=subprocess.run):
    cmd = clock_args(mhz) if os.geteuid() == 0 else ["sudo", "-n", *clock_args(mhz)]
    try:
        r = run(cmd, capture_output=True, text=True, timeout=15)
        return r.returncode == 0, (r.stderr or r.stdout).strip().replace("\n", " ")[:200]
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:200]


def cpu_tool(word, run=subprocess.run):
    """(worked, message). Only 'limit' and 'restore' need root."""
    cmd = [CPU_TOOL, word] if word in ("check", "status") or os.geteuid() == 0 else ["sudo", "-n", CPU_TOOL, word]
    try:
        r = run(cmd, capture_output=True, text=True, timeout=15)
        return r.returncode == 0, (r.stdout.strip() or r.stderr.strip()).replace("\n", " ")[:200]
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:200]


def cpu_is_hottest(zones, margin):
    """True only when both sides can be read and the CPU side is clearly hotter."""
    good = {n: c for n, c in zones if c is not None}
    cpu = [good[n] for n in CPU_ZONES if n in good]
    return bool(cpu) and GPU_ZONE in good and max(cpu) - good[GPU_ZONE] >= margin


def hottest(zones, gpu_c, expected):
    """(temperature, sensor name, all sensors present). Zones are what we guard by:
    with every zone unreadable the answer is 'unknown', even if the GPU sensor
    still works, because that sensor can read far lower."""
    good = [(c, n) for n, c in zones if c is not None]
    if not good:
        return None, "", False
    return *max(good + ([(gpu_c, "GPU sensor")] if gpu_c is not None else [])), len(good) >= expected


class Runner:
    def __init__(self, cfg, folder, dry=False, zones=read_zones, gpu=read_gpu, setter=set_clock, run=subprocess.run,
                 cpu=cpu_tool):
        self.cfg, self.folder, self.dry = cfg, folder, dry
        self.zones, self.gpu, self.setter, self.run, self.cpu = zones, gpu, setter, run, cpu
        self.expected, self.previous = 0, ""
        self.cap_file = folder / "cap"
        self.cpu_note, limited = "", None
        if cfg["cpu_step"]:
            ok, why = cpu("check")
            if ok:
                limited = not dry and cpu("status")[1] == "on"
            else:
                self.cpu_note = f"CPU step is off: {why or 'no answer'}"
        self.guard = Guard(cfg, self.remembered(), limited)

    def remembered(self):
        if self.dry:
            return 0
        try:
            return self.cfg["levels"].index(int(self.cap_file.read_text()))
        except (OSError, ValueError):
            return 0

    def log(self, text):
        line = time.strftime("%F %T ") + ("[dry run] " if self.dry else "") + text
        print(line, flush=True)
        with open(self.folder / "guard.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def change(self, action):
        if isinstance(action, str):
            if self.dry:
                return True
            ok, why = self.cpu(action.split()[1])
            if not ok:
                self.log(f"FAILED: {action}: {why or 'no message'}. Will try again.")
            return ok
        level = action
        mhz = self.cfg["levels"][level]
        if self.dry:
            return True
        ok, why = self.setter(mhz)
        if ok:
            self.cap_file.write_text(str(mhz))
        else:
            self.log(f"FAILED to set the clock limit to {label(mhz)}: {why or 'no message'}. Will try again.")
        return ok

    def start(self):
        # Leave clocks alone unless we hold a limit, so we do not undo one set by hand.
        if self.cfg["levels"][self.guard.level]:
            self.change(self.guard.level)
        self.log(f"START limit={label(self.cfg['levels'][self.guard.level])}" + (", CPU step on" if self.guard.cpu is not None else ""))
        if self.cpu_note:
            self.log(self.cpu_note)

    def check(self, now):
        g, levels = self.guard, self.cfg["levels"]
        zones, (gpu_c, mhz) = self.zones(), self.gpu()
        self.expected = max(self.expected, sum(c is not None for _, c in zones))
        temp, name, complete = hottest(zones, gpu_c, self.expected)
        state, target = g.decide(temp, complete, now, cpu_is_hottest(zones, self.cfg["cpu_margin_c"]))
        facts = f"hottest={'unknown' if temp is None else f'{temp:.0f}C'} ({name or 'no sensor'}) gpu_sensor={gpu_c}C clock={mhz}MHz"
        if state != self.previous and state != "ok":
            self.log(f"{state.upper()} {facts}")
        if state == "emergency" and self.previous != "emergency":
            self.stop_units()
        self.previous = state
        if g.cpu is False and (state == "emergency" or state == "blind" and g.blind >= self.cfg["blind_checks"]):
            if self.change("cpu limit"):  # in an emergency both limits go on together
                g.cpu = True
                self.log(f"CPU LIMIT {facts}")
        if isinstance(target, str):
            if self.change(target):
                g.applied(target, now)
                self.log(f"{target.upper()} {facts}")
        elif target is not None:
            before = levels[g.level]
            up = target < g.level
            if self.change(target):
                g.applied(target, now)
                self.log(f"{'UP' if up else 'DOWN'} {facts} limit {label(before)} -> {label(levels[target])}"
                         + ("" if up else f", next step up after {g.wait // 60} min cool, sooner if cold"))
        self.save({"t": int(time.time()), "state": state, "hottest_c": None if temp is None else round(temp), "sensor": name,
                   "gpu_c": gpu_c, "clock_mhz": mhz, "limit_mhz": levels[g.level], "cpu_limited": bool(g.cpu), "dry_run": self.dry})

    def stop_units(self):
        for u in self.cfg["emergency_stop_units"]:
            if self.dry:
                self.log(f"would stop {u}")
                continue
            try:
                ok = self.run(["systemctl", "--user", "stop", "--no-block", u], capture_output=True, timeout=10).returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
            self.log(f"{'stopped' if ok else 'FAILED to stop'} {u}")

    def save(self, state):
        tmp = self.folder / "state.json.tmp"
        tmp.write_text(json.dumps(state))
        os.replace(tmp, self.folder / "state.json")


def show():
    zones = read_zones()
    for name, c in zones:
        print(f"{name:12} {'unreadable' if c is None else f'{c:.0f} C'}")
    crit = set()
    for t in ZONES.glob("thermal_zone*/trip_point_*_type"):
        try:
            if t.read_text().strip() == "critical":
                crit.add(int(t.with_name(t.name.replace("_type", "_temp")).read_text()) / 1000)
        except (OSError, ValueError):
            pass
    print("GPU sensor  ", "unreadable" if read_gpu()[0] is None else f"{read_gpu()[0]} C")
    print("Critical temperature reported by these sensors:", ", ".join(f"{c:g} C" for c in sorted(crit)) or "none given")


def sudoers(cfg, user):
    """Exact commands only. In sudoers a comma inside an argument needs a backslash."""
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", user):
        raise ConfigError("unusual user name, please write the rule by hand")
    cmds = [" ".join(clock_args(m)).replace(",", r"\,") for m in sorted({0, *cfg["levels"]})]
    if cfg["cpu_step"]:
        cmds += [f"{CPU_TOOL} limit", f"{CPU_TOOL} restore"]
    return f"{user} ALL=(root) NOPASSWD: " + ", \\\n    ".join(cmds)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sparkguard", description="Lowers the GPU clock limit when a DGX Spark runs hot.")
    ap.add_argument("--config", help=f"default {DEFAULT_CONFIG}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="print every temperature sensor")
    p = sub.add_parser("run", help="watch and act")
    p.add_argument("--dry-run", action="store_true", help="only log what it would do")
    sub.add_parser("reset", help="put the clocks back to normal")
    sub.add_parser("sudoers", help="print the sudo rule it needs")
    a = ap.parse_args(argv)
    if a.cmd == "show":
        return show()
    try:
        cfg = load_config(a.config)
        if a.cmd == "sudoers":
            print(sudoers(cfg, getpass.getuser()))
            return 0
    except ConfigError as e:
        ap.exit(2, f"sparkguard: {e}\n")
    dry = a.cmd == "run" and a.dry_run
    folder = Path(STATE_DIR).expanduser() / ("dry-run" if dry else "")
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            ap.exit(1, "sparkguard: it is already running. Stop it first.\n")
        if a.cmd == "reset":
            ok, why = set_clock(0)
            if ok:
                (folder / "cap").unlink(missing_ok=True)
            print("GPU clocks are back to normal." if ok else f"Could not reset the GPU clocks: {why}")
            if Path(CPU_TOOL).exists() and cpu_tool("status")[1] == "on":
                cpu_ok, why = cpu_tool("restore")
                print("CPU limit is off." if cpu_ok else f"Could not lift the CPU limit: {why}")
                ok = ok and cpu_ok
            return 0 if ok else 1
        r = Runner(cfg, folder, dry)
        r.start()
        try:
            while True:
                r.check(time.monotonic())
                time.sleep(cfg["check_seconds"])
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    sys.exit(main())
