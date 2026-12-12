from django.apps import AppConfig


class BookmarksConfig(AppConfig):
    name = "bookmarks"

    def ready(self):
        # Register signal handlers and system checks
        # noinspection PyUnusedImports
        import bookmarks.checks  # noqa: F401
        import bookmarks.signals  # noqa: F401
