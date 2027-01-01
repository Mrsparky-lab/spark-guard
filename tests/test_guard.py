import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import sparkguard as sg  # noqa: E402


def drive(guard, temps, start=0, every=5, complete=True):
    """Feed made-up temperatures, one per check. Returns the level after each."""
    out, t = [], start
    for c in temps:
        _, target = guard.decide(c, complete, t)
        if target is not None:
            guard.applied(target, t)
        out.append(guard.level)
        t += every
    return out


class Rules(unittest.TestCase):
    def setUp(self):
        self.g = sg.Guard(sg.check_config({}))

    def test_three_hot_checks_make_one_step(self):
        self.assertEqual(drive(self.g, [90, 90, 90, 89, 90, 90, 89]), [0, 0, 1, 1, 1, 1, 1])

    def test_never_below_the_lowest_step(self):
        self.assertEqual(drive(self.g, [95] * 100)[-1], 6)

    def test_two_cool_minutes_make_one_step_up(self):
        self.g.level = 2
        levels = drive(self.g, [82] * 26)
        self.assertEqual((levels[23], levels[24], levels[25]), (2, 1, 1))

    def test_a_warm_moment_restarts_the_wait(self):
        self.g.level = 1
        self.assertEqual(drive(self.g, [80] * 20 + [85] + [80] * 20)[-1], 1)

    def test_emergency_goes_to_the_lowest_step_at_once(self):
        self.assertEqual(drive(self.g, [98]), [6])

    def test_unreadable_is_never_cool(self):
        self.g.level = 3
        self.assertEqual(drive(self.g, [None] * 11)[-1], 3)
        self.assertEqual(drive(self.g, [None], start=55)[-1], 6)

    def test_missing_sensor_may_slow_down_but_not_speed_up(self):
        self.g.level = 1
        self.assertEqual(drive(self.g, [60] * 200, complete=False)[-1], 1)
        self.assertEqual(drive(self.g, [91] * 3, complete=False)[-1], 2)

    def test_failed_change_is_tried_again(self):
        for t in range(3):
            target = self.g.decide(91, True, t * 5)[1]
        self.assertEqual(target, 1)
        self.assertEqual(self.g.decide(91, True, 15)[1], 1)  # applied() was not called

    @staticmethod
    def simulate(**cfg):
        """A crude machine under a steady load: fine at 2200 MHz, too hot at 2400."""
        g, temp, changes = sg.Guard(sg.check_config(cfg)), 60.0, 0
        for i in range(6 * 720):  # six hours
            before = g.level
            drive(g, [temp], start=i * 5)
            changes += g.level != before
            mhz = g.cfg["levels"][g.level] or 2500
            temp += ((93 if mhz >= 2400 else 79) - temp) * 5 / 120
        return changes

    def test_waiting_longer_calms_the_see_saw(self):
        plain, calm = self.simulate(max_up_seconds=120), self.simulate()
        self.assertGreater(plain, 60)
        self.assertLess(calm, plain / 2)

    def test_wait_goes_back_to_normal_once_a_step_up_holds(self):
        self.g.level, self.g.wait, self.g.last_up = 1, 1800, 0
        self.g.decide(85, True, 900)
        self.assertEqual(self.g.wait, 120)


    def test_cold_machine_uses_the_normal_wait(self):
        self.g.level, self.g.wait = 3, 1800
        levels = drive(self.g, [60] * 75)  # a little over six minutes
        self.assertEqual((levels[23], levels[24], levels[-1]), (3, 2, 0))
        self.assertEqual(self.g.wait, 1800)

    def test_cool_but_not_cold_keeps_the_longer_wait(self):
        self.g.level, self.g.wait = 1, 480
        levels = drive(self.g, [61] * 97)
        self.assertEqual((levels[95], levels[96]), (1, 0))

    def test_a_short_cold_moment_is_not_enough(self):
        self.g.level, self.g.wait = 1, 1800
        self.assertEqual(drive(self.g, ([50] * 20 + [70]) * 5)[-1], 1)

    def test_missing_sensor_is_never_cold(self):
        self.g.level = 1
        self.assertEqual(drive(self.g, [40] * 200, complete=False)[-1], 1)


class CpuStep(unittest.TestCase):
    def setUp(self):
        self.g = sg.Guard(sg.check_config({"cpu_step": True}), cpu=False)

    def go(self, temps, cpu_hot, start=0):
        out, t = [], start
        for c in temps:
            _, action = self.g.decide(c, True, t, cpu_hot)
            if action is not None:
                self.g.applied(action, t)
                out.append(action)
            t += 5
        return out

    def test_cpu_first_then_gpu(self):
        self.assertEqual(self.go([91] * 9, True), ["cpu limit", 1, 2])

    def test_gpu_heat_leaves_the_cpu_alone(self):
        self.assertEqual(self.go([91] * 6, False), [1, 2])

    def test_gpu_is_raised_before_the_cpu(self):
        self.g.level, self.g.cpu = 1, True
        self.assertEqual(self.go([75] * 60, False), [0, "cpu restore"])

    def test_see_saw_rule_counts_cpu_steps_too(self):
        self.g.cpu = True
        self.assertEqual(self.go([75] * 25, True), ["cpu restore"])
        self.assertEqual(self.go([91] * 3, True, start=200), ["cpu limit"])
        self.assertEqual(self.g.wait, 240)

    def test_without_the_step_nothing_changes(self):
        self.g = sg.Guard(sg.check_config({}))
        self.assertEqual(self.go([91] * 6, True), [1, 2])

    def test_which_side_is_hot(self):
        z = lambda cpu, gpu: [("TSOC", max(cpu or 0, gpu or 0)), ("TS0P", cpu), ("TS1P", 60.0), ("TGPU", gpu)]
        self.assertTrue(sg.cpu_is_hottest(z(91.0, 88.0), 3))
        self.assertFalse(sg.cpu_is_hottest(z(90.0, 88.0), 3))
        self.assertFalse(sg.cpu_is_hottest(z(91.0, None), 3))  # cannot compare, so do not guess
        self.assertFalse(sg.cpu_is_hottest([("acpitz", 95.0)], 3))

    def runner(self, feed, cpu, dry=False):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.set, self.log, it = [], [], iter(feed)
        r = sg.Runner(sg.check_config({"cpu_step": True}), Path(d.name), dry, zones=lambda: next(it), gpu=lambda: (60, 2400),
                      setter=lambda mhz: (self.set.append(mhz) or True, ""), cpu=cpu)
        r.log = self.log.append
        r.start()
        for i in range(len(feed)):
            r.check(i * 5)
        return r

    def test_runner_limits_the_cpu_and_not_the_gpu(self):
        said = []
        r = self.runner([[("TS0P", 92.0), ("TGPU", 75.0)]] * 3, lambda w: said.append(w) or (True, "off"))
        self.assertEqual((said, self.set), (["check", "status", "limit"], []))
        self.assertTrue(json.loads((r.folder / "state.json").read_text())["cpu_limited"])

    def test_emergency_uses_both(self):
        said = []
        self.runner([[("TS0P", 99.0), ("TGPU", 98.0)]], lambda w: said.append(w) or (True, "off"))
        self.assertEqual((said[-1], self.set), ("limit", [1600]))

    def test_unsuitable_machine_or_missing_helper_keeps_the_old_way(self):
        self.runner([[("TS0P", 92.0), ("TGPU", 75.0)]] * 3, lambda w: (False, "no such file"))
        self.assertEqual(self.set, [2600])
        self.assertTrue(any("CPU step is off" in x for x in self.log))

    def test_refused_cpu_limit_is_tried_again(self):
        said = []
        r = self.runner([[("TS0P", 92.0), ("TGPU", 75.0)]] * 5, lambda w: said.append(w) or (w != "limit", "off"))
        self.assertEqual((said.count("limit"), r.guard.cpu), (3, False))

    def test_dry_run_never_calls_limit(self):
        said = []
        self.runner([[("TS0P", 92.0), ("TGPU", 75.0)]] * 4, lambda w: said.append(w) or (True, "off"), dry=True)
        self.assertEqual(said, ["check"])

    def test_sudo_rule_names_only_two_words(self):
        rule = sg.sudoers(sg.check_config({"cpu_step": True}), "me")
        self.assertIn("/usr/local/sbin/sparkguard-cpu limit", rule)
        self.assertNotIn("*", rule)
        self.assertNotIn("sparkguard-cpu", sg.sudoers(sg.check_config({}), "me"))


@unittest.skipIf(os.geteuid() == 0, "as root the helper would change this machine")
class Helper(unittest.TestCase):
    """Runs the real helper script against a copy of the system files."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        (self.root / "run").mkdir()
        for i in range(4):
            self.core(i, 3900000 if i > 1 else 2808000)

    def core(self, i, top, now=None):
        p = self.root / f"sys/devices/system/cpu/cpufreq/policy{i}"
        p.mkdir(parents=True, exist_ok=True)
        (p / "cpuinfo_max_freq").write_text(f"{top}\n")
        (p / "scaling_max_freq").write_text(f"{now or top}\n")

    def now(self):
        return [int((self.root / f"sys/devices/system/cpu/cpufreq/policy{i}/scaling_max_freq").read_text()) for i in range(4)]

    def call(self, word):
        return subprocess.run(["sh", str(ROOT / "sparkguard-cpu"), word], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "SPARKGUARD_TEST_ROOT": str(self.root)})

    def test_limit_and_restore(self):
        self.core(3, 3900000, 3500000)  # somebody had already lowered this one a little
        self.assertEqual(self.call("check").returncode, 0)
        for _ in range(2):  # twice, so the saved originals are not overwritten
            self.assertEqual(self.call("limit").returncode, 0)
        self.assertEqual((self.now(), self.call("status").stdout), ([2808000, 2808000, 3000000, 3000000], "on\n"))
        self.assertEqual(self.call("restore").returncode, 0)
        self.assertEqual((self.now(), self.call("status").stdout), ([2808000, 2808000, 3900000, 3500000], "off\n"))

    def test_never_raises_a_lower_limit(self):
        self.core(2, 3900000, 2000000)
        self.call("limit")
        self.assertEqual(self.now()[2], 2000000)

    def test_refuses_other_machines(self):
        for i in range(4):
            self.core(i, 3900000)
        self.assertNotEqual(self.call("check").returncode, 0)
        self.assertNotEqual(self.call("limit").returncode, 0)
        self.assertEqual(self.now(), [3900000] * 4)

    def test_already_limited_by_somebody_else(self):
        for i in (2, 3):
            self.core(i, 3900000, 3000000)
        self.assertNotEqual(self.call("check").returncode, 0)

    def test_other_words_do_nothing(self):
        self.assertEqual(self.call("2000000").returncode, 2)


class Hardware(unittest.TestCase):
    def test_zones(self):
        with tempfile.TemporaryDirectory() as d:
            for i, t in enumerate(("91000", "", "junk", "-274000")):
                z = Path(d) / f"thermal_zone{i}"
                (z / "device").mkdir(parents=True)
                (z / "temp").write_text(t)
                (z / "type").write_text("acpitz")
            (Path(d) / "thermal_zone0/device/path").write_text("\\_TZ_.TGPU\n")
            self.assertEqual(sg.read_zones(Path(d)), [("TGPU", 91.0), ("acpitz", None), ("acpitz", None), ("acpitz", None)])
            self.assertEqual(sg.read_zones(Path(d) / "nothing"), [])

    def test_hottest(self):
        self.assertEqual(sg.hottest([("a", 80.0), ("b", 91.0)], 79, 2), (91.0, "b", True))
        self.assertEqual(sg.hottest([("a", 80.0), ("b", None)], 79, 2), (80.0, "a", False))
        self.assertEqual(sg.hottest([], 60, 7), (None, "", False))  # the GPU sensor alone is not enough

    def test_nvidia_smi_failures(self):
        def boom(*a, **k):
            raise subprocess.TimeoutExpired("nvidia-smi", 5)
        reply = lambda out, code=0: lambda *a, **k: SimpleNamespace(stdout=out, stderr="", returncode=code)
        self.assertEqual(sg.read_gpu(boom), (None, None))
        self.assertEqual(sg.read_gpu(reply("79, 2340\n")), (79, 2340))
        self.assertEqual(sg.read_gpu(reply("[N/A], 2340\n")), (None, 2340))
        self.assertEqual(sg.read_gpu(reply("79, 2340\n", 9)), (None, None))
        self.assertFalse(sg.set_clock(2000, boom)[0])


class Running(unittest.TestCase):
    def runner(self, temps, dry=False, works=True, **cfg):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.set, self.ran, feed = [], [], iter(temps)
        r = sg.Runner(sg.check_config(cfg), Path(d.name), dry, zones=lambda: [("TGPU", next(feed))], gpu=lambda: (70, 2400),
                      setter=lambda mhz: (self.set.append(mhz) or works, "" if works else "no permission"),
                      run=lambda cmd, **k: self.ran.append(cmd) or SimpleNamespace(returncode=0))
        r.log = lambda text: None
        r.start()
        for i in range(len(temps)):
            r.check(i * 5)
        return r

    def test_real_run(self):
        r = self.runner([91.0] * 3)
        self.assertEqual((self.set, r.cap_file.read_text()), ([2600], "2600"))
        s = json.loads((r.folder / "state.json").read_text())
        self.assertEqual((s["state"], s["hottest_c"], s["limit_mhz"], s["sensor"]), ("hot", 91, 2600, "TGPU"))
        self.assertEqual(sg.Runner(r.cfg, r.folder).guard.level, 1)  # remembered after a restart

    def test_dry_run_changes_nothing(self):
        r = self.runner([99.0] * 5, dry=True, emergency_stop_units=["x.service"])
        self.assertEqual((self.set, self.ran, r.guard.level), ([], [], 6))

    def test_refused_change_is_not_recorded(self):
        r = self.runner([91.0] * 5, works=False)
        self.assertEqual((r.guard.level, len(self.set), r.cap_file.exists()), (0, 3, False))

    def test_emergency_stops_nothing_by_default(self):
        self.runner([99.0] * 3)
        self.assertEqual((self.set, self.ran), ([1600], []))

    def test_emergency_stops_only_named_units_once(self):
        self.runner([99.0] * 3, emergency_stop_units=["train.service"])
        self.assertEqual([c[-1] for c in self.ran], ["train.service"])


class Config(unittest.TestCase):
    def test_example_matches_the_defaults(self):
        self.assertEqual(sg.load_config(str(ROOT / "config.example.toml")), sg.check_config({}))

    def test_permanent_limit(self):
        self.assertEqual(sg.check_config({"max_mhz": 2200})["levels"], [2200, 2000, 1800, 1600])

    def test_bad_values(self):
        for raw in ({"up_c": 95}, {"cold_c": 82}, {"steps_mhz": [1600, 2600]}, {"steps_mhz": []}, {"typo": 1}, {"down_c": "90"},
                    {"emergency_stop_units": ["*"]}, {"emergency_stop_units": ["train-*.service"]}, {"emergency_stop_units": ["--all"]}):
            with self.subTest(raw=raw), self.assertRaises(sg.ConfigError):
                sg.check_config(raw)

    def test_sudo_rule_is_narrow(self):
        rule = sg.sudoers(sg.check_config({}), "me")
        self.assertIn(r"/usr/bin/nvidia-smi -lgc 0\,2600", rule)
        self.assertIn("/usr/bin/nvidia-smi -rgc", rule)
        self.assertNotIn("*", rule)
        self.assertNotIn("NOPASSWD: ALL", rule)


if __name__ == "__main__":
    unittest.main()
