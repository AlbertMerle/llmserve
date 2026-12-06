#!/usr/bin/env python3
"""Minimal Piper TTS HTTP server (stdlib only).

Endpoints:
  GET  /health
  GET  /?text=Hello
  POST /                 body = plain text  → audio/wav
  POST /v1/audio/speech  JSON {"input":"..."} → audio/wav
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Serialize piper invocations — safer under concurrent device load.
_SYNTH_LOCK = threading.Lock()
_MAX_BODY = 64 * 1024  # 64 KiB request body cap
_MAX_TEXT = 4000


def synthesize(piper_bin: Path, model: Path, text: str, espeak_data: Path | None) -> bytes:
    text = (text or "").strip()
    if not text:
        raise ValueError("no text provided")
    if len(text) > _MAX_TEXT:
        raise ValueError(f"text too long (max {_MAX_TEXT} chars)")

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        out_path = Path(tmp.name)

    cmd = [str(piper_bin), "--model", str(model), "--output_file", str(out_path)]
    if espeak_data and espeak_data.is_dir():
        cmd.extend(["--espeak_data", str(espeak_data)])

    env = os.environ.copy()
    # Ensure onnxruntime libs next to the binary are visible.
    libdir = str(piper_bin.parent)
    env["LD_LIBRARY_PATH"] = libdir + (os.pathsep + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")

    try:
        with _SYNTH_LOCK:
            proc = subprocess.run(
                cmd,
                input=text.encode("utf-8"),
                capture_output=True,
                timeout=120,
                check=False,
                env=env,
            )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace")
            raise RuntimeError(err.strip() or f"piper exited {proc.returncode}")
        data = out_path.read_bytes()
        if not data:
            raise RuntimeError("piper produced empty audio")
        return data
    finally:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass


def make_handler(piper_bin: Path, model: Path, espeak_data: Path | None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "llmserve-piper/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except BrokenPipeError:
                pass
            except ConnectionResetError:
                pass

        def _json_err(self, code: int, message: str) -> None:
            payload = json.dumps({"error": message}).encode("utf-8")
            self._send(code, payload, "application/json; charset=utf-8")

        def _read_body(self) -> bytes | None:
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError:
                self._json_err(400, "invalid Content-Length")
                return None
            if length < 0:
                self._json_err(400, "invalid Content-Length")
                return None
            if length > _MAX_BODY:
                self._json_err(413, f"body too large (max {_MAX_BODY} bytes)")
                return None
            if length == 0:
                return b""
            return self.rfile.read(length)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in ("/health", "/healthz"):
                self._send(200, b'{"ok":true,"service":"piper"}\n', "application/json")
                return
            if parsed.path in ("/", "/tts"):
                qs = parse_qs(parsed.query)
                text = (qs.get("text") or [""])[0]
                try:
                    wav = synthesize(piper_bin, model, text, espeak_data)
                except ValueError as e:
                    self._json_err(400, str(e))
                    return
                except Exception as e:  # noqa: BLE001
                    self._json_err(500, str(e))
                    return
                self._send(200, wav, "audio/wav")
                return
            self._json_err(404, "not found")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            raw = self._read_body()
            if raw is None:
                return

            text = ""
            if parsed.path in ("/v1/audio/speech", "/v1/audio/speech/"):
                try:
                    obj = json.loads(raw.decode("utf-8") if raw else "{}")
                except json.JSONDecodeError:
                    self._json_err(400, "invalid JSON")
                    return
                if not isinstance(obj, dict):
                    self._json_err(400, "JSON object required")
                    return
                text = str(obj.get("input") or obj.get("text") or "")
            elif parsed.path in ("/", "/tts"):
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype == "application/json":
                    try:
                        obj = json.loads(raw.decode("utf-8") if raw else "{}")
                        text = (
                            str(obj.get("input") or obj.get("text") or "")
                            if isinstance(obj, dict)
                            else ""
                        )
                    except json.JSONDecodeError:
                        self._json_err(400, "invalid JSON")
                        return
                else:
                    text = raw.decode("utf-8", errors="replace")
            else:
                self._json_err(404, "not found")
                return

            try:
                wav = synthesize(piper_bin, model, text, espeak_data)
            except ValueError as e:
                self._json_err(400, str(e))
                return
            except Exception as e:  # noqa: BLE001
                self._json_err(500, str(e))
                return
            self._send(200, wav, "audio/wav")

    return Handler


def main() -> int:
    p = argparse.ArgumentParser(description="llmserve Piper TTS HTTP wrapper")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8082)
    p.add_argument("--piper", required=True, help="Path to piper binary")
    p.add_argument("--model", required=True, help="Path to .onnx voice model")
    p.add_argument("--espeak-data", default="", help="Optional espeak-ng-data directory")
    args = p.parse_args()

    piper_bin = Path(args.piper).resolve()
    model = Path(args.model).resolve()
    if not piper_bin.is_file() or not os.access(piper_bin, os.X_OK):
        print(f"piper binary not found or not executable: {piper_bin}", file=sys.stderr)
        return 1
    if not model.is_file():
        print(f"piper model not found: {model}", file=sys.stderr)
        return 1

    espeak = Path(args.espeak_data).resolve() if args.espeak_data else None
    if espeak is None:
        cand = piper_bin.parent / "espeak-ng-data"
        if cand.is_dir():
            espeak = cand

    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    # Make sibling libs visible for this process too (children inherit).
    libdir = str(piper_bin.parent)
    os.environ["LD_LIBRARY_PATH"] = libdir + (
        os.pathsep + os.environ["LD_LIBRARY_PATH"] if os.environ.get("LD_LIBRARY_PATH") else ""
    )

    handler = make_handler(piper_bin, model, espeak)
    httpd = ThreadingHTTPServer((args.host, args.port), handler)
    httpd.daemon_threads = True
    httpd.allow_reuse_address = True
    print(f"piper-http listening on http://{args.host}:{args.port}", flush=True)
    print(f"model: {model}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
