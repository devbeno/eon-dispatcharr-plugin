from __future__ import annotations

import base64
import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

import requests

BROKER_URL = "https://broker.global.united.cloud/"
PROVIDER_IDENTIFIER = "telemach-ba"

PLATFORM = {
    "api_prefix": "web",
    "api_selector": "be",
    "device_name": "Android Mobile",
    "device_type": "web_linux_chrome",
    "device_model": "Chrome",
    "device_platform": "web",
    "system_sw": "Linux",
    "system_version": "x86_64",
    "user_agent": (
        "Mozilla/5.0 (Linux; Android 11; SHIELD Android TV Build/RQ1A.210105.003; wv) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/114.0.5735.196 "
        "Mobile Safari/537.36; XDKAndroidWebView/3.0.1/XDKWebView NVIDIA NVIDIA/mdarcy/mdarcy:11/"
        "RQ1A.210105.003/7825230_3167.5736:user/release-keys NVIDIA AndroidTV 1.00A_ATV "
        "SHIELD Android TV Android/11 ExoPlayer ((1.00A_ATV::1.14.1::androidtv::)"
    ),
}

WEB_CLIENT_ID = "b8d9ade4-1093-46a7-a4f7-0e47be463c10"
WEB_CLIENT_SECRET = "1w4dmww87x1e9l89essqvc81pidrqsa0li1rva23"


class EonError(RuntimeError):
    pass


@dataclass
class EonChannel:
    channel_id: int
    name: str
    short_name: str
    logo_url: str
    group: str
    publishing_point: str
    profile_ids: list[int]
    signature: str
    subscribed: bool
    age_rating: int
    aa_enabled: bool
    channel_type: str = "TV"
    cutv_enabled: bool = False


class EonClient:
    def __init__(self, settings: dict[str, Any], state: dict[str, Any]):
        self.settings = settings
        self.state = state
        self.brand_identifier = PROVIDER_IDENTIFIER
        self.session = requests.Session()
        self.session.headers["User-Agent"] = PLATFORM["user_agent"]
        self.username = str(settings.get("username", "")).strip()
        self.password = str(settings.get("password", ""))
        self.api = ""
        self.images_api = ""
        self.service_provider = ""
        self.live_servers: list[dict[str, str]] = []
        self.timeshift_servers: list[dict[str, str]] = []
        self.rendering_profiles: dict[int, dict[str, Any]] = {}

    def connect(self, *, force: bool = True) -> None:
        if not all((self.username, self.password)):
            raise EonError("EON username and password are required.")
        self._ensure_generic_token(force=force)
        self._discover_api()
        self._ensure_device()
        self._ensure_access_token()

        household = self._get("v1/households")
        self.state["subscriber_id"] = str(household.get("id", ""))
        if not self.state["subscriber_id"]:
            raise EonError("EON did not return a subscriber ID.")

        service_provider = self._get("v1/sp")
        self.service_provider = str(service_provider.get("identifier", ""))
        if not self.service_provider:
            raise EonError("EON did not return a service provider identifier.")

        servers_payload = self._get("v1/servers")
        self.live_servers = servers_payload.get("live_servers") or []
        self.timeshift_servers = servers_payload.get("timeshift_servers") or []

        profiles = self._get("v1/rndprofiles")
        self.rendering_profiles = {
            int(item["id"]): item for item in profiles if item.get("id") is not None
        }

    def channels(self, *, include_radio: bool = False) -> list[EonChannel]:
        channel_types = ["TV"]
        if include_radio:
            channel_types.append("RADIO")

        output: list[EonChannel] = []
        seen_ids: set[int] = set()

        for ctype in channel_types:
            try:
                categories = self._get(f"v2/categories/{ctype}")
                records = self._get(f"v3/channels?channelType={ctype}")
            except EonError:
                if ctype == "TV":
                    raise
                continue

            category_by_id = {
                int(item["id"]): item.get("name", "Radio" if ctype == "RADIO" else "Other")
                for item in (categories or [])
                if item.get("id") is not None
            }

            for item in records or []:
                cid = int(item["id"])
                if cid in seen_ids:
                    continue
                publishing = item.get("publishingPoint") or []
                if not publishing:
                    continue
                point = publishing[0]
                cfg = next(
                    (c for c in point.get("playerCfgs", []) if c.get("type") == "live"),
                    {},
                )
                category = next(
                    (val for val in item.get("categories", []) if val.get("primary")),
                    None,
                )
                category_id = int(category.get("id", 0)) if category else 0
                image = next(
                    (img for img in item.get("images", []) if img.get("size") == "XL"),
                    {},
                )
                try:
                    age_rating = int(item.get("ageRating") or 0)
                except (TypeError, ValueError):
                    age_rating = 0

                cutv_enabled = bool(
                    item.get("cutvEnabled")
                    or item.get("timeshiftEnabled")
                    or point.get("cutvEnabled")
                    or any(c.get("type") in ("cutv", "timeshift", "replay") for c in point.get("playerCfgs", []))
                )

                default_group = "Radio" if ctype == "RADIO" else "Other"
                group_name = str(category_by_id.get(category_id, default_group))
                if ctype == "RADIO" and "radio" not in group_name.lower():
                    group_name = f"Radio - {group_name}"

                seen_ids.add(cid)
                output.append(
                    EonChannel(
                        channel_id=cid,
                        name=str(item.get("name") or item.get("shortName") or cid),
                        short_name=str(item.get("shortName") or item.get("name") or cid),
                        logo_url=f"{self.images_api}{image.get('path', '')}" if image.get("path") else "",
                        group=group_name,
                        publishing_point=str(point.get("publishingPoint", "")),
                        profile_ids=[int(pid) for pid in point.get("profileIds", [])],
                        signature=str(cfg.get("sig", "")),
                        subscribed=bool(item.get("subscribed", False)),
                        age_rating=age_rating,
                        aa_enabled=bool(item.get("aaEnabled", False)),
                        channel_type=ctype,
                        cutv_enabled=cutv_enabled,
                    )
                )

        return output

    def epg(self, channel_id: int, start: datetime, end: datetime) -> list[dict[str, Any]]:
        start_ms = int(start.timestamp() * 1000)
        end_ms = int(end.timestamp() * 1000)
        data = self._get(f"v1/events/epg?cid={channel_id}&fromTime={start_ms}&toTime={end_ms}")
        return data.get(str(channel_id), []) if isinstance(data, dict) else []

    def playback_url(self, channel: EonChannel, *, start_utc_seconds: int | None = None) -> str:
        profile = self._select_profile(channel)
        is_replay = bool(start_utc_seconds and channel.cutv_enabled and self.timeshift_servers)
        servers = self.timeshift_servers if is_replay else self.live_servers
        server = self._select_server(servers, kind="timeshift" if is_replay else "live")

        stream_key = str(self.state.get("stream_key", ""))
        stream_user = str(self.state.get("stream_user", ""))
        device_number = str(self.state.get("device_number", ""))
        if not all((stream_key, stream_user, device_number, server.get("hostname"))):
            raise EonError("The EON session does not contain stream credentials or a streaming server.")

        session_id = str(uuid.uuid4())
        parts = [
            f"channel={channel.publishing_point}",
            f"stream={profile['coreStreamId']}",
            f"sp={self.service_provider}",
            f"u={stream_user}",
            f"ss={stream_key}",
            "minvbr=100",
            f"sig={channel.signature}",
            f"session={session_id}",
            f"m={server.get('ip', '')}",
            f"device={device_number}",
            f"ctime={self._server_time()}",
            "conn=BROWSER",
            "adaptive=true",
            "player=m3u8",
            f"aa={'true' if channel.aa_enabled else 'false'}",
        ]
        if is_replay and start_utc_seconds:
            start_ms = int(start_utc_seconds) * 1000
            parts.append("mode=CUTV")
            parts.append(f"t={start_ms}")
            parts.append(f"seek={start_ms}")

        plain = ";".join(parts)
        encrypted_iv, encrypted_payload = self._encrypt_payload(stream_key, plain)
        return (
            f"https://{server['hostname']}/stream?i={quote(encrypted_iv)}&a={quote(encrypted_payload)}"
            f"&sp={quote(self.service_provider)}&u={quote(stream_user)}&player=m3u8"
            f"&session={quote(session_id)}&sig={quote(channel.signature)}"
        )

    def _discover_api(self) -> None:
        cdns = self._broker_get("v1/cdninfo")
        brands = self._broker_get("v2/brands")
        brand = next((item for item in brands if item.get("identifier") == self.brand_identifier), None)
        if not brand:
            raise EonError(f"EON brand '{self.brand_identifier}' was not returned.")
        cdn = next((item for item in cdns if item.get("identifier") == brand.get("cdnIdentifier")), None)
        base_api = ((cdn or {}).get("domains", {}).get("baseApi", {}).get(PLATFORM["api_selector"]))
        if not base_api:
            raise EonError(f"EON did not return a web API endpoint for '{self.brand_identifier}'.")
        self.api = f"https://api-{PLATFORM['api_prefix']}.{base_api.rstrip('/')}"
        self.images_api = f"https://images-{PLATFORM['api_prefix']}.{base_api.rstrip('/')}"

    def _ensure_generic_token(self, *, force: bool = False) -> None:
        if self.state.get("generic_token") and not force:
            return
        response = self.session.post(
            f"{BROKER_URL}oauth/token?grant_type=client_credentials",
            json={},
            timeout=30,
            headers={"Authorization": self._basic_auth()},
        )
        self._raise(response, "obtain the generic EON token")
        self.state["generic_token"] = response.json().get("access_token", "")
        if not self.state["generic_token"]:
            raise EonError("EON did not return a generic access token.")

    def _ensure_device(self) -> None:
        if self.state.get("device_number") and self.state.get("device_id"):
            return
        configured_serial = str(self.settings.get("device_serial") or "").strip()
        serial = configured_serial or self.state.get("device_serial") or str(uuid.uuid4())
        self.state["device_serial"] = serial
        payload = {
            "deviceName": PLATFORM["device_name"],
            "deviceType": PLATFORM["device_type"],
            "modelName": PLATFORM["device_model"],
            "platform": PLATFORM["device_platform"],
            "serial": serial,
            "clientSwVersion": "",
            "systemSwVersion": {
                "name": PLATFORM["system_sw"],
                "version": PLATFORM["system_version"],
            },
        }
        response = self.session.post(
            f"{self.api}/v1/devices",
            json=payload,
            timeout=30,
            headers={"Authorization": f"Bearer {self.state['generic_token']}"},
        )
        self._raise(response, "register an EON web device")
        data = response.json()
        self.state["device_id"] = str(data.get("deviceId", ""))
        self.state["device_number"] = str(data.get("deviceNumber", ""))
        if not self.state["device_number"]:
            raise EonError("EON device registration did not return a device number.")

    def _ensure_access_token(self) -> None:
        refresh_token = self.state.get("refresh_token")
        if refresh_token:
            url = f"{self.api}/oauth/token?grant_type=refresh_token&refresh_token={quote(str(refresh_token))}"
            response = self.session.post(url, json={}, timeout=30, headers={"Authorization": self._basic_auth()})
            if response.status_code == 200:
                self._store_tokens(response.json())
                return
            self.state.pop("refresh_token", None)

        user_hash = hashlib.sha256(self.username.encode("utf-8")).hexdigest().upper()
        boundary = "----WebKitFormBoundary2VHeBtQPpnSo3SjK"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="username"\r\n\r\n'
            f"{user_hash}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="password"\r\n\r\n'
            f"{self.password}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="device_number"\r\n\r\n'
            f"{self.state['device_number']}\r\n"
            f"--{boundary}--\r\n"
        )
        response = self.session.post(
            f"{self.api}/oauth/token?grant_type=password",
            data=body,
            timeout=30,
            headers={
                "Authorization": self._basic_auth(),
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        self._raise(response, "authenticate the EON account")
        self._store_tokens(response.json())

    def _store_tokens(self, data: dict[str, Any]) -> None:
        for key, response_key in (
            ("access_token", "access_token"),
            ("refresh_token", "refresh_token"),
            ("stream_key", "stream_key"),
            ("stream_user", "stream_un"),
        ):
            if data.get(response_key):
                self.state[key] = str(data[response_key])
        if not all(self.state.get(key) for key in ("access_token", "stream_key", "stream_user")):
            raise EonError("EON authentication did not return usable playback credentials.")

    def _get(self, path: str) -> Any:
        headers = {"Authorization": f"Bearer {self.state.get('access_token', '')}"}
        if "/events/epg" in path:
            headers["x-ucp-time-format"] = "timestamp"
        response = self.session.get(f"{self.api}/{path.lstrip('/')}", timeout=30, headers=headers)
        if response.status_code == 401:
            self.state.pop("refresh_token", None)
            self._ensure_access_token()
            headers["Authorization"] = f"Bearer {self.state['access_token']}"
            response = self.session.get(f"{self.api}/{path.lstrip('/')}", timeout=30, headers=headers)
        self._raise(response, f"request EON API {path}")
        return response.json()

    def _broker_get(self, path: str) -> Any:
        authorization = (
            f"Bearer {self.state['generic_token']}"
            if self.state.get("generic_token")
            else self._basic_auth()
        )
        response = self.session.get(
            f"{BROKER_URL}{path.lstrip('/')}",
            timeout=30,
            headers={"Authorization": authorization},
        )
        if response.status_code == 401:
            self.state.pop("generic_token", None)
            self._ensure_generic_token(force=True)
            response = self.session.get(
                f"{BROKER_URL}{path.lstrip('/')}",
                timeout=30,
                headers={"Authorization": f"Bearer {self.state['generic_token']}"},
            )
        self._raise(response, f"request EON broker API {path}")
        return response.json()

    def _server_time(self) -> str:
        value = self._get("v1/time").get("time", "")
        return str(value)

    def _select_profile(self, channel: EonChannel) -> dict[str, Any]:
        override = str(self.settings.get("stream_profile", "")).strip()
        if override:
            return {"coreStreamId": override, "videoBitrate": 0}
        profiles = [
            self.rendering_profiles[pid]
            for pid in channel.profile_ids
            if pid in self.rendering_profiles
        ]
        if not profiles:
            raise EonError(f"No rendering profile is available for {channel.name}.")
        return max(profiles, key=lambda p: int(p.get("videoBitrate") or 0))

    @staticmethod
    def _select_server(servers: list[dict[str, str]], *, kind: str) -> dict[str, str]:
        if not servers:
            raise EonError(f"EON did not return a {kind} streaming server.")
        return servers[0]

    def _basic_auth(self) -> str:
        value = f"{WEB_CLIENT_ID}:{WEB_CLIENT_SECRET}".encode("utf-8")
        return f"Basic {base64.b64encode(value).decode('ascii')}"

    @staticmethod
    def _urlsafe(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")

    def _encrypt_payload(self, stream_key: str, plaintext: str) -> tuple[str, str]:
        try:
            from Crypto.Cipher import AES
            from Crypto.Util.Padding import pad
        except ImportError as exc:
            raise EonError("PyCryptodome is required in the Dispatcharr container.") from exc
        key = base64.urlsafe_b64decode(stream_key + "=" * (-len(stream_key) % 4))
        iv = uuid.uuid4().bytes
        encrypted = AES.new(key, AES.MODE_CBC, iv).encrypt(pad(plaintext.encode("utf-8"), AES.block_size))
        return self._urlsafe(iv), self._urlsafe(encrypted)

    @staticmethod
    def _raise(response: requests.Response, action: str) -> None:
        if response.ok:
            return
        detail = ""
        text = (response.text or "").strip()
        if text and not text.startswith("<"):
            detail = f" ({text[:160]})"
        raise EonError(f"Unable to {action}: EON returned HTTP {response.status_code}{detail}.")
