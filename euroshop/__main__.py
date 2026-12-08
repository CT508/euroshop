"""Kommandolinje:

    python -m euroshop import-master FIL.csv [--dry-run] [--db STI]
    python -m euroshop serve [--host 127.0.0.1] [--port 8000] [--db STI]
"""

import argparse
import sys

from . import db
from .master_import import import_master_csv


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="euroshop")
    sub = p.add_subparsers(dest="cmd", required=True)

    imp = sub.add_parser("import-master", help="Importér masterkatalog fra CSV")
    imp.add_argument("file")
    imp.add_argument("--dry-run", action="store_true", help="Tjek filen uden at gemme")
    imp.add_argument("--db")

    srv = sub.add_parser("serve", help="Start webserveren")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8000)
    srv.add_argument("--db")

    args = p.parse_args(argv)

    if args.cmd == "import-master":
        with open(args.file, "rb") as f:
            data = f.read()
        r = import_master_csv(db.connect(args.db), data, filename=args.file, dry_run=args.dry_run)
        if r.fatal:
            print(f"STOPPET: {r.fatal}")
            return 2
        mode = "PRØVEKØRSEL (intet gemt)" if r.dry_run else "IMPORT"
        print(f"{mode}: {r.rows_total} rækker, {r.created} nye, {r.updated} opdateret, {r.failed} afvist")
        for e in r.errors:
            print(f"  linje {e.row}: {e.message}")
        return 1 if r.errors else 0

    if args.cmd == "serve":
        from .web import serve
        serve(args.host, args.port, args.db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
