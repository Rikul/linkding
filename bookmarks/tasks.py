from huey.contrib.djhuey import HUEY as huey

# Expose task modules to Huey Django extension
# noinspection PyUnusedImports
import bookmarks.services.tasks  # noqa: F401
from bookmarks.services import telegram_bot


# Run the Telegram bot as a background thread of the task processor. Startup
# hooks run once per worker, telegram_bot.start() only starts a single thread.
@huey.on_startup()
def start_telegram_bot():
    telegram_bot.start()
