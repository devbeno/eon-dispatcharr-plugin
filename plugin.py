from . import tasks as _tasks  # noqa: F401
from .sync import clear_session, get_status, run_sync


class Plugin:
    def run(self, action, params, context):
        settings = context.get("settings", {})
        logger = context.get("logger")

        if action == "status":
            return get_status(settings)

        if action == "clear_session":
            clear_session(settings)
            return {"status": "ok", "message": "Saved EON session cleared."}

        actions = {
            "test_connection": (False, False, True),
            "sync_channels": (True, False, False),
            "sync_epg": (False, True, False),
            "sync_all": (True, True, False),
        }
        if action not in actions:
            return {"status": "error", "message": f"Unknown action: {action}"}

        channels, epg, test_only = actions[action]
        try:
            result = run_sync(settings, channels=channels, epg=epg, test_only=test_only, logger=logger)
            return {"status": "ok", "message": result.message, **result.as_dict()}
        except Exception as exc:
            if logger:
                logger.exception("EON TV action failed")
            return {"status": "error", "message": str(exc)}
