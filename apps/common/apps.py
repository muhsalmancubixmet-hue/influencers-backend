from django.apps import AppConfig


def _enable_sqlite_wal(sender, connection, **kwargs):
    """
    Enable SQLite Write-Ahead Logging (WAL) and busy timeout on new DB connections
    to eliminate concurrent write lock errors ('database is locked') under Daphne ASGI.

    :param sender: Django database backend class dispatching the signal.
    :param connection: Newly opened database connection wrapper.
    :param kwargs: Unused signal keyword arguments.
    :return: None.
    """
    if getattr(connection, 'vendor', '') == 'sqlite':
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA journal_mode=WAL;')
            cursor.execute('PRAGMA synchronous=NORMAL;')
            cursor.execute('PRAGMA busy_timeout=30000;')


class CommonConfig(AppConfig):
    """Application configuration for shared platform models, signals, and media utilities."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.common'
    verbose_name = 'Common & Infrastructure'

    def ready(self) -> None:
        """
        Register global SQLite concurrency tuning signal once Django apps initialize.

        :return: None.
        """
        from django.db.backends.signals import connection_created

        connection_created.connect(
            _enable_sqlite_wal,
            dispatch_uid='common.enable_sqlite_wal',
        )
