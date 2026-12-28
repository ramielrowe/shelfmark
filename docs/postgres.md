# Using Postgres

> **Experimental.** SQLite is the default and suits most installs.

Shelfmark keeps users, requests, download history and similar data in SQLite files in its config folder. Postgres is for setups where that folder is on network storage, such as an NFS volume in Kubernetes. SQLite's write-ahead log, which Shelfmark uses, [does not work over a network filesystem](https://www.sqlite.org/wal.html).

It does not let you run more than one Shelfmark. The download queue is in memory, so there must be exactly one running copy on either database.

## Setup

1. Create an empty database on Postgres 15 or newer, and a user that owns it:

   ```sql
   CREATE USER shelfmark PASSWORD 'change-me';
   CREATE DATABASE shelfmark OWNER shelfmark;
   ```

2. Set `DATABASE_URL`:

   ```
   DATABASE_URL=postgresql://shelfmark:change-me@db-host:5432/shelfmark
   ```

   Percent-encode special characters in the password: `%40` for `@`, `%2F` for `/`, `%3A` for `:`, `%25` for `%`. Connection options go at the end, such as `?sslmode=require`.

3. Start Shelfmark. It creates its tables by itself.

To keep the data of an existing install, copy it before step 3. See [Moving from SQLite](#moving-from-sqlite).

**Keep the config volume.** Settings, the key that signs sessions, and cached covers are still files in `/config`. These are ordinary files and can be on NFS.

### Docker Compose

```yaml
services:
  shelfmark:
    image: ghcr.io/calibrain/shelfmark:latest
    environment:
      DATABASE_URL: postgresql://shelfmark:change-me@db/shelfmark
    depends_on:
      - db
    ports:
      - 8084:8084
    restart: unless-stopped
    volumes:
      - /path/to/books:/books
      - /path/to/config:/config

  db:
    image: postgres:18
    environment:
      POSTGRES_USER: shelfmark
      POSTGRES_PASSWORD: change-me
    restart: unless-stopped
    volumes:
      - /path/to/postgres:/var/lib/postgresql
```

### Kubernetes

Use one replica and the `Recreate` strategy. With a rolling update the new pod starts while the old one is still running, and marks the old pod's downloads as interrupted.

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: shelfmark
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: shelfmark
  template:
    metadata:
      labels:
        app: shelfmark
    spec:
      containers:
        - name: shelfmark
          image: ghcr.io/calibrain/shelfmark:latest
          env:
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: shelfmark-database
                  key: url
          ports:
            - containerPort: 8084
          # Allows for the minute that Shelfmark waits for Postgres.
          startupProbe:
            httpGet:
              path: /api/health
              port: 8084
            periodSeconds: 5
            failureThreshold: 30
          livenessProbe:
            httpGet:
              path: /api/health
              port: 8084
            periodSeconds: 30
            timeoutSeconds: 10
          volumeMounts:
            - name: config
              mountPath: /config
            - name: books
              mountPath: /books
      volumes:
        - name: config
          persistentVolumeClaim:
            claimName: shelfmark-config
        - name: books
          persistentVolumeClaim:
            claimName: shelfmark-books
```

## Moving from SQLite

1. Stop Shelfmark, for example with `docker compose stop shelfmark`. The command below cannot tell that an idle Shelfmark is still running, and anything saved after the copy is lost.
2. Create the empty Postgres database and set `DATABASE_URL`, but do not start Shelfmark yet.
3. Run the copy once, with the same config volume:

   ```bash
   docker compose run --rm shelfmark python -m shelfmark.core.copy_to_postgres
   ```

   In Kubernetes, run a Job with the image, environment and config volume of the Deployment, and `args: ["python", "-m", "shelfmark.core.copy_to_postgres"]`.

4. Check that it ends with `Done`, then start Shelfmark.

It copies everything or nothing, and refuses a database that already has data. If Shelfmark has already been started on that database, drop it and create it again first.

The SQLite files are not changed. To go back, stop Shelfmark and remove `DATABASE_URL`. What was done while on Postgres is not copied back.

## When Postgres is unavailable

- **At start-up** Shelfmark waits up to a minute, then exits with the reason in its log.
- **While running**, pages and actions that need the database fail after about 10 seconds. Nobody is signed out, and Shelfmark reconnects by itself.
- `/api/health` keeps answering 200, so that an orchestrator does not restart Shelfmark and interrupt its downloads. Monitor Postgres itself.

## Troubleshooting

| Message | Meaning |
| --- | --- |
| `DATABASE_URL is not a valid Postgres URL` | Usually a special character in the password that is not percent-encoded. |
| `Shelfmark cannot start without its database` | The rest of the message is the reason Postgres or the network gave. |
| `permission denied for schema public` | The user does not own the database. Run `ALTER DATABASE shelfmark OWNER TO shelfmark;` |
| `The database is at version …` | An older Shelfmark was started on a database that a newer one has updated. Update Shelfmark, or restore a backup. |

## Backups

Back up the Postgres database, for example with `pg_dump`, and the config folder.
