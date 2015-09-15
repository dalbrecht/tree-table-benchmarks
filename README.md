# Tree model benchmark

These are the local experiments for Don Albrecht's *Three Ways to Store Trees in Tables*. The runners create and drop `category` and, for the closure table, `category_path`. Use dedicated empty PostgreSQL and MySQL databases. SQLite creates temporary database files.

## Recorded run

[results.csv](results.csv) contains the three numbered latency runs and pooled percentiles for each engine and model. [lock-results.csv](lock-results.csv) contains all 63 two-writer trials. Both experiments ran on December 31, 2026, natively on an Apple M4 Pro MacBook Pro with 24 GB of RAM, macOS 27.2.1, and Python 3.14.3.

| Engine | Local configuration |
| --- | --- |
| PostgreSQL 17.12 (Homebrew) | `fsync=on`, `synchronous_commit=on`, `wal_sync_method=open_datasync` |
| MySQL 8.4.13 (Homebrew build 8.4.13.1) | InnoDB, 128 MiB buffer pool, `innodb_flush_log_at_trx_commit=1`, `log_bin=ON`, `sync_binlog=1` |
| SQLite 3.52.0 (linked to Homebrew Python) | File-backed, `journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON` |

## Reproduce

Run these commands from the directory containing this README with Python 3.14 and local servers already running.

```sh
python3 -m venv /tmp/tree-models-venv
/tmp/tree-models-venv/bin/python -m pip install 'psycopg[binary]==3.3.11' 'mysql-connector-python==26.10.0'

export TREE_POSTGRES_DSN='host=/path/to/postgres/socket-directory port=5432 dbname=tree_bench'
export TREE_MYSQL_SOCKET=/path/to/mysql.sock
export TREE_MYSQL_DATABASE=tree_bench
export TREE_MYSQL_USER=tree_bench
# Supply TREE_MYSQL_PASSWORD in the environment before running MySQL.

for engine in postgres mysql sqlite; do
  /tmp/tree-models-venv/bin/python bench.py "$engine" > "/tmp/tree-$engine.csv"
  /tmp/tree-models-venv/bin/python lock_probe.py "$engine" > "/tmp/tree-$engine-locks.csv"
done
```

Run the engines sequentially. Use `--blocks 1 --repeats 1` for a smoke test. The measured PostgreSQL and MySQL clients used Unix sockets. The SQLite version comes from the library linked to Python, which can differ from the `sqlite3` command-line version.

Generate the article plots from the recorded CSVs with Matplotlib.

```sh
/tmp/tree-models-venv/bin/python -m pip install 'matplotlib==3.11.2'
/tmp/tree-models-venv/bin/python plot.py /tmp/tree-plots
```

## Workload and timing

- Each model starts with the same full four-way tree of 21,845 categories, with the root at depth zero and leaves at depth seven. Each model gets three freshly loaded runs. The seeds are 6052 through 6054, and model order rotates between runs.
- Each run has 2,000 shuffled operations. There are 900 subtree reads from depth five, 900 from depth three, 180 leaf inserts under depth-six parents, and 20 moves of 85-node subtrees between distinct depth-three parents. The read result sizes start at 21 and 341 rows and change as writes land. Every read includes the subtree root and fetches both ID and name, in unspecified order. Leaf inserts and moves append at the destination for nested sets. The workload supplies valid destinations, so the timings exclude cycle detection.
- Each run warms the read roots and refreshes planner statistics before timing. One persistent client times the SQL and fetch for each read and the entire transaction for each write. Fixture loading, connection setup, warmup, and correctness checks are outside the timed interval. Every timed read is checked against a separate in-memory tree, and every model's final state is checked in full.
- Adjacency lists have a parent index. Nested sets have indexes on both boundaries and use dense numbering, with one range update per write. Closure tables have an ancestor-first primary key and a descendant index. Closure moves replace all links to external ancestors, including shared ancestors. Each move deletes 340 path rows and inserts 340 path rows.
- `p50_ms` and `p95_ms` use nearest-rank percentiles, calculated separately for each operation. The rows with `repeat=all` pool individual timings across the three runs. For reads, `min_rows` and `max_rows` count fetched categories. For writes, they count inserted, updated, or deleted rows across both tables where applicable.

A separate PostgreSQL `EXPLAIN (ANALYZE, BUFFERS)` spot check used root ID 22 on a freshly loaded fixture. The recursive CTE used an index scan on `category_parent`. The closure query found 341 paths through the primary-key index and used a hash join with a sequential scan of all 21,845 rows in `category`.

## Two-writer probe

`lock_probe.py` starts from the same dense nested-set fixture for each trial. It runs each operation separately and rolls it back to count the actual rows changed and the intersection of those row sets. It then opens two connections, leaves the first transaction uncommitted after its write, and lets the second attempt its write and commit. The configured lock wait is one second. PostgreSQL uses Read Committed, MySQL uses Repeatable Read, and SQLite uses WAL with deferred `BEGIN`.

There are seven cases per engine, with three trials each. Inserts go at opposite ends of the tree, and move pairs either cross a shared region or stay within separate branches. Mixed pairs run in both orders with shared and disjoint rows. In the CSV, `committed` means the second transaction committed while the first stayed open. `blocked` means a PostgreSQL or MySQL lock timeout or an immediate SQLite `SQLITE_BUSY`. The timer covers writer B's initial attempt. The MySQL plan columns describe the boundary updates under `EXPLAIN` on the freshly loaded fixture.

The probe rolls back writer A, retries any blocked writer B, and verifies the entire resulting tree against the fixture with only B's change applied.

## Plots

- [Subtree read latency](plots/tree-read-latency.png)
- [Tree write latency](plots/tree-write-latency.png)
- [Two-writer outcomes](plots/tree-writer-locks.png)
