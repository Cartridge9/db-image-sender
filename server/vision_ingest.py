"""AQIS single-product import into the existing vision dashboard."""
import hmac
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from PIL import Image
from pydantic import BaseModel, Field, FiniteFloat
from starlette.concurrency import run_in_threadpool

from backend import db
from backend.routers.vision import IMAGE_DIR


def authenticate(x_api_key: str = Header(default="")):
    expected = os.getenv("VISION_INGEST_KEY", "")
    if not expected:
        raise HTTPException(503, "Vision ingest key is not configured")
    if not hmac.compare_digest(expected.encode(), x_api_key.encode()):
        raise HTTPException(401, "Invalid ingest key")


router = APIRouter(prefix="/api/vision-ingest", dependencies=[Depends(authenticate)])
POINTS = {"PI001": ("CAM-PI001", "WELD-001"), "PI002": ("CAM-PI002", "WELD-002")}


class SpcReading(BaseModel):
    raw_displacement: FiniteFloat | None = None
    lower_limit: FiniteFloat | None = None
    upper_limit: FiniteFloat | None = None
    result_text: str | None = Field(default=None, max_length=1000)
    mode: str | None = Field(default=None, max_length=20)

    def storage_values(self):
        message = (self.result_text or "").strip() or None
        raw = self.raw_displacement
        error_code = -99 if raw == -99 else None
        failed = (message or "").casefold().startswith((
            "not detected", "bolt not detected", "thread not detected",
            "no image available", "laser not connected", "thread inspection error",
        ))
        if error_code is not None or failed:
            status, raw = "error", None
        elif raw is None or self.mode in ("0", "3"):
            status, raw = "unavailable", None
        else:
            status = "measured"
        return raw, self.lower_limit, self.upper_limit, message, self.mode, status, error_code


class Point(BaseModel):
    code: Literal["PI001", "PI002"]
    ins_cd: str = Field(min_length=1, max_length=10)
    result: Literal["OK", "NG"]
    defect: str | None = Field(default=None, max_length=255)
    captured: datetime
    spc: SpcReading | None = None
    yolo_ins_distance: FiniteFloat | None = None


class Inspection(BaseModel):
    serial: str = Field(min_length=1, max_length=30)
    start: datetime
    end: datetime
    result: Literal["OK", "NG"]
    points: list[Point] = Field(max_length=2)


@contextmanager
def transaction():
    conn = db.connect()
    try:
        if db.BACKEND == "mssql":
            conn.execute("""IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
                DECLARE @r int;
                EXEC @r = sys.sp_getapplock @Resource='aqis-vision-import',
                    @LockMode='Exclusive', @LockOwner='Transaction', @LockTimeout=10000;
                IF @r < 0 THROW 50001, 'Vision ingest lock timeout', 1;""")
        else:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def stamp(value):
    if value.tzinfo is not None:
        raise HTTPException(422, "Expected local plant time without offset")
    return value.isoformat(" ", timespec="milliseconds")


@router.post("/inspections")
def inspection(item: Inspection):
    if len({p.code for p in item.points}) != len(item.points):
        raise HTTPException(409, "Multiple inspections for the same point")
    start, end = stamp(item.start), stamp(item.end)
    if end < start:
        raise HTTPException(422, "Inspection ends before it starts")
    with transaction() as conn:
        masters = conn.execute("""SELECT l.line_id, p.product_id, r.recipe_id
            FROM m_line l CROSS JOIN m_product p JOIN m_recipe r ON r.product_id=p.product_id
            WHERE l.line_code IN ('LX3', 'LX3 QTR LWR') AND p.product_code='QTR-LWR-HW'
              AND r.recipe_no='LX3-QTR-LWR-HW-DEFAULT' AND r.version=1""").fetchall()
        if len(masters) != 1:
            raise HTTPException(409, "Missing or ambiguous LX3 master data")
        master = masters[0]
        lot = conn.execute("SELECT lot_id,line_id,product_id,recipe_id FROM t_lot WHERE lot_no=?", (item.serial,)).fetchone()
        if lot:
            if tuple(lot)[1:] != tuple(master):
                raise HTTPException(409, "Existing LOT master data conflict")
            lot_id = lot[0]
            conn.execute("UPDATE t_lot SET final_result=?,lot_start_time=?,lot_end_time=? WHERE lot_id=?",
                         (item.result, start, end, lot_id))
        else:
            lot_id = conn.execute("""INSERT INTO t_lot
                (lot_no,line_id,product_id,recipe_id,lot_start_time,lot_end_time,final_result)
                VALUES (?,?,?,?,?,?,?)""", (item.serial, *master, start, end, item.result)).lastrowid
        details = {}
        for p in item.points:
            camera, _ = POINTS[p.code]
            rows = conn.execute("""SELECT c.machine_id,w.weld_point_id FROM m_weld_point w
                JOIN m_machine c ON c.machine_id=w.vision_machine_id
                JOIN m_weld_machine wm ON wm.weld_machine_id=w.weld_machine_id
                JOIN m_machine m ON m.machine_id=wm.machine_id
                WHERE c.machine_code=? AND w.weld_point_code=? AND m.machine_type='WELDER'""",
                (camera, p.code)).fetchall()
            if len(rows) != 1:
                raise HTTPException(409, f"Invalid master data for {p.code}")
            machine, weld_point = rows[0]
            linked = conn.execute("""SELECT ins_cd,detail_id FROM aqis_point_import
                WHERE prdt_sn=? AND point_cd=?""", (item.serial, p.code)).fetchone()
            defect = p.defect if p.result == "NG" else None
            captured = stamp(p.captured)
            if linked:
                if linked[0] != p.ins_cd:
                    raise HTTPException(409, f"Inspection code changed for {p.code}")
                detail = linked[1]
                conn.execute("UPDATE t_vision_inspection_detail SET result=?,defect_type=? WHERE detail_id=?",
                             (p.result, defect, detail))
                conn.execute("""UPDATE t_vision_inspection SET inspection_start_time=?,inspection_end_time=?,overall_result=?
                    WHERE vision_inspection_id=(SELECT vision_inspection_id FROM t_vision_inspection_detail WHERE detail_id=?)""",
                    (start, end, p.result, detail))
                conn.execute("UPDATE aqis_point_import SET captured_time=? WHERE detail_id=?", (captured, detail))
            else:
                header = conn.execute("""INSERT INTO t_vision_inspection
                    (lot_id,machine_id,inspection_start_time,inspection_end_time,overall_result)
                    VALUES (?,?,?,?,?)""", (lot_id, machine, start, end, p.result)).lastrowid
                detail = conn.execute("""INSERT INTO t_vision_inspection_detail
                    (vision_inspection_id,weld_point_id,result,defect_type) VALUES (?,?,?,?)""",
                    (header, weld_point, p.result, defect)).lastrowid
                conn.execute("""INSERT INTO aqis_point_import (prdt_sn,point_cd,ins_cd,detail_id,captured_time)
                    VALUES (?,?,?,?,?)""", (item.serial, p.code, p.ins_cd, detail, captured))
            if p.spc is not None:
                conn.execute("""UPDATE t_vision_inspection_detail SET
                    spc_raw_displacement=?, spc_lower_limit=?, spc_upper_limit=?, spc_result_text=?,
                    spc_mode=?, spc_measurement_status=?, spc_error_code=?
                    WHERE detail_id=?""", (*p.spc.storage_values(), detail))
            if p.yolo_ins_distance is not None:
                conn.execute("UPDATE t_vision_inspection_detail SET yolo_ins_distance=? WHERE detail_id=?",
                             (p.yolo_ins_distance, detail))
            details[p.code] = detail
        return {"lot_id": lot_id, "details": details,
                "spc_saved": any(point.spc is not None for point in item.points),
                "yolo_distance_saved": any(point.yolo_ins_distance is not None for point in item.points)}


def path_component(value):
    if (not value or value in (".", "..") or value.endswith((" ", "."))
            or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in value)
            or PureWindowsPath(value).is_reserved()):
        raise HTTPException(422, "Invalid image path component")
    return value


def store_image(detail: int, temp: Path, filename=None):
    try:
        with Image.open(temp) as pic:
            if pic.format != "JPEG":
                raise ValueError("Expected JPEG")
            pic.load()
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise HTTPException(422, "Invalid JPEG") from error
    with transaction() as conn:
        row = conn.execute("""SELECT d.vision_inspection_id,a.captured_time,a.prdt_sn,h.inspection_start_time
            FROM aqis_point_import a JOIN t_vision_inspection_detail d ON d.detail_id=a.detail_id
            JOIN t_vision_inspection h ON h.vision_inspection_id=d.vision_inspection_id
            WHERE a.detail_id=?""", (detail,)).fetchone()
        if not row:
            raise HTTPException(404, "Unknown AQIS detail")
        existing = conn.execute("""SELECT image_id,image_path FROM t_vision_image
            WHERE detail_id=? AND image_type='OVERLAY'""", (detail,)).fetchall()
        if len(existing) > 1:
            raise HTTPException(409, "Multiple overlay images for detail")
        if existing:
            relative = existing[0][1]
        elif filename is None:
            relative = f"aqis/{detail // 1000}/{detail}.jpg"
        else:
            try:
                name = path_component(unquote(filename, errors="strict"))
            except UnicodeDecodeError as exc:
                raise HTTPException(422, "Invalid filename encoding") from exc
            serial = path_component(row[2])
            day = datetime.fromisoformat(str(row[3])).date().isoformat()
            relative = f"aqis/{day}/{serial}/Result/{name}"
            if conn.execute("SELECT image_id FROM t_vision_image WHERE LOWER(image_path)=LOWER(?)",
                            (relative,)).fetchone():
                raise HTTPException(409, "Image path belongs to another record")
        target = IMAGE_DIR / relative
        if not target.resolve().is_relative_to(IMAGE_DIR.resolve()):
            raise HTTPException(409, "Image path outside storage")
        if existing and target.is_file():
            return {"image_id": existing[0][0]}
        target.parent.mkdir(exist_ok=True, parents=True)
        image_id = existing[0][0] if existing else conn.execute("""INSERT INTO t_vision_image
            (vision_inspection_id,detail_id,image_type,image_path,captured_time) VALUES (?,?,'OVERLAY',?,?)""",
            (row[0], detail, relative, row[1])).lastrowid
        temp.replace(target)
        return {"image_id": image_id}


@router.put("/details/{detail}/image")
async def upload(detail: int, request: Request, x_aqis_filename: str | None = Header(default=None, max_length=600)):
    IMAGE_DIR.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=IMAGE_DIR, delete=False) as stream:
        temp = Path(stream.name)
    try:
        with temp.open("wb") as stream:
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > 32 * 1024 * 1024:
                    raise HTTPException(413, "JPEG exceeds 32 MiB")
                stream.write(chunk)
        return await run_in_threadpool(store_image, detail, temp, x_aqis_filename)
    finally:
        temp.unlink(missing_ok=True)

