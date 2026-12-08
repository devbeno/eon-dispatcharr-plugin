from __future__ import annotations

import html
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .eon_client import EonChannel, EonClient, PROVIDER_IDENTIFIER

_PLUGIN_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("EON_DISPATCHARR_PLUGIN_DATA_DIR", _PLUGIN_DIR.parent.parent / _PLUGIN_DIR.name))
STATE_FILE = DATA_DIR / "state.json"
M3U_FILE = DATA_DIR / "channels.m3u"
EPG_FILE = DATA_DIR / "epg.xml"
CHANNELS_CACHE_FILE = DATA_DIR / "channels.json"
SETTINGS_CACHE_FILE = DATA_DIR / "settings.json"
M3U_ACCOUNT_NAME = "EON TV"
EPG_SOURCE_NAME = "EON TV"
STREAM_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 11; SHIELD Android TV Build/RQ1A.210105.003; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/114.0.5735.196 "
    "Mobile Safari/537.36; XDKAndroidWebView/3.0.1/XDKWebView NVIDIA NVIDIA/mdarcy/mdarcy:11/"
    "RQ1A.210105.003/7825230_3167.5736:user/release-keys NVIDIA AndroidTV 1.00A_ATV "
    "SHIELD Android TV Android/11 ExoPlayer ((1.00A_ATV::1.14.1::androidtv::)"
)


@dataclass
class SyncResult:
    channel_count: int = 0
    programme_count: int = 0
    message: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"channels": self.channel_count, "programmes": self.programme_count}


def get_status(_settings: dict[str, Any]) -> dict[str, Any]:
    state = _load_state()
    cached_channels: dict[str, Any] = {}
    if CHANNELS_CACHE_FILE.exists():
        try:
            cached_channels = json.loads(CHANNELS_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            cached_channels = {}

    catchup_count = sum(1 for ch in cached_channels.values() if ch.get("cutv_enabled"))
    radio_count = sum(1 for ch in cached_channels.values() if ch.get("channel_type") == "RADIO")
    has_session = bool(state.get("device_number") and state.get("access_token"))

    return {
        "status": "ok",
        "message": (
            f"Provider={PROVIDER_IDENTIFIER}, session={'active' if has_session else 'none'}, "
            f"cached_channels={len(cached_channels)} (radio={radio_count}, catchup={catchup_count}), "
            f"m3u_exists={M3U_FILE.exists()}, epg_exists={EPG_FILE.exists()}."
        ),
        "provider": PROVIDER_IDENTIFIER,
        "has_session": has_session,
        "cached_channels": len(cached_channels),
        "radio_channels": radio_count,
        "catchup_channels": catchup_count,
        "m3u_exists": M3U_FILE.exists(),
        "epg_exists": EPG_FILE.exists(),
    }


def run_sync(settings: dict[str, Any], *, channels: bool, epg: bool, test_only: bool, logger=None) -> SyncResult:
    state = _load_state()
    client = EonClient(settings, state)
    client.connect()
    if test_only:
        _save_state(state)
        return SyncResult(message="Telemach BH EON authentication succeeded.")

    include_radio = bool(settings.get("include_radio", False))
    enable_catchup = bool(settings.get("enable_catchup", True))

    result = SyncResult()
    channel_list: list[EonChannel] = []
    if channels or epg:
        channel_list = client.channels(include_radio=include_radio)
        if settings.get("hide_unsubscribed", True):
            channel_list = [channel for channel in channel_list if channel.subscribed]

    if channels:
        _save_settings(settings)
        _write_channel_cache(channel_list)
        _write_m3u(channel_list, enable_catchup=enable_catchup)
        _configure_m3u_account(channel_list)
        result.channel_count = len(channel_list)

    if epg:
        try:
            days = max(1, min(int(settings.get("epg_days", 3) or 3), 7))
        except (TypeError, ValueError):
            days = 3
        result.programme_count = _write_epg(client, channel_list, days)
        _configure_epg_source()

    _save_state(state)
    _ensure_periodic_sync_task(settings)
    _queue_dispatcharr_refresh(channels=channels, epg=epg)

    parts = []
    if channels:
        parts.append(f"{result.channel_count} channels")
    if epg:
        parts.append(f"{result.programme_count} programmes")
    result.message = f"Telemach BH sync completed: {', '.join(parts)}."
    return result


def clear_session(_settings: dict[str, Any]) -> None:
    if STATE_FILE.exists():
        STATE_FILE.unlink()


def _write_m3u(channels: list[EonChannel], *, enable_catchup: bool = True) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lines = ["#EXTM3U"]
    for channel in channels:
        url = f"http://localhost/eon/{channel.channel_id}"
        attrs = {
            "tvg-id": str(channel.channel_id),
            "tvg-name": channel.name,
            "tvg-logo": channel.logo_url,
            "group-title": channel.group,
        }
        if enable_catchup and channel.cutv_enabled and channel.channel_type == "TV":
            attrs["catchup"] = "default"
            attrs["catchup-days"] = "7"
            attrs["catchup-source"] = f"{url}?start={{utc}}"

        rendered = " ".join(f'{key}="{_m3u_escape(value)}"' for key, value in attrs.items() if value)
        lines.append(f"#EXTINF:-1 {rendered},{channel.name}")
        lines.append(f"#EXTVLCOPT:http-user-agent={STREAM_USER_AGENT}")
        lines.append(url)
    M3U_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _save_settings(settings: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "provider": PROVIDER_IDENTIFIER,
        "username": str(settings.get("username", "")).strip(),
        "password": str(settings.get("password", "")),
        "device_serial": str(settings.get("device_serial", "")).strip(),
        "stream_profile": str(settings.get("stream_profile", "")).strip(),
        "include_radio": bool(settings.get("include_radio", False)),
        "enable_catchup": bool(settings.get("enable_catchup", True)),
        "hide_unsubscribed": bool(settings.get("hide_unsubscribed", True)),
        "epg_days": max(1, min(int(settings.get("epg_days", 3) or 3), 7)),
    }
    temp = SETTINGS_CACHE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    temp.replace(SETTINGS_CACHE_FILE)
    SETTINGS_CACHE_FILE.chmod(0o600)


def _write_channel_cache(channels: list[EonChannel]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        str(channel.channel_id): {
            "channel_id": channel.channel_id,
            "name": channel.name,
            "short_name": channel.short_name,
            "logo_url": channel.logo_url,
            "group": channel.group,
            "publishing_point": channel.publishing_point,
            "profile_ids": channel.profile_ids,
            "signature": channel.signature,
            "subscribed": channel.subscribed,
            "age_rating": channel.age_rating,
            "aa_enabled": channel.aa_enabled,
            "channel_type": channel.channel_type,
            "cutv_enabled": channel.cutv_enabled,
        }
        for channel in channels
    }
    temp = CHANNELS_CACHE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    temp.replace(CHANNELS_CACHE_FILE)


def _write_epg(client: EonClient, channels: list[EonChannel], days: int) -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    days = max(1, min(days, 7))
    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(days=days)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<tv generator-info-name="Dispatcharr EON TV">']
    for channel in channels:
        lines.append(f'<channel id="{channel.channel_id}"><display-name>{html.escape(channel.name)}</display-name>')
        if channel.logo_url:
            lines.append(f'<icon src="{html.escape(channel.logo_url, quote=True)}"/>')
        lines.append("</channel>")
    count = 0
    for channel in channels:
        if channel.channel_type != "TV":
            continue
        for event in client.epg(channel.channel_id, start, end):
            event_start = _event_time(event.get("startTime") or event.get("start"))
            event_end = _event_time(event.get("endTime") or event.get("end"))
            if not event_start or not event_end:
                continue
            title = str(event.get("title") or event.get("name") or "")
            if not title:
                continue
            lines.append(f'<programme start="{event_start}" stop="{event_end}" channel="{channel.channel_id}">')
            lines.append(f"<title>{html.escape(title)}</title>")
            description = str(event.get("description") or event.get("shortDescription") or "")
            if description:
                lines.append(f"<desc>{html.escape(description)}</desc>")
            category = str(event.get("category") or event.get("genre") or "")
            if category:
                lines.append(f"<category>{html.escape(category)}</category>")
            lines.append("</programme>")
            count += 1
    lines.append("</tv>")
    EPG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return count


def _configure_m3u_account(channel_list: list[EonChannel] | None = None) -> None:
    from apps.m3u.models import M3UAccount
    from apps.channels.models import Channel, ChannelGroup, ChannelGroupM3UAccount, Stream
    from core.models import StreamProfile, UserAgent

    ua, _ = UserAgent.objects.update_or_create(
        name="EON TV UA",
        defaults={"user_agent": STREAM_USER_AGENT},
    )
    stream_profile, _ = StreamProfile.objects.update_or_create(
        name="EON TV",
        defaults={
            "command": "python3",
            "parameters": '/data/plugins/eon_dispatcharr_plugin/ffmpeg_wrapper.py -allowed_extensions ALL -user_agent "{userAgent}" -i {streamUrl} -c:v copy -c:a copy -f mpegts pipe:1',
            "is_active": True,
        },
    )
    account, _ = M3UAccount.objects.update_or_create(
        name=M3U_ACCOUNT_NAME,
        defaults={
            "file_path": str(M3U_FILE.resolve()),
            "server_url": None,
            "max_streams": 1,
            "is_active": True,
            "locked": True,
            "user_agent": ua,
            "stream_profile": stream_profile,
        },
    )

    if channel_list:
        group_names = sorted({channel.group for channel in channel_list if channel.group})
        for group_name in group_names:
            group, _ = ChannelGroup.objects.get_or_create(name=group_name)
            rel, created = ChannelGroupM3UAccount.objects.get_or_create(
                channel_group=group,
                m3u_account=account,
                defaults={
                    "enabled": True,
                    "custom_properties": {"stream_profile_id": stream_profile.id},
                },
            )
            if not created:
                props = rel.custom_properties or {}
                if not isinstance(props, dict):
                    props = {}
                if props.get("stream_profile_id") != stream_profile.id:
                    props["stream_profile_id"] = stream_profile.id
                    rel.custom_properties = props
                    rel.save(update_fields=["custom_properties"])

        eon_stream_ids = list(
            Stream.objects.filter(m3u_account=account).values_list("id", flat=True)
        )
        Stream.objects.filter(id__in=eon_stream_ids).update(stream_profile=stream_profile)
        Channel.objects.filter(streams__id__in=eon_stream_ids).update(stream_profile=stream_profile)


def _ensure_periodic_sync_task(settings: dict[str, Any]) -> None:
    try:
        from django_celery_beat.models import IntervalSchedule, PeriodicTask
    except Exception:
        return

    raw = settings.get("sync_interval_hours")
    try:
        hours = int(raw) if raw is not None else 4
    except (TypeError, ValueError):
        hours = 4

    name = "EON TV auto sync"
    task = "eon_dispatcharr_plugin.tasks.sync_all"

    if hours <= 0:
        PeriodicTask.objects.filter(name=name).update(enabled=False)
        return

    hours = max(1, min(hours, 24))
    schedule, _ = IntervalSchedule.objects.get_or_create(
        every=hours, period=IntervalSchedule.HOURS
    )
    PeriodicTask.objects.update_or_create(
        name=name,
        defaults={
            "interval": schedule,
            "task": task,
            "enabled": True,
            "kwargs": json.dumps({}),
        },
    )


def _configure_epg_source() -> None:
    from apps.epg.models import EPGSource
    EPGSource.objects.update_or_create(
        name=EPG_SOURCE_NAME,
        defaults={
            "source_type": "xmltv",
            "file_path": str(EPG_FILE.resolve()),
            "url": None,
            "is_active": True,
        },
    )


def _queue_dispatcharr_refresh(*, channels: bool, epg: bool) -> None:
    if channels:
        from apps.m3u.models import M3UAccount
        from apps.m3u.tasks import refresh_single_m3u_account
        refresh_single_m3u_account.delay(M3UAccount.objects.get(name=M3U_ACCOUNT_NAME).id)
    if epg:
        from apps.epg.models import EPGSource
        from apps.epg.tasks import refresh_epg_data
        refresh_epg_data.delay(EPGSource.objects.get(name=EPG_SOURCE_NAME).id)


def _load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(state: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
    temp.replace(STATE_FILE)
    STATE_FILE.chmod(0o600)


def _event_time(value: Any) -> str:
    if value is None:
        return ""
    try:
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y%m%d%H%M%S +0000")
    except (TypeError, ValueError, OSError):
        return ""


def _m3u_escape(value: str) -> str:
    return value.replace('"', "'").replace("\n", " ").replace("\r", " ")


def run_configured_sync() -> None:
    from apps.plugins.models import PluginConfig
    config = PluginConfig.objects.get(key="eon_dispatcharr_plugin")
    result = run_sync(config.settings, channels=True, epg=True, test_only=False)
    print(result.message)


if __name__ == "__main__":
    run_configured_sync()
