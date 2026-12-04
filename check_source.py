"""Read-only check of a single AQIS inspection using local settings."""
import argparse
import os

import pymysql

from sender import batches
from local_settings import load_settings, require_setting


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", nargs="?")
    parser.add_argument("user", nargs="?")
    parser.add_argument("serial", nargs="?", default="20260824071224-1")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    load_settings()
    host = args.host or require_setting("AQIS_HOST")
    user = args.user or require_setting("AQIS_USER")
    port = args.port or int(os.getenv("AQIS_PORT", "3306"))
    password = require_setting("AQIS_PASSWORD")
    print(f"{user}@{host}:{port} / aqis_vms / {args.serial}")
    try:
        with pymysql.connect(host=host, port=port, user=user, password=password,
                             database="aqis_vms", charset="utf8mb4", connect_timeout=8,
                             read_timeout=15, cursorclass=pymysql.cursors.DictCursor) as conn:
            sample = next(batches(conn, args.serial), None)
        if sample:
            _, points = sample
            print(f"조회 성공: 대상 포인트 {len(points)}개")
            for point in points:
                print(point["point_cd"], point["p_result"])
        else:
            print("조회 성공: 이 검사번호는 전송 대상 조회 결과에 없습니다.")
    except pymysql.MySQLError as exc:
        raise SystemExit(f"조회 실패: {exc}") from None


if __name__ == "__main__":
    main()
