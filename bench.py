#!/usr/bin/env python3
"""Run the same checked tree workload against a dedicated benchmark database."""

import argparse
from collections import defaultdict
import csv
from math import ceil
import os
from pathlib import Path
from random import Random
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns

MODELS = ("adjacency", "nested sets", "closure")
FANOUT = 4
MAX_DEPTH = 7

READ_SQL = {
    "adjacency": """
        WITH RECURSIVE subtree AS (
            SELECT id, name FROM category WHERE id = ?
            UNION ALL
            SELECT child.id, child.name
            FROM category child JOIN subtree ON child.parent_id = subtree.id
        )
        SELECT id, name FROM subtree
    """,
    "nested sets": """
        SELECT child.id, child.name
        FROM category parent JOIN category child
          ON child.lft BETWEEN parent.lft AND parent.rgt
        WHERE parent.id = ?
    """,
    "closure": """
        SELECT c.id, c.name FROM category c
        JOIN category_path p ON c.id = p.descendant WHERE p.ancestor = ?
    """,
}


def fixture():
    parents = {1: None}
    levels = [[1]]
    for _ in range(MAX_DEPTH):
        first = len(parents) + 1
        for parent in levels[-1]:
            for _ in range(FANOUT):
                parents[len(parents) + 1] = parent
        levels.append(list(range(first, len(parents) + 1)))
    return parents, levels


def children_of(parents):
    children = defaultdict(list)
    for node, parent in parents.items():
        children[parent].append(node)
    return children


def name(node):
    return f"Category {node:05d}"


def path_rows(parents):
    for node in parents:
        ancestor, depth = node, 0
        while ancestor is not None:
            yield ancestor, node, depth
            ancestor, depth = parents[ancestor], depth + 1


def workload(seed, blocks):
    """Build a shuffled mix and its expected results outside the timed loop."""
    rng = Random(seed)
    parents, levels = fixture()
    children = children_of(parents)
    # Reserve move sources so inserts never grow one of the 85-node subtrees.
    sources = rng.sample(levels[4], blocks)
    movable = set(sources)
    insert_parents = [
        node for node in levels[6] if parents[parents[node]] not in movable
    ]
    kinds = ["read small"] * (45 * blocks) + ["read large"] * (45 * blocks)
    kinds += ["insert"] * (9 * blocks) + ["move"] * blocks
    rng.shuffle(kinds)
    operations = []
    for kind in kinds:
        if kind.startswith("read"):
            root = rng.choice(levels[5 if kind == "read small" else 3])
            subtree = [root]
            for node in subtree:
                subtree.extend(children.get(node, ()))
            operations.append((kind, (root,), {(n, name(n)) for n in subtree}))
        elif kind == "insert":
            node, parent = len(parents) + 1, rng.choice(insert_parents)
            parents[node] = parent
            children[parent].append(node)
            operations.append((kind, (node, parent), None))
        else:
            node = sources.pop()
            old_parent = parents[node]
            choices = [p for p in levels[3] if p != old_parent]
            parent = rng.choice(choices)
            children[old_parent].remove(node)
            children[parent].append(node)
            parents[node] = parent
            operations.append((kind, (node, parent), None))
    return operations, parents


class Database:
    def __init__(self, engine, sqlite_file):
        self.engine = engine
        if engine == "postgres":
            import psycopg

            self.conn = psycopg.connect(os.environ["TREE_POSTGRES_DSN"], prepare_threshold=None)
        elif engine == "mysql":
            import mysql.connector

            self.conn = mysql.connector.connect(
                unix_socket=os.environ["TREE_MYSQL_SOCKET"],
                user=os.environ.get("TREE_MYSQL_USER", "tree_bench"),
                password=os.environ["TREE_MYSQL_PASSWORD"],
                database=os.environ.get("TREE_MYSQL_DATABASE", "tree_bench"),
                use_pure=False,
            )
        else:
            self.conn = sqlite3.connect(sqlite_file)
        self.cur = self.conn.cursor()
        if engine == "sqlite":
            self.run("PRAGMA journal_mode=WAL").fetchone()
            self.run("PRAGMA synchronous=FULL")
            self.run("PRAGMA foreign_keys=ON")

    def sql(self, query):
        return query if self.engine == "sqlite" else query.replace("?", "%s")

    def run(self, query, params=()):
        self.cur.execute(self.sql(query), params)
        return self.cur

    def load(self, query, rows):
        self.cur.executemany(self.sql(query), rows)

    def version(self):
        query = {
            "sqlite": "SELECT sqlite_version()",
            "postgres": "SHOW server_version",
            "mysql": "SELECT version()",
        }[self.engine]
        return self.run(query).fetchone()[0]

    def autocommit(self, enabled):
        if self.engine == "sqlite":
            self.conn.isolation_level = None if enabled else "DEFERRED"
        else:
            self.conn.autocommit = enabled

    def setup(self, model):
        parents, _ = fixture()
        base = "id INT PRIMARY KEY, name VARCHAR(100) NOT NULL"
        engine = " ENGINE=InnoDB" if self.engine == "mysql" else ""
        if model == "adjacency":
            self.run(
                f"CREATE TABLE category ({base}, parent_id INT,"
                f" FOREIGN KEY (parent_id) REFERENCES category(id)){engine}"
            )
            self.load("INSERT INTO category VALUES (?, ?, ?)", [(n, name(n), p) for n, p in parents.items()])
            self.run("CREATE INDEX category_parent ON category(parent_id)")
        elif model == "nested sets":
            self.run(f"CREATE TABLE category ({base}, lft INT NOT NULL, rgt INT NOT NULL){engine}")
            rows = []
            children = children_of(parents)
            counter = 0

            def visit(node):
                nonlocal counter
                counter += 1
                left = counter
                for child in children.get(node, ()):
                    visit(child)
                counter += 1
                rows.append((node, name(node), left, counter))

            visit(1)
            self.load("INSERT INTO category VALUES (?, ?, ?, ?)", rows)
            self.run("CREATE INDEX category_left ON category(lft)")
            self.run("CREATE INDEX category_right ON category(rgt)")
        else:
            self.run(f"CREATE TABLE category ({base}){engine}")
            self.run(f"""
                CREATE TABLE category_path (
                    ancestor INT NOT NULL, descendant INT NOT NULL, depth INT NOT NULL,
                    PRIMARY KEY (ancestor, descendant),
                    FOREIGN KEY (ancestor) REFERENCES category(id),
                    FOREIGN KEY (descendant) REFERENCES category(id)
                ){engine}
            """)
            self.load("INSERT INTO category VALUES (?, ?)", [(n, name(n)) for n in parents])
            self.load("INSERT INTO category_path VALUES (?, ?, ?)", list(path_rows(parents)))
            self.run("CREATE INDEX path_descendant ON category_path(descendant)")
        tables = ["category", "category_path"] if model == "closure" else ["category"]
        for table in tables:
            if self.engine == "mysql":
                self.run(f"ANALYZE TABLE {table}").fetchall()
            else:
                self.run(f"ANALYZE {table}")
        self.conn.commit()

    def teardown(self, model):
        if model == "closure":
            self.run("DROP TABLE category_path")
        self.run("DROP TABLE category")
        self.conn.commit()

    def insert(self, model, node, parent):
        if model == "adjacency":
            self.run("INSERT INTO category VALUES (?, ?, ?)", (node, name(node), parent))
            return 1
        if model == "nested sets":
            point, = self.run("SELECT rgt FROM category WHERE id = ?", (parent,)).fetchone()
            shifted = self.run("""
                UPDATE category
                SET lft = CASE WHEN lft >= ? THEN lft + 2 ELSE lft END, rgt = rgt + 2
                WHERE rgt >= ?
            """, (point, point)).rowcount
            self.run("INSERT INTO category VALUES (?, ?, ?, ?)", (node, name(node), point, point + 1))
            return shifted + 1
        self.run("INSERT INTO category VALUES (?, ?)", (node, name(node)))
        paths = self.run("""
            INSERT INTO category_path
            SELECT ancestor, ?, depth + 1 FROM category_path WHERE descendant = ?
            UNION ALL SELECT ?, ?, 0
        """, (node, parent, node, node)).rowcount
        return paths + 1

    def move(self, model, node, parent):
        if model == "adjacency":
            return self.run("UPDATE category SET parent_id = ? WHERE id = ?", (parent, node)).rowcount
        if model == "nested sets":
            left, right = self.run("SELECT lft, rgt FROM category WHERE id = ?", (node,)).fetchone()
            point, = self.run("SELECT rgt FROM category WHERE id = ?", (parent,)).fetchone()
            width = right - left + 1
            if point > right:
                first, last = left, point - 1
                moved_delta, gap_delta = point - right - 1, -width
            else:
                first, last = point, right
                moved_delta, gap_delta = point - left, width
            return self.run("""
                UPDATE category
                SET lft = lft + CASE WHEN lft BETWEEN ? AND ? THEN ?
                                    WHEN lft BETWEEN ? AND ? THEN ? ELSE 0 END,
                    rgt = rgt + CASE WHEN rgt BETWEEN ? AND ? THEN ?
                                    WHEN rgt BETWEEN ? AND ? THEN ? ELSE 0 END
                WHERE lft BETWEEN ? AND ? OR rgt BETWEEN ? AND ?
            """, (left, right, moved_delta, first, last, gap_delta) * 2
                 + (first, last, first, last)).rowcount
        if self.engine == "mysql":
            # MySQL permits the target table in a multi-table DELETE join.
            deleted = self.run("""
                DELETE p FROM category_path p
                JOIN category_path old ON old.descendant = ? AND old.depth > 0
                                      AND old.ancestor = p.ancestor
                JOIN category_path sub ON sub.ancestor = old.descendant
                                      AND sub.descendant = p.descendant
            """, (node,)).rowcount
        else:
            deleted = self.run("""
                DELETE FROM category_path
                WHERE ancestor IN (
                    SELECT ancestor FROM category_path WHERE descendant = ? AND depth > 0
                ) AND descendant IN (
                    SELECT descendant FROM category_path WHERE ancestor = ?
                )
            """, (node, node)).rowcount
        inserted = self.run("""
            INSERT INTO category_path
            SELECT a.ancestor, s.descendant, a.depth + s.depth + 1
            FROM category_path a CROSS JOIN category_path s
            WHERE a.descendant = ? AND s.ancestor = ?
        """, (parent, node)).rowcount
        if (deleted, inserted) != (340, 340):
            raise RuntimeError(f"Wrong number of paths for move: {deleted}, {inserted}")
        return deleted + inserted

    def verify(self, model, parents):
        names = dict(self.run("SELECT id, name FROM category").fetchall())
        if names != {node: name(node) for node in parents}:
            raise RuntimeError("Wrong category rows")
        if model == "closure":
            actual = set(self.run("SELECT ancestor, descendant, depth FROM category_path").fetchall())
            if actual != set(path_rows(parents)):
                raise RuntimeError("Wrong closure paths")
            return
        if model == "adjacency":
            actual = dict(self.run("SELECT id, parent_id FROM category").fetchall())
        else:
            actual = {}
            marks, stack = set(), []
            for node, left, right in self.run("SELECT id, lft, rgt FROM category ORDER BY lft").fetchall():
                while stack and stack[-1][1] < left:
                    stack.pop()
                if left >= right or (stack and right >= stack[-1][1]):
                    raise RuntimeError(f"Invalid nested set interval: {node}")
                marks.update((left, right))
                actual[node] = stack[-1][0] if stack else None
                stack.append((node, right))
            if marks != set(range(1, 2 * len(parents) + 1)):
                raise RuntimeError("Wrong nested set boundaries")
        if actual != parents:
            raise RuntimeError("Wrong parents")


def run_model(db, model, operations, parents):
    db.setup(model)
    # Warm the data and query paths with one read for every timed read root.
    for root in sorted({args[0] for kind, args, _ in operations if kind.startswith("read")}):
        db.run(READ_SQL[model], (root,)).fetchall()
    db.conn.commit()
    db.autocommit(True)

    samples = defaultdict(list)
    for kind, args, expected in operations:
        start = perf_counter_ns()
        if expected is not None:
            rows = db.run(READ_SQL[model], args).fetchall()
            touched = len(rows)
        else:
            db.run("BEGIN")
            if kind == "insert":
                touched = db.insert(model, *args)
            else:
                touched = db.move(model, *args)
            db.run("COMMIT")
        elapsed = perf_counter_ns() - start
        if expected is not None and (len(rows) != len(expected) or set(rows) != expected):
            raise RuntimeError(f"Wrong subtree for {args[0]}")
        samples[kind].append((elapsed, touched))

    db.verify(model, parents)
    db.teardown(model)
    return samples


def report(writer, engine, version, model, repeat, samples):
    for kind, measurements in sorted(samples.items()):
        times, touched = zip(*measurements)
        times = sorted(times)
        writer.writerow([
            engine, version, model, repeat, kind, len(times),
            *(f"{times[ceil(len(times) * percentile) - 1] / 1e6:.6f}" for percentile in (0.50, 0.95)),
            min(touched), max(touched),
        ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=("sqlite", "postgres", "mysql"))
    parser.add_argument("--blocks", type=int, default=20, choices=range(1, FANOUT**4), metavar="1–255")
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")

    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["engine", "version", "model", "repeat", "operation", "samples", "p50_ms",
                     "p95_ms", "min_rows", "max_rows"])
    pooled = {model: defaultdict(list) for model in MODELS}
    with TemporaryDirectory(prefix="tree-bench-") as temp:
        for repeat in range(args.repeats):
            operations, parents = workload(6052 + repeat, args.blocks)
            for offset in range(len(MODELS)):
                model = MODELS[(repeat + offset) % len(MODELS)]
                db = Database(args.engine, Path(temp) / f"{repeat}-{offset}.sqlite")
                try:
                    version = db.version()
                    db.conn.commit()
                    print(f"{args.engine} {version} | run {repeat + 1} | {model}", file=sys.stderr, flush=True)
                    samples = run_model(db, model, operations, parents)
                finally:
                    db.conn.close()
                report(writer, args.engine, version, model, repeat + 1, samples)
                sys.stdout.flush()
                for kind, measurements in samples.items():
                    pooled[model][kind].extend(measurements)
        for model, samples in pooled.items():
            report(writer, args.engine, version, model, "all", samples)


if __name__ == "__main__":
    main()
