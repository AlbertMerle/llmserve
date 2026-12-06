# llmserve

Run a local **llama.cpp** API on your Arch server. Pick a model over SSH, then point **OpenCode** (or any OpenAI-compatible app, including Android) at the server’s LAN IP.

Optional **voice**: Whisper STT on **:8081** and Piper TTS on **:8082**, so phones / kiosks / other devices send audio to the *server* (compute stays here, not on the device). Voice is **OFF by default** — turn it on with `/voice on`.

---

## One-time setup (on the server)

### 1. Install dependencies

```bash
# Arch examples — use whatever you already use for llama.cpp
sudo pacman -S llama-cpp curl python3 ffmpeg
# ffmpeg = optional audio convert on STT
# OpenCode is optional on the server; you mainly need it on client devices
```

Put this `llmserve` folder somewhere stable, e.g. `~/llmserve`.

```bash
cd ~/llmserve
./install.sh
# curl-downloads Piper + Whisper binaries and voice models into ./vendor/
# (use --skip-voice to skip voice)
```

**USB / another server:** copy the project **without** `vendor/`, `state/`, `logs/`, or local `.gguf` files — then on the target machine run `./install.sh` once (needs network). Nothing heavy is shipped in the repo; voice weights are fetched at install time.

### 2. Drop your models in

```bash
# copy or symlink .gguf files here
cp /path/to/*.gguf ~/llmserve/models/
# or: ln -s /path/to/model.gguf ~/llmserve/models/
```

### 3. Expose on the LAN + open the firewall

`config.env` already binds to **all interfaces** (`HOST=0.0.0.0`) on port **8080** (LLM). Voice uses **8081** / **8082** when enabled.

```bash
# if you use ufw (common):
sudo ufw allow 8080/tcp comment 'llmserve'
sudo ufw allow 8081/tcp comment 'llmserve-whisper'
sudo ufw allow 8082/tcp comment 'llmserve-piper'
sudo ufw reload
sudo ufw status

# if you use firewalld instead:
# sudo firewall-cmd --permanent --add-port=8080/tcp
# sudo firewall-cmd --permanent --add-port=8081/tcp
# sudo firewall-cmd --permanent --add-port=8082/tcp
# sudo firewall-cmd --reload
```

Find the server’s LAN IP:

```bash
ip -4 -br addr
# example: 192.168.12.50
```

### 4. API key (optional)

**Default is blank** — no API key required.

In the `llmserve` menu:

```text
/api ""                 # clear / keep blank (no auth)
/api "my-secret"        # enable real Bearer API key auth
/api                    # show current value
```

Yes — when set, it is a real API key: clients must send  
`Authorization: Bearer my-secret`.

If the server is already running, restart the model after changing the key.

---

## Everyday use (on the server, over SSH)

```bash
llmserve
```

1. Type the number of the model you want  
2. Wait until the console says it’s listening  
3. Leave that SSH session open while you use it (Ctrl+C **hard-kills** the model and frees RAM/VRAM)  
4. At the menu: Ctrl+C twice (or `q`) to quit  

**Power tip:** when you’re done, Ctrl+C so the model is not sitting in memory overnight.

Useful extras:

| Command | Meaning |
|---------|---------|
| `llmserve` | Interactive menu (normal way) |
| `llmserve off` | Hard-kill if something is still running |
| `llmserve status` | Is it ON/OFF? |
| `llmserve models` | List GGUFs in `models/` |
| `llmserve doctor` | Check install / paths |
| `llmserve url` | Print base URL + auth hint |
| `llmserve on <model>` | Background mode (survives SSH logout) |
| `llmserve off` | Stop background mode |
| `llmserve voice on` | Start Whisper (:8081) + Piper (:8082) |
| `llmserve voice off` | Stop voice services |
| `llmserve mon` | Live system monitor (util, DRAM/VRAM, power W, temp) |
| `llmserve com cpu` | Force CPU + DRAM (`--n-gpu-layers 0`) |
| `llmserve com gpu` | GPU + VRAM (`N_GPU_LAYERS` from `config.env`) |

In the interactive menu:

| Command | Meaning |
|---------|---------|
| `/voice` | Show voice status (default OFF) |
| `/voice on` | Enable STT + TTS (background, survives logout) |
| `/voice off` | Disable voice |
| `/com` | Show compute mode (cpu = DRAM, gpu = VRAM) |
| `/com cpu` | CPU inference — uses RAM/DRAM, not the GPU |
| `/com gpu` | GPU inference — uses VRAM when available |
| `m` | Live monitor stream (focus follows `/com`) |

Changing `/com` while a model is **ON** does not hot-swap the running process — the CLI prints **Restart Required**. Stop (`s` / Ctrl+C) and start the model again.

---

## Voice for devices (STT / TTS on the server)

After `./install.sh` and `/voice on` (or `llmserve voice on`):

| Service | Port | Role |
|---------|------|------|
| Whisper (whisper.cpp) | **8081** | Speech → text |
| Piper | **8082** | Text → speech (WAV) |

Devices only need network access to the server — they do **not** run Whisper/Piper locally.

**Speech-to-text** (Whisper):

```bash
curl -sS "http://SERVER_LAN_IP:8081/inference" \
  -F file="@recording.wav" \
  -F response_format="json"
```

**Text-to-speech** (Piper):

```bash
# plain text body → WAV
curl -sS -X POST "http://SERVER_LAN_IP:8082/" \
  --data "Hello from the server." -o out.wav

# OpenAI-style JSON
curl -sS -X POST "http://SERVER_LAN_IP:8082/v1/audio/speech" \
  -H "Content-Type: application/json" \
  -d '{"input":"Hello from the server."}' -o out.wav
```

Health: `http://SERVER_LAN_IP:8082/health`

---

## Connect from another device (OpenCode / any harness)

While a model is serving on the server:

**Base URL** (note the `/v1`):

```text
http://SERVER_LAN_IP:8080/v1
```

Example: `http://192.168.12.50:8080/v1`

**API key:** only if you set one with `/api "…"`. Otherwise leave the key field empty / unused.

### OpenCode

In OpenCode, add an OpenAI-compatible provider:

- Base URL: `http://SERVER_LAN_IP:8080/v1`
- API key: (paste the key)
- Model id: whatever alias you started (shown in the `llmserve` menu), e.g. `Qwen_Qwen3-4B-Instruct-2507-Q4_K_M`

Or on a machine with OpenCode already configured against that host, use `/models` and pick the local one.

### Android / other apps

Any app that supports a **custom OpenAI-compatible endpoint**:

- URL: `http://SERVER_LAN_IP:8080/v1`
- Key: your API key
- Same Wi‑Fi / LAN as the server (or VPN into that LAN)

### Quick test from a laptop on the LAN

```bash
# no auth (default):
curl http://SERVER_LAN_IP:8080/v1/models

# with a key you set via /api "YOUR_API_KEY":
curl http://SERVER_LAN_IP:8080/v1/models \
  -H "Authorization: Bearer YOUR_API_KEY"
```

You should get a JSON list of models. If it times out, the firewall or wrong IP is the usual cause.

---

## Intel / AMD integrated GPU (Vulkan)

Arch’s `llama-cpp` package is often **CPU-only**. For Intel UHD / Iris iGPU acceleration, use a **Vulkan** build of llama.cpp:

```bash
# one-time (needs ~/llamacpp/llama.cpp clone or set LLAMACPP_SRC)
./install.sh
# or: lib/build-llama-vulkan.sh

# point config.env at the build:
#   LLAMA_SERVER_BIN="$HOME/llamacpp/llama.cpp/build/bin/llama-server"
```

`llmserve doctor` should list something like `Vulkan0: Intel(R) UHD Graphics …`. Then `/com gpu` (or `llmserve com gpu`) and restart the model. Optional: `/comconfig devices Vulkan0`.

---

## Compute mode (CPU vs GPU)

Default is **gpu** (uses `N_GPU_LAYERS` from `config.env`, e.g. `auto`).

```bash
/com cpu          # or: llmserve com cpu
/com gpu          # or: llmserve com gpu
```

| Mode | llama.cpp | Monitor focus |
|------|-----------|---------------|
| `cpu` | `--n-gpu-layers 0` — weights in **DRAM**, CPU runs inference | DRAM / CPU util / package watts / CPU temp |
| `gpu` | `--n-gpu-layers` from config — weights in **VRAM** when possible | VRAM / GPU util / GPU watts / GPU temp |

Saved in `state/compute-mode`. Takes effect on the **next** model start. If the server is already running you’ll see:

```text
Restart Required
```

## System monitor

```bash
llmserve mon          # live stream (Ctrl+C to quit)
# or at the menu: m
```

Reads software sensors — no extra daemon:

- **NVIDIA:** `nvidia-smi` (VRAM, util, temp, power)
- **AMD:** amdgpu sysfs (VRAM, busy %, temp, power)
- **Intel:** GT clocks + RAPL package/uncore watts (RAPL often needs `chmod a+r` once — `llmserve doctor` warns)
- **Always:** CPU %, system DRAM, coretemp; laptop battery watts when present

## What happens when it’s running

- Server loads the GGUF once, then **idles** until something calls the API  
- Terminal shows the **live llama-server log**  
- Clients stream replies when *they* request streaming (OpenCode does)  
- Ctrl+C on the server = **SIGKILL** the llama process (fully stopped)

---

## Security (short)

- Ports **8080** / **8081** / **8082** on your LAN — only do this on a network you trust  
- API key is **off** by default (`/api ""`). Set one if phones/guests share your Wi‑Fi (covers the LLM; voice endpoints have no auth yet)  
- Do **not** port-forward these from the public internet unless you know what you’re doing  

To bind localhost-only again instead of LAN, set in `config.env`:

```bash
HOST=127.0.0.1
```

---

## Layout

```
llmserve/
  bin/llmserve          # main command
  config.env            # HOST/PORT + voice ports/…
  models/               # put .gguf files here
  models.conf           # optional aliases / extra args
  state/                # api.key, pids (private)
  logs/                 # server logs
  vendor/               # Whisper + Piper (created by install.sh — do not copy to USB)
  lib/piper_http.py     # Piper HTTP wrapper (:8082)
  lib/monitor.py        # CPU/GPU live monitor
  install.sh            # PATH symlink + curl voice install
```


---

## The TUI (`llmserve`)

On start (when no server is running) it asks a few questions first, then launches llama.cpp once with all of it applied; Esc skips. Any later change (`/set`, `/ctx`, `/com`, `/comconfig`, `/api`, `/model`) restarts a running server with the new flags, or is saved for the next start.

A boxed live console (llama.cpp log) with a separate prompt underneath. Type `/` for commands;
Tab completes, ↑/↓ moves, Enter runs. The line above the prompt describes the highlighted option.

| Command | Meaning |
|---------|---------|
| `/model [name]` | Switch model (restarts the server if running) |
| `/setup` | Re-run the startup questions (model → context 64k/128k/200k/300k/1m → CPU/GPU → GPU count) |
| `/ctx <64k\|128k\|200k\|300k\|1m\|tokens>` | Context size |
| `/com cpu\|gpu` | Compute device |
| `/comconfig` | Show GPUs; `gpus N`, `devices A,B`, `split 3,1`, `mode layer`, `main 0`, `layers 99`, `reset` (GPU mode only) |
| `/set <flag> [value]` | Set **any** llama.cpp flag — type part of a name *or description* to search (`/set context`, `/set kv`) |
| `/unset <flag\|all>` | Remove a flag you set |
| `/flags` | Flags you have set |
| `/find <text>` | Search every flag with descriptions |
| `/api`, `/voice`, `/url`, `/status`, `/doctor`, `/start`, `/stop`, `/restart`, `/clear`, `/quit [keep]` | As before |

The flag list is read from your installed `llama-server --help` (cached in `state/flags-cache.json`),
so it always matches your llama.cpp version. Your choices persist in `state/flags.json` and
`state/gpu.json` and are applied on every start (also `llmserve on`). Order: `config.env` EXTRA_ARGS
< `/set` flags < per-model args in `models.conf`; `/com cpu` always forces `--n-gpu-layers 0`.
Flags llmserve owns (`--model`, `--alias`, `--host`, `--port`, `--api-key*`) are refused.
Scripting: `llmserve flags [list|find <text>|set <flag> [value]|unset <flag>|clear]`.

## Updating

`./update.sh [git-url|dir|tarball]` compares `VERSION`, backs up the code, reinstalls, and rolls back on failure.
models/, state/ (key, flags, GPU settings), logs/, vendor/, config.env and models.conf are kept.
