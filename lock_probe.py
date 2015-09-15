#!/usr/bin/env python3
"""Check whether a second nested-set write commits while the first stays open."""

import argparse
import csv
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from bench import Database, FANOUT, fixture

MODEL = "nested sets"
TIMEOUTS = {
    "postgres": "SET lock_timeout = '1s'",
    "mysql": "SET SESSION innodb_lock_wait_timeout = 1",
    "sqlite": "PRAGMA busy_timeout = 1000",
}
ISOLATION = {
    "postgres": "SHOW transaction_isolation",
    "mysql": "SELECT @@transaction_isolation",
}


def cases():
    parents, levels = fixture()

    def node(*path):
        index = 0
        for child in path:
            index = index * FANOUT + child
        return levels[len(path)][index]

    insert_left = ("insert", len(parents) + 1, node(0, 0, 0, 0, 0, 0))
    insert_right = ("insert", len(parents) + 2, node(3, 3, 3, 3, 3, 3))
    move_left = ("move", node(0, 0, 0, 0), node(0, 0, 1))
    move_right = ("move", node(3, 0, 0, 0), node(3, 0, 1))
    move_across_left = ("move", node(0, 0, 0, 0), node(2, 0, 0))
    move_across_right = ("move", node(1, 0, 0, 0), node(3, 0, 0))
    return [
        ("insert_insert_overlap", insert_left, insert_right),
        ("insert_move_overlap", insert_left, move_right),
        ("insert_move_disjoint", insert_right, move_left),
        ("move_insert_overlap", move_right, insert_left),
        ("move_insert_disjoint", move_left, insert_right),
        ("move_move_overlap", move_across_left, move_across_right),
        ("move_move_disjoint", move_left, move_right),
    ]


class ProbeDatabase(Database):
    def run(self, query, params=()):
        if query.lstrip().startswith("UPDATE category"):
            self.last_update = query, params
        return super().run(query, params)


def bounds(db):
    return {node: (left, right) for node, left, right in
            db.run("SELECT id, lft, rgt FROM category").fetchall()}


def write(db, operation):
    kind, node, parent = operation
    if kind == "insert":
        return db.insert(MODEL, node, parent)
    return db.move(MODEL, node, parent)


def footprint(db, operation, original):
    """Measure actual changed rows and inspect the MySQL update plan on the base tree."""
    db.run("BEGIN")
    touched = write(db, operation)
    changed = {node for node, pair in bounds(db).items() if original.get(node) != pair}
    db.run("ROLLBACK")
    if len(changed) != touched:
        raise RuntimeError(f"Expected {touched} changed rows, saw {len(changed)}")

    plan = ""
    if db.engine == "mysql":
        query, params = db.last_update
        cursor = db.run("EXPLAIN " + query, params)
        columns = dict(zip(cursor.column_names, cursor.fetchone()))
        plan = f"{columns['type']} ({columns['key'] or 'no key'})"
    return changed, plan


def lock_error(engine, error):
    if engine == "postgres" and getattr(error, "sqlstate", None) == "55P03":
        return "55P03"
    if engine == "mysql" and getattr(error, "errno", None) == 1205:
        return "1205"
    if engine == "sqlite" and getattr(error, "sqlite_errorname", None) == "SQLITE_BUSY":
        return "SQLITE_BUSY"
    raise error


def run_pair(a, path, case, first, second):
    engine = a.engine
    a.setup(MODEL)
    a.autocommit(True)
    original = bounds(a)
    first_rows, first_plan = footprint(a, first, original)
    second_rows, second_plan = footprint(a, second, original)
    shared = len(first_rows & second_rows)
    if bool(shared) != case.endswith("_overlap"):
        raise RuntimeError(f"Unexpected row overlap for {case}: {shared}")

    b = Database(engine, path)
    try:
        b.autocommit(True)
        b.run(TIMEOUTS[engine])
        isolation = b.run(ISOLATION[engine]).fetchone()[0] if engine in ISOLATION else "WAL, deferred BEGIN"
        a.run("BEGIN")
        if write(a, first) != len(first_rows):
            raise RuntimeError(f"Unexpected first write size for {case}")

        code = ""
        start = perf_counter_ns()
        try:
            b.run("BEGIN")
            touched = write(b, second)
            b.run("COMMIT")
        except Exception as error:
            elapsed = perf_counter_ns() - start
            code = lock_error(engine, error)
            b.run("ROLLBACK")
        else:
            elapsed = perf_counter_ns() - start
        a.run("ROLLBACK")

        if code:
            b.run("BEGIN")
            touched = write(b, second)
            b.run("COMMIT")
        if touched != len(second_rows):
            raise RuntimeError(f"Unexpected second write size for {case}")

        parents, _ = fixture()
        _, node, parent = second
        parents[node] = parent
        b.verify(MODEL, parents)
        return [a.version(), isolation, len(first_rows), len(second_rows), shared,
                "blocked" if code else "committed", code, f"{elapsed / 1e6:.3f}", first_plan, second_plan]
    finally:
        b.conn.close()
        a.conn.rollback()
        a.teardown(MODEL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=TIMEOUTS)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")

    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["engine", "case", "repeat", "version", "isolation", "first_rows",
                     "second_rows", "shared_rows", "outcome", "lock_code", "attempt_ms",
                     "first_update_plan", "second_update_plan"])
    with TemporaryDirectory(prefix="tree-locks-") as temp:
        for repeat in range(1, args.repeats + 1):
            for case, first, second in cases():
                path = Path(temp) / f"{repeat}-{case}.sqlite"
                a = ProbeDatabase(args.engine, path)
                try:
                    result = run_pair(a, path, case, first, second)
                finally:
                    a.conn.close()
                writer.writerow([args.engine, case, repeat, *result])
                print(f"{args.engine} {case} {repeat}: {result[5]}", file=sys.stderr, flush=True)
                sys.stdout.flush()


if __name__ == "__main__":
    main()
