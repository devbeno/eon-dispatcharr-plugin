#!/usr/bin/env python3
from __future__ import annotations

import base64
import http.server
import json
import os
import re
import signal
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_DATA_DIR = Path(
    os.environ.get(
        "EON_DISPATCHARR_PLUGIN_DATA_DIR",
        _PLUGIN_DIR.parent.parent / _PLUGIN_DIR.name,
    )
)
SETTINGS_FILE = _DATA_DIR / "settings.json"
STATE_FILE = _DATA_DIR / "state.json"
CHANNELS_FILE = _DATA_DIR / "channels.json"

_PLACEHOLDER_RE = re.compile(r"^https?://[^/]+/eon/(\d+)(?:\?(.*))?$")
_HLS_RE = re.compile(r"^/hls/([^/]+)/([^/?]+)$")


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
    server_version = "EONProxy/1.3"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        pass

    def _upstream_headers(self, url: str = "") -> dict[str, str]:
        headers: dict[str, str] = {
            "User-Agent": self.server._eon_user_agent,
            "Accept": "*/*",
            "Connection": "close",
        }
        if url:
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme and parsed.netloc:
                origin = f"{parsed.scheme}://{parsed.netloc}"
                headers["Origin"] = origin
                headers["Referer"] = f"{origin}/"
        return headers

    def _send_bytes(self, body: bytes, content_type: str, cache_control: str = "no-cache") -> None:
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_playlist(self, text: str) -> None:
        self._send_bytes(text.encode("utf-8"), "application/vnd.apple.mpegurl")

    def _serve_hls_file(self, stream_id: str, filename: str) -> None:
        hls_root = getattr(self.server, "_hls_root", None)
        if not hls_root:
            self.send_response(404)
            self.end_headers()
            return

        safe_name = os.path.basename(filename)
        if safe_name != filename or safe_name.startswith("."):
            self.send_response(403)
            self.end_headers()
            return

        file_path = Path(hls_root) / stream_id / safe_name
        deadline = time.monotonic() + 10.0
        while not file_path.exists() and time.monotonic() < deadline:
            time.sleep(0.15)

        if not file_path.exists():
            self.send_response(404)
            self.end_headers()
            return

        if safe_name.endswith(".m3u8"):
            self._send_bytes(file_path.read_bytes(), "application/vnd.apple.mpegurl")
        elif safe_name.endswith(".ts"):
            self._send_bytes(
                file_path.read_bytes(),
                "video/mp2t",
                cache_control="public, max-age=60",
            )
        else:
            self.send_response(404)
            self.end_headers()

    def _proxy_segment(self, url: str) -> None:
        import requests

        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                with requests.Session() as sess:
                    resp = sess.get(
                        url,
                        headers=self._upstream_headers(url),
                        timeout=25,
                        stream=True,
                    )
                    resp.raise_for_status()
                    content = b"".join(
                        chunk for chunk in resp.iter_content(chunk_size=16384) if chunk
                    )
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "public, max-age=60")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(content)
                return
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:
                last_exc = exc
                time.sleep(0.25 * (attempt + 1))

        print(f"[EON proxy] segment fetch failed: {last_exc}", file=sys.stderr, flush=True)
        try:
            self.send_response(502)
            self.end_headers()
        except Exception:
            pass

    def _rewrite_master(self, url: str) -> str:
        import requests

        resp = requests.get(url, headers=self._upstream_headers(url), timeout=15)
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

        resp = requests.get(url, headers=self._upstream_headers(url), timeout=15)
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
            hls_match = _HLS_RE.match(parsed.path)
            if hls_match:
                self._serve_hls_file(hls_match.group(1), hls_match.group(2))
            elif parsed.path == "/master.m3u8":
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
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            print(f"[EON proxy] request failed: {exc}", file=sys.stderr, flush=True)
            try:
                self.send_response(502)
                self.end_headers()
            except Exception:
                pass

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_proxy(user_agent: str, hls_root: Path | None = None) -> tuple[int, socketserver.BaseServer]:
    httpd = _ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    port = httpd.server_address[1]
    httpd._eon_user_agent = user_agent
    httpd._eon_port = port
    httpd._hls_root = str(hls_root) if hls_root else None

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


def _resolve_eon(url: str) -> tuple[str, str]:
    match = _PLACEHOLDER_RE.match(url)
    if not match:
        return url, ""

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
    return real_url, user_agent


def _run_hls_mode(args: list[str], ffmpeg_bin: str) -> None:
    input_url: str | None = None
    user_agent = ""
    i = 0
    while i < len(args):
        if args[i] == "-i" and i + 1 < len(args):
            input_url = args[i + 1]
            i += 2
        elif args[i] == "-user_agent" and i + 1 < len(args):
            user_agent = args[i + 1]
            i += 2
        elif args[i] == "-allowed_extensions" and i + 1 < len(args):
            i += 2
        else:
            i += 1

    if not input_url:
        raise RuntimeError("Missing -i input URL for HLS mode")

    resolved_url, eon_ua = _resolve_eon(input_url)
    if eon_ua:
        user_agent = eon_ua

    stream_id = f"s_{os.getpid()}_{int(time.time())}"
    hls_root = Path("/tmp/eon_hls")
    stream_dir = hls_root / stream_id
    stream_dir.mkdir(parents=True, exist_ok=True)

    port, _ = _start_proxy(user_agent, hls_root=hls_root)
    source_for_ffmpeg = resolved_url
    if resolved_url.startswith("http"):
        source_for_ffmpeg = f"http://127.0.0.1:{port}/master.m3u8?url={_b64e(resolved_url)}"

    playlist_path = stream_dir / "index.m3u8"
    segment_pattern = str(stream_dir / "seg_%05d.ts")

    hls_cmd = [
        ffmpeg_bin,
        "-fflags",
        "+genpts+discardcorrupt",
        "-allowed_extensions",
        "ALL",
        "-i",
        source_for_ffmpeg,
        "-c:v",
        "copy",
        "-copyts",
        "-avoid_negative_ts",
        "make_zero",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-f",
        "hls",
        "-hls_time",
        "3",
        "-hls_list_size",
        "6",
        "-hls_flags",
        "delete_segments+append_list+omit_endlist",
        "-hls_segment_filename",
        segment_pattern,
        str(playlist_path),
    ]

    print(f"[EON hls] starting: {' '.join(hls_cmd)}", file=sys.stderr, flush=True)
    proc = subprocess.Popen(hls_cmd, stdout=subprocess.DEVNULL, stderr=sys.stderr)

    ready_deadline = time.monotonic() + 15.0
    while time.monotonic() < ready_deadline:
        if playlist_path.exists() and any(stream_dir.glob("*.ts")):
            break
        if proc.poll() is not None:
            raise RuntimeError(f"ffmpeg exited early with code {proc.returncode}")
        time.sleep(0.2)

    def _cleanup(*_sig) -> None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(stream_dir, ignore_errors=True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _cleanup)
    signal.signal(signal.SIGINT, _cleanup)

    try:
        while proc.poll() is None:
            if playlist_path.exists():
                sys.stdout.buffer.seek(0)
                data = playlist_path.read_bytes()
                rewritten = "\n".join(
                    (
                        f"http://127.0.0.1:{port}/hls/{stream_id}/{line.strip()}"
                        if line.strip() and not line.strip().startswith("#")
                        else line
                    )
                    for line in data.decode("utf-8", errors="ignore").splitlines()
                ) + "\n"
                sys.stdout.write(rewritten)
                sys.stdout.flush()
            time.sleep(1.5)
    except BrokenPipeError:
        pass
    finally:
        _cleanup()


def main() -> None:
    args = sys.argv[1:]
    ffmpeg_bin = os.environ.get("FFMPEG_BINARY", "ffmpeg")

    if "--hls" in args:
        filtered = [a for a in args if a != "--hls"]
        _run_hls_mode(filtered, ffmpeg_bin)
        return

    new_args: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "-i" and i + 1 < len(args):
            resolved_url, eon_ua = _resolve_eon(args[i + 1])
            if resolved_url != args[i + 1]:
                port, _ = _start_proxy(eon_ua)
                proxy_url = f"http://127.0.0.1:{port}/master.m3u8?url={_b64e(resolved_url)}"
                print(
                    f"[EON wrapper] proxy={proxy_url}",
                    file=sys.stderr,
                    flush=True,
                )
                new_args.extend(["-allowed_extensions", "ALL", "-i", proxy_url])
            else:
                new_args.extend(["-allowed_extensions", "ALL", "-i", resolved_url])
            i += 2
        else:
            new_args.append(args[i])
            i += 1

    print(f"[EON wrapper] exec: ffmpeg {' '.join(new_args)}", file=sys.stderr, flush=True)
    os.execvp(ffmpeg_bin, ["ffmpeg"] + new_args)


if __name__ == "__main__":
    main()
