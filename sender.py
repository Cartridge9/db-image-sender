"""AQIS source PC sender. Run with --serial, --once, or --watch."""
import argparse
import hashlib
import json
import logging
import math
import os
import sqlite3
import time
import sys
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlsplit

from local_settings import APP_DIR, load_settings, require_setting


def batches(conn, serial=None, *, after="", through=None, keys=None, include_pending=False, one_page=False):
    """Read complete products per page, including products with no eligible point rows."""
    from itertools import groupby
    while True:
        if keys is not None:
            if not keys:
                return
            condition = "prdt_sn IN (" + ",".join(["%s"] * len(keys)) + ")"
            params = list(keys)
        else:
            condition = "prdt_sn=%s" if serial is not None else "prdt_sn>%s"
            params = [serial if serial is not None else after]
        if through is not None:
            condition += " AND prdt_sn<=%s"
            params.append(through)
        verdict = "(result IN ('OK','NG') OR result IS NULL)" if include_pending else "result IN ('OK','NG')"
        with conn.cursor() as cur:
            cur.execute(f"""SELECT p.*,r.point_cd,r.ins_cd,r.p_result,r.yolo_ng_reason,r.insp_dt,
                       r.result_img_path,r.result_img_name,r.yolo_ins_distance,r.spc_ins_displacement_raw,
                       r.spc_std_lsl,r.spc_std_usl,r.spc_ins_result,r.spc_ins_mode
                FROM (SELECT prdt_sn,start_dt,end_dt,result,is_img_del FROM t_prdt_result
                      WHERE {condition} AND {verdict}
                        AND COALESCE(isVisible,'Y') <> 'N' AND COALESCE(is_test_mode,'N') <> 'Y'
                      ORDER BY prdt_sn LIMIT 500) p
                LEFT JOIN t_point_result r ON r.prdt_sn=p.prdt_sn
                      AND r.point_cd IN ('PI001','PI002') AND COALESCE(r.is_test_mode,'N') <> 'Y'
                ORDER BY p.prdt_sn,r.point_cd,r.ins_cd""", tuple(params))
            rows = cur.fetchall()
        if not rows:
            return
        for after, grouped in groupby(rows, key=lambda r: r["prdt_sn"]):
            points = list(grouped)
            yield points[0], [p for p in points if p["point_cd"] is not None]
        if serial is not None or keys is not None or one_page:
            return


def required_time(value, column):
    if value is None:
        raise ValueError(f"Missing {column}")
    return value.isoformat(" ")


def finite_number(value):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def spc_payload(row):
    mode = row.get("spc_ins_mode")
    message = (row.get("spc_ins_result") or "").strip()
    return {
        "raw_displacement": finite_number(row.get("spc_ins_displacement_raw")),
        "lower_limit": finite_number(row.get("spc_std_lsl")),
        "upper_limit": finite_number(row.get("spc_std_usl")),
        "result_text": message or None,
        "mode": (str(mode).strip() or None) if mode is not None else None,
    }


def payload(product, rows):
    points = []
    for row in rows:
        point = {
            "code": row["point_cd"], "ins_cd": row["ins_cd"],
            "result": {"Y": "OK", "N": "NG"}[row["p_result"]],
            "captured": required_time(row["insp_dt"], "insp_dt"),
            "defect": row["yolo_ng_reason"] or None if row["p_result"] == "N" else None,
        }
        distance = finite_number(row.get("yolo_ins_distance"))
        if distance is not None:
            point["yolo_ins_distance"] = distance
        spc = spc_payload(row)
        if any(value is not None for value in spc.values()):
            point["spc"] = spc
        points.append(point)
    return {"serial": product["prdt_sn"], "start": required_time(product["start_dt"], "start_dt"),
            "end": required_time(product["end_dt"], "end_dt"), "result": product["result"], "points": points}


class Api:
    def __init__(self, url, key):
        import requests
        address = urlsplit(url)
        if address.scheme not in ("http", "https") or not address.hostname:
            raise ValueError("VISION_API_URL에 http:// 또는 https://로 시작하는 서버 주소를 입력하세요.")
        self.base = url.rstrip("/") + "/api/vision-ingest"
        self.session = requests.Session()
        self.session.headers["X-API-Key"] = key

    def send(self, method, path, **kwargs):
        response = self.session.request(method, self.base + path, allow_redirects=False, timeout=(10, 90), **kwargs)
        if response.status_code != 200:
            raise RuntimeError(f"API {path}: HTTP {response.status_code}: {response.text[:300]}")
        return response.json()


def open_state(path):
    state = sqlite3.connect(path)
    state.execute("""CREATE TABLE IF NOT EXISTS sent (
        destination TEXT, serial TEXT, fingerprint TEXT NOT NULL, details TEXT NOT NULL,
        uploaded TEXT NOT NULL, PRIMARY KEY(destination,serial))""")
    state.execute("""CREATE TABLE IF NOT EXISTS poll_schedule (
        destination TEXT PRIMARY KEY, newest TEXT NOT NULL, history_after TEXT NOT NULL DEFAULT '',
        history_end TEXT, completed_day TEXT)""")
    state.execute("""CREATE TABLE IF NOT EXISTS poll_pending (
        destination TEXT NOT NULL, serial TEXT NOT NULL, checked REAL NOT NULL,
        PRIMARY KEY(destination,serial))""")
    state.execute("CREATE INDEX IF NOT EXISTS poll_pending_due ON poll_pending(destination,checked)")
    return state


def transfer(product, rows, state, api, root):
    serial = product["prdt_sn"]
    data = payload(product, rows)
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    old = state.execute("SELECT fingerprint,details,uploaded FROM sent WHERE destination=? AND serial=?",
                        (api.base, serial)).fetchone()
    if old and fingerprint == old[0]:
        details = json.loads(old[1])
        uploaded = set(json.loads(old[2]))
    else:
        response = api.send("POST", "/inspections", json=data)
        if any("spc" in point for point in data["points"]) and response.get("spc_saved") is not True:
            raise RuntimeError("QMS 서버가 SPC 저장을 확인하지 않았습니다. QMS API 업데이트를 확인하세요.")
        if any("yolo_ins_distance" in point for point in data["points"]) and response.get("yolo_distance_saved") is not True:
            raise RuntimeError("QMS 서버가 무게중심 간 거리 저장을 확인하지 않았습니다. QMS API 업데이트를 확인하세요.")
        details = response["details"]
        uploaded = set(json.loads(old[2])) if old else set()
        state.execute("INSERT OR REPLACE INTO sent VALUES (?,?,?,?,?)",
                      (api.base, serial, fingerprint, json.dumps(details), json.dumps(sorted(uploaded))))
        state.commit()
        logging.info("%s 검사 결과 등록 (%d 포인트)", serial, len(details))
    if product["is_img_del"] == "Y":
        return True
    complete = True
    for row in rows:
        detail = details[row["point_cd"]]
        if detail in uploaded:
            continue
        try:
            if not row["result_img_name"] or not row["result_img_path"]:
                raise FileNotFoundError("원본 경로 미등록")
            name = row["result_img_name"]
            if Path(name).name != name:
                raise ValueError("Invalid image name")
            filename = (Path(row["result_img_path"]) / name).resolve()
            if not filename.is_relative_to(root):
                raise ValueError("Image is outside AQIS_IMAGE_ROOT")
            with filename.open("rb") as image:
                api.send("PUT", f"/details/{detail}/image", data=image,
                         headers={"Content-Type": "image/jpeg", "X-AQIS-Filename": quote(name, safe="")})
        except (OSError, ValueError, RuntimeError) as error:
            logging.warning("%s %s 사진 대기: %s", serial, row["point_cd"], error)
            complete = False
            continue
        uploaded.add(detail)
        state.execute("UPDATE sent SET uploaded=? WHERE destination=? AND serial=?",
                      (json.dumps(sorted(uploaded)), api.base, serial))
        state.commit()
        logging.info("%s %s 사진 등록", serial, row["point_cd"])
    return complete


def watch_cycle(conn, state, api, root, today=None):
    today = today or date.today().isoformat()
    dest = api.base
    schedule = state.execute("SELECT newest,history_after,history_end,completed_day FROM poll_schedule WHERE destination=?",
                             (dest,)).fetchone()
    if schedule is None:
        with conn.cursor() as cur:
            cur.execute("SELECT MAX(prdt_sn) AS newest FROM t_prdt_result", ())
            newest = cur.fetchall()[0]["newest"] or ""
        with state:
            state.execute("INSERT INTO poll_schedule(destination,newest,history_end) VALUES (?,?,?)",
                          (dest, newest, newest))
        history_after, history_end, completed_day = "", newest, None
    else:
        newest, history_after, history_end, completed_day = schedule
    cycle_start = time.time()

    def handle(product, rows):
        serial = product["prdt_sn"]
        done = False
        if product["result"] is not None:
            try:
                done = transfer(product, rows, state, api, root)
            except Exception:
                logging.exception("%s 전송 보류", serial)
        with state:
            if done:
                state.execute("DELETE FROM poll_pending WHERE destination=? AND serial=?", (dest, serial))
            else:
                state.execute("INSERT OR REPLACE INTO poll_pending VALUES (?,?,?)", (dest, serial, time.time()))

    # Save progress only after sending or recording a durable retry.
    for product, rows in batches(conn, after=newest, include_pending=True):
        handle(product, rows)
        newest = product["prdt_sn"]
        with state:
            state.execute("UPDATE poll_schedule SET newest=? WHERE destination=?", (newest, dest))

    retry_deadline = time.monotonic() + 10
    while time.monotonic() < retry_deadline:
        keys = [r[0] for r in state.execute("""SELECT serial FROM poll_pending
            WHERE destination=? AND checked<? ORDER BY checked,serial LIMIT 500""", (dest, cycle_start))]
        if not keys:
            break
        unseen = set(keys)
        for product, rows in batches(conn, keys=keys, include_pending=True):
            unseen.remove(product["prdt_sn"])
            handle(product, rows)
            if time.monotonic() >= retry_deadline:
                break
        else:
            # Deleted or excluded at the source since the last poll.
            with state:
                state.executemany("DELETE FROM poll_pending WHERE destination=? AND serial=?",
                                  [(dest, serial) for serial in unseen])

    if history_end is None:
        if completed_day == today:
            return
        history_after, history_end = "", newest
        with state:
            state.execute("UPDATE poll_schedule SET history_after='',history_end=? WHERE destination=?",
                          (history_end, dest))
    # Yield regularly during the initial backfill and daily reconciliation.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        previous = history_after
        for product, rows in batches(conn, after=history_after, through=history_end, include_pending=True, one_page=True):
            handle(product, rows)
            history_after = product["prdt_sn"]
            if time.monotonic() >= deadline:
                break
        with state:
            if previous == history_after:
                state.execute("UPDATE poll_schedule SET history_end=NULL,completed_day=? WHERE destination=?",
                              (today, dest))
                return
            state.execute("UPDATE poll_schedule SET history_after=? WHERE destination=?", (history_after, dest))


def run(args):
    import pymysql
    load_settings()
    host, user, password = (require_setting(k) for k in ("AQIS_HOST", "AQIS_USER", "AQIS_PASSWORD"))
    api = Api(require_setting("VISION_API_URL"), require_setting("VISION_INGEST_KEY"))
    root = Path(os.getenv("AQIS_IMAGE_ROOT", r"D:\AQIS_VMS\DATA")).resolve()
    state = open_state(args.state)
    try:
        while True:
            errors = 0
            started = time.monotonic()
            try:
                with pymysql.connect(host=host, port=int(os.getenv("AQIS_PORT","3306")),
                         user=user, password=password, database="aqis_vms",
                         charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor, autocommit=True,
                         connect_timeout=10, read_timeout=60) as conn:
                    found = False
                    if args.watch:
                        watch_cycle(conn, state, api, root)
                    else:
                        for product, rows in batches(conn, args.serial):
                            found = True
                            try:
                                if not transfer(product, rows, state, api, root):
                                    errors += 1
                            except Exception:
                                logging.exception("%s 전송 보류", product["prdt_sn"])
                                errors += 1
                    if args.serial and not found:
                        logging.info("%s 미등록·미확정 또는 제외 대상", args.serial)
            except Exception:
                logging.exception("원본 조회 실패")
                errors += 1
            if not args.watch:
                return int(errors > 0)
            time.sleep(max(0, 30 - (time.monotonic() - started)))
    finally:
        api.session.close()
        state.close()


MENU = """AQIS 비전검사 전송기
  1  한 건 전송 · 검사번호 입력
  2  자동 전송 · 기존 데이터도 포함, Ctrl+C로 중지
  3  전체 전송 · 한 번 처리 후 종료
  help  사용 방법       0  종료"""


def menu():
    print(MENU)
    while True:
        choice = input("\n번호 또는 help 입력 > ").strip().lower()
        if choice in ("0", "exit", "quit"):
            return 0
        if choice in ("help", "?", "도움말"):
            print("받은 .env를 실행 파일 옆에 두고, 처음에는 1번으로 사진 한 건을 확인하세요.")
            print(MENU)
            continue
        if choice not in ("1", "2", "3"):
            print("1, 2, 3, help 또는 0을 입력하세요.")
            continue
        serial = input("검사번호 > ").strip() if choice == "1" else None
        if choice == "1" and not serial:
            continue
        if choice != "1" and input("기존 검사도 전송합니다. 시작하려면 Y 입력 > ").strip().upper() != "Y":
            continue
        try:
            status = run(argparse.Namespace(serial=serial, watch=choice=="2", once=choice=="3",
                                            state=APP_DIR / "transfer.sqlite3"))
            print("처리 종료. 위의 조회·등록 메시지를 확인하세요." if not status else "미완료 건이 있습니다. 위 메시지를 확인하세요.")
        except (SystemExit, ValueError, OSError, sqlite3.Error) as exc:
            print(f"설정 및 실행 위치를 확인하세요. {exc}")
        except KeyboardInterrupt:
            print("전송을 중지했습니다.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not sys.argv[1:]:
        try:
            raise SystemExit(menu())
        except (EOFError, KeyboardInterrupt):
            raise SystemExit(0)
    parser = argparse.ArgumentParser(description=MENU, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--serial")
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--watch", action="store_true")
    parser.add_argument("--state", type=Path, default=APP_DIR / "transfer.sqlite3")
    if sys.argv[1:] == ["help"]:
        parser.print_help()
        raise SystemExit(0)
    raise SystemExit(run(parser.parse_args()))

