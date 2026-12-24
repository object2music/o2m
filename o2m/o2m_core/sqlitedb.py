"""SQLite for a small install: the database is one file, nothing to run beside O2M.

The queries of this project were written for MySQL. What differs is answered here, so
that no query has to know which of the two it is talking to:

- an upsert names no conflict target (MySQL refuses one, SQLite requires one): it is the
  primary key, which is what every upsert of the project means;
- the raw statements use MySQL's `%s` and `%%`;
- `%` in peewee is LIKE there and GLOB here;
- RAND(), RIGHT() and CHAR_LENGTH() do not exist.
"""

import random

from peewee import SqliteDatabase


def _right(text, n):
    return None if text is None else (str(text)[-int(n):] if int(n) > 0 else '')


def _length(text):
    return None if text is None else len(str(text))


class O2mSqlite(SqliteDatabase):
    operations = {**SqliteDatabase.operations, 'LIKE': 'LIKE'}

    def __init__(self, path, **kwargs):
        # Many threads read and write (requests, warmups, playback events): readers
        # must not wait for a writer, and a writer waits its turn instead of failing.
        super().__init__(path, pragmas={'journal_mode': 'wal', 'synchronous': 'normal'},
                         timeout=30, **kwargs)
        self.register_function(lambda *seed: random.random(), 'RAND')
        self.register_function(_right, 'RIGHT', 2)
        self.register_function(_length, 'CHAR_LENGTH', 1)

    def execute_sql(self, sql, params=None, *args, **kwargs):
        # peewee writes `?`, so a `%s` or a `%%` can only come from a raw statement.
        if '%s' in sql or '%%' in sql:
            sql = sql.replace('%s', '?').replace('%%', '%')
        return super().execute_sql(sql, params, *args, **kwargs)

    def conflict_update(self, oc, query):
        if (oc._update or oc._preserve) and not oc._conflict_target:
            key = query.table._meta.primary_key
            names = getattr(key, 'field_names', None) or (key.name,)
            oc = oc.clone() if hasattr(oc, 'clone') else oc
            oc._conflict_target = [query.table._meta.fields[n] for n in names]
        return super().conflict_update(oc, query)
