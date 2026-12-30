from uuid import uuid4

from conftest import token_from
from models.db import execute, query
from services.reporting import diversity, irrigation_usage


def test_rotation_boundaries(operator):
    farm = query("SELECT id FROM Farm LIMIT 1")[0]["id"]
    crop = query("SELECT id FROM Indigenous_Crop LIMIT 1")[0]["id"]
    code = uuid4().hex
    first = execute("""INSERT INTO Crop_Rotation
        (farm_id,current_crop_id,plot_label,plan_code,start_date,end_date,season,status)
        VALUES (%s,%s,%s,%s,'2025-01-01','2025-02-01','Rabi','active')""", (farm,crop,code,code))
    try:
        data = dict(farm_id=farm, current_crop_id=crop, plot_label=" " + code.upper() + " ",
                    plan_code=code+"B", start_date="2025-02-01", season="Rabi", status="planned",
                    csrf=token_from(operator.get("/records/rotations/new")))
        saved = operator.post("/records/rotations/new", data=data)
        assert saved.status_code == 302
        link = f"/records/rotations/{first}".encode()
        assert link in operator.get(saved.location).data
        assert link in operator.get("/rotations/conflicts").data
        data["start_date"] = "2025-02-02"
        edited = operator.post(saved.location+"/edit", data=data, follow_redirects=True)
        assert edited.status_code == 200 and b"overlaps" not in edited.data
    finally:
        execute("DELETE FROM Crop_Rotation WHERE plan_code IN (%s,%s)", (code, code+"B"))


def test_publication_and_private_fields(operator):
    visitor = operator.application.test_client()
    code = uuid4().hex
    private = uuid4().hex
    record = execute("""INSERT INTO Traditional_Knowledge
        (entry_code,practice_name,category,origin_region,description,documented_on,consent_basis,community_attribution)
        VALUES (%s,'Example','Demo','Demo','Fictional practice',CURRENT_DATE,%s,'Demo group')""", (code, private))
    url = f"/records/knowledge/{record}"
    try:
        data = dict(csrf=token_from(operator.get(url)), access_level="public")
        operator.post(url+"/publication", data=data)
        assert visitor.get(url).status_code == 404
        execute("UPDATE Traditional_Knowledge SET verification_status='source reviewed' WHERE id=%s", (record,))
        operator.post(url+"/publication", data=data)
        page = visitor.get(url)
        assert page.status_code == 200 and private.encode() not in page.data
        assert url.encode() in visitor.get("/records/knowledge?q="+code).data
        assert b"No matching records" in visitor.get("/records/knowledge?q="+private).data
        row = query("SELECT * FROM Traditional_Knowledge WHERE id=%s", (record,))[0]
        form = {key: str(value) if value is not None else "" for key,value in row.items()}
        form.update(csrf=data["csrf"], consent_basis=" ")
        assert operator.post(url+"/edit", data=form).status_code == 422
        data["access_level"] = "restricted"
        operator.post(url+"/publication", data=data)
        assert visitor.get(url).status_code == 404
        assert b"No matching records" in visitor.get("/records/knowledge?q="+code).data
    finally:
        execute("DELETE FROM Traditional_Knowledge WHERE id=%s", (record,))


def test_irrigation_sources_and_missing(operator):
    cycle = query("SELECT id,farm_id FROM Cultivation_Record LIMIT 1")[0]
    method = uuid4().hex
    day = "2025-04-01"
    try:
        execute("""INSERT INTO Irrigation_Record (farm_id,event_code,irrigated_on,method)
                   VALUES (%s,%s,%s,%s)""", (cycle["farm_id"], method, day, method))
        url = f"/reports/irrigation?farm={cycle['farm_id']}&start={day}&end={day}&method={method}"
        assert b"Unavailable" in operator.get(url).data
        execute("""INSERT INTO Irrigation_Record (cultivation_id,event_code,irrigated_on,method,quantity_l)
                   VALUES (%s,%s,%s,%s,25)""", (cycle["id"], method+"B", day, method))
        row, = irrigation_usage(cycle["farm_id"], day, day, method)
        assert (row["liters"], row["measured"], row["missing"]) == (25, 1, 1)
    finally:
        execute("DELETE FROM Irrigation_Record WHERE method=%s", (method,))


def test_distinct_banks_and_units(operator):
    crop = query("SELECT id FROM Indigenous_Crop LIMIT 1")[0]["id"]
    bank, other = query("SELECT id FROM Seed_Bank LIMIT 2")
    code = uuid4().hex
    variety = execute("INSERT INTO Seed_Variety (crop_id,accession_code,name) VALUES (%s,%s,%s)", (crop,code,code))
    try:
        for i, (location, unit, status) in enumerate([(bank["id"],"kg","available"), (bank["id"],"g","available"),
                                                     (None,"kg","available"), (other["id"],"kg","retired")]):
            execute("""INSERT INTO Seed_Storage (seed_variety_id,seed_bank_id,batch_number,storage_location,
                       initial_quantity,current_quantity,quantity_unit,stored_on,status)
                       VALUES (%s,%s,%s,'Demo',1,1,%s,CURRENT_DATE,%s)""", (variety,location,code+str(i),unit,status))
        item, = [row for row in diversity(True) if row["id"] == variety]
        assert item["assigned"] == {"kg":1, "g":1} and item["unassigned"] == {"kg":1}
        assert code.encode() in operator.get("/dashboard/diversity?single=1").data
        execute("UPDATE Seed_Storage SET status='available' WHERE seed_variety_id=%s", (variety,))
        assert code.encode() not in operator.get("/dashboard/diversity?single=1").data
    finally:
        execute("DELETE FROM Seed_Storage WHERE seed_variety_id=%s", (variety,))
        execute("DELETE FROM Seed_Variety WHERE id=%s", (variety,))


def test_trace_details(operator):
    row = query("""SELECT h.id, c.id AS cultivation, c.cultivation_code, s.id AS batch,
                          s.batch_number, b.name, q.report_code
                   FROM Harvest_Record h JOIN Cultivation_Record c ON c.id=h.cultivation_id
                   JOIN Seed_Storage s ON s.id=c.seed_storage_id JOIN Seed_Bank b ON b.id=s.seed_bank_id
                   JOIN Seed_Quality_Test q ON q.seed_storage_id=s.id LIMIT 1""")[0]
    for url in (f"/records/harvests/{row['id']}", f"/records/cultivation/{row['cultivation']}"):
        page = operator.get(url)
        assert all(row[key].encode() in page.data for key in ("batch_number", "name", "report_code"))
    assert row["cultivation_code"].encode() in operator.get(f"/records/storage/{row['batch']}").data
    old = query("SELECT id FROM Cultivation_Record WHERE seed_storage_id IS NULL LIMIT 1")[0]
    assert b"Batch not recorded" in operator.get(f"/records/cultivation/{old['id']}").data
