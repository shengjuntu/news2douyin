"""Install focus URL lookup indexes outside the startup and request paths."""

from contextlib import nullcontext

from sqlalchemy import func, literal_column, text

MENTION_INDEX = 'ix_officialmention_focus_document_prefix'
URL_PREFIX = 240


def url_prefix(column):
    return func.substr(column, literal_column('1'), literal_column(str(URL_PREFIX)))


def ensure_worker_index(engine, name, definition, lock, *, limits=None):
    context = limits or (lambda _connection: nullcontext())
    if engine.dialect.name == 'sqlite':
        with engine.begin() as connection, context(connection):
            if not connection.execute(text(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=:name"
            ), {'name': name}).scalar():
                connection.exec_driver_sql(f'CREATE INDEX IF NOT EXISTS {name} ON {definition}')
        return
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection, context(connection):
        if not connection.execute(text('SELECT pg_try_advisory_lock(:key)'), {'key': lock}).scalar():
            raise RuntimeError(f'{name}_busy')
        try:
            valid = connection.execute(text(
                'SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)'
            ), {'name': name}).scalar()
            if valid is False:
                connection.exec_driver_sql(f'DROP INDEX CONCURRENTLY IF EXISTS {name}')
            if not valid:
                timeout = connection.exec_driver_sql('SHOW statement_timeout').scalar_one()
                if limits is None:
                    connection.execute(text("SELECT set_config('statement_timeout', '0', false)"))
                try:
                    connection.exec_driver_sql(f'CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {definition}')
                finally:
                    connection.execute(text("SELECT set_config('statement_timeout', :timeout, false)"),
                                       {'timeout': timeout})
        finally:
            connection.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': lock})


def ensure_mention_index(engine):
    ensure_worker_index(engine, MENTION_INDEX,
            f'officialmention (substr(doc_identifier, 1, {URL_PREFIX}))', 67451157019)


def ensure_preview_indexes(engine):
    ensure_mention_index(engine)
    ensure_worker_index(engine, 'ix_officialevent_focus_source_prefix',
            f'officialevent (substr(source_url, 1, {URL_PREFIX}), last_seen DESC, event_id)', 67451157020)
    ensure_worker_index(engine, 'ix_sourcepreview_focus_fetched', 'sourcepreview (fetched_at, key)', 67451157021)
