# Using Postgres

> **Experimental.** SQLite is the default and suits most installs.

Shelfmark keeps users, requests, download history and similar data in SQLite files in its config folder. Postgres is for setups where that folder is on network storage, such as an NFS volume in Kubernetes. SQLite's write-ahead log, which Shelfmark uses, [does not work over a network filesystem](https://www.sqlite.org/wal.html).

It does not let you run more than one Shelfmark. The download queue is in memory, so there must be exactly one running copy on either database.

## Setup

1. Create an empty database on Postgres 15 or newer, and a user that owns it:

   ```sql
   CREATE USER shelfmark PASSWORD 'change-me';
   CREATE DATABASE shelfmark OWNER shelfmark ENCODING 'UTF8' TEMPLATE template0;
   ```

2. Set `DATABASE_URL`:

   ```
   DATABASE_URL=postgresql://shelfmark:change-me@db-host:5432/shelfmark
   ```

   Percent-encode special characters in the password: `%40` for `@`, `%2F` for `/`, `%3A` for `:`, `%25` for `%`. Connection options go at the end, such as `?sslmode=require`.

3. Start Shelfmark. It creates its tables by itself.

To keep the data of an existing install, copy it before step 3. See [Moving from SQLite](#moving-from-sqlite).

**Keep the config volume.** Settings, the key that signs sessions, and cached covers are still files in `/config`. These are ordinary files and can be on NFS.

**Postgres's own data** can be on NFS as well, if the volume is mounted with the `hard` option. See [what Postgres says about NFS](https://www.postgresql.org/docs/current/creating-cluster.html#CREATING-CLUSTER-NFS).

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

Keep the URL in a Secret. Its host is the name of the Postgres Service, with the namespace if that is a different one, such as `postgres.databases.svc`:

```bash
kubectl create secret generic shelfmark-database \
  --from-literal=url='postgresql://shelfmark:change-me@postgres:5432/shelfmark'
```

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

   In Kubernetes, follow [these steps](#moving-in-kubernetes) instead.

4. Check that it ends with `Done`, then start Shelfmark.

It copies everything or nothing, and refuses a database that already has data. If you have already used Shelfmark on that database, for example to create a user, drop it and create it again first.

Rows that belong to a user or request that no longer exists are left out. The command says how many.

The SQLite files are not changed. To go back, stop Shelfmark and remove `DATABASE_URL`. What was done while on Postgres is not copied back.

### Moving in Kubernetes

1. Pause anything that would undo the next steps, such as Argo CD or Flux, and stop Shelfmark:

   ```bash
   kubectl scale deployment shelfmark --replicas=0
   kubectl wait --for=delete pod -l app=shelfmark --timeout=120s
   ```

2. Create the empty database and the Secret.
3. Run the copy as a Job. Use the image of the new version. If your Deployment has a `securityContext` or sets `PUID` and `PGID`, use the same user and group here, because the Job must be able to read the files in `/config`.

   ```yaml
   apiVersion: batch/v1
   kind: Job
   metadata:
     name: shelfmark-copy
   spec:
     backoffLimit: 0
     template:
       spec:
         restartPolicy: Never
         securityContext:
           runAsUser: 1000
           runAsGroup: 1000
         containers:
           - name: copy
             image: ghcr.io/calibrain/shelfmark:latest
             args: ["python", "-m", "shelfmark.core.copy_to_postgres"]
             env:
               - name: DATABASE_URL
                 valueFrom:
                   secretKeyRef:
                     name: shelfmark-database
                     key: url
             volumeMounts:
               - name: config
                 mountPath: /config
         volumes:
           - name: config
             persistentVolumeClaim:
               claimName: shelfmark-config
   ```

4. Check that its log ends with `Done`:

   ```bash
   kubectl wait --for=condition=complete job/shelfmark-copy --timeout=300s
   kubectl logs job/shelfmark-copy
   ```

   If it failed, nothing was copied. Delete the Job before you run it again.

5. Add `DATABASE_URL` and the `Recreate` strategy to the Deployment, scale it back to one replica, and resume what you paused.

## When Postgres is unavailable

- **At start-up** Shelfmark waits up to a minute, then exits with the reason in its log.
- **While running**, pages and actions that need the database fail after about 10 seconds. Nobody is signed out, and Shelfmark reconnects by itself. A download that finishes meanwhile is recorded, and notified, once Postgres is back.
- `/api/health` keeps answering 200, so that an orchestrator does not restart Shelfmark and interrupt its downloads. Monitor Postgres itself.

## Troubleshooting

| Message | Meaning |
| --- | --- |
| `DATABASE_URL is not a valid Postgres URL` | Usually a special character in the password that is not percent-encoded. |
| `Shelfmark cannot start without its database` | The rest of the message is the reason Postgres or the network gave. |
| `Waiting for Postgres: …` | The rest of the line is the reason, such as a wrong password or a host name that is not found. Shelfmark tries again for a minute. |
| `The Postgres database already has data` | The copy needs an empty database. Drop it and create it again, if you do not need what is in it. |
| `The Postgres database has no users, but …/users.db exists` | Your SQLite data has not been copied yet. See [Moving from SQLite](#moving-from-sqlite). |
| `The Postgres database has the encoding …` | Create the database again with `ENCODING 'UTF8' TEMPLATE template0`. |
| `permission denied for schema public` | The user does not own the database. Run `ALTER DATABASE shelfmark OWNER TO shelfmark;` |
| `The database is at version …` | An older Shelfmark was started on a database that a newer one has updated. Update Shelfmark, or restore a backup. |

## Backups

Back up the Postgres database, for example with `pg_dump`, and the config folder.
