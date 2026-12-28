# Database

Shelfmark keeps its own data in SQLite, or in Postgres when `DATABASE_URL` is set. Both run the same SQL through one small layer.

| Module | What it does |
| --- | --- |
| `shelfmark/core/database.py` | The `Database` interface, its errors, SQLite, and `app_database()`, which returns this install's database |
| `shelfmark/core/postgres.py` | Postgres |
| `shelfmark/core/migrations.py` | Tables and changes to them |
| `shelfmark/core/copy_to_postgres.py` | The one-time copy from SQLite to Postgres |

`UserDB`, `DownloadHistoryService`, `ActivityViewStateService`, `stats` and `torrent_ledger` hold the queries. Other code calls those and does not write SQL. Databases that Shelfmark only reads, such as a Calibre library, do not use this layer.

## Reading and writing

```python
with self._db.read() as conn:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

with self._db.write() as conn:
    conn.execute("UPDATE users SET email = ? WHERE id = ?", (email, user_id))
```

- `read()` cannot write.
- `write()` is one transaction. It is saved when the block ends and undone if it raises. Only one runs at a time, across processes too.
- Calls inside a `write()` join it, if they are on the same thread and use the same `Database` object. The torrent ledger is a database of its own on SQLite, so its calls never join. When a check decides whether to write, put both in one `write()`, or in `user_db.transaction()`. Otherwise two requests at once can both pass the check.
- Do nothing slow inside a `write()`, such as a network call. Every other writer waits for it.
- Catch `DatabaseError` or one of its subclasses, never an error from `sqlite3` or `psycopg`.

## SQL that runs on both

- Use `?` for values.
- Use `RETURNING` to get the row or ID of an insert.
- Use `ON CONFLICT` and not `INSERT OR REPLACE`.
- Name every selected column in `GROUP BY` or aggregate it.
- Compare like with like. Postgres does not turn text into numbers.
- If you sort by a text column, give it `COLLATE "C"` on Postgres, as the timestamps have. SQLite sorts by character code, and Postgres by the language of the database.
- Timestamps are text in UTC, and JSON is text. Work out times in Python and pass them as values.
- Postgres text cannot hold a NUL character, so `postgres.py` leaves it out.

## Changing the tables

Add a `Migration` with the next number to `MIGRATIONS`. It runs once, in the same transaction that records it. Never edit one that has been released, and leave the version 1 tables as they are.

- Do not rebuild a table by creating a new one, copying and dropping the old one. On SQLite the drop deletes the rows that refer to it. This needs support in `migrations.py` first.
- An older release refuses a database with a newer version number, so after a migration there is no way back except a backup.

SQLite and Postgres name some column types differently. If a migration needs that, pick the type inside its `apply` function. `BIGINT`, `TEXT` and `DOUBLE PRECISION` work on both.

Add new tables to `USER_TABLES` in `copy_to_postgres.py`, after the tables they refer to. A test fails if one is missing.

## Tests

The tests use SQLite by default. To run them on Postgres, point `SHELFMARK_TEST_POSTGRES` at a server where the user may create databases:

```bash
docker run --rm -d --name shelfmark-test-db -e POSTGRES_PASSWORD=secret -p 5432:5432 postgres:19
SHELFMARK_TEST_POSTGRES="postgresql://postgres:secret@localhost:5432/postgres" make python-test
```

Each test worker replaces its own `shelfmark_test_…` databases there and touches nothing else. CI runs the tests on SQLite and on Postgres 15 and 19.

- Open databases by path, as the existing tests do. That gives an isolated database on either.
- Change or inspect rows with `tests/core/db_rows.py`, not with `sqlite3`.
- Mark a test of the SQLite file itself with `sqlite_only`.

`make e2e-platform-profile PROFILE=postgres` runs the whole app in Docker on Postgres, with a real torrent download and a database restart.
