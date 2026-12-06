#!/usr/bin/env python3
"""llama.cpp flag catalog + persisted user flags + GPU settings for llmserve.

The catalog is parsed from `llama-server --help`, so it always matches the
installed llama.cpp. User choices live in state/flags.json and state/gpu.json;
`llamaflags.py args <cpu|gpu>` prints them as a shell-quoted string that
bin/llmserve appends to the llama-server command line.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("LLMSERVE_ROOT") or Path(__file__).resolve().parent.parent)
STATE = ROOT / "state"
FLAGS_FILE = STATE / "flags.json"
GPU_FILE = STATE / "gpu.json"
CACHE_FILE = STATE / "flags-cache.json"

# Owned by llmserve (via /model, /api, /com, config.env) — refuse to override.
PROTECTED = {
    "-m": "/model", "--model": "/model", "--alias": "/model",
    "--host": "config.env (HOST)", "--port": "config.env (PORT)",
    "--jinja": "always on (required for chat templates / tool calls)",
    "--no-jinja": "--jinja is always on",
    "--api-key": "/api", "--api-key-file": "/api",
    "-h": "not a server setting", "--help": "not a server setting", "--usage": "not a server setting",
    "--version": "not a server setting", "--completion-bash": "not a server setting",
    "-cl": "not a server setting", "--cache-list": "not a server setting",
    "--list-devices": "use /comconfig to see devices", "--license": "not a server setting",
    "-mu": "use /model with a local file", "--model-url": "use /model with a local file",
    "-hf": "use /model with a local file", "--hf-repo": "use /model with a local file",
}


# ---------- llama.cpp discovery ----------

LLAMA_BIN_FILE = STATE / "llama-bin"


def llama_cmd() -> list[str]:
    raw = os.environ.get("LLAMA_SERVER_BIN", "").strip()
    if raw:
        return shlex.split(raw)
    try:
        override = LLAMA_BIN_FILE.read_text().strip()
        if override:
            return shlex.split(override)
    except OSError:
        pass
    if shutil.which("llama"):
        return ["llama", "server"]
    return ["llama-server"]


def llama_version() -> str:
    return _run(["--version"]).strip()


def _run(args: list[str], timeout: float = 20) -> str:
    try:
        p = subprocess.run(llama_cmd() + args, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, env={**os.environ, "NO_COLOR": "1"})
    except (OSError, subprocess.SubprocessError):
        return ""
    return (p.stdout or "") + (p.stderr or "")


def list_devices() -> list[tuple[str, str]]:
    """[(name, description)] from `llama-server --list-devices`."""
    out = _run(["--list-devices"])
    devs, seen = [], False
    for line in out.splitlines():
        if line.startswith("Available devices"):
            seen = True
            continue
        m = re.match(r"^\s+([A-Za-z0-9_]+\d*):\s+(.*)$", line)
        if seen and m:
            devs.append((m.group(1), m.group(2).strip()))
    return devs


# ---------- catalog ----------

class Flag:
    __slots__ = ("names", "metavar", "desc", "env", "section")

    def __init__(self, names, metavar, desc, env, section):
        self.names, self.metavar, self.desc, self.env, self.section = names, metavar, desc, env, section

    @property
    def canonical(self) -> str:
        longs = [n for n in self.names if n.startswith("--")]
        return max(longs, key=len) if longs else self.names[0]

    @property
    def takes_value(self) -> bool:
        return bool(self.metavar) and not self.metavar.startswith("[")

    @property
    def choices(self) -> list[str]:
        m = re.match(r"^([\[{<])(.+)[\]}>]$", self.metavar)
        if not m:
            return []
        sep = r"[|,]" if m.group(1) == "{" else r"\|"
        if not re.search(sep, m.group(2)):
            return []
        return [c for c in re.split(sep, m.group(2)) if c and not c.startswith(".")]

    @property
    def default(self) -> str:
        m = re.search(r"\(default:\s*([^)]*)\)", self.desc)
        return m.group(1).strip() if m else ""

    @property
    def short(self) -> str:
        d = self.desc
        d = re.sub(r"\s*\(default:[^)]*\)", "", d)
        d = re.split(r"(?<=[.;])\s+(?=[A-Z])", d, maxsplit=1)[0]
        return d.strip()

    def label(self) -> str:
        return f"{self.canonical} {self.metavar}".strip()

    def to_json(self):
        return [self.names, self.metavar, self.desc, self.env, self.section]


COL = 40


def parse_help(text: str) -> list[Flag]:
    flags: list[Flag] = []
    section = "general"
    cur: list | None = None  # [names, metavar, [desc lines], env, section]

    def flush():
        nonlocal cur
        if cur:
            desc = " ".join(x.strip() for x in cur[2] if x.strip())
            env = ""
            m = re.search(r"\(env:\s*([^)]*)\)", desc)
            if m:
                env = m.group(1).strip()
                desc = (desc[:m.start()] + desc[m.end():]).strip()
            desc = re.sub(r"\[[^\]]*\]\([^)]*\)", "", desc).strip()
            flags.append(Flag(cur[0], cur[1], re.sub(r"\s+", " ", desc), env, cur[4]))
        cur = None

    for line in text.splitlines():
        m = re.match(r"^-{3,}\s*(.*?)\s*-{3,}$", line)
        if m:
            flush()
            section = m.group(1) or section
            continue
        if line.startswith("-"):
            flush()
            if len(line) > COL and line[COL - 1] == " ":
                left, rest = line[:COL], line[COL:]
            else:
                left, rest = line, ""
            names, metavar = [], ""
            for tok in re.split(r",\s+", left.strip()):
                parts = tok.split(None, 1)
                if not parts or not parts[0].startswith("-"):
                    continue
                names.append(parts[0].rstrip(","))
                if len(parts) > 1:
                    metavar = parts[1].strip()
            if names:
                cur = [names, metavar, [rest], "", section]
        elif cur is not None and line.strip():
            cur[2].append(line)
    flush()
    return flags


def clear_cache() -> None:
    try:
        CACHE_FILE.unlink()
    except OSError:
        pass


def catalog() -> list[Flag]:
    cmd = llama_cmd()
    ver = _run(["--version"]).strip()
    try:
        c = json.loads(CACHE_FILE.read_text())
        if c.get("cmd") == cmd and c.get("ver") == ver and c.get("flags"):
            return [Flag(*f) for f in c["flags"]]
    except (OSError, ValueError, TypeError):
        pass
    flags = parse_help(_run(["--help"], timeout=30))
    if flags:
        try:
            STATE.mkdir(mode=0o700, exist_ok=True)
            CACHE_FILE.write_text(json.dumps({"cmd": cmd, "ver": ver, "flags": [f.to_json() for f in flags]}))
        except OSError:
            pass
    return flags


def find_flag(cat: list[Flag], name: str) -> Flag | None:
    for f in cat:
        if name in f.names:
            return f
    return None


def search(cat: list[Flag], query: str, limit: int = 80) -> list[Flag]:
    """Every word must match the flag's name, description or section; best matches first."""
    words = [w for w in query.lower().replace("-", " ").split() if w]
    if not words:
        return cat[:limit]
    scored = []
    for f in cat:
        names = [n.lstrip("-").lower() for n in f.names]
        hay_names = " ".join(n.replace("-", " ") for n in names)
        desc, sec = f.desc.lower(), f.section.lower()
        total = 0
        for w in words:
            if any(n.replace("-", " ") == w for n in names):
                total += 0
            elif any(n.replace("-", " ").startswith(w) for n in names):
                total += 1
            elif w in hay_names:
                total += 2
            elif w in desc:
                total += 3
            elif w in sec:
                total += 4
            else:
                total = None
                break
        if total is not None:
            scored.append((total, f))
    scored.sort(key=lambda t: t[0])
    return [f for _, f in scored[:limit]]


# ---------- persisted user flags ----------

def _load(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _save(path: Path, data) -> None:
    STATE.mkdir(mode=0o700, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def user_flags() -> list[list]:
    """[[flag, value|None], ...] in the order set."""
    data = _load(FLAGS_FILE, [])
    return [[str(a), (None if b is None else str(b))] for a, b in data
            if isinstance(a, str)] if isinstance(data, list) else []


def set_flag(cat: list[Flag], name: str, value: str | None) -> str:
    """Set a flag. Returns a message; raises ValueError on bad input."""
    if name in PROTECTED:
        raise ValueError(f"{name} is managed by llmserve ({PROTECTED[name]})")
    f = find_flag(cat, name)
    if cat and f is None:
        raise ValueError(f"unknown flag {name} (try /find)")
    if f is not None:
        if f.canonical in PROTECTED or any(n in PROTECTED for n in f.names):
            raise ValueError(f"{name} is managed by llmserve (see /model, /api, config.env)")
        if f.takes_value and not value:
            raise ValueError(f"{f.canonical} needs a value: {f.metavar}")
        if not f.metavar and value:
            raise ValueError(f"{f.canonical} takes no value")
        ch = f.choices
        if ch and value and value not in ch and all(not re.fullmatch(r"-?\d+", c) for c in ch):
            raise ValueError(f"{f.canonical} must be one of: {', '.join(ch)}")
        names = set(f.names)
        canon = f.canonical
    else:
        names, canon = {name}, name
    cur = [x for x in user_flags() if x[0] not in names]
    cur.append([canon, value or None])
    _save(FLAGS_FILE, cur)
    return f"{canon} {value}".strip() if value else canon


def unset_flag(cat: list[Flag], name: str) -> bool:
    f = find_flag(cat, name)
    names = set(f.names) if f else {name}
    cur = user_flags()
    new = [x for x in cur if x[0] not in names]
    if len(new) == len(cur):
        return False
    _save(FLAGS_FILE, new)
    return True


def clear_flags() -> None:
    _save(FLAGS_FILE, [])


# ---------- GPU settings ----------

GPU_KEYS = ("gpus", "devices", "split", "mode", "main", "layers")


def gpu_settings() -> dict:
    d = _load(GPU_FILE, {})
    return {k: d[k] for k in GPU_KEYS if isinstance(d, dict) and d.get(k) not in (None, "")}


def set_gpu(key: str, value) -> None:
    d = gpu_settings()
    if value in (None, ""):
        d.pop(key, None)
    else:
        d[key] = value
    if key == "gpus":
        d.pop("devices", None)
    if key == "devices":
        d.pop("gpus", None)
    _save(GPU_FILE, d)


def reset_gpu() -> None:
    _save(GPU_FILE, {})


def gpu_args(devices: list[str] | None = None) -> list[str]:
    s = gpu_settings()
    out: list[str] = []
    if "devices" in s:
        out += ["--device", s["devices"]]
    elif "gpus" in s:
        names = devices if devices is not None else [d for d, _ in list_devices()]
        n = int(s["gpus"])
        if names and n < len(names):
            out += ["--device", ",".join(names[:n])]
    if "split" in s:
        out += ["--tensor-split", s["split"]]
    if "mode" in s:
        out += ["--split-mode", s["mode"]]
    if "main" in s:
        out += ["--main-gpu", str(s["main"])]
    if "layers" in s:
        out += ["--n-gpu-layers", str(s["layers"])]
    return out


def all_args(mode: str) -> list[str]:
    out: list[str] = []
    for name, value in user_flags():
        out.append(name)
        if value is not None:
            out.append(value)
    if mode == "gpu":
        out += gpu_args()
    return out


# ---------- CLI (used by bin/llmserve) ----------

def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "list"
    if cmd == "args":
        print(shlex.join(all_args(argv[1] if len(argv) > 1 else "gpu")))
        return 0
    cat = catalog()
    if cmd == "list":
        uf = user_flags()
        for n, v in uf:
            print(f"{n} {v}".strip())
        if not uf:
            print("(no custom flags)")
    elif cmd == "find":
        for f in search(cat, " ".join(argv[1:]), 40):
            print(f"{f.label():<34} {f.short}")
    elif cmd == "set" and len(argv) >= 2:
        try:
            print("set", set_flag(cat, argv[1], " ".join(argv[2:]) or None))
        except ValueError as e:
            print(f"llmserve: {e}", file=sys.stderr)
            return 1
    elif cmd == "unset" and len(argv) >= 2:
        print("removed" if unset_flag(cat, argv[1]) else "not set")
    elif cmd == "clear":
        clear_flags()
    else:
        print("usage: llmserve flags [list|find <text>|set <flag> [value]|unset <flag>|clear]", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
