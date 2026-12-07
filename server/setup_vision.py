"""Run from the web project with python -m backend.setup_vision equipment.json."""
import argparse
import json
from datetime import date
from pathlib import Path

from backend import db
from backend.routers.vision_ingest import POINTS, transaction


def ensure(conn, table, id_column, keys, fields):
    values = {**keys, **fields}
    where = " AND ".join(f"{key}=?" for key in keys)
    row = conn.execute(f"SELECT {id_column} FROM {table} WHERE {where}", tuple(keys.values())).fetchone()
    if row:
        return row[0]
    columns = ",".join(values)
    marks = ",".join("?" for _ in values)
    return conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())).lastrowid


def setup(equipment):
    with transaction() as conn:
        if db.BACKEND == "mssql":
            conn.execute("""IF OBJECT_ID('dbo.aqis_point_import','U') IS NULL
                CREATE TABLE dbo.aqis_point_import (
                    prdt_sn varchar(30) NOT NULL, point_cd varchar(10) NOT NULL,
                    ins_cd varchar(10) NOT NULL, detail_id int NOT NULL UNIQUE
                    REFERENCES dbo.t_vision_inspection_detail(detail_id) ON DELETE CASCADE,
                    captured_time datetime2(3) NOT NULL, PRIMARY KEY(prdt_sn,point_cd))""")
            conn.execute("""IF COL_LENGTH('dbo.t_vision_inspection_detail','defect_type') < 510
                ALTER TABLE dbo.t_vision_inspection_detail ALTER COLUMN defect_type nvarchar(255) NULL""")
        else:
            conn.execute("""CREATE TABLE IF NOT EXISTS aqis_point_import (
                prdt_sn TEXT NOT NULL, point_cd TEXT NOT NULL, ins_cd TEXT NOT NULL,
                detail_id INTEGER UNIQUE NOT NULL REFERENCES t_vision_inspection_detail(detail_id) ON DELETE CASCADE,
                captured_time TEXT NOT NULL, PRIMARY KEY(prdt_sn,point_cd))""")
        line = ensure(conn, "m_line","line_id",{"line_code":"LX3"},{"line_name":"LX3"})
        product = ensure(conn,"m_product","product_id",{"product_code":"QTR-LWR-HW"},{"product_name":"QTR LWR H/W"})
        ensure(conn,"m_recipe","recipe_id",{"recipe_no":"LX3-QTR-LWR-HW-DEFAULT","version":1},
               {"product_id":product,"effective_from":date.fromisoformat(equipment["recipe_effective_from"]).isoformat()})
        stations = {}
        for number, kind in enumerate(("WELD", "VISION"), 1):
            stations[kind] = ensure(conn,"m_station","station_id",{"station_code":f"LX3-{kind}"},
                {"line_id":line,"station_name":f"LX3 {kind}","station_type":kind,"sequence_no":number})
        for sequence, (point, (camera, welder)) in enumerate(POINTS.items(), 1):
            machines = {}
            for code, station, kind in [(camera,"VISION","VISION"),(welder,"WELD","WELDER")]:
                info = equipment["machines"][code]
                machines[code] = ensure(conn,"m_machine","machine_id",{"machine_code":code},
                    {"machine_name":info.get("machine_name", code),"station_id":stations[station],"machine_type":kind,
                     "model_name":info["model_name"],"manufacturer":info["manufacturer"],
                     "install_date":date.fromisoformat(info["install_date"]).isoformat()})
            spec = equipment["machines"][welder]
            weld_machine = ensure(conn, "m_weld_machine", "weld_machine_id", {"machine_id":machines[welder]},
                {key:spec[key] for key in ("electrode_type","tip_type","tip_change_cycle","tip_dress_cycle")})
            ensure(conn,"m_weld_point","weld_point_id",
                {"weld_point_code":point,"weld_machine_id":weld_machine,"sequence_no":sequence},
                {"vision_machine_id":machines[camera],"weld_type":equipment["weld_type"][point]})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("equipment", type=Path)
    args = parser.parse_args()
    setup(json.loads(args.equipment.read_text(encoding="utf-8-sig")))

