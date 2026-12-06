#!/usr/bin/env python3
"""Simple chat web UI for llmserve — proxies LLM (:8080), Whisper (:8081), Piper (:8082).

Stdlib only. Serves static files from ../web and /api/* for discovery + proxy (no CORS pain).
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
API_KEY_FILE = ROOT / "state" / "api.key"
MODEL_FILE = ROOT / "state" / "current-model"

DEFAULT_LLM_PORTS = (8080,)
DEFAULT_WHISPER_PORTS = (8081, 8082, 8083, 8084, 8085)
DEFAULT_PIPER_PORTS = (8082, 8081, 8083, 8084, 8085)


def _read_api_key() -> str:
    try:
        return API_KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _default_model() -> str:
    try:
        return MODEL_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _probe_url(url: str, path: str, timeout: float = 2.0) -> bool:
    try:
        req = urllib.request.Request(f"{url.rstrip('/')}{path}", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def _probe_llm(base: str, timeout: float, api_key: str = "") -> bool:
    try:
        hdrs: dict[str, str] = {}
        if api_key:
            hdrs["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            f"{base.rstrip('/')}/v1/models", method="GET", headers=hdrs
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def normalize_upstream_host(raw: str, fallback: str) -> str:
    s = (raw or "").strip()
    if not s:
        return fallback
    if "://" in s:
        parsed = urlparse(s)
        if parsed.hostname:
            return parsed.hostname
    s = s.split("/")[0].split("?")[0]
    if s.startswith("[") and "]" in s:
        return s[: s.index("]") + 1]
    if s.count(":") == 1 and not s.rsplit(":", 1)[-1].isdigit():
        return s
    if s.count(":") == 1:
        s = s.rsplit(":", 1)[0]
    return s or fallback


def discover_services(
    host: str,
    llm_ports: tuple[int, ...],
    whisper_ports: tuple[int, ...],
    piper_ports: tuple[int, ...],
    timeout: float,
    api_key: str = "",
) -> dict[str, Any]:
    llm_base = ""
    for port in llm_ports:
        base = f"http://{host}:{port}"
        if _probe_llm(base, timeout, api_key):
            llm_base = base
            break

    whisper_base = ""
    for port in whisper_ports:
        base = f"http://{host}:{port}"
        if _probe_url(base, "/", timeout):
            whisper_base = base
            break

    piper_base = ""
    for port in piper_ports:
        base = f"http://{host}:{port}"
        if _probe_url(base, "/health", timeout):
            piper_base = base
            break

    return {
        "host": host,
        "llm": llm_base,
        "whisper": whisper_base,
        "piper": piper_base,
    }


def _http_request(
    method: str,
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> tuple[int, bytes, str]:
    hdrs = dict(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            ctype = resp.headers.get("Content-Type") or "application/octet-stream"
            return resp.status, body, ctype
    except urllib.error.HTTPError as e:
        body = e.read() if e.fp else b""
        ctype = e.headers.get("Content-Type") if e.headers else "text/plain"
        return e.code, body, ctype or "text/plain"


class TalkConfig:
    def __init__(
        self,
        upstream_host: str,
        llm_ports: tuple[int, ...],
        whisper_ports: tuple[int, ...],
        piper_ports: tuple[int, ...],
        api_key: str,
        default_model: str,
        probe_timeout: float,
    ) -> None:
        self.upstream_host = upstream_host
        self.llm_ports = llm_ports
        self.whisper_ports = whisper_ports
        self.piper_ports = piper_ports
        self.api_key = api_key
        self.default_model = default_model
        self.probe_timeout = probe_timeout
        self.services = discover_services(
            upstream_host,
            llm_ports,
            whisper_ports,
            piper_ports,
            probe_timeout,
            api_key,
        )

    def discover(
        self, host: str | None = None, api_key: str | None = None
    ) -> dict[str, Any]:
        h = normalize_upstream_host(host or "", self.upstream_host)
        key = self.api_key if api_key is None else api_key
        return discover_services(
            h,
            self.llm_ports,
            self.whisper_ports,
            self.piper_ports,
            self.probe_timeout,
            key,
        )


def make_handler(cfg: TalkConfig):
    class Handler(BaseHTTPRequestHandler):
        server_version = "llmserve-talk/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj).encode("utf-8")
            self._send_bytes(code, body, "application/json; charset=utf-8")

        def _read_body(self, max_len: int = 25 * 1024 * 1024) -> bytes | None:
            raw = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw)
            except ValueError:
                self._send_json(400, {"error": "invalid Content-Length"})
                return None
            if length < 0 or length > max_len:
                self._send_json(413, {"error": "body too large"})
                return None
            if length == 0:
                return b""
            return self.rfile.read(length)

        def _auth_headers(self, api_key: str) -> dict[str, str]:
            if api_key:
                return {"Authorization": f"Bearer {api_key}"}
            return {}

        def _client_upstream(self) -> tuple[str, str]:
            """Host + API key from UI headers, with server defaults as fallback."""
            raw_host = self.headers.get("X-Llmserve-Host")
            if raw_host is not None:
                host = normalize_upstream_host(raw_host, cfg.upstream_host)
            else:
                host = cfg.upstream_host

            if "X-Llmserve-Api-Key" in self.headers:
                api_key = (self.headers.get("X-Llmserve-Api-Key") or "").strip()
            else:
                api_key = cfg.api_key
            return host, api_key

        def _services_for_request(self) -> tuple[dict[str, Any], str, str]:
            host, api_key = self._client_upstream()
            svc = cfg.discover(host, api_key)
            return svc, host, api_key

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/api/status":
                query = urlparse(self.path).query
                host_q = ""
                for part in query.split("&"):
                    if part.startswith("host="):
                        host_q = unquote(part[5:])
                        break
                host, api_key = self._client_upstream()
                if host_q:
                    host = normalize_upstream_host(host_q, host)
                svc = cfg.discover(host, api_key)
                self._send_json(
                    200,
                    {
                        **svc,
                        "model_hint": cfg.default_model,
                        "default_host": cfg.upstream_host,
                        "using_api_key": bool(api_key),
                    },
                )
                return

            if path in ("", "/"):
                path = "/index.html"
            file_path = (WEB_DIR / path.lstrip("/")).resolve()
            if not str(file_path).startswith(str(WEB_DIR.resolve())):
                self._send_json(404, {"error": "not found"})
                return
            if not file_path.is_file():
                self._send_json(404, {"error": "not found"})
                return
            ctype = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
            self._send_bytes(200, file_path.read_bytes(), ctype)

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            raw = self._read_body()
            if raw is None:
                return

            if path == "/api/chat":
                self._handle_chat(raw)
                return
            if path == "/api/stt":
                self._handle_stt(raw)
                return
            if path == "/api/tts":
                self._handle_tts(raw)
                return
            self._send_json(404, {"error": "not found"})

        def _handle_chat(self, raw: bytes) -> None:
            svc, _host, api_key = self._services_for_request()
            base = svc.get("llm") or ""
            if not base:
                self._send_json(503, {"error": "LLM not found — check server IP and llmserve on :8080"})
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                self._send_json(400, {"error": "invalid JSON"})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "JSON object required"})
                return
            if not payload.get("model") and cfg.default_model:
                payload["model"] = cfg.default_model

            url = f"{base.rstrip('/')}/v1/chat/completions"
            hdrs = {"Content-Type": "application/json", **self._auth_headers(api_key)}
            code, body, ctype = _http_request(
                "POST", url, data=json.dumps(payload).encode("utf-8"), headers=hdrs
            )
            if "application/json" in ctype:
                self._send_bytes(code, body, ctype)
            else:
                self._send_json(code if code >= 400 else 502, {"error": body.decode("utf-8", errors="replace")})

        def _handle_stt(self, raw: bytes) -> None:
            svc, _host, _api_key = self._services_for_request()
            base = svc.get("whisper") or ""
            if not base:
                self._send_json(503, {"error": "Whisper not found — run llmserve voice on"})
                return
            ctype_in = (self.headers.get("Content-Type") or "audio/wav").split(";")[0].strip()
            boundary = "----llmserve-talk-boundary"
            filename = "audio.wav"
            if "webm" in ctype_in:
                filename = "audio.webm"
            elif "ogg" in ctype_in:
                filename = "audio.ogg"
            parts = [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
                f"Content-Type: {ctype_in}\r\n\r\n".encode(),
                raw,
                b"\r\n",
                f"--{boundary}\r\n".encode(),
                b'Content-Disposition: form-data; name="response_format"\r\n\r\n',
                b"json\r\n",
                f"--{boundary}--\r\n".encode(),
            ]
            body = b"".join(parts)
            url = f"{base.rstrip('/')}/inference"
            hdrs = {
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(body)),
            }
            code, resp_body, resp_ct = _http_request("POST", url, data=body, headers=hdrs, timeout=180.0)
            if code != 200:
                self._send_json(
                    code,
                    {"error": resp_body.decode("utf-8", errors="replace")},
                )
                return
            try:
                obj = json.loads(resp_body.decode("utf-8"))
                text = str(obj.get("text") or "").strip()
            except json.JSONDecodeError:
                text = resp_body.decode("utf-8", errors="replace").strip()
            self._send_json(200, {"text": text})

        def _handle_tts(self, raw: bytes) -> None:
            svc, _host, _api_key = self._services_for_request()
            base = svc.get("piper") or ""
            if not base:
                self._send_json(503, {"error": "Piper not found — run llmserve voice on"})
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
                text = str(payload.get("text") or payload.get("input") or "").strip()
            except json.JSONDecodeError:
                self._send_json(400, {"error": "invalid JSON"})
                return
            if not text:
                self._send_json(400, {"error": "no text"})
                return
            url = f"{base.rstrip('/')}/v1/audio/speech"
            hdrs = {"Content-Type": "application/json"}
            code, body, ctype = _http_request(
                "POST",
                url,
                data=json.dumps({"input": text}).encode("utf-8"),
                headers=hdrs,
                timeout=120.0,
            )
            if code != 200:
                err = body.decode("utf-8", errors="replace")
                self._send_json(code, {"error": err})
                return
            self._send_bytes(200, body, ctype or "audio/wav")

    return Handler


def _parse_ports(s: str, default: tuple[int, ...]) -> tuple[int, ...]:
    s = (s or "").strip()
    if not s:
        return default
    out: list[int] = []
    for part in s.split(","):
        part = part.strip()
        if part:
            out.append(int(part))
    return tuple(out) if out else default


def main() -> int:
    p = argparse.ArgumentParser(description="llmserve talk — simple chat web UI")
    p.add_argument("--host", default="0.0.0.0", help="bind address (default 0.0.0.0)")
    p.add_argument("--port", type=int, default=8090, help="web UI port (default 8090)")
    p.add_argument(
        "--upstream-host",
        default=os.environ.get("LLMSERVE_UPSTREAM", "127.0.0.1"),
        help="host where llama/whisper/piper listen (default 127.0.0.1)",
    )
    p.add_argument("--llm-ports", default="", help="comma ports to probe for LLM (default 8080)")
    p.add_argument(
        "--whisper-ports",
        default="",
        help="comma ports to probe for Whisper (default 8081,8082,...)",
    )
    p.add_argument(
        "--piper-ports",
        default="",
        help="comma ports to probe for Piper (default 8082,8081,...)",
    )
    p.add_argument("--api-key", default="", help="Bearer token for LLM (default: state/api.key)")
    args = p.parse_args()

    api_key = args.api_key.strip() or _read_api_key()
    cfg = TalkConfig(
        upstream_host=args.upstream_host.strip(),
        llm_ports=_parse_ports(args.llm_ports, DEFAULT_LLM_PORTS),
        whisper_ports=_parse_ports(args.whisper_ports, DEFAULT_WHISPER_PORTS),
        piper_ports=_parse_ports(args.piper_ports, DEFAULT_PIPER_PORTS),
        api_key=api_key,
        default_model=_default_model(),
        probe_timeout=2.5,
    )

    if not WEB_DIR.is_dir():
        print(f"missing web directory: {WEB_DIR}", file=sys.stderr)
        return 1

    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    handler = make_handler(cfg)
    httpd = ThreadingHTTPServer((args.host, args.port), handler)
    httpd.daemon_threads = True
    httpd.allow_reuse_address = True

    svc = cfg.services
    print(f"talk web UI  http://{args.host}:{args.port}", flush=True)
    print(f"upstream     {args.upstream_host}", flush=True)
    print(f"  LLM        {svc.get('llm') or '(not found)'}", flush=True)
    print(f"  Whisper    {svc.get('whisper') or '(not found)'}", flush=True)
    print(f"  Piper      {svc.get('piper') or '(not found)'}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
