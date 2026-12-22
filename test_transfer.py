"""Integration regression with local HTTPS, the real sender client and isolated data."""
import http.client
import gc
from contextlib import closing
import io
import ipaddress
import json
import os
import re
import socket
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

WEB = Path(os.environ["AQIS_WEB_PROJECT"])
sys.path.insert(0, str(WEB))
os.environ["DB_BACKEND"] = "sqlite"
os.environ["VISION_INGEST_KEY"] = "test-key"
import uvicorn
from PIL import Image
from backend import db, db_sqlite
from backend.main import app
from backend.routers import vision, vision_ingest
from backend.security import require_user
from backend.setup_vision import setup
import sender


def local_certificate(root):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "AQIS loopback test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    pem, private = root / "local.pem", root / "local.key"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    return pem, private


class LocalApi:
    def __init__(self, port, pem):
        self.port = port
        self.context = ssl.create_default_context(cafile=str(pem))

    def request(self, method, route, body=None, key="test-key", mime="application/json"):
        client = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=10, context=self.context)
        try:
            client.request(method, route, body, {"Content-Type": mime, "X-API-Key": key})
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

def create_test_db(path):
    # Mirror the checked-in MSSQL column names and required columns.
    ddl = (WEB / "mssql_query.sql").read_text(encoding="utf-8-sig")
    with closing(sqlite3.connect(path)) as con, con:
        for table, body in re.findall(r"CREATE TABLE \[dbo\]\.\[(\w+)\] \((.*?)\n    \);", ddl, re.S):
            columns = []
            for name, decl in re.findall(r"^        \[(\w+)\] ([^\n]+)", body, re.M):
                if "IDENTITY" in decl:
                    columns.append(f"{name} INTEGER PRIMARY KEY")
                    continue
                types = {"INT": "INTEGER", "FLOAT": "REAL"}
                text = f"{name} {types.get(decl.split()[0], 'TEXT')}"
                if "NOT NULL" in decl:
                    text += " NOT NULL"
                if " DEFAULT " in decl:
                    default = re.search(r"DEFAULT \('([^']*)'\)", decl)
                    text += " DEFAULT " + ("'" + default[1] + "'" if default else "CURRENT_TIMESTAMP")
                columns.append(text)
            con.execute(f"CREATE TABLE {table} ({','.join(columns)})")
        con.execute("ALTER TABLE t_alarm_event ADD cleared_time TEXT")
        con.execute("CREATE UNIQUE INDEX detail_point ON t_vision_inspection_detail(vision_inspection_id,weld_point_id)")
        con.execute("CREATE UNIQUE INDEX lot_no_idx ON t_lot(lot_no)")


class Flow(unittest.TestCase):
    def test_yolo_distance_preserves_signed_and_zero_values(self):
        from sender import finite_number
        self.assertEqual(finite_number("-0.31"), -0.31)
        self.assertEqual(finite_number("0"), 0)
        self.assertIsNone(finite_number(None))
        self.assertIsNone(finite_number("nan"))

    def test_source_filters_and_late_finalization(self):
        with closing(sqlite3.connect(":memory:")) as source:
            source.row_factory = sqlite3.Row
            source.executescript("""
                CREATE TABLE t_prdt_result(prdt_sn,start_dt,end_dt,result,is_img_del,isVisible,is_test_mode);
                CREATE TABLE t_point_result(prdt_sn,point_cd,ins_cd,p_result,yolo_ng_reason,insp_dt,
                    result_img_path,result_img_name,is_test_mode,spc_ins_displacement_raw,
                    spc_std_lsl,spc_std_usl,spc_ins_result,spc_ins_mode,yolo_ins_distance);
                INSERT INTO t_prdt_result VALUES
                    ('A',1,2,NULL,'N','Y','N'), ('B',1,2,'OK','N','N','N'),
                    ('C',1,2,'OK','N','Y','Y'), ('D',1,2,'NG','Y','Y','N');
                INSERT INTO t_point_result VALUES
                    ('D','PI001','INS001','N',NULL,2,NULL,NULL,'N',-99,-2,2,'LASER NOT CONNECTED',4,-0.31),
                    ('D','PI002','INS001','Y',NULL,2,NULL,NULL,'Y',0,-2,2,'OK',5,0);""")

            class Cursor:
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    self.cur.close()
                def execute(self, sql, params):
                    self.cur = source.execute(sql.replace("%s", "?"), params)
                def fetchall(self):
                    return self.cur.fetchall()

            class Source:
                cursor = Cursor

            eligible = list(sender.batches(Source()))
            self.assertEqual([(p["prdt_sn"], len(r)) for p,r in eligible], [("D",1)])
            self.assertEqual(eligible[0][1][0]["point_cd"], "PI001")
            self.assertEqual(list(sender.batches(Source(), "A")), [])
            source.execute("UPDATE t_prdt_result SET result='OK' WHERE prdt_sn='A'")
            self.assertEqual(next(sender.batches(Source(), "A"))[0]["prdt_sn"], "A")

            # D waits for its image. E is discovered pending and finalizes the next tick.
            with tempfile.TemporaryDirectory() as folder:
                ledger = Path(folder) / "watch.sqlite3"
                api = SimpleNamespace(base="test")
                calls = []
                waiting_for_photo = {"D"}
                def receive(product, rows, state, api, root):
                    calls.append(product["prdt_sn"])
                    if product["prdt_sn"] in waiting_for_photo:
                        waiting_for_photo.remove(product["prdt_sn"])
                        return False
                    return True

                def tick(day):
                    calls.clear()
                    with closing(sender.open_state(ledger)) as state:
                        sender.watch_cycle(Source(), state, api, Path(folder), day)
                    return list(calls)

                with patch.object(sender, "transfer", side_effect=receive):
                    self.assertEqual(tick("2026-12-04"), ["A", "D"])
                    source.execute("INSERT INTO t_prdt_result VALUES ('E',1,2,NULL,'N','Y','N')")
                    source.execute("INSERT INTO t_prdt_result VALUES ('F',1,2,'OK','N','Y','N')")
                    self.assertEqual(tick("2026-12-04"), ["F","D"])
                    source.execute("UPDATE t_prdt_result SET result='NG' WHERE prdt_sn='E'")
                    source.execute("INSERT INTO t_prdt_result VALUES ('AA',1,2,'OK','N','Y','N')")
                    self.assertIn("E", tick("2026-12-04"))
                    self.assertNotIn("AA", calls)
                    self.assertEqual(tick("2026-12-04"), [])
                    self.assertEqual(set(tick("2026-12-05")), {"A","AA","D","E","F"})
                    self.assertEqual(tick("2026-12-05"), [])

    def test_late_image_replay_and_dashboard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dbfile = root / "factory.db"
            create_test_db(dbfile)
            images = root / "serve"
            with patch.object(db, "DB_PATH", dbfile), patch.object(db_sqlite, "DB_PATH", dbfile), \
                 patch.object(vision, "IMAGE_DIR", images), patch.object(vision_ingest, "IMAGE_DIR", images):
                equip = {"recipe_effective_from":"2026-01-01","weld_type":{"PI001":"TEST","PI002":"TEST"},
                         "machines":{code:{"manufacturer":"TEST","model_name":"TEST","install_date":"2026-01-01"}
                                     for code in ("CAM-PI001","CAM-PI002","WELD-001","WELD-002")}}
                for code in ("WELD-001", "WELD-002"):
                    equip["machines"][code].update(machine_name=f"LX3-QTR-LWR-{code}",electrode_type="TEST",tip_type="TEST",
                                                   tip_change_cycle=100,tip_dress_cycle=10)
                setup(equip)
                setup(equip)
                self.assertEqual(db.query("SELECT COUNT(*) n FROM m_weld_machine")[0]["n"], 2)
                self.assertEqual(db.query("SELECT machine_name FROM m_machine WHERE machine_code='WELD-001'")[0]["machine_name"],
                                 "LX3-QTR-LWR-WELD-001")
                pairs = db.query("""SELECT w.weld_point_code, m.machine_code AS welder, c.machine_code AS camera
                    FROM m_weld_point w JOIN m_weld_machine s ON s.weld_machine_id=w.weld_machine_id
                    JOIN m_machine m ON m.machine_id=s.machine_id JOIN m_machine c ON c.machine_id=w.vision_machine_id
                    ORDER BY w.weld_point_code""")
                self.assertEqual([(p["weld_point_code"],p["welder"],p["camera"]) for p in pairs],
                                 [("PI001","WELD-001","CAM-PI001"),("PI002","WELD-002","CAM-PI002")])
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    pem, private = local_certificate(root)
                    api = LocalApi(sock.getsockname()[1], pem)
                    server = uvicorn.Server(uvicorn.Config(app, log_level="error", ssl_certfile=str(pem),
                                                           ssl_keyfile=str(private)))
                    thread = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
                    app.dependency_overrides[require_user] = lambda: {"role":"ADMIN"}
                    thread.start()
                    try:
                        for _ in range(100):
                            if server.started:
                                break
                            time.sleep(.05)
                        with patch.dict(os.environ, {"REQUESTS_CA_BUNDLE":str(pem), "NO_PROXY":"127.0.0.1"}):
                            self.exercise(root, api)
                    finally:
                        server.should_exit = True
                        thread.join(10)
                        app.dependency_overrides.pop(require_user, None)
                        gc.collect()

    def exercise(self, root, api):
        serial = "20260824071224-1"
        moment = datetime.fromisoformat("2026-08-24 07:12:38")
        product = dict(prdt_sn=serial, start_dt=moment, end_dt=moment, result="NG", is_img_del="N")
        rows = [dict(point_cd=code,ins_cd="INS001",p_result=result,insp_dt=moment,
                     result_img_name=f"{code}.jpg",result_img_path=str(root),yolo_ng_reason="surface")
                for code,result in [("PI001","Y"),("PI002","N")]]
        rows[0].update(spc_ins_displacement_raw=0, spc_std_lsl=-2, spc_std_usl=2,
                       spc_ins_result="OK", spc_ins_mode=5, yolo_ins_distance=0)
        rows[1].update(spc_ins_displacement_raw=-99, spc_std_lsl=-2, spc_std_usl=2,
                       spc_ins_result="LASER NOT CONNECTED", spc_ins_mode=4, yolo_ins_distance=-0.31)
        for point in sender.payload(product, rows)["points"]:
            self.assertEqual(point["spc"], {"lower_limit": -2, "upper_limit": 2})
        self.assertEqual(api.request("POST","/api/vision-ingest/inspections","{}",key="wrong")[0], 401)
        photos = {}
        for number,color in [(1,"green"),(2,"red")]:
            buffer = io.BytesIO()
            Image.new("RGB",(12,12),color=color).save(buffer,format="JPEG")
            photos[number] = buffer.getvalue()
        (root / "PI001.jpg").write_bytes(photos[1])
        state = sender.open_state(":memory:")
        self.addCleanup(state.close)
        client = sender.Api(f"https://127.0.0.1:{api.port}", "test-key")
        self.addCleanup(client.session.close)
        self.assertFalse(sender.transfer(product,rows,state,client,root))
        self.assertEqual(db.query("SELECT COUNT(*) n FROM t_vision_image")[0]["n"],1)
        (root / "PI002.jpg").write_bytes(photos[2])
        self.assertTrue(sender.transfer(product,rows,state,client,root))
        state.execute("DELETE FROM sent")
        state.commit()
        self.assertTrue(sender.transfer(product,rows,state,client,root))
        for table,count in [("t_lot",1),("t_vision_inspection",2),("t_vision_inspection_detail",2),("t_vision_image",2)]:
            self.assertEqual(db.query(f"SELECT COUNT(*) n FROM {table}")[0]["n"],count)
        status, response = api.request("GET","/api/vision?date=2026-08-24")
        self.assertEqual(status,200,response)
        cards = json.loads(response)["cards"]
        self.assertEqual([(c["partNo"],c["result"]) for c in cards],[(1,"OK"),(2,"NG")])
        for c in cards:
            self.assertEqual(api.request("GET",f"/api/vision/images/{c['imageId']}"),(200,photos[c["partNo"]]))
        for card, expected in zip(cards, (
            {"raw_displacement": None, "lower_limit": -2, "upper_limit": 2, "result_text": None,
             "mode": None, "status": "unavailable", "error_code": None},
            {"raw_displacement": None, "lower_limit": -2, "upper_limit": 2, "result_text": None,
             "mode": None, "status": "unavailable", "error_code": None},
        )):
            status, response = api.request("GET", f"/api/vision/details/{card['detailId']}")
            self.assertEqual(status, 200, response)
            self.assertEqual(json.loads(response)["spc"], expected)
            self.assertEqual(json.loads(response)["yolo_ins_distance"], [0, -0.31][card["partNo"]-1])
        db.execute("UPDATE t_vision_inspection_detail SET spc_error_code=-99 WHERE detail_id=?",
                   (cards[1]["detailId"],))
        self.assertTrue(sender.transfer(product, rows, state, client, root))
        old_payload = sender.payload(product, rows)
        for point in old_payload["points"]:
            del point["spc"]
            del point["yolo_ins_distance"]
        self.assertEqual(api.request("POST", "/api/vision-ingest/inspections", json.dumps(old_payload))[0], 200)
        self.assertEqual(db.query("SELECT spc_error_code FROM t_vision_inspection_detail WHERE detail_id=?",
                                  (cards[1]["detailId"],))[0]["spc_error_code"], -99)
        self.assertEqual(db.query("SELECT yolo_ins_distance FROM t_vision_inspection_detail WHERE detail_id=?",
                                  (cards[1]["detailId"],))[0]["yolo_ins_distance"], -0.31)
        paths = db.query("SELECT detail_id,image_path FROM t_vision_image ORDER BY detail_id")
        folder = f"aqis/2026-08-24/{serial}/Result"
        self.assertEqual([p["image_path"] for p in paths], [f"{folder}/PI001.jpg", f"{folder}/PI002.jpg"])
        # Replay from an updated sender against a photo already stored by the old API.
        detail = paths[0]["detail_id"]
        legacy = f"aqis/{detail // 1000}/{detail}.jpg"
        old_file = vision.IMAGE_DIR / legacy
        old_file.parent.mkdir(parents=True, exist_ok=True)
        (vision.IMAGE_DIR / paths[0]["image_path"]).rename(old_file)
        db.execute("UPDATE t_vision_image SET image_path=? WHERE detail_id=?", (legacy, detail))
        state.execute("DELETE FROM sent")
        state.commit()
        self.assertTrue(sender.transfer(product, rows, state, client, root))
        self.assertEqual(db.query("SELECT COUNT(*) n FROM t_vision_image")[0]["n"], 2)
        self.assertEqual(api.request("GET",f"/api/vision/images/{cards[0]['imageId']}"),(200,photos[1]))
        conflict = sender.payload(product, rows)
        conflict["points"][1]["ins_cd"]="OTHER"
        self.assertEqual(api.request("POST","/api/vision-ingest/inspections",json.dumps(conflict))[0],409)


if __name__ == "__main__":
    unittest.main()

