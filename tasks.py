from __future__ import annotations

from pathlib import Path

try:
    from celery import shared_task
except ImportError:
    shared_task = None  # type: ignore

from .sync import run_sync

if shared_task is not None:
    @shared_task(name="eon_dispatcharr_plugin.tasks.sync_all", bind=True, max_retries=3)
    def sync_all_task(self):
        try:
            from apps.plugins.models import PluginConfig
        except Exception as exc:
            return {"status": "error", "message": f"Cannot load PluginConfig: {exc}"}

        config = PluginConfig.objects.filter(key=Path(__file__).resolve().parent.name).first()
        if not config:
            return {"status": "skipped", "message": "EON TV plugin config not found."}

        result = run_sync(config.settings, channels=True, epg=True, test_only=False)
        return {"status": "ok", "message": result.message, **result.as_dict()}
