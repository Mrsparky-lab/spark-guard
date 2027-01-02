# Spark Guard

A small tool that lowers the GPU clock limit when a DGX Spark (or other GB10 machine) runs hot, and raises it again when it cools.

**It changes your GPU clock limit**, so read the limits at the end before you use it.

## You may not need it

In [our own 10-minute test](https://github.com/Mrsparky-lab/Spark-research/blob/main/docs/thermal.md), a steady GPU load reached 78 to 81 °C on the hottest sensor and nothing slowed down. Many workloads never get near the point where this tool acts. Look first:

```
python3 sparkguard.py show
```

That prints every temperature sensor and changes nothing.

## Why we wrote it

`nvidia-smi` shows one temperature. Linux on our Sparks shows seven more, and the hottest of those is often well above it. During a long job on 31 December 2026 the hottest one read 91 °C while `nvidia-smi` showed 79 °C.

These are the lines from our guard's logs where the hottest sensor was at 89 °C or more. The logs do not cover cooler moments, so this is not an all-day average:

| | Worker | Second Spark |
|---|---|---|
| Lines at 89 °C or more | 410 | 54 |
| Typical gap (median) | 16.5 °C | 26 °C |
| Largest gap | 42 °C | 44 °C |
| Typical gap when `nvidia-smi` showed 75 °C or more | 11 °C (4 to 18) | 9 °C (8 to 9) |
| Typical gap when `nvidia-smi` showed under 60 °C | 37 °C | 40 °C |

The largest gaps came while the GPU sensor was fairly cool. That suggests the heat was coming from another part of the chip, probably the CPU.

**Which sensor is it?** Linux calls all seven `acpitz`. The firmware names are `TSOC`, `TS0E`, `TS0P`, `TS1E`, `TS1P`, `TGPU` and `TUNC`. `TSOC` is not a place of its own: in 4,671 readings on our two Sparks it was always within 0.1 °C of the highest of the other six. `TS0P` follows a busy program on CPU cores 5 to 9 and `TS1P` one on cores 15 to 19, so those two sit near the big CPU cores. `TGPU` is the hottest under a pure GPU load. This is what we measured, not official documentation.

All seven report a critical temperature of 104.8 °C on our machines. `show` prints yours.

## What it does

Every 5 seconds it takes the highest reading of all sensors:

- **90 °C or more, three times in a row:** lower the clock limit one step (2600, 2400, 2200, 2000, 1800, 1600 MHz).
- **82 °C or less for 2 minutes:** raise it one step. The wait gets longer if that keeps failing, as explained below.
- **60 °C or less for 2 minutes:** the job is probably over, so raise it one step even if the wait had become longer.
- **98 °C:** go straight to the lowest step. It can also stop systemd user services, but only ones you name. That is **off** by default.
- **Some sensors missing:** it may slow down, but it will not speed up.
- **No sensor readable for a minute:** go to the lowest step. An unreadable temperature is never treated as cool.
- **The clock change fails:** log it and try again.

Every number is in [config.example.toml](config.example.toml).

## How often ours acted

The version we have been running uses the same temperatures and steps:

| | Period in 2026 | Steps down | Steps up | Emergencies |
|---|---|---|---|---|
| Worker | 29 Dec 02:48 to 31 Dec 13:45 | 53 | 53 | 0 |
| Second Spark | 30 Dec 01:53 to 31 Dec 12:44 | 5 | 5 | 0 |

**These counts are not typical of a stock machine.** The worker sits on a custom 3D-printed stand. Both Sparks are on a shelf with extractor fans above them and the air inlet below, and we changed the airflow partway through. At first one fan blew inward and one outward. Since 30 December at about 15:00 both blow outward. The worker stepped down 20 times before that change and 33 times after, but the jobs were different, so those counts say nothing about the fans.

**The fan direction does seem to matter.** We ran the same 10-minute GPU test on both Sparks before and after. This is the mean of the hottest sensor over the last five minutes:

| | One fan in, one out (29 Dec) | Both out (31 Dec) |
|---|---|---|
| Worker | 81.9 °C (85.9 °C on a newer stand) | 74.8 °C |
| Second Spark | 68.3 °C (67.5 °C) | 75.2 °C |

The figures in brackets are from a second run that day, with the worker on a different stand. Speed and clocks were about the same in every run, and the guard did not step down in the 31 December test.

**Correction, 2 January 2027:** we first wrote that the heat was now shared more evenly. Later tests do not support that. The second Spark started the 31 December test 8 °C warmer. Counted from the starting temperature, the worker heated up by 36 °C instead of 40, and the second Spark by 30 °C instead of 31. So the change seems to have helped the worker by about 4 °C. One or two runs for each setup.

**It see-saws.** Under a steady heavy load the worker kept going between 2200 and 2400 MHz. On 31 December it was usually too hot again 2 to 3 minutes after stepping up.

So this version waits longer. If it gets hot within 15 minutes of a step up, the next wait doubles, up to 30 minutes. In a simple simulation with made-up temperatures, that cut the changes in six hours from 94 to 27.

## Our trials on a real Spark

On 31 December this version ran on the worker twice in place of the old one, for 2 hours 24 minutes and then for 35 minutes. These are the figures from the first trial:

| | Old version | This version |
|---|---|---|
| Time under heavy load | 66 minutes | 68 minutes |
| Steps down in that time | 12 | 7 |

In the second trial it stepped down once in 29 minutes of heavy load. The jobs were not the same, so treat this as a sign that the longer wait helps, not proof. It still see-saws, just less often.

- **It works on real hardware.** Over both trials there were 8 steps down and 10 up, with no failed change and no missing reading. The clock was never above the limit in a reading.
- **The hottest reading was 92.1 °C.** The emergency level was never reached.
- **Average clock under heavy load:** 2241 and 2205 MHz in the two heavy stretches of the first trial, and 2330 MHz in the second trial.
- **The first steps did little.** Under this load the GPU ran at about 2350 MHz by itself, so limits of 2600 and 2400 MHz hardly changed anything. The step to 2200 MHz did the work. If yours is the same, a shorter `steps_mhz` list would act sooner.
- **Returning to full speed was slow, so we added the 60 °C rule.** In the first trial it took 20 minutes after the job ended, on a machine at about 40 °C. Replaying those readings with the new rule gives 6 and a half minutes.
- **The 60 °C rule has not been needed on a real Spark yet.** In the second trial normal clocks were back 4 minutes after the job ended, but the wait had not become longer, so the guard would have done the same without the rule.
- **A dry run is only a guide.** It ran beside the real one and made different choices (6 down, 9 up), because its own steps do not cool anything.

## CPU-heavy work

It does not help much there. It watches every sensor, so it also reacts to heat from the CPU. But the only thing it can turn down is the GPU clock. On 1 January 2027 a software build ran next to a model, the CPU was about 14 °C hotter than the GPU, and our guard slowed the GPU.

What did help on one of our Sparks was limiting the ten big CPU cores to 3000 MHz instead of 3900:

| | Hottest sensor | Speed |
|---|---|---|
| CPU-only job | 85 to 65 °C | writing 5% slower, prompts 19% slower |
| Model on the GPU, writing | 71.5 to about 67 °C | 0 to 2.5% slower |
| Model next to a software build | 88.8 to 77.5 °C on average | model not slower, builds 10% slower |

At 2400 MHz Linux moved the work to the small cores, and the CPU-only job lost about half its speed. These are one to four runs for each setting, on one machine.

Spark Guard can now do this by itself, see below.


## Optional: slow the CPU first

On a Spark the CPU can be the hottest part, for example when a software build runs next to a model. Slowing the GPU hardly helps then. With `cpu_step = true`, Spark Guard first limits the big CPU cores to 3000 MHz instead of 3900. It only slows the GPU if that is not enough. This is **off** by default.

**When it acts:** at the same 90 °C, but only if the CPU sensors (`TS0E`, `TS0P`, `TS1E`, `TS1P`) are at least 3 °C hotter than the GPU one (`TGPU`). If those names are missing, or your machine has other CPU cores, the step stays off. On the way back, the GPU gets its speed back first and then the CPU. At 98 °C both limits go on together.

**What it did on our worker** on 2 January 2027, with a model writing while software was built over and over, 13 minutes each time:

| | Old guard (GPU only), two runs | With the CPU step |
|---|---|---|
| Hottest sensor, average | 88.9 and 88.6 °C | 81.9 °C |
| Time at 90 °C or more | 42% and 37% | 8% |
| GPU slow-downs | 4 and 5 | 0 |
| GPU clock, average | 2214 and 2048 MHz | 2521 MHz |
| Model writing speed | 71.0 and 69.7 tokens/s | 72.5 tokens/s |
| One build | 32.0 and 31.3 s | 34.0 s |

Keeping the big cores at 3000 MHz the whole time was cooler still: 77.5 °C on average, never above 83.2 °C, with builds of 35.0 s.

**What to know:**

- It reacts after three hot checks, so short peaks still get through. The highest reading was 93.4 °C.
- It see-saws too. Twice it was hot again within a minute or so of lifting the limit, so the wait got longer.
- One trial on one ASUS GX10. Going on to slow the GPU as well, and the 98 °C step, are only tested with made-up temperatures.
- Don't set the limit much lower. At 2400 MHz Linux moved the work to the small cores, and a CPU-only job lost about half its speed.

**To use it,** install the small helper that changes the limit, then set `cpu_step = true` in your config and make the sudo rule again:

```
sudo install -m 0755 sparkguard-cpu /usr/local/sbin/sparkguard-cpu
sparkguard-cpu check        # says nothing if your machine is suitable
```

The helper knows four fixed words and takes no numbers. The sudo rule allows only `limit` and `restore`. `sparkguard.py reset` also lifts the CPU limit. To remove the helper: `sudo rm /usr/local/sbin/sparkguard-cpu`.

## Set it up

1. **Try a dry run.** It reads real temperatures and logs what it would do, without changing anything.

   ```
   python3 sparkguard.py run --dry-run
   ```

2. **Allow only the clock commands.** Changing the clock needs root. Please do not give your user passwordless sudo for everything. This prints a rule that allows only the exact commands the guard uses:

   ```
   python3 sparkguard.py sudoers > /tmp/sparkguard.sudoers
   cat /tmp/sparkguard.sudoers        # read it first
   sudo visudo -cf /tmp/sparkguard.sudoers && sudo install -m 0440 /tmp/sparkguard.sudoers /etc/sudoers.d/sparkguard
   ```

   Any program running as your user can then set those clock limits too. If you change `steps_mhz` or `max_mhz`, make the rule again.

3. **Start it.** The unit file expects this repo in `~/spark-guard`. Edit the path if you cloned it somewhere else.

   ```
   mkdir -p ~/.config/systemd/user
   cp sparkguard.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now sparkguard
   loginctl enable-linger
   ```

The log is `~/.local/state/sparkguard/guard.log`. Do not run it next to another tool that sets the GPU clock. Going back to normal clocks also removes a limit you set by hand, so put a permanent limit in `max_mhz` instead.

## Remove it

Stopping the guard leaves the last clock limit in place. `reset` puts the clocks back to normal, so run it before you delete the sudo rule:

```
systemctl --user disable --now sparkguard
python3 sparkguard.py reset
sudo rm /etc/sudoers.d/sparkguard
rm ~/.config/systemd/user/sparkguard.service
```

## Printed stand

The stand one of our Sparks sits on is in [stand/](stand/), with what we measured. It did not run cooler than our old one.

## Help wanted

Known issues, and the things we would like help with, are in [CONTRIBUTING.md](CONTRIBUTING.md). Readings from other machines are especially welcome.

## Limits

- Our logs come from two ASUS Ascent GX10 machines, one of them on a custom stand, on a shelf with extractor fans, running an earlier version of this tool. This tidied version has run for about 3 hours in all on one of them. We used our existing sudo rights for that, so the narrow sudo rule above has only had its syntax checked. The emergency action has only been tested with made-up temperatures.
- When it acts, your GPU is slower. That is how it works.
- It does not replace good airflow or the machine's own protection.
- We cannot promise it prevents damage.
