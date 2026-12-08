"""Check legacy files from both imports of the AQIS pilot inspection."""
import argparse
from pathlib import Path

from backend import db
from backend.routers.vision_ingest import IMAGE_DIR, transaction


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="delete unreferenced pilot files")
    args = parser.parse_args()
    with transaction() as conn:
        if db.BACKEND != "mssql" or conn.execute("SELECT DB_NAME()").fetchone()[0] != "HW_Q_DB":
            raise RuntimeError("Expected the web server's HW_Q_DB connection")
        candidates = {IMAGE_DIR / "aqis" / "1" / f"{detail}.jpg" for detail in (1002, 1003, 1004, 1005)}
        referenced = set()
        for row in conn.execute("SELECT image_path FROM t_vision_image").fetchall():
            value = row[0]
            if value and not value.startswith("sim://"):
                path = Path(IMAGE_DIR, value).resolve()
                if path in candidates:
                    referenced.add(path)
        for path in sorted(candidates):
            if path.resolve() != path:
                raise RuntimeError(f"Unexpected redirected path: {path}")
            if path in referenced:
                status = "referenced - kept"
            elif not path.is_file():
                status = "absent"
            elif args.apply:
                path.unlink()
                status = "deleted"
            else:
                status = "unreferenced - eligible"
            print(status, path)


if __name__ == "__main__":
    main()
