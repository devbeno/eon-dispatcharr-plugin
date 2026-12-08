#!/usr/bin/env python3
from __future__ import annotations

import base64
import http.server
import json
import os
import re
import signal
import socketserver
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_DATA_DIR = Path(os.environ.get("EON_DISPATCHARR_PLUGIN_DATA_DIR", _PLUGIN_DIR.parent.parent / _PLUGIN_DIR.name))
SETTINGS_FILE = _DATA_DIR / "settings.json"
STATE_FILE = _DATA_DIR / "state.json"
CHANNELS_FILE = _DATA_DIR / "channels.json"

_PLACEHOLDER_RE = re.compile(r"^https?://[^/]+/eon/(\d+)(?:\?(.*))?$")


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    temp.replace(path)
    path.chmod(0o600)


def _b64e(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii").rstrip("=")


def _b64d(s: str) -> str:
    pad = -len(s) % 4
    return base64.urlsafe_b64decode(s.encode("ascii") + b"=" * pad).decode("utf-8")


def _parse_start_utc(raw_query: str | None) -> int | None:
    if not raw_query:
        return None
    params = urllib.parse.parse_qs(raw_query)
    for key in ("start", "utc", "timestamp"):
        vals = params.get(key)
        if not vals:
            continue
        val = str(vals[0]).strip()
        if not val or val.startswith("{"):
            return None
        try:
            num = int(float(val))
            if num > 10_000_000_000:
                num //= 1000
            return num if num > 0 else None
        except ValueError:
            try:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                ts = int(dt.timestamp())
                return ts if ts > 0 else None
            except Exception:
                return None
    return None


class _ProxyHandler(http.server.BaseHTTPRequestHandler):
    server_version = "EONProxy/1.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        pass

    def _upstream_headers(self) -> dict[str, str]:
        return {"User-Agent": self.server._eon_user_agent}

    def _send_playlist(self, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _proxy_segment(self, url: str) -> None:
        import requests

        try:
            resp = requests.get(
                url,
                headers=self._upstream_headers(),
                timeout=30,
                stream=True,
            )
            self.send_response(resp.status_code)
            for key, value in resp.headers.items():
                if key.lower() in ("content-type", "content-length", "accept-ranges"):
                    self.send_header(key, value)
            self.end_headers()
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    self.wfile.write(chunk)
        except Exception as exc:
            print(f"[EON proxy] segment fetch failed: {exc}", file=sys.stderr, flush=True)
            self.send_response(502)
            self.end_headers()

    def _rewrite_master(self, url: str) -> str:
        import requests

        resp = requests.get(url, headers=self._upstream_headers(), timeout=15)
        resp.raise_for_status()
        lines = resp.text.splitlines()
        out: list[str] = []
        pending_inf: str | None = None
        for line in lines:
            stripped = line.strip()
            if not stripped:
                if pending_inf is not None:
                    out.append(pending_inf)
                    pending_inf = None
                out.append(line)
                continue
            if stripped.startswith("#"):
                if pending_inf is not None:
                    out.append(pending_inf)
                    pending_inf = None
                if stripped.startswith("#EXT-X-STREAM-INF"):
                    pending_inf = line
                else:
                    out.append(line)
                continue

            var_url = urllib.parse.urljoin(url, stripped)
            proxy = (
                f"http://127.0.0.1:{self.server._eon_port}"
                f"/variant/{_b64e(var_url)}.m3u8?orig={_b64e(var_url)}"
            )
            if pending_inf is not None:
                out.append(pending_inf)
                pending_inf = None
            out.append(proxy)
        if pending_inf is not None:
            out.append(pending_inf)
        return "\n".join(out) + "\n"

    def _rewrite_variant(self, url: str) -> str:
        import requests

        resp = requests.get(url, headers=self._upstream_headers(), timeout=15)
        resp.raise_for_status()
        lines = resp.text.splitlines()
        out: list[str] = []
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                out.append(line)
                continue
            seg_url = stripped
            if not seg_url.startswith("http"):
                seg_url = urllib.parse.urljoin(url, seg_url)
            proxy = (
                f"http://127.0.0.1:{self.server._eon_port}"
                f"/segment/{_b64e(seg_url)}.ts?orig={_b64e(seg_url)}"
            )
            out.append(proxy)
        return "\n".join(out) + "\n"

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if parsed.path == "/master.m3u8":
                url = _b64d(query["url"][0])
                self._send_playlist(self._rewrite_master(url))
            elif parsed.path.startswith("/variant/") and parsed.path.endswith(".m3u8"):
                url = _b64d(query["orig"][0])
                self._send_playlist(self._rewrite_variant(url))
            elif parsed.path.startswith("/segment/") and parsed.path.endswith(".ts"):
                url = _b64d(query["orig"][0])
                self._proxy_segment(url)
            else:
                self.send_response(404)
                self.end_headers()
        except Exception as exc:
            print(f"[EON proxy] request failed: {exc}", file=sys.stderr, flush=True)
            self.send_response(502)
            self.end_headers()

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.end_headers()


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_proxy(user_agent: str) -> tuple[int, socketserver.BaseServer]:
    httpd = _ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    port = httpd.server_address[1]
    httpd._eon_user_agent = user_agent
    httpd._eon_port = port

    pid = os.fork()
    if pid == 0:
        try:
            signal.signal(signal.SIGTERM, lambda _s, _f: sys.exit(0))

            def _watch_parent():
                while True:
                    time.sleep(1)
                    if os.getppid() == 1:
                        try:
                            httpd.shutdown()
                        except Exception:
                            pass
                        break

            threading.Thread(target=_watch_parent, daemon=True).start()
            httpd.serve_forever()
        except Exception as exc:
            print(f"[EON proxy] child error: {exc}", file=sys.stderr, flush=True)
        finally:
            try:
                httpd.server_close()
            except Exception:
                pass
            os._exit(0)

    time.sleep(0.1)
    return port, httpd


def _resolve(url: str) -> str:
    match = _PLACEHOLDER_RE.match(url)
    if not match:
        return url

    channel_id = int(match.group(1))
    start_utc = _parse_start_utc(match.group(2))
    from eon_client import EonChannel, EonClient, EonError

    settings = _load_json(SETTINGS_FILE)
    state = _load_json(STATE_FILE)
    client = EonClient(settings, state)
    client.connect(force=False)

    channels = _load_json(CHANNELS_FILE)
    info = channels.get(str(channel_id))
    if not info:
        raise EonError(f"EON channel {channel_id} is not in the cached channel list.")

    channel = EonChannel(**info)
    real_url = client.playback_url(channel, start_utc_seconds=start_utc)
    _save_json(STATE_FILE, state)

    user_agent = client.session.headers.get("User-Agent", "")
    port, _ = _start_proxy(user_agent)
    proxy_url = f"http://127.0.0.1:{port}/master.m3u8?url={_b64e(real_url)}"
    print(
        f"[EON wrapper] channel={channel_id} start_utc={start_utc} proxy={proxy_url}",
        file=sys.stderr,
        flush=True,
    )
    return proxy_url


def main() -> None:
    args = sys.argv[1:]
    new_args: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "-i" and i + 1 < len(args):
            new_args.extend(["-allowed_extensions", "ALL", "-i", _resolve(args[i + 1])])
            i += 2
        else:
            new_args.append(args[i])
            i += 1

    ffmpeg = os.environ.get("FFMPEG_BINARY", "ffmpeg")
    print(f"[EON wrapper] exec: ffmpeg {' '.join(new_args)}", file=sys.stderr, flush=True)
    os.execvp(ffmpeg, ["ffmpeg"] + new_args)


if __name__ == "__main__":
    main()
