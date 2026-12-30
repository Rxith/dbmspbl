import csv
from datetime import date, timedelta
from io import StringIO
from decimal import Decimal, InvalidOperation
from hmac import compare_digest

from flask import (Blueprint, Response, abort, current_app, flash, redirect,
                   render_template, request, session, url_for)
from mysql.connector import Error

from models.catalog import MODULES, identifier
from models.db import connection, execute, query
from services.records import TABLES, editable_fields, friendly_error, parse_values, schema_fields
from services.reporting import DEMONSTRATIONS, call, dashboard, diversity, irrigation_usage

web = Blueprint("web", __name__)

def operator_only():
    if not session.get("operator"):
        return redirect(url_for("web.login"))
    return None

def module_for(slug):
    return MODULES.get(slug) or abort(404)

PUBLIC_KNOWLEDGE = MODULES["knowledge"].fields + (
    "description", "community_attribution", "reuse_terms", "limitations", "seasonal_relevance", "crop_id",
)


def publication_error(data):
    if data.get("verification_status") not in ("source reviewed", "community reviewed") or not all(
        (data.get(key) or "").strip() for key in ("community_attribution", "consent_basis")
    ):
        return "Publishing requires review, community attribution and documented consent."


def public_guard(slug):
    if slug == "knowledge" and not session.get("operator"):
        return """access_level='public' AND verification_status IN ('source reviewed','community reviewed')
                  AND community_attribution REGEXP '[^[:space:]]' AND consent_basis REGEXP '[^[:space:]]'"""
    return "1=1"

def lookup(slug, record_id):
    module = module_for(slug)
    rows = query(f"SELECT * FROM {identifier(module.table)} WHERE id=%s AND {public_guard(slug)}", (record_id,))
    return rows[0] if rows else abort(404)

@web.get("/")
def home():
    return render_template("home.html")

@web.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        password = current_app.config["OPERATOR_PASSWORD"]
        if password and compare_digest(password.encode(), request.form.get("password", "").encode()):
            session.clear()
            session["operator"] = True
            return redirect(url_for("web.dashboard_page"))
        flash("The operator password is incorrect or has not been configured.", "danger")
        return render_template("login.html"), 401
    return render_template("login.html")

@web.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("web.home"))

def rotation_conflicts(record_id=None):
    # An individual plan can be on either side. For the full list show each pair once.
    pair = "a.id=%s AND a.id<>b.id" if record_id else "a.id<b.id"
    return query(f"""SELECT f.name AS farm, a.plot_label, a.id, a.plan_code,
                     b.id AS other_id, b.plan_code AS other_code,
                     GREATEST(a.start_date,b.start_date) AS overlap_start
              FROM Crop_Rotation a JOIN Crop_Rotation b ON a.farm_id=b.farm_id
              JOIN Farm f ON f.id=a.farm_id
              WHERE {pair} AND a.status IN ('planned','active') AND b.status IN ('planned','active')
                AND TRIM(a.plot_label)<>'' AND LOWER(TRIM(a.plot_label))=LOWER(TRIM(b.plot_label))
                AND (a.end_date IS NULL OR b.start_date<=a.end_date)
                AND (b.end_date IS NULL OR a.start_date<=b.end_date)
              ORDER BY overlap_start, a.id, b.id""", (record_id,) if record_id else ())


@web.get("/rotations/conflicts")
def conflicts():
    if (response := operator_only()) is not None:
        return response
    return render_template("conflicts.html", conflicts=rotation_conflicts())


@web.get("/dashboard")
def dashboard_page():
    if (response := operator_only()) is not None:
        return response
    stats, totals, charts = dashboard()
    return render_template("dashboard.html", stats=stats, totals=totals, charts=charts)

@web.get("/records/<slug>")
def records(slug):
    module = module_for(slug)
    if not module.public and (response := operator_only()) is not None:
        return response
    table = identifier(module.table)
    guard = public_guard(slug)
    where = [guard]
    args = []
    search = request.args.get("q", "").strip()[:120]
    search_fields = PUBLIC_KNOWLEDGE if slug == "knowledge" and not session.get("operator") else module.fields
    if search:
        where.append("(" + " OR ".join(f"CAST({identifier(field)} AS CHAR) LIKE %s ESCAPE '!'" for field in search_fields) + ")")
        pattern = "%" + search.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        args.extend([pattern] * len(search_fields))
    filters = {}
    for field in module.filters:
        column = identifier(field)
        filters[field] = [row["value"] for row in query(
            f"SELECT DISTINCT {column} AS value FROM {table} WHERE {column} IS NOT NULL AND {guard} ORDER BY 1")]
        if value := request.args.get(field, "")[:150]:
            where.append(f"{column} = %s")
            args.append(value)
    criteria = " AND ".join(where)
    total = query(f"SELECT COUNT(*) AS total FROM {table} WHERE {criteria}", tuple(args))[0]["total"]
    pages = max(1, (total + 14) // 15)
    page = min(pages, max(1, request.args.get("page", 1, type=int)))
    rows = query(f"SELECT * FROM {table} WHERE {criteria} ORDER BY id DESC LIMIT 15 OFFSET %s",
                 (*args, (page - 1) * 15))
    other_args = {key: request.args[key] for key in ("q", *module.filters) if key in request.args}
    return render_template("records.html", slug=slug, module=module, rows=rows, total=total,
                           filters=filters, page=page, pages=pages, other_args=other_args)

@web.get("/records/<slug>/<int:record_id>")
def detail(slug, record_id):
    module = module_for(slug)
    if not module.public and (response := operator_only()) is not None:
        return response
    row = lookup(slug, record_id)
    fields = schema_fields(module.table)
    if slug == "knowledge" and not session.get("operator"):
        fields = [field for field in fields if field["name"] in PUBLIC_KNOWLEDGE]
    related = []
    seed_records = []
    seed_records_slug = None
    trace = None
    cultivations = []
    if slug in ("cultivation", "harvests"):
        cultivation_id = row["id"] if slug == "cultivation" else row["cultivation_id"]
        trace = query("""SELECT s.id, s.batch_number, b.id AS bank_id, b.name AS bank
                         FROM Cultivation_Record c JOIN Seed_Storage s ON s.id=c.seed_storage_id
                         LEFT JOIN Seed_Bank b ON b.id=s.seed_bank_id WHERE c.id=%s""", (cultivation_id,))
        trace = trace[0] if trace else None
    if slug == "crops":
        related = query("SELECT id,name FROM Seed_Variety WHERE crop_id=%s ORDER BY name", (record_id,))
    elif slug == "seed-banks":
        seed_records = query("SELECT id, batch_number AS title FROM Seed_Storage WHERE seed_bank_id=%s ORDER BY batch_number",
                             (record_id,))
        seed_records_slug = "storage"
    if slug == "storage":
        cultivations = query("""SELECT id, cultivation_code FROM Cultivation_Record
                                WHERE seed_storage_id=%s ORDER BY sowing_date DESC""", (record_id,))
    if slug == "storage" or trace:
        seed_records = query("""SELECT id, report_code AS title FROM Seed_Quality_Test
                                WHERE seed_storage_id=%s ORDER BY sampled_on DESC, id DESC""", (trace["id"] if trace else record_id,))
        seed_records_slug = "seed-quality"
    return render_template("detail.html", slug=slug, module=module, row=row, fields=fields,
                           related=related, trace=trace, cultivations=cultivations,
                           conflicts=rotation_conflicts(record_id) if slug == "rotations" else [], tables=TABLES, seed_records=seed_records, seed_records_slug=seed_records_slug)

@web.route("/records/<slug>/new", methods=["GET", "POST"])
@web.route("/records/<slug>/<int:record_id>/edit", methods=["GET", "POST"])
def edit(slug, record_id=None):
    if (response := operator_only()) is not None:
        return response
    module = module_for(slug)
    row = lookup(slug, record_id) if record_id else {}
    fields = editable_fields(module.table, updating=bool(record_id))
    values = {field["name"]: row.get(field["name"], field["default_value"]) for field in fields}
    for field in fields:
        value = values[field["name"]]
        if field["kind"] == "time" and isinstance(value, timedelta):
            hours, seconds = divmod(int(value.total_seconds()), 3600)
            minutes, seconds = divmod(seconds, 60)
            values[field["name"]] = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    errors = []
    if request.method == "POST":
        values = request.form.to_dict()
        if not record_id:
            for field in fields:
                if field["default_value"] is not None:
                    values.setdefault(field["name"], field["default_value"])
        data, errors = parse_values(fields, values)
        if slug == "knowledge" and data.get("access_level") == "public":
            if error := publication_error(data):
                errors.append(error)
        if slug == "cultivation" and row.get("seed_storage_id"):
            if any(data.get(key) != row[key] for key in ("seed_variety_id", "seed_quantity", "seed_unit")):
                errors.append("The allocated variety, quantity and unit must match the original allocation.")
        if not errors:
            table = identifier(module.table)
            try:
                if record_id:
                    assignments = ", ".join(f"{identifier(key)}=%s" for key in data)
                    execute(f"UPDATE {table} SET {assignments} WHERE id=%s", (*data.values(), record_id))
                else:
                    columns = ", ".join(map(identifier, data))
                    placeholders = ", ".join(["%s"] * len(data))
                    record_id = execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(data.values()))
                flash("Record saved.", "success")
                return redirect(url_for("web.detail", slug=slug, record_id=record_id))
            except Error as error:
                errors.append(friendly_error(error))
    return render_template("form.html", slug=slug, module=module, record_id=record_id,
                           values=values, fields=fields, errors=errors,
                           conflicts=rotation_conflicts(record_id) if slug == "rotations" and record_id else []), 422 if errors else 200

@web.post("/records/knowledge/<int:record_id>/publication")
def publication(record_id):
    if (response := operator_only()) is not None:
        return response
    level = request.form.get("access_level")
    if level not in ("public", "restricted"):
        abort(400)
    with connection() as db, db.cursor(dictionary=True) as cursor:
        cursor.execute("SELECT * FROM Traditional_Knowledge WHERE id=%s FOR UPDATE", (record_id,))
        row = cursor.fetchone() or abort(404)
        if level == "public" and (error := publication_error(row)):
            flash(error, "warning")
        else:
            cursor.execute("UPDATE Traditional_Knowledge SET access_level=%s WHERE id=%s", (level, record_id))
            flash("Published." if level == "public" else "Unpublished.", "success")
    return redirect(url_for("web.detail", slug="knowledge", record_id=record_id))


@web.post("/records/<slug>/<int:record_id>/delete")
def delete(slug, record_id):
    if (response := operator_only()) is not None:
        return response
    module = module_for(slug)
    lookup(slug, record_id)
    try:
        execute(f"DELETE FROM {identifier(module.table)} WHERE id=%s", (record_id,))
    except Error as error:
        flash(friendly_error(error), "danger")
        return redirect(url_for("web.detail", slug=slug, record_id=record_id))
    flash("Record deleted.", "success")
    return redirect(url_for("web.records", slug=slug))

def decimal_input(name, precision, scale):
    value = Decimal(request.form[name])
    if not value.is_finite() or value.as_tuple().exponent < -scale or abs(value) >= 10**(precision-scale):
        raise ValueError
    return value

@web.post("/records/storage/<int:record_id>/adjust")
def adjust_stock(record_id):
    if (response := operator_only()) is not None:
        return response
    try:
        call("adjust_seed_stock", (record_id, decimal_input("delta", 12, 3)))
        flash("Stock adjusted.", "success")
    except (ValueError, InvalidOperation, KeyError):
        flash("Enter a quantity adjustment with up to three decimal places.", "danger")
    except Error as error:
        flash(friendly_error(error), "danger")
    return redirect(url_for("web.detail", slug="storage", record_id=record_id))

SEASONS = ("Kharif", "Rabi", "Zaid", "Perennial")

@web.route("/allocate", methods=["GET", "POST"])
def allocate():
    if (response := operator_only()) is not None:
        return response
    if request.method == "POST":
        try:
            farm = int(request.form["farm"])
            batch = int(request.form["batch"])
            sowing = date.fromisoformat(request.form["sowing"])
            code = request.form["code"].strip()
            season = request.form["season"]
            if not code or len(code) > 40 or season not in SEASONS:
                raise ValueError
            call("allocate_seed", (batch, decimal_input("quantity", 12, 3), farm,
                                   code, sowing, season, decimal_input("area", 10, 2)))
            flash("Seed allocated and cultivation created.", "success")
            return redirect(url_for("web.records", slug="cultivation"))
        except (ValueError, InvalidOperation, KeyError):
            flash("Enter valid allocation, farm, and cultivation values.", "danger")
        except Error as error:
            flash(friendly_error(error), "danger")
    return render_template("allocate.html", farms=query("SELECT id,name FROM Farm ORDER BY name"),
                           batches=query("""SELECT id,batch_number,current_quantity,quantity_unit
                             FROM Seed_Storage WHERE status='available' AND current_quantity>0
                             AND (expected_expiry_on IS NULL OR expected_expiry_on>=CURRENT_DATE)
                             ORDER BY batch_number"""), seasons=SEASONS)

@web.get("/reports")
def reports():
    if (response := operator_only()) is not None:
        return response
    season = request.args.get("season") or None
    year = request.args.get("year", type=int)
    if season and season not in SEASONS:
        abort(400)
    if request.args.get("year") and (year is None or not 1000 <= year <= 9999):
        abort(400)
    rows = call("seasonal_harvest", (year, season))
    if request.args.get("format") == "csv":
        output = StringIO()
        writer = csv.writer(output)
        fields = ("harvest_year", "season", "yield_unit", "harvests", "gross_yield", "net_yield", "losses")
        writer.writerow(fields)
        writer.writerows([row[field] for field in fields] for row in rows)
        return Response(output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=seasonal-harvest.csv"})
    return render_template("reports.html", rows=rows, seasons=SEASONS, season=season, year=year)

@web.get("/dbms")
def demo():
    if (response := operator_only()) is not None:
        return response
    selected = request.args.get("example", next(iter(DEMONSTRATIONS)))
    sql = DEMONSTRATIONS.get(selected) or abort(400)
    farmer_id = request.args.get("farmer", type=int)
    farmers = query("SELECT id,registration_code FROM Farmer ORDER BY registration_code")
    rows = call("farmer_cultivations", (farmer_id,)) if farmer_id else query(sql)
    if farmer_id:
        sql = "CALL farmer_cultivations(?)"
    return render_template("demo.html", rows=rows, sql=sql, selected=selected,
                           examples=DEMONSTRATIONS, farmers=farmers, farmer_id=farmer_id)


@web.get("/reports/irrigation")
def irrigation_report():
    if (response := operator_only()) is not None:
        return response
    args = request.args
    try:
        farm = int(args["farm"]) if args.get("farm") else None
        start = date.fromisoformat(args["start"]) if args.get("start") else None
        end = date.fromisoformat(args["end"]) if args.get("end") else None
    except ValueError:
        abort(400)
    if start and end and start > end:
        abort(400, "Choose a start date on or before the end date.")
    return render_template("irrigation.html", rows=irrigation_usage(farm, start, end, args.get("method") or None),
                           farms=query("SELECT id,name,farm_code FROM Farm ORDER BY name"),
                           methods=query("SELECT DISTINCT method FROM Irrigation_Record ORDER BY method"))


@web.get("/dashboard/diversity")
def seed_diversity():
    if (response := operator_only()) is not None:
        return response
    single = request.args.get("single") == "1"
    return render_template("diversity.html", rows=diversity(single), single=single)
