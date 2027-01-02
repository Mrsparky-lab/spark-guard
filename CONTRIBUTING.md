# Known issues, and how you can help

Help is welcome, even if it's just your numbers.

## Known issues

- **Only tried on ASUS Ascent GX10 machines.** We have not run it on NVIDIA's own DGX Spark or other makes.
- **It can't do much about CPU heat,** unless you switch on the optional CPU step. Without it, it only lowers the GPU clock.
- **The first two steps (2600 and 2400 MHz) hardly did anything** under our heavy load, because the GPU was already running at about 2350 MHz.
- **The quick return to full speed** on a cold machine has only been tested by replaying old readings.
- **The narrow sudo rule** has only had its syntax checked. We ran our trials with existing sudo rights.
- **The emergency step** has only been tested with made-up temperatures.
- **We only know what the sensor names mean from our own tests,** see the README. An official source would be welcome.

## Where we'd like help

- **Readings from other machines.** Run `python3 sparkguard.py show` when idle and under load. It changes nothing.
- **CPU heat:** limiting CPU frequency, or pinning work to certain cores, with before and after temperatures.
- **What the sensor names mean,** ideally with a source.
- **The printed stand:** changes that make it run cooler, with a test to show it.

## How to send it

- **Found a problem or have readings?** [Open an issue](https://github.com/Mrsparky-lab/spark-guard/issues/new/choose).
- **Have a fix?** Send a pull request. Keep it small, and run `python3 -m unittest discover -s tests` first.
- **Please don't post** passwords, keys, public IP addresses or full system logs.

This is a hobby project, so replies may take a few days. Anything you send in is shared under the repo's MIT licence.
