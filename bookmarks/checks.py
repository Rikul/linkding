from django.conf import settings
from django.core.checks import Warning, register


@register()
def telegram_requires_background_tasks(app_configs, **kwargs):
    if settings.LD_TELEGRAM_ENABLED and settings.LD_DISABLE_BACKGROUND_TASKS:
        return [
            Warning(
                "The Telegram bot is enabled, but background tasks are disabled.",
                hint="The Telegram bot runs as a background task and will not "
                "start. Unset LD_DISABLE_BACKGROUND_TASKS to use it.",
                id="bookmarks.W001",
            )
        ]
    return []
