import argparse
from contextlib import closing
import json
import sqlite3
import sys

from .audit import audit, snapshot
from .checks import Rejected
from .demo import demo
from .filesystem import MountFault
from .routes import ACTIONS
from .store import connect, initialize, run


DESCRIPTION = "Rack breaker windows and boot power settlement"


def parse_json(text):
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError(f"duplicate JSON field {key}")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f"invalid JSON constant {value}")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=reject_constant)


def main(argv=None):
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("--db", required=True, help="SQLite database path")
    sub = parser.add_subparsers(dest="mode", required=True)
    command = sub.add_parser("command", help="run one journaled command")
    command.add_argument("action", help=", ".join(sorted(ACTIONS)))
    command.add_argument("request")
    command.add_argument("payload", help="JSON, or - for stdin")
    sub.add_parser("demo", help="run the reproducible recovery scenario")
    sub.add_parser("audit", help="replay original commands into a fresh database")
    snapshot_parser = sub.add_parser("snapshot", help="read a stable business projection")
    snapshot_parser.add_argument("table", nargs="?", default="all")
    args = parser.parse_args(argv)
    status = 0
    try:
        readonly = args.mode in ("audit", "snapshot")
        with closing(connect(args.db, readonly)) as db:
            if not readonly:
                initialize(db)
            if args.mode == "command":
                payload = parse_json(sys.stdin.read() if args.payload == "-" else args.payload)
                result = run(db, ACTIONS, args.action, args.request, payload)
                status = 2 if result["status"] == "rejected" else 0
            elif args.mode == "demo":
                result = demo(db)
            elif args.mode == "audit":
                result = audit(db, ACTIONS)
                status = 0 if result["verified"] else 1
            else:
                result = snapshot(db, args.table)
    except MountFault as error:
        # A real mount I/O failure: no receipt exists, distinguish it from refusals.
        result = error.result()
        status = 1
    except (ValueError, sqlite3.Error, OSError, Rejected) as error:
        result = {"error": str(error), "status": "error"}
        if args.mode == "audit":
            result.update(verified=False, differences=[{"kind": "audit_error"}])
        status = 1
    print(json.dumps(result, sort_keys=True, ensure_ascii=True))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
