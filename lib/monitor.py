#!/usr/bin/env python3
"""llmserve system monitor — CPU/GPU util, memory/VRAM, power (W), temperatures.

Reads whatever the host exposes without requiring proprietary SDKs:
  • NVIDIA: nvidia-smi (VRAM, util, temp, power)
  • AMD:    amdgpu sysfs (VRAM, temp, power, busy %)
  • Intel:  i915/Xe GT clocks + RAPL package/uncore power (if readable)
  • Always: /proc CPU%, RAM, coretemp / sensors temps
  • Laptop: battery power_now as system draw fallback

Usage:
  python3 lib/monitor.py              # one JSON snapshot
  python3 lib/monitor.py --text       # one human line block
  python3 lib/monitor.py --watch      # live TUI (Ctrl+C to quit)
  python3 lib/monitor.py --watch 0.5  # refresh every 0.5s
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
SYSFS = Path("/sys")
PROC = Path("/proc")


@dataclass
class CpuSnap:
    name: str = ""
    util_pct: float | None = None
    mem_used_mib: float | None = None
    mem_total_mib: float | None = None
    temp_c: float | None = None
    power_w: float | None = None  # package / CPU RAPL
    power_label: str = ""


@dataclass
class GpuSnap:
    vendor: str = ""  # nvidia | amd | intel | ""
    name: str = ""
    util_pct: float | None = None
    mem_used_mib: float | None = None
    mem_total_mib: float | None = None
    temp_c: float | None = None
    power_w: float | None = None
    clock_mhz: float | None = None
    clock_max_mhz: float | None = None
    note: str = ""


@dataclass
class SystemSnap:
    ts: float = 0.0
    cpu: CpuSnap = field(default_factory=CpuSnap)
    gpus: list[GpuSnap] = field(default_factory=list)
    battery_w: float | None = None
    battery_status: str = ""
    llama_rss_mib: float | None = None
    hints: list[str] = field(default_factory=list)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    t = _read_text(path)
    if t is None:
        return None
    try:
        return int(t.split()[0])
    except (ValueError, IndexError):
        return None


def _read_float(path: Path) -> float | None:
    t = _read_text(path)
    if t is None:
        return None
    try:
        return float(t.split()[0])
    except (ValueError, IndexError):
        return None


def _cpu_model() -> str:
    try:
        for line in (PROC / "cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "CPU"


def _cpu_times() -> tuple[int, int] | None:
    """Return (idle+iowait, total) jiffies from /proc/stat."""
    try:
        line = (PROC / "stat").read_text(encoding="utf-8").splitlines()[0]
    except OSError:
        return None
    parts = line.split()
    if len(parts) < 5 or parts[0] != "cpu":
        return None
    nums = [int(x) for x in parts[1:]]
    total = sum(nums)
    idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
    return idle, total


def _mem_mib() -> tuple[float, float]:
    total = avail = 0.0
    try:
        for line in (PROC / "meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total = int(line.split()[1]) / 1024.0
            elif line.startswith("MemAvailable:"):
                avail = int(line.split()[1]) / 1024.0
    except OSError:
        pass
    used = max(0.0, total - avail) if total else 0.0
    return used, total


def _hwmon_by_name() -> dict[str, Path]:
    out: dict[str, Path] = {}
    root = SYSFS / "class" / "hwmon"
    if not root.is_dir():
        return out
    for hw in root.iterdir():
        name = _read_text(hw / "name")
        if name:
            out[name] = hw
    return out


def _coretemp_package_c(hwmons: dict[str, Path]) -> float | None:
    hw = hwmons.get("coretemp")
    if not hw:
        # zenpower / k10temp for AMD CPUs
        for key in ("k10temp", "zenpower", "cpu_thermal"):
            hw = hwmons.get(key)
            if hw:
                break
    if not hw:
        return None
    # Prefer temp1 (Package id 0 / Tctl); else max of temp*_input
    t = _read_int(hw / "temp1_input")
    if t is not None:
        return t / 1000.0
    vals: list[float] = []
    for p in sorted(hw.glob("temp*_input")):
        v = _read_int(p)
        if v is not None:
            vals.append(v / 1000.0)
    return max(vals) if vals else None


class RaplSampler:
    """Delta energy_uj → watts for Intel RAPL domains."""

    def __init__(self) -> None:
        self._prev: dict[str, tuple[int, float]] = {}
        self.denied = False
        self.domains: dict[str, Path] = {}
        root = SYSFS / "class" / "powercap"
        if not root.is_dir():
            return
        for d in sorted(root.glob("intel-rapl*")):
            if not d.is_dir():
                continue
            name = _read_text(d / "name")
            energy = d / "energy_uj"
            if name and energy.exists():
                # Prefer unique names; nested domains share package-* labels sometimes
                key = name if name not in self.domains else f"{name}:{d.name}"
                self.domains[key] = energy

    def sample(self) -> dict[str, float | None]:
        now = time.monotonic()
        out: dict[str, float | None] = {}
        for name, path in self.domains.items():
            try:
                uj = int(path.read_text().strip())
            except PermissionError:
                self.denied = True
                out[name] = None
                continue
            except OSError:
                out[name] = None
                continue
            prev = self._prev.get(name)
            self._prev[name] = (uj, now)
            if prev is None:
                out[name] = None
                continue
            prev_uj, prev_t = prev
            dt = now - prev_t
            if dt <= 0:
                out[name] = None
                continue
            duj = uj - prev_uj
            if duj < 0:
                # counter wrap
                out[name] = None
                continue
            out[name] = (duj / dt) / 1_000_000.0  # uJ/s → W
        return out


def _battery() -> tuple[float | None, str]:
    bat = SYSFS / "class" / "power_supply" / "BAT0"
    if not bat.is_dir():
        # first BAT*
        root = SYSFS / "class" / "power_supply"
        if root.is_dir():
            for c in sorted(root.iterdir()):
                if c.name.startswith("BAT") and (c / "power_now").exists():
                    bat = c
                    break
            else:
                return None, ""
        else:
            return None, ""
    status = _read_text(bat / "status") or ""
    # power_now is µW on most kernels
    pw = _read_int(bat / "power_now")
    if pw is not None and pw > 0:
        return pw / 1_000_000.0, status
    # fallback: current_now (µA) * voltage_now (µV)
    cur = _read_int(bat / "current_now")
    volt = _read_int(bat / "voltage_now")
    if cur is not None and volt is not None and cur > 0 and volt > 0:
        return (cur * volt) / 1e12, status
    return None, status


def _llama_rss_mib() -> float | None:
    """Best-effort RSS of our llama-server (shared state pid or pgrep)."""
    root = Path(os.environ.get("LLMSERVE_ROOT", "") or Path(__file__).resolve().parent.parent)
    pid_file = root / "state" / "llama-server.pid"
    pid: int | None = None
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text().strip())
        except ValueError:
            pid = None
    if pid is None:
        try:
            out = subprocess.check_output(
                ["pgrep", "-n", "-f", "llama[- ]server"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            if out:
                pid = int(out.splitlines()[0])
        except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
            return None
    status = Path(f"/proc/{pid}/status")
    if not status.is_file():
        return None
    try:
        for line in status.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024.0
    except OSError:
        return None
    return None


def _nvidia_gpus() -> list[GpuSnap]:
    if not shutil.which("nvidia-smi"):
        return []
    query = (
        "name,utilization.gpu,memory.used,memory.total,"
        "temperature.gpu,power.draw,clocks.sm,clocks.max.sm"
    )
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                f"--query-gpu={query}",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return []

    def num(s: str) -> float | None:
        s = s.strip()
        if not s or s.upper() == "N/A" or s == "[N/A]":
            return None
        try:
            return float(s)
        except ValueError:
            return None

    gpus: list[GpuSnap] = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 8:
            continue
        gpus.append(
            GpuSnap(
                vendor="nvidia",
                name=parts[0],
                util_pct=num(parts[1]),
                mem_used_mib=num(parts[2]),
                mem_total_mib=num(parts[3]),
                temp_c=num(parts[4]),
                power_w=num(parts[5]),
                clock_mhz=num(parts[6]),
                clock_max_mhz=num(parts[7]),
            )
        )
    return gpus


def _amd_gpus() -> list[GpuSnap]:
    gpus: list[GpuSnap] = []
    drm = SYSFS / "class" / "drm"
    if not drm.is_dir():
        return gpus
    for card in sorted(drm.glob("card[0-9]*")):
        if "-" in card.name:
            continue
        dev = card / "device"
        if not (dev / "mem_info_vram_total").exists():
            continue
        vendor = _read_text(dev / "vendor") or ""
        # AMD PCI vendor 0x1002
        if vendor and vendor != "0x1002":
            continue
        used = _read_int(dev / "mem_info_vram_used")
        total = _read_int(dev / "mem_info_vram_total")
        busy = _read_int(dev / "gpu_busy_percent")
        # hwmon under device
        temp = power = clock = clock_max = None
        hwmon_root = dev / "hwmon"
        if hwmon_root.is_dir():
            for hw in hwmon_root.iterdir():
                t = _read_int(hw / "temp1_input")
                if t is not None:
                    temp = t / 1000.0
                # power1_average is µW
                p = _read_int(hw / "power1_average")
                if p is not None:
                    power = p / 1_000_000.0
                f = _read_int(hw / "freq1_input")
                if f is not None:
                    clock = f / 1_000_000.0  # Hz → MHz
        # pp_dpm_sclk current *
        sclk = _read_text(dev / "pp_dpm_sclk")
        if sclk:
            for line in sclk.splitlines():
                if "*" in line:
                    # e.g. "0: 300Mhz *"
                    tok = line.replace("*", "").split(":")[-1].strip().lower().replace("mhz", "")
                    try:
                        clock = float(tok)
                    except ValueError:
                        pass
        name = _read_text(dev / "product_name") or f"AMD {card.name}"
        gpus.append(
            GpuSnap(
                vendor="amd",
                name=name,
                util_pct=float(busy) if busy is not None else None,
                mem_used_mib=(used / (1024 * 1024)) if used is not None else None,
                mem_total_mib=(total / (1024 * 1024)) if total is not None else None,
                temp_c=temp,
                power_w=power,
                clock_mhz=clock,
                clock_max_mhz=clock_max,
            )
        )
    return gpus


def _intel_igpu(rapl_w: dict[str, float | None]) -> GpuSnap | None:
    drm = SYSFS / "class" / "drm"
    if not drm.is_dir():
        return None
    card_path: Path | None = None
    for card in sorted(drm.glob("card[0-9]*")):
        if "-" in card.name:
            continue
        # Prefer cards with gt_* freq nodes (i915 / xe)
        if (card / "gt_cur_freq_mhz").exists() or (card / "gt" / "gt0" / "rps_cur_freq_mhz").exists():
            card_path = card
            break
        driver = _read_text(card / "device" / "driver")
        # driver is a symlink — basename
        link = card / "device" / "driver"
        if link.is_symlink():
            drv = link.resolve().name
            if drv in ("i915", "xe", "ivpu"):
                card_path = card
                break
    if card_path is None:
        return None

    cur = _read_float(card_path / "gt_cur_freq_mhz")
    act = _read_float(card_path / "gt_act_freq_mhz")
    mx = _read_float(card_path / "gt_max_freq_mhz") or _read_float(card_path / "gt_RP0_freq_mhz")
    gt0 = card_path / "gt" / "gt0"
    if cur is None and gt0.is_dir():
        cur = _read_float(gt0 / "rps_cur_freq_mhz")
        act = act or _read_float(gt0 / "rps_act_freq_mhz")
        mx = mx or _read_float(gt0 / "rps_max_freq_mhz") or _read_float(gt0 / "rps_RP0_freq_mhz")

    clock = act or cur
    util = None
    if clock is not None and mx and mx > 0:
        util = min(100.0, max(0.0, (clock / mx) * 100.0))

    # Uncore RAPL ≈ iGPU / uncore fabric on many Intel parts
    uncore = rapl_w.get("uncore")
    pci = _read_text(card_path / "device" / "device") or ""
    name = "Intel iGPU"
    # Try a friendlier name from uevent or modalias — keep short
    drv_link = card_path / "device" / "driver"
    if drv_link.is_symlink():
        name = f"Intel iGPU ({drv_link.resolve().name})"

    note = "shared system RAM (no discrete VRAM)"
    return GpuSnap(
        vendor="intel",
        name=name,
        util_pct=util,
        mem_used_mib=None,
        mem_total_mib=None,
        temp_c=None,  # usually no separate GPU temp on Ice Lake UHD
        power_w=uncore,
        clock_mhz=clock,
        clock_max_mhz=mx,
        note=note + (f"  pci={pci}" if pci else ""),
    )


_rapl = RaplSampler()
_prev_cpu: tuple[int, int] | None = None


def sample() -> SystemSnap:
    global _prev_cpu
    snap = SystemSnap(ts=time.time())
    hwmons = _hwmon_by_name()

    # CPU
    cpu = CpuSnap(name=_cpu_model())
    times = _cpu_times()
    if times and _prev_cpu:
        idle0, tot0 = _prev_cpu
        idle1, tot1 = times
        didle = idle1 - idle0
        dtot = tot1 - tot0
        if dtot > 0:
            cpu.util_pct = max(0.0, min(100.0, (1.0 - didle / dtot) * 100.0))
    if times:
        _prev_cpu = times
    used, total = _mem_mib()
    cpu.mem_used_mib = used
    cpu.mem_total_mib = total
    cpu.temp_c = _coretemp_package_c(hwmons)

    rapl_w = _rapl.sample()
    pkg = rapl_w.get("package-0")
    if pkg is None:
        # some boards name it differently
        for k, v in rapl_w.items():
            if k.startswith("package"):
                pkg = v
                break
    if pkg is not None:
        cpu.power_w = pkg
        cpu.power_label = "package"
    elif rapl_w.get("core") is not None:
        cpu.power_w = rapl_w["core"]
        cpu.power_label = "core"
    if _rapl.denied:
        snap.hints.append(
            "Intel RAPL power is root-only here. Fix once with:\n"
            "  sudo chmod -R a+r /sys/class/powercap/intel-rapl*\n"
            "  # or: sudo setfacl -m u:$USER:r /sys/class/powercap/intel-rapl:0/energy_uj"
        )
    elif _rapl.domains and pkg is None and not _rapl.denied:
        # first sample has no delta yet — not a hint
        pass

    bat_w, bat_st = _battery()
    snap.battery_w = bat_w
    snap.battery_status = bat_st

    snap.llama_rss_mib = _llama_rss_mib()

    # GPUs: prefer discrete (nvidia/amd); else intel iGPU
    gpus = _nvidia_gpus()
    if not gpus:
        gpus = _amd_gpus()
    if not gpus:
        ig = _intel_igpu(rapl_w)
        if ig:
            gpus = [ig]
    snap.gpus = gpus
    snap.cpu = cpu
    return snap


def _fmt_mib(v: float | None, total: float | None = None) -> str:
    if v is None and total is None:
        return "—"
    if total is not None and v is not None:
        return f"{v:,.0f}/{total:,.0f} MiB"
    if v is not None:
        return f"{v:,.0f} MiB"
    return f"?/{total:,.0f} MiB" if total else "—"


def _fmt_pct(v: float | None) -> str:
    return f"{v:5.1f}%" if v is not None else "  —  "


def _fmt_w(v: float | None) -> str:
    return f"{v:6.1f} W" if v is not None else "   —   "


def _fmt_c(v: float | None) -> str:
    return f"{v:5.1f}°C" if v is not None else "   —  "


def render_text(snap: SystemSnap, focus: str = "auto") -> str:
    """focus: auto | cpu | gpu — cpu emphasizes DRAM; gpu emphasizes VRAM."""
    focus = (focus or "auto").lower().strip()
    if focus not in ("auto", "cpu", "gpu"):
        focus = "auto"

    # auto: gpu if discrete NVIDIA/AMD present, else cpu
    if focus == "auto":
        if any(g.vendor in ("nvidia", "amd") for g in snap.gpus):
            focus = "gpu"
        else:
            focus = "cpu"

    lines: list[str] = []
    title = "CPU / DRAM" if focus == "cpu" else "GPU / VRAM"
    lines.append(f"┌─ llmserve monitor · {title} ───────────────────────────────")
    cpu = snap.cpu
    # Always label system memory as DRAM when cpu-focused (user request)
    mem_label = "DRAM" if focus == "cpu" else "RAM"
    mem = _fmt_mib(cpu.mem_used_mib, cpu.mem_total_mib)
    pwr = _fmt_w(cpu.power_w)
    if cpu.power_label and cpu.power_w is not None:
        pwr = f"{pwr} ({cpu.power_label})"
    lines.append(
        f"│ CPU  {_fmt_pct(cpu.util_pct)}  {mem_label} {mem}  temp {_fmt_c(cpu.temp_c)}  power {pwr}"
    )
    short = (cpu.name[:52] + "…") if len(cpu.name) > 53 else cpu.name
    if short:
        lines.append(f"│      {short}")

    if focus == "cpu":
        if snap.llama_rss_mib is not None:
            lines.append(f"│ llama RSS (DRAM)  {snap.llama_rss_mib:,.0f} MiB")
        # Compact GPU footnote only
        if snap.gpus:
            g = snap.gpus[0]
            bits = [g.vendor.upper() or "GPU", g.name[:40]]
            if g.util_pct is not None:
                bits.append(f"util {_fmt_pct(g.util_pct).strip()}")
            lines.append(f"│ GPU   (idle/secondary)  {' · '.join(bits)}")
    else:
        if snap.gpus:
            for g in snap.gpus:
                tag = g.vendor.upper() or "GPU"
                if g.vendor == "intel" and g.mem_used_mib is None:
                    # iGPU: show DRAM again as working set, not fake VRAM
                    mem = _fmt_mib(cpu.mem_used_mib, cpu.mem_total_mib)
                    vlabel = "DRAM"
                else:
                    mem = _fmt_mib(g.mem_used_mib, g.mem_total_mib)
                    vlabel = "VRAM"
                clk = ""
                if g.clock_mhz is not None:
                    if g.clock_max_mhz:
                        clk = f"  clk {g.clock_mhz:.0f}/{g.clock_max_mhz:.0f} MHz"
                    else:
                        clk = f"  clk {g.clock_mhz:.0f} MHz"
                lines.append(
                    f"│ {tag:<5} {_fmt_pct(g.util_pct)}  {vlabel} {mem}  "
                    f"temp {_fmt_c(g.temp_c)}  power {_fmt_w(g.power_w)}{clk}"
                )
                name = (g.name[:56] + "…") if len(g.name) > 57 else g.name
                if name:
                    lines.append(f"│      {name}")
                if g.note:
                    lines.append(f"│      note: {g.note}")
        else:
            lines.append("│ GPU   (none detected — showing DRAM only)")
            lines.append(f"│      DRAM {_fmt_mib(cpu.mem_used_mib, cpu.mem_total_mib)}")
        if snap.llama_rss_mib is not None:
            lines.append(f"│ llama-server RSS  {snap.llama_rss_mib:,.0f} MiB")

    if snap.battery_w is not None:
        lines.append(
            f"│ battery draw      {_fmt_w(snap.battery_w)}  ({snap.battery_status or '?'})"
        )

    lines.append("└────────────────────────────────────────────────────────────")
    for h in snap.hints:
        for hl in h.splitlines():
            lines.append(f"  ! {hl}")
    return "\n".join(lines)


def watch(interval: float, focus: str = "auto") -> int:
    # Prime CPU + RAPL deltas
    sample()
    time.sleep(max(0.2, min(interval, 1.0)))
    try:
        while True:
            snap = sample()
            text = render_text(snap, focus=focus)
            # Clear screen + home (works over SSH)
            sys.stdout.write("\033[H\033[J")
            sys.stdout.write(text)
            sys.stdout.write(
                f"\n  focus={focus} · refresh {interval:g}s · Ctrl+C to quit · "
                f"{time.strftime('%H:%M:%S')}\n"
            )
            sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        sys.stdout.write("\n")
        return 0


def main() -> int:
    p = argparse.ArgumentParser(description="llmserve hardware monitor")
    p.add_argument("--json", action="store_true", help="emit JSON snapshot")
    p.add_argument("--text", action="store_true", help="emit text snapshot")
    p.add_argument(
        "--focus",
        choices=("auto", "cpu", "gpu"),
        default="auto",
        help="cpu=DRAM-focused, gpu=VRAM-focused",
    )
    p.add_argument(
        "--watch",
        nargs="?",
        const=1.0,
        type=float,
        metavar="SEC",
        help="live stream (default interval 1s)",
    )
    args = p.parse_args()

    if args.watch is not None:
        interval = args.watch if args.watch > 0 else 1.0
        return watch(interval, focus=args.focus)

    # One-shot: need two samples for CPU%/RAPL
    sample()
    time.sleep(0.4)
    snap = sample()

    if args.json:
        print(json.dumps(asdict(snap), indent=2))
        return 0

    print(render_text(snap, focus=args.focus))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
