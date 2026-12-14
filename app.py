import os
import sys
import sqlite3
import secrets
import hashlib
import io
import json
import re
import time
import urllib.error
import urllib.request
from itertools import combinations
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import (
    Flask, request, redirect, url_for, session, flash,
    render_template_string, abort
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "medifind.db"
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
PRESCRIPTION_DIR = UPLOAD_DIR / "prescriptions"
PRESCRIPTION_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("MEDIFIND_SECRET", secrets.token_hex(32))
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024
app.config["UPLOAD_FOLDER"] = str(UPLOAD_DIR)
app.config["PRESCRIPTION_MAX_PAGES"] = 10
app.config["SMS_MAX_ATTEMPTS"] = 3
ALLOWED_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "webp"}

def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")

class ClosingSQLiteConnection(sqlite3.Connection):
    """Make the existing `with get_db()` pattern commit/roll back and release its file handle."""
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()

def get_db():
    conn = sqlite3.connect(DB_PATH, factory=ClosingSQLiteConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def init_db():
    with get_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('customer','pharmacy','admin')),
            premium_until TEXT DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pharmacies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            address TEXT NOT NULL,
            city TEXT NOT NULL,
            phone TEXT NOT NULL,
            verified INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS medicines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            ingredient TEXT DEFAULT '',
            strength TEXT DEFAULT '',
            form TEXT DEFAULT '',
            category TEXT DEFAULT '',
            UNIQUE(name, strength, form)
        );
        CREATE TABLE IF NOT EXISTS inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pharmacy_id INTEGER NOT NULL REFERENCES pharmacies(id) ON DELETE CASCADE,
            medicine_id INTEGER NOT NULL REFERENCES medicines(id) ON DELETE CASCADE,
            quantity INTEGER NOT NULL DEFAULT 0 CHECK(quantity >= 0),
            price REAL NOT NULL CHECK(price >= 0),
            updated_at TEXT NOT NULL,
            UNIQUE(pharmacy_id, medicine_id)
        );
        CREATE TABLE IF NOT EXISTS stock_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            inventory_id INTEGER NOT NULL REFERENCES inventory(id) ON DELETE CASCADE,
            old_quantity INTEGER NOT NULL,
            new_quantity INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS enquiries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            pharmacy_id INTEGER NOT NULL REFERENCES pharmacies(id) ON DELETE CASCADE,
            medicine_id INTEGER NOT NULL REFERENCES medicines(id),
            message TEXT NOT NULL,
            response TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'Pending',
            created_at TEXT NOT NULL,
            responded_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS medicine_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            medicine_name TEXT NOT NULL,
            strength TEXT DEFAULT '',
            city TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'Open',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS medicine_baskets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pharmacy_fulfilment_options (
            pharmacy_id INTEGER PRIMARY KEY REFERENCES pharmacies(id) ON DELETE CASCADE,
            pickup_available INTEGER NOT NULL DEFAULT 1 CHECK(pickup_available IN (0,1)),
            delivery_available INTEGER NOT NULL DEFAULT 0 CHECK(delivery_available IN (0,1)),
            delivery_charge REAL CHECK(delivery_charge IS NULL OR delivery_charge >= 0),
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS medicine_basket_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            basket_id INTEGER NOT NULL REFERENCES medicine_baskets(id) ON DELETE CASCADE,
            medicine_id INTEGER NOT NULL REFERENCES medicines(id),
            quantity INTEGER NOT NULL CHECK(quantity > 0),
            source TEXT NOT NULL DEFAULT 'catalog' CHECK(source IN ('catalog','manual')),
            verification_status TEXT NOT NULL DEFAULT 'unverified'
                CHECK(verification_status IN ('unverified','pharmacist_verified')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(basket_id, medicine_id)
        );
        CREATE TABLE IF NOT EXISTS basket_request_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            basket_id INTEGER NOT NULL REFERENCES medicine_baskets(id),
            fulfillment_method TEXT NOT NULL CHECK(fulfillment_method IN ('pickup','delivery')),
            delivery_address TEXT DEFAULT '',
            recommendation TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Pending pharmacist verification',
            created_at TEXT NOT NULL,
            UNIQUE(customer_id, basket_id, idempotency_key)
        );
        CREATE TABLE IF NOT EXISTS basket_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL REFERENCES basket_request_groups(id) ON DELETE CASCADE,
            customer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            pharmacy_id INTEGER NOT NULL REFERENCES pharmacies(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'Pending',
            created_at TEXT NOT NULL,
            responded_at TEXT DEFAULT '',
            UNIQUE(group_id, pharmacy_id)
        );
        CREATE TABLE IF NOT EXISTS basket_request_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            basket_request_id INTEGER NOT NULL REFERENCES basket_requests(id) ON DELETE CASCADE,
            medicine_id INTEGER NOT NULL REFERENCES medicines(id),
            requested_quantity INTEGER NOT NULL CHECK(requested_quantity > 0),
            available_quantity INTEGER,
            final_price REAL,
            status TEXT NOT NULL DEFAULT 'Pending'
                CHECK(status IN ('Pending','Confirmed','Insufficient stock','Rejected')),
            UNIQUE(basket_request_id, medicine_id)
        );
        CREATE TABLE IF NOT EXISTS prescriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            original_filename TEXT NOT NULL,
            storage_name TEXT NOT NULL UNIQUE,
            mime_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL CHECK(size_bytes > 0),
            ocr_status TEXT NOT NULL DEFAULT 'uploaded'
                CHECK(ocr_status IN ('uploaded','extracted','needs_configuration','failed')),
            ocr_text TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS prescription_medicines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            prescription_id INTEGER NOT NULL REFERENCES prescriptions(id) ON DELETE CASCADE,
            medicine_id INTEGER REFERENCES medicines(id),
            raw_name TEXT NOT NULL DEFAULT '',
            brand_name TEXT DEFAULT '',
            strength TEXT DEFAULT '',
            dosage_form TEXT DEFAULT '',
            dosage_instructions TEXT DEFAULT '',
            frequency TEXT DEFAULT '',
            duration TEXT DEFAULT '',
            quantity INTEGER CHECK(quantity IS NULL OR quantity > 0),
            review_status TEXT NOT NULL DEFAULT 'needs_confirmation'
                CHECK(review_status IN ('needs_confirmation','confirmed','added_to_basket')),
            created_at TEXT NOT NULL,
            confirmed_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS basket_item_prescription_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            basket_item_id INTEGER NOT NULL REFERENCES medicine_basket_items(id) ON DELETE CASCADE,
            prescription_medicine_id INTEGER NOT NULL REFERENCES prescription_medicines(id) ON DELETE CASCADE,
            UNIQUE(basket_item_id,prescription_medicine_id)
        );
        CREATE TABLE IF NOT EXISTS basket_request_prescriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            basket_request_id INTEGER NOT NULL REFERENCES basket_requests(id) ON DELETE CASCADE,
            prescription_id INTEGER NOT NULL REFERENCES prescriptions(id) ON DELETE RESTRICT,
            UNIQUE(basket_request_id,prescription_id)
        );
        CREATE TABLE IF NOT EXISTS medicine_price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            inventory_id INTEGER NOT NULL REFERENCES inventory(id) ON DELETE CASCADE,
            pharmacy_id INTEGER NOT NULL REFERENCES pharmacies(id) ON DELETE CASCADE,
            medicine_id INTEGER NOT NULL REFERENCES medicines(id),
            price REAL NOT NULL CHECK(price >= 0),
            quantity INTEGER NOT NULL CHECK(quantity >= 0),
            is_verified INTEGER NOT NULL DEFAULT 0 CHECK(is_verified IN (0,1)),
            is_simulated INTEGER NOT NULL DEFAULT 0 CHECK(is_simulated IN (0,1)),
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_price_history_medicine_time
            ON medicine_price_history(medicine_id,recorded_at DESC);
        CREATE INDEX IF NOT EXISTS idx_price_history_inventory_time
            ON medicine_price_history(inventory_id,recorded_at DESC);
        CREATE TABLE IF NOT EXISTS customer_notification_preferences (
            customer_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            phone TEXT DEFAULT '',
            phone_verified INTEGER NOT NULL DEFAULT 0 CHECK(phone_verified IN (0,1)),
            sms_consent INTEGER NOT NULL DEFAULT 0 CHECK(sms_consent IN (0,1)),
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS phone_verification_codes (
            customer_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            code_hash TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS medicine_price_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            medicine_id INTEGER NOT NULL REFERENCES medicines(id),
            target_price REAL CHECK(target_price IS NULL OR target_price >= 0),
            drop_percentage REAL CHECK(drop_percentage IS NULL OR (drop_percentage > 0 AND drop_percentage <= 100)),
            baseline_price REAL,
            locality TEXT DEFAULT '',
            sms_enabled INTEGER NOT NULL DEFAULT 0 CHECK(sms_enabled IN (0,1)),
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','paused')),
            cooldown_hours INTEGER NOT NULL DEFAULT 24 CHECK(cooldown_hours BETWEEN 1 AND 720),
            last_notified_price REAL,
            last_notified_at TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK(target_price IS NOT NULL OR drop_percentage IS NOT NULL)
        );
        CREATE INDEX IF NOT EXISTS idx_price_alerts_medicine_active
            ON medicine_price_alerts(medicine_id,status);
        CREATE TABLE IF NOT EXISTS sms_notification_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            alert_id INTEGER REFERENCES medicine_price_alerts(id) ON DELETE SET NULL,
            customer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            medicine_id INTEGER NOT NULL REFERENCES medicines(id),
            pharmacy_id INTEGER REFERENCES pharmacies(id) ON DELETE SET NULL,
            price_history_id INTEGER REFERENCES medicine_price_history(id) ON DELETE SET NULL,
            destination_phone TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued'
                CHECK(status IN ('queued','retry','pending_configuration','sent','failed')),
            provider_message_id TEXT DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
            last_error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            sent_at TEXT DEFAULT '',
            UNIQUE(alert_id,price_history_id)
        );
        CREATE INDEX IF NOT EXISTS idx_sms_notifications_pending
            ON sms_notification_logs(status,created_at);
        """)
        # Backward-compatible migration for databases created by the earlier version.
        user_columns = {row[1] for row in db.execute("PRAGMA table_info(users)").fetchall()}
        if "premium_until" not in user_columns:
            db.execute("ALTER TABLE users ADD COLUMN premium_until TEXT DEFAULT ''")

        # Demo catalogue and comparison data. These are illustrative records, not live stock.
        samples = [
            ("Paracetamol", "Paracetamol", "500 mg", "Tablet", "Pain and fever"),
            ("Cetirizine", "Cetirizine", "10 mg", "Tablet", "Allergy"),
            ("ORS", "Oral rehydration salts", "Standard", "Powder", "Rehydration"),
            ("Omeprazole", "Omeprazole", "20 mg", "Capsule", "Digestive health"),
            ("Vitamin C", "Ascorbic acid", "500 mg", "Tablet", "Supplement"),
            ("Azithromycin", "Azithromycin", "500 mg", "Tablet", "Antibiotic – prescription may be required"),
            ("Amoxicillin", "Amoxicillin", "500 mg", "Capsule", "Antibiotic – prescription may be required"),
            ("Ibuprofen", "Ibuprofen", "200 mg", "Tablet", "Pain and inflammation"),
            ("Pantoprazole", "Pantoprazole", "40 mg", "Tablet", "Digestive health"),
            ("Metformin", "Metformin", "500 mg", "Tablet", "Diabetes medicine"),
            ("Amlodipine", "Amlodipine", "5 mg", "Tablet", "Blood pressure medicine"),
            ("Loratadine", "Loratadine", "10 mg", "Tablet", "Allergy"),
            ("Calcium + Vitamin D3", "Calcium and Cholecalciferol", "500 mg + 400 IU", "Tablet", "Supplement"),
            ("Dextromethorphan", "Dextromethorphan", "10 mg/5 ml", "Syrup", "Cough relief"),
            ("Clotrimazole", "Clotrimazole", "1%", "Cream", "Topical antifungal")
        ]
        for item in samples:
            db.execute("INSERT OR IGNORE INTO medicines(name,ingredient,strength,form,category) VALUES(?,?,?,?,?)", item)

        demo_pharmacies = [
            ("Demo Health Pharmacy - Indiranagar", "12 Demo Main Road", "Bengaluru", "08000000001"),
            ("Demo Care Pharmacy - Koramangala", "22 Sample 5th Block", "Bengaluru", "08000000002"),
            ("Demo Medico - Jayanagar", "8 Example 4th Block", "Bengaluru", "08000000003"),
            ("Demo Wellness Pharmacy - Whitefield", "41 Test Market Road", "Bengaluru", "08000000004"),
            ("Demo Life Pharmacy - Malleshwaram", "6 Sample Sampige Road", "Bengaluru", "08000000005"),
            ("Demo Plus Pharmacy - HSR Layout", "19 Example Sector 2", "Bengaluru", "08000000006")
        ]
        base_prices = [22, 35, 28, 48, 65, 95, 82, 30, 42, 38, 26, 32, 75, 58, 44]
        med_rows = [db.execute("SELECT id,name FROM medicines WHERE name=?", (item[0],)).fetchone() for item in samples]
        for idx, (pname, address, city, phone) in enumerate(demo_pharmacies):
            email = f"demo.pharmacy{idx+1}@medifind.invalid"
            owner = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            if not owner:
                cur = db.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                                 (pname, email, generate_password_hash(secrets.token_urlsafe(24)), "pharmacy", now()))
                owner_id = cur.lastrowid
            else:
                owner_id = owner["id"]
            pharmacy = db.execute("SELECT id FROM pharmacies WHERE owner_id=?", (owner_id,)).fetchone()
            if not pharmacy:
                cur = db.execute("INSERT INTO pharmacies(owner_id,name,address,city,phone,verified,created_at) VALUES(?,?,?,?,?,1,?)",
                                 (owner_id, pname, address, city, phone, now()))
                pharmacy_id = cur.lastrowid
            else:
                pharmacy_id = pharmacy["id"]
            for midx, med in enumerate(med_rows[:15]):
                price = round(base_prices[midx] * (0.91 + idx * 0.035 + (midx % 3) * 0.025), 2)
                db.execute("INSERT OR IGNORE INTO inventory(pharmacy_id,medicine_id,quantity,price,updated_at) VALUES(?,?,?,?,?)",
                           (pharmacy_id, med["id"], 8 + ((idx * 7 + midx * 3) % 31), price, now()))

        # Preserve the first observed price for pre-existing inventory without
        # inventing a timeline. Demo records are explicitly marked simulated.
        db.execute("""
            INSERT INTO medicine_price_history
                (inventory_id,pharmacy_id,medicine_id,price,quantity,is_verified,is_simulated,recorded_at)
            SELECT i.id,i.pharmacy_id,i.medicine_id,i.price,i.quantity,p.verified,
                   CASE WHEN u.email LIKE '%.invalid' THEN 1 ELSE 0 END,i.updated_at
            FROM inventory i JOIN pharmacies p ON p.id=i.pharmacy_id
            JOIN users u ON u.id=p.owner_id
            WHERE NOT EXISTS (SELECT 1 FROM medicine_price_history h WHERE h.inventory_id=i.id)
        """)

def current_user():
    return session.get("user")

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper

def role_required(*roles):
    def decorator(fn):
        @wraps(fn)
        @login_required
        def wrapper(*args, **kwargs):
            if current_user()["role"] not in roles:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return decorator

def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(24)
    return session["_csrf"]

@app.before_request
def protect_posts():
    if request.method == "POST":
        sent = request.form.get("_csrf", "")
        expected = session.get("_csrf", "")
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, "Your form session expired. Refresh the page and try again.")

def money(value):
    return f"₹{float(value):,.2f}"

def hours_since(value):
    """Return a defensive age for inventory timestamps supplied by old databases."""
    try:
        return max(0, (datetime.now().astimezone() - datetime.fromisoformat(value)).total_seconds() / 3600)
    except (TypeError, ValueError):
        return 9999

def get_or_create_basket(db, customer_id):
    basket = db.execute("SELECT * FROM medicine_baskets WHERE customer_id=?", (customer_id,)).fetchone()
    if basket:
        return basket
    timestamp = now()
    cur = db.execute("INSERT INTO medicine_baskets(customer_id,created_at,updated_at) VALUES(?,?,?)",
                     (customer_id, timestamp, timestamp))
    return db.execute("SELECT * FROM medicine_baskets WHERE id=?", (cur.lastrowid,)).fetchone()

def basket_items(db, basket_id):
    return db.execute("""
        SELECT bi.*,m.name,m.ingredient,m.strength,m.form,m.category
        FROM medicine_basket_items bi JOIN medicines m ON m.id=bi.medicine_id
        WHERE bi.basket_id=? ORDER BY bi.id
    """, (basket_id,)).fetchall()

def invalidate_basket_submission_token(basket_id):
    tokens = dict(session.get("basket_request_tokens", {}))
    tokens.pop(str(basket_id), None)
    session["basket_request_tokens"] = tokens

def basket_submission_token(basket_id):
    tokens = dict(session.get("basket_request_tokens", {}))
    token = tokens.get(str(basket_id))
    if not token:
        token = secrets.token_urlsafe(24)
        tokens[str(basket_id)] = token
        session["basket_request_tokens"] = tokens
    return token

def _plan_for_pharmacies(pharmacies, items, pharmacy_ids, fulfillment_method, require_complete=True):
    """Price a pharmacy set using exact medicine IDs only; no substitutions are considered."""
    assignments = []
    for item in items:
        choices = []
        for pharmacy_id in pharmacy_ids:
            listing = pharmacies[pharmacy_id]["listings"].get(item["medicine_id"])
            if listing and listing["quantity"] >= item["quantity"]:
                choices.append(listing)
        if not choices:
            if require_complete:
                return None
            continue
        listing = min(choices, key=lambda row: (row["price"] * item["quantity"], row["pharmacy_id"]))
        assignments.append({
            "medicine_id": item["medicine_id"], "medicine_name": item["name"],
            "strength": item["strength"], "form": item["form"],
            "quantity": item["quantity"], "pharmacy_id": listing["pharmacy_id"],
            "pharmacy_name": listing["pharmacy_name"], "unit_price": listing["price"],
            "line_total": round(listing["price"] * item["quantity"], 2),
            "age_hours": listing["age_hours"],
        })
    if require_complete and len(assignments) != len(items):
        return None
    used_ids = sorted({assignment["pharmacy_id"] for assignment in assignments})
    delivery_total = 0.0
    if fulfillment_method == "delivery":
        delivery_total = sum(float(pharmacies[pharmacy_id]["delivery_charge"] or 0) for pharmacy_id in used_ids)
    item_total = round(sum(assignment["line_total"] for assignment in assignments), 2)
    avg_age = (sum(assignment["age_hours"] for assignment in assignments) / len(assignments)) if assignments else 9999
    return {
        "pharmacy_ids": used_ids, "pharmacy_names": [pharmacies[pid]["name"] for pid in used_ids],
        "assignments": assignments, "covered_count": len(assignments), "complete": len(assignments) == len(items),
        "item_total": item_total, "delivery_total": round(delivery_total, 2),
        "total": round(item_total + delivery_total, 2), "average_age_hours": avg_age,
    }

def build_basket_comparison(db, items, fulfillment_method):
    """Evaluate exact-medicine pharmacy combinations for the current local catalogue."""
    comparison = {
        "fulfillment_method": fulfillment_method, "pharmacies": [], "unavailable": [],
        "lowest": None, "single": None, "balanced": None, "limited": False,
    }
    if not items:
        return comparison
    medicine_ids = [item["medicine_id"] for item in items]
    placeholders = ",".join("?" for _ in medicine_ids)
    method_filter = "COALESCE(fo.pickup_available,1)=1" if fulfillment_method == "pickup" else "COALESCE(fo.delivery_available,0)=1"
    rows = db.execute(f"""
        SELECT p.id pharmacy_id,p.name pharmacy_name,p.address,p.city,p.phone,
               COALESCE(fo.pickup_available,1) pickup_available,
               COALESCE(fo.delivery_available,0) delivery_available,fo.delivery_charge,
               i.medicine_id,i.quantity,i.price,i.updated_at
        FROM inventory i JOIN pharmacies p ON p.id=i.pharmacy_id
        LEFT JOIN pharmacy_fulfilment_options fo ON fo.pharmacy_id=p.id
        WHERE p.verified=1 AND {method_filter} AND i.medicine_id IN ({placeholders})
    """, medicine_ids).fetchall()
    pharmacies = {}
    for row in rows:
        record = dict(row)
        record["age_hours"] = hours_since(record["updated_at"])
        pharmacy = pharmacies.setdefault(record["pharmacy_id"], {
            "id": record["pharmacy_id"], "name": record["pharmacy_name"], "address": record["address"],
            "city": record["city"], "phone": record["phone"], "delivery_charge": record["delivery_charge"],
            "listings": {},
        })
        pharmacy["listings"][record["medicine_id"]] = record

    for item in items:
        sufficient = [p for p in pharmacies.values()
                      if (listing := p["listings"].get(item["medicine_id"])) and listing["quantity"] >= item["quantity"]]
        if not sufficient:
            comparison["unavailable"].append({
                "name": item["name"], "strength": item["strength"], "form": item["form"],
                "quantity": item["quantity"],
            })

    for pharmacy in pharmacies.values():
        summary_items = []
        for item in items:
            listing = pharmacy["listings"].get(item["medicine_id"])
            available = bool(listing and listing["quantity"] >= item["quantity"])
            summary_items.append({
                "name": item["name"], "strength": item["strength"], "form": item["form"],
                "requested_quantity": item["quantity"], "available": available,
                "listed_quantity": listing["quantity"] if listing else 0,
                "price": listing["price"] if listing else None,
                "updated_at": listing["updated_at"] if listing else "",
                "age_hours": listing["age_hours"] if listing else 9999,
            })
        partial = _plan_for_pharmacies(pharmacies, items, [pharmacy["id"]], fulfillment_method, require_complete=False)
        pharmacy["summary_items"] = summary_items
        pharmacy["covered_count"] = partial["covered_count"] if partial else 0
        pharmacy["partial_total"] = partial["total"] if partial else 0
        comparison["pharmacies"].append(pharmacy)

    comparison["pharmacies"].sort(key=lambda pharmacy: (-pharmacy["covered_count"], pharmacy["partial_total"], pharmacy["name"]))
    if not pharmacies:
        return comparison
    candidate_ids = list(pharmacies)
    if len(candidate_ids) > 12:
        covered = {pharmacy["id"]: pharmacy["covered_count"] for pharmacy in comparison["pharmacies"]}
        candidate_ids.sort(key=lambda pharmacy_id: (-covered[pharmacy_id], pharmacy_id))
        candidate_ids = candidate_ids[:12]
        comparison["limited"] = True

    complete_plans = []
    for count in range(1, len(candidate_ids) + 1):
        for candidate_set in combinations(candidate_ids, count):
            plan = _plan_for_pharmacies(pharmacies, items, candidate_set, fulfillment_method)
            if plan:
                complete_plans.append(plan)
    if complete_plans:
        comparison["lowest"] = min(complete_plans, key=lambda plan: (plan["total"], len(plan["pharmacy_ids"]), plan["average_age_hours"]))
        comparison["balanced"] = min(complete_plans, key=lambda plan: (
            plan["total"] + (max(0, len(plan["pharmacy_ids"]) - 1) * 25) + min(plan["average_age_hours"], 168) * 0.05,
            plan["total"],
        ))
    partial_plans = [_plan_for_pharmacies(pharmacies, items, [pharmacy_id], fulfillment_method, require_complete=False)
                     for pharmacy_id in candidate_ids]
    partial_plans = [plan for plan in partial_plans if plan and plan["covered_count"]]
    if partial_plans:
        comparison["single"] = min(partial_plans, key=lambda plan: (
            -plan["covered_count"], 0 if plan["complete"] else 1, plan["total"], plan["average_age_hours"]
        ))
    return comparison

def refresh_basket_group_status(db, group_id):
    statuses = [row["status"] for row in db.execute("SELECT status FROM basket_requests WHERE group_id=?", (group_id,)).fetchall()]
    if not statuses:
        return
    if all(status == "Fulfilled" for status in statuses):
        group_status = "Fulfilled"
    elif all(status == "Ready" for status in statuses):
        group_status = "Ready"
    elif any(status in ("Rejected", "Needs customer review") for status in statuses):
        group_status = "Needs customer review"
    elif all(status == "Accepted" for status in statuses):
        group_status = "Accepted"
    elif any(status == "Stock confirmed" for status in statuses):
        group_status = "Stock confirmed"
    else:
        group_status = "Pending pharmacist verification"
    db.execute("UPDATE basket_request_groups SET status=? WHERE id=?", (group_status, group_id))

def normalized_phone(value):
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 10 and digits[0] in "6789":
        return "91" + digits
    if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
        return digits
    return ""

def sha256_text(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def price_chart_points(history):
    """Return safe SVG coordinates for a small, factual price-history sparkline."""
    if not history:
        return ""
    values = [float(row["price"]) for row in history]
    low, high = min(values), max(values)
    span = high - low or 1
    width = 180
    return " ".join(
        f"{round(index * width / max(1, len(values)-1), 1)},{round(42 - ((price-low) / span * 34), 1)}"
        for index, price in enumerate(values)
    )

def validate_prescription_upload(raw, extension):
    """Validate declared extension and real parsable image/PDF content before storage."""
    if not raw or len(raw) > app.config["MAX_CONTENT_LENGTH"]:
        raise ValueError("Prescription files must be between 1 byte and 5 MB.")
    extension = extension.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError("Upload a JPG, JPEG, PNG or PDF prescription.")
    signatures = {
        "jpg": b"\xff\xd8\xff", "jpeg": b"\xff\xd8\xff", "png": b"\x89PNG\r\n\x1a\n", "pdf": b"%PDF-",
    }
    if not raw.startswith(signatures[extension]):
        raise ValueError("The file contents do not match the selected prescription file type.")
    if extension == "pdf":
        try:
            import fitz
        except ImportError as exc:
            raise RuntimeError("PDF validation requires PyMuPDF. Complete the OCR installation first.") from exc
        try:
            document = fitz.open(stream=raw, filetype="pdf")
            if document.needs_pass or document.page_count < 1 or document.page_count > app.config["PRESCRIPTION_MAX_PAGES"]:
                raise ValueError("Use an unlocked PDF with between 1 and 10 pages.")
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("The PDF could not be safely read.") from exc
        finally:
            if "document" in locals():
                document.close()
        return "application/pdf"
    try:
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = 25_000_000
        image = Image.open(io.BytesIO(raw))
        image.verify()
    except Exception as exc:
        raise ValueError("The image could not be safely read.") from exc
    return "image/png" if extension == "png" else "image/jpeg"

def extract_prescription_text(path, mime_type):
    """Use local OCR only. No prescription file or text leaves this deployment."""
    try:
        if mime_type == "application/pdf":
            import fitz
            document = fitz.open(path)
            try:
                text = "\n".join(page.get_text("text") for page in document)
                if text.strip():
                    return text[:12000], "extracted"
                from PIL import Image
                import pytesseract
                pages = []
                for page in document:
                    pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                    pages.append(pytesseract.image_to_string(Image.open(io.BytesIO(pixmap.tobytes("png")))))
                return "\n".join(pages)[:12000], "extracted"
            finally:
                document.close()
        from PIL import Image
        import pytesseract
        return pytesseract.image_to_string(Image.open(path))[:12000], "extracted"
    except ImportError:
        return "", "needs_configuration"
    except Exception:
        # Avoid putting OCR output or sensitive document details into logs/flash text.
        return "", "failed"

def prescription_candidates(ocr_text):
    """Extract only literal readable tokens; every candidate still requires confirmation."""
    candidates = []
    ignored = {"prescription", "patient", "doctor", "date", "signature", "advice", "tablet", "capsule"}
    for source_line in ocr_text.splitlines():
        line = re.sub(r"^\s*(?:rx|\d+[.)-])\s*", "", source_line.strip(), flags=re.I)
        if len(line) < 3 or not re.search(r"[A-Za-z]", line) or line.lower() in ignored:
            continue
        strength_match = re.search(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|%|iu)(?:\s*\+\s*\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|%|iu))?\b", line, re.I)
        form_match = re.search(r"\b(tablet|tab|capsule|cap|syrup|cream|drops|injection|powder)\b", line, re.I)
        frequency_match = re.search(r"\b(?:od|bd|tds|qid|once daily|twice daily|three times daily|every \d+ hours)\b", line, re.I)
        duration_match = re.search(r"\b(?:for\s+)?\d+\s*(?:day|days|week|weeks|month|months)\b", line, re.I)
        quantity_match = re.search(r"\b(?:qty|quantity|#)\s*[:x-]?\s*(\d{1,3})\b", line, re.I)
        raw_name = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|%|iu)\b.*$", "", line, flags=re.I).strip(" -,:;")
        if len(raw_name) < 3:
            raw_name = line[:120]
        candidates.append({
            "raw_name": raw_name[:120], "brand_name": "", "strength": strength_match.group(0) if strength_match else "",
            "dosage_form": form_match.group(0).title() if form_match else "",
            "dosage_instructions": "", "frequency": frequency_match.group(0) if frequency_match else "",
            "duration": duration_match.group(0) if duration_match else "",
            "quantity": int(quantity_match.group(1)) if quantity_match else None,
        })
    return candidates[:20]

def pharmacy_is_simulated(db, pharmacy_id):
    row = db.execute("""SELECT u.email FROM pharmacies p JOIN users u ON u.id=p.owner_id
                      WHERE p.id=?""", (pharmacy_id,)).fetchone()
    return bool(row and row["email"].endswith(".invalid"))

def record_price_history(db, inventory_id, pharmacy_id, medicine_id, price, quantity):
    pharmacy = db.execute("SELECT verified FROM pharmacies WHERE id=?", (pharmacy_id,)).fetchone()
    cur = db.execute("""
        INSERT INTO medicine_price_history
        (inventory_id,pharmacy_id,medicine_id,price,quantity,is_verified,is_simulated,recorded_at)
        VALUES(?,?,?,?,?,?,?,?)
    """, (inventory_id, pharmacy_id, medicine_id, price, quantity,
          int(bool(pharmacy and pharmacy["verified"])), int(pharmacy_is_simulated(db, pharmacy_id)), now()))
    return cur.lastrowid

def msg91_configured():
    return bool(os.environ.get("MSG91_AUTHKEY") and os.environ.get("MSG91_FLOW_TEMPLATE_ID"))

def send_msg91_flow(phone, variables):
    """Submit an approved MSG91 Flow template; never expose credentials to a browser."""
    if not msg91_configured():
        return False, "SMS gateway is not configured.", ""
    payload = {
        "template_id": os.environ["MSG91_FLOW_TEMPLATE_ID"],
        "short_url": "0",
        "realTimeResponse": "1",
        "recipients": [{"mobiles": phone, **variables}],
    }
    request_data = json.dumps(payload).encode("utf-8")
    request_obj = urllib.request.Request(
        "https://control.msg91.com/api/v5/flow", data=request_data, method="POST",
        headers={"accept": "application/json", "content-type": "application/json", "authkey": os.environ["MSG91_AUTHKEY"]},
    )
    try:
        with urllib.request.urlopen(request_obj, timeout=10) as response:
            response_data = json.loads(response.read(4096).decode("utf-8", "replace") or "{}")
        message_id = str(response_data.get("request_id") or response_data.get("message") or "")[:180]
        return True, "", message_id
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError) as exc:
        return False, str(exc)[:300], ""

def queue_price_alerts(db, price_history_id):
    """Create one durable outbox record per eligible verified, non-demo price update."""
    history = db.execute("""
        SELECT h.*,p.city,m.name medicine_name FROM medicine_price_history h
        JOIN pharmacies p ON p.id=h.pharmacy_id JOIN medicines m ON m.id=h.medicine_id
        WHERE h.id=?
    """, (price_history_id,)).fetchone()
    if not history or not history["is_verified"] or history["is_simulated"] or history["quantity"] <= 0:
        return 0
    alerts = db.execute("""
        SELECT a.*,pref.phone,pref.phone_verified,pref.sms_consent FROM medicine_price_alerts a
        JOIN customer_notification_preferences pref ON pref.customer_id=a.customer_id
        WHERE a.medicine_id=? AND a.status='active' AND a.sms_enabled=1
          AND pref.phone_verified=1 AND pref.sms_consent=1
    """, (history["medicine_id"],)).fetchall()
    queued = 0
    for alert in alerts:
        if alert["locality"] and alert["locality"].lower() not in history["city"].lower():
            continue
        target_hit = alert["target_price"] is not None and history["price"] <= alert["target_price"]
        percentage_hit = bool(alert["drop_percentage"] and alert["baseline_price"] and
                              ((alert["baseline_price"] - history["price"]) / alert["baseline_price"] * 100 >= alert["drop_percentage"]))
        if not target_hit and not percentage_hit:
            continue
        if alert["last_notified_price"] is not None:
            if history["price"] >= alert["last_notified_price"] * 0.99:
                continue
            try:
                if datetime.now().astimezone() < datetime.fromisoformat(alert["last_notified_at"]) + timedelta(hours=alert["cooldown_hours"]):
                    continue
            except (TypeError, ValueError):
                pass
        cur = db.execute("""
            INSERT OR IGNORE INTO sms_notification_logs
            (alert_id,customer_id,medicine_id,pharmacy_id,price_history_id,destination_phone,status,created_at)
            VALUES(?,?,?,?,?,?,?,?)
        """, (alert["id"], alert["customer_id"], history["medicine_id"], history["pharmacy_id"],
              history["id"], alert["phone"], "queued" if msg91_configured() else "pending_configuration", now()))
        if cur.rowcount:
            db.execute("UPDATE medicine_price_alerts SET last_notified_price=?,last_notified_at=?,updated_at=? WHERE id=?",
                       (history["price"], now(), now(), alert["id"]))
            queued += 1
    return queued

def process_pending_sms(limit=20):
    """Send/retry durable outbox work. Run this from the dedicated deployed worker."""
    with get_db() as db:
        notifications = db.execute("""
            SELECT n.*,m.name medicine_name,p.name pharmacy_name,p.city FROM sms_notification_logs n
            JOIN medicines m ON m.id=n.medicine_id LEFT JOIN pharmacies p ON p.id=n.pharmacy_id
            WHERE n.status IN ('queued','retry','pending_configuration') ORDER BY n.id LIMIT ?
        """, (limit,)).fetchall()
        processed = 0
        for notification in notifications:
            if not msg91_configured():
                db.execute("UPDATE sms_notification_logs SET status='pending_configuration',last_error=? WHERE id=?",
                           ("MSG91 credentials or Flow template are not configured.", notification["id"]))
                continue
            variables = {
                os.environ.get("MSG91_VAR_MEDICINE", "VAR1"): notification["medicine_name"][:30],
                os.environ.get("MSG91_VAR_PRICE", "VAR2"): f"INR {notification['price_history_id'] and db.execute('SELECT price FROM medicine_price_history WHERE id=?', (notification['price_history_id'],)).fetchone()['price']:.2f}",
                os.environ.get("MSG91_VAR_PHARMACY", "VAR3"): (notification["pharmacy_name"] or "participating pharmacy")[:30],
                os.environ.get("MSG91_VAR_LOCALITY", "VAR4"): (notification["city"] or "your locality")[:30],
            }
            success, error, provider_id = send_msg91_flow(notification["destination_phone"], variables)
            attempts = notification["attempts"] + 1
            if success:
                db.execute("UPDATE sms_notification_logs SET status='sent',attempts=?,provider_message_id=?,last_error='',sent_at=? WHERE id=?",
                           (attempts, provider_id, now(), notification["id"]))
            else:
                status = "failed" if attempts >= app.config["SMS_MAX_ATTEMPTS"] else "retry"
                db.execute("UPDATE sms_notification_logs SET status=?,attempts=?,last_error=? WHERE id=?",
                           (status, attempts, error, notification["id"]))
            processed += 1
    return processed

app.jinja_env.globals["csrf_token"] = csrf_token
app.jinja_env.globals["money"] = money

CSS = """
:root{--green:#087f5b;--green2:#10a37f;--ink:#172b26;--muted:#71817b;--bg:#f4f8f6;--line:#e4ece8;--white:#fff;--red:#c0392b;--amber:#a96b08}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif}
a{color:inherit;text-decoration:none}button,input,select,textarea{font:inherit}.nav{height:72px;background:#fff;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 max(5%,calc((100% - 1180px)/2));position:sticky;top:0;z-index:5}
.brand{font-weight:850;font-size:23px;letter-spacing:-1px;color:var(--green);display:flex;gap:9px;align-items:center}.brand-mark{width:34px;height:34px;border-radius:11px;background:linear-gradient(135deg,#0b8d67,#28bd91);color:#fff;display:grid;place-items:center;font-size:19px}
.navlinks{display:flex;gap:20px;align-items:center;color:#53635d;font-size:14px}.navlinks a:hover{color:var(--green)}.wrap{max-width:1180px;margin:0 auto;padding:32px 22px 70px}
.hero{background:linear-gradient(120deg,#063f35,#087f5b 65%,#16a47d);border-radius:26px;padding:54px;color:#fff;display:grid;grid-template-columns:1.3fr .7fr;gap:24px;align-items:center;overflow:hidden;box-shadow:0 18px 45px #0b68451c}
.hero h1{font-size:clamp(34px,5vw,56px);line-height:1.05;letter-spacing:-2px;margin:12px 0}.hero p{font-size:17px;color:#d9f5e9;max-width:610px;line-height:1.7}.hero-art{font-size:115px;text-align:center;filter:drop-shadow(0 15px 18px #003e3155)}.eyebrow{font-size:12px;text-transform:uppercase;letter-spacing:1.7px;font-weight:800;color:#baf2dc}
.btn{border:0;border-radius:11px;padding:11px 17px;background:var(--green);color:#fff;font-weight:700;cursor:pointer;display:inline-flex;justify-content:center;align-items:center;gap:8px}.btn:hover{filter:brightness(.94);transform:translateY(-1px)}.btn-light{background:#fff;color:var(--green)}.btn-outline{background:#fff;color:var(--green);border:1px solid #b8d9cb}.btn-danger{background:#fff0ef;color:#b33b32}.btn-small{padding:8px 11px;font-size:13px}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:18px}.grid-2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}.card{background:#fff;border:1px solid var(--line);border-radius:18px;padding:22px;box-shadow:0 7px 22px #153d2c08}.card h3{margin:0 0 8px;font-size:17px}.muted{color:var(--muted)}.small{font-size:12px}.stat{font-size:30px;font-weight:850;letter-spacing:-1px;margin:6px 0}.stat-icon{width:42px;height:42px;border-radius:13px;background:#e8f7f0;display:grid;place-items:center;font-size:20px}
.section-head{display:flex;justify-content:space-between;align-items:end;gap:14px;margin:32px 0 16px}.section-head h2{margin:0;font-size:25px;letter-spacing:-.7px}.form-card{max-width:620px;margin:24px auto;background:#fff;padding:30px;border:1px solid var(--line);border-radius:22px;box-shadow:0 15px 45px #153d2c0c}
label{display:block;font-size:13px;font-weight:700;margin:14px 0 7px}input,select,textarea{width:100%;padding:12px 13px;border:1px solid #dce7e1;border-radius:10px;background:#fff;outline:none;color:var(--ink)}input:focus,select:focus,textarea:focus{border-color:#39a982;box-shadow:0 0 0 3px #10a37f18}textarea{min-height:90px;resize:vertical}.form-row{display:grid;grid-template-columns:1fr 1fr;gap:13px}
.table-wrap{overflow:auto;border:1px solid var(--line);border-radius:14px;background:#fff}table{width:100%;border-collapse:collapse;min-width:650px}th,td{text-align:left;padding:13px 15px;border-bottom:1px solid #edf1ee;font-size:13px}th{background:#f8fbf9;color:#62736b;font-size:11px;text-transform:uppercase;letter-spacing:.7px}tr:last-child td{border-bottom:0}
.badge{display:inline-block;border-radius:30px;padding:5px 9px;font-size:11px;font-weight:800;background:#edf3ef;color:#56645d}.good{background:#e4f7ed;color:#08784f}.warn{background:#fff4df;color:#99620a}.bad{background:#ffeded;color:#b33b32}.blue{background:#eaf2ff;color:#3563a8}
.flash{padding:12px 15px;border-radius:11px;margin:0 0 12px;background:#eaf7f0;color:#08784f;font-size:14px}.flash.warning{background:#fff4df;color:#93600b}.flash.error{background:#ffeded;color:#b33b32}
.searchbar{display:flex;gap:9px}.searchbar input{flex:1}.pharmacy-card{display:flex;justify-content:space-between;gap:15px;align-items:start}.pharmacy-card+.pharmacy-card{border-top:1px solid var(--line);padding-top:17px;margin-top:17px}
.empty{padding:35px;text-align:center;color:var(--muted)}.empty-icon{font-size:38px;margin-bottom:8px}.footer{text-align:center;color:#84918b;font-size:12px;padding:26px}
.back-row{margin:0 0 16px}.back-btn{background:#fff;color:var(--green);border:1px solid #cfe1d8;border-radius:10px;padding:9px 13px;font-weight:700;cursor:pointer}.chat-answer{white-space:pre-line;background:#f0faf5;border:1px solid #d6eee2;border-radius:14px;padding:16px;line-height:1.65}.premium{background:linear-gradient(120deg,#34205f,#7953c8);color:#fff}.premium p{color:#eee6ff}.pill{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:30px;padding:7px 11px;font-size:12px;color:#5d6c65}
@media(max-width:800px){.hero{grid-template-columns:1fr;padding:34px}.hero-art{display:none}.grid{grid-template-columns:1fr 1fr}.navlinks{gap:10px}.navlinks .hide-mobile{display:none}}
@media(max-width:560px){.wrap{padding:20px 14px 50px}.nav{padding:0 14px;height:64px}.brand{font-size:20px}.grid,.grid-2,.form-row{grid-template-columns:1fr}.hero{border-radius:18px;padding:28px 22px}.hero h1{font-size:37px}.section-head{align-items:start;flex-direction:column}.form-card{padding:22px 17px}.searchbar{flex-direction:column}}
"""

BASE = r"""
<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ title }} · MediFind</title><style>{{ css|safe }}</style></head><body>
<nav class="nav"><a class="brand" href="{{ url_for('home') }}"><span class="brand-mark">✚</span>MediFind</a>
<div class="navlinks">
{% if user %}
<a href="{{ url_for('dashboard') }}">Dashboard</a>
{% if user.role == 'customer' %}<a href="{{ url_for('search') }}">Find medicine</a><a href="{{ url_for('basket') }}">Basket</a><a href="{{ url_for('premium') }}">Premium</a><a href="{{ url_for('health_assistant') }}">Health assistant</a>{% endif %}
{% if user.role == 'pharmacy' %}<a href="{{ url_for('inventory') }}">Inventory</a><a href="{{ url_for('pharmacy_basket_requests') }}">Basket requests</a><a href="{{ url_for('pharmacy_enquiries') }}">Enquiries</a>{% endif %}
{% if user.role == 'admin' %}<a href="{{ url_for('admin_dashboard') }}">Admin</a>{% endif %}
<span class="hide-mobile">{{ user.name }}</span><a class="btn btn-small" href="{{ url_for('logout') }}">Log out</a>
{% else %}<a href="{{ url_for('login') }}">Log in</a><a class="btn btn-small" href="{{ url_for('register') }}">Get started</a>{% endif %}
</div></nav>
<main class="wrap">
<div class="back-row"><button class="back-btn" type="button" onclick="if(history.length>1){history.back()}else{location.href='{{ url_for('dashboard') if user else url_for('home') }}'}">← Back</button></div>
{% with messages = get_flashed_messages(with_categories=true) %}{% for category,message in messages %}<div class="flash {{ category }}">{{ message }}</div>{% endfor %}{% endwith %}
{{ content|safe }}
</main><script>function mfBack(){if(history.length>1){history.back()}else{location.href="/"}}</script><div class="footer">MediFind · Medicine availability discovery platform · Always confirm stock and price with the pharmacy.</div>
</body></html>
"""

def page(title, template, **context):
    inner = render_template_string(template, **context)
    return render_template_string(BASE, title=title, content=inner, css=CSS, user=current_user())

HOME = r"""
<section class="hero"><div><div class="eyebrow">A smarter way to find medicines</div><h1>Find your medicine.<br>Find your pharmacy.</h1>
<p>Search medicine availability across participating pharmacies before you travel. Compare reported stock, check update times and contact the pharmacy directly.</p>
<a class="btn btn-light" href="{{ url_for('search') }}">Search medicines →</a> <a class="btn" style="background:#ffffff20;border:1px solid #ffffff55" href="{{ url_for('register') }}">Join MediFind</a></div><div class="hero-art">💊</div></section>
<div class="section-head"><div><h2>How MediFind helps</h2><div class="muted">A simple connection between customers and local pharmacies.</div></div></div>
<div class="grid">
<div class="card"><div class="stat-icon">🔎</div><h3>Search once</h3><p class="muted">Find matching medicine listings by name, ingredient, strength or form.</p></div>
<div class="card"><div class="stat-icon">🏪</div><h3>Compare pharmacies</h3><p class="muted">See participating pharmacies, listed prices and reported stock quantities.</p></div>
<div class="card"><div class="stat-icon">🕒</div><h3>Check freshness</h3><p class="muted">See when stock was last updated and contact the pharmacy to confirm.</p></div>
</div>
<div class="section-head"><div><h2>Get started</h2><div class="muted">Choose the account that matches how you use MediFind.</div></div></div>
<div class="grid-2"><div class="card"><h3>🙋 I'm looking for medicine</h3><p class="muted">Search listings, contact pharmacies and request medicines that are not currently listed.</p><a class="btn" href="{{ url_for('register', role='customer') }}">Create customer account</a></div>
<div class="card"><h3>🏥 I manage a pharmacy</h3><p class="muted">Register your pharmacy, maintain inventory and respond to customer enquiries.</p><a class="btn btn-outline" href="{{ url_for('register', role='pharmacy') }}">Register pharmacy</a></div></div>
"""

REGISTER = r"""
<div class="form-card"><div class="eyebrow" style="color:#0b8c65">Join MediFind</div><h1 style="margin:7px 0">Create your account</h1><p class="muted">Choose the account type that fits you.</p>
<form method="post"><input type="hidden" name="_csrf" value="{{ csrf_token() }}">
<label>Full name / Contact person</label><input name="name" required maxlength="100" placeholder="Your name">
<label>Email address</label><input type="email" name="email" required maxlength="120" placeholder="you@example.com">
<label>Password (minimum 8 characters)</label><input type="password" name="password" required minlength="8">
<label>Account type</label><select name="role" id="role" onchange="document.getElementById('pharmacy-fields').style.display=this.value==='pharmacy'?'block':'none'">
<option value="customer" {% if selected_role=='customer' %}selected{% endif %}>Customer</option><option value="pharmacy" {% if selected_role=='pharmacy' %}selected{% endif %}>Pharmacy</option></select>
<div id="pharmacy-fields" style="display:{{ 'block' if selected_role=='pharmacy' else 'none' }}">
<label>Pharmacy name</label><input name="pharmacy_name" maxlength="150" placeholder="Pharmacy name">
<label>Street address</label><input name="address" maxlength="250" placeholder="Shop address">
<div class="form-row"><div><label>City / Area</label><input name="city" maxlength="100" placeholder="Bengaluru"></div><div><label>Phone</label><input name="phone" maxlength="20" placeholder="Contact number"></div></div>
</div><button class="btn" style="width:100%;margin-top:20px">Create account</button></form>
<p class="muted small">Already registered? <a style="color:#087f5b;font-weight:700" href="{{ url_for('login') }}">Log in</a></p></div>
"""

LOGIN = r"""
<div class="form-card"><div class="eyebrow" style="color:#0b8c65">Welcome back</div><h1 style="margin:7px 0">Log in to MediFind</h1><p class="muted">Access your medicine search or pharmacy workspace.</p>
<form method="post"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label>Email address</label><input type="email" name="email" required><label>Password</label><input type="password" name="password" required><button class="btn" style="width:100%;margin-top:20px">Log in</button></form>
<p class="muted small">New to MediFind? <a style="color:#087f5b;font-weight:700" href="{{ url_for('register') }}">Create an account</a></p></div>
"""

SEARCH = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Medicine discovery</div><h2>Find medicine availability</h2><div class="muted">Compare the lowest listed prices first. All preloaded pharmacies, prices and stock are illustrative demo data — confirm real availability directly.</div></div></div>
<form class="card" method="get" action="{{ url_for('search') }}"><div class="form-row"><div><label>Medicine name or ingredient</label><input name="q" value="{{ q }}" placeholder="e.g. Paracetamol"></div><div><label>City / area (optional)</label><input name="city" value="{{ city }}" placeholder="e.g. Bengaluru"></div></div><button class="btn" style="margin-top:15px">Search medicines</button></form>
{% if q %}
<div class="section-head"><div><h2>Search results</h2><div class="muted">{{ results|length }} matching listing(s) for “{{ q }}”</div></div></div>
{% if results %}<div class="card">
{% for r in results %}<div class="pharmacy-card"><div><h3>{{ r.medicine_name }} <span class="muted" style="font-weight:500">{{ r.strength }} {{ r.form }}</span></h3><strong>{{ r.pharmacy_name }}</strong><div class="muted small">{{ r.address }}, {{ r.city }}</div><div class="small" style="margin-top:8px">Ingredient: {{ r.ingredient or 'Not specified' }} · {{ r.category or 'Uncategorised' }}</div><div class="small muted">Updated: {{ r.updated_at|replace('T',' ') }}</div>
{% if r.age_hours < 24 %}<span class="badge good">Recently updated</span>{% elif r.age_hours < 72 %}<span class="badge warn">Update is ageing</span>{% else %}<span class="badge bad">Unverified – stale listing</span>{% endif %}
</div><div style="text-align:right;min-width:115px"><div class="stat" style="font-size:21px">{{ money(r.price) }}</div>{% if premium_active %}<div class="small" style="color:#087f5b;font-weight:800">Plus price: {{ money(r.price * 0.95) }} (5% demo offer)</div>{% endif %}{% if r.quantity > 0 and r.age_hours < 72 %}<span class="badge good">{{ r.quantity }} reported</span>{% elif r.quantity > 0 %}<span class="badge warn">Old stock data</span>{% else %}<span class="badge bad">Out of stock</span>{% endif %}
 {% if user and user.role=='customer' %}<form method="post" action="{{ url_for('basket_add') }}" style="margin-top:10px"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><input type="hidden" name="medicine_id" value="{{ r.medicine_id }}"><input type="hidden" name="next" value="search"><input type="number" name="quantity" min="1" max="999" value="1" aria-label="Quantity" style="width:62px;padding:7px"><button class="btn btn-small">Add to basket</button></form><form method="post" action="{{ url_for('enquiry', inventory_id=r.inventory_id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn btn-small btn-outline" style="margin-top:7px">Ask pharmacy</button></form>{% else %}<a class="btn btn-small" style="margin-top:10px" href="tel:{{ r.phone }}">Call pharmacy</a>{% endif %}
<div class="small muted" style="margin-top:5px">{{ r.phone }}</div></div></div>{% endfor %}</div>
{% else %}<div class="card empty"><div class="empty-icon">🔍</div><h3>No matching listings found</h3><p>Try another spelling or submit a medicine request.</p></div>{% endif %}
{% if user and user.role=='customer' %}<div class="card" style="margin-top:18px"><h3>Can't find your medicine?</h3><form method="post" action="{{ url_for('medicine_request') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><div class="form-row"><div><label>Medicine name</label><input name="medicine_name" required value="{{ q }}"></div><div><label>Strength (optional)</label><input name="strength" placeholder="e.g. 500 mg"></div></div><label>City / area</label><input name="request_city" value="{{ city }}" placeholder="Your area"><label>Additional details (optional)</label><textarea name="notes" maxlength="500" placeholder="Any useful details"></textarea><button class="btn" style="margin-top:12px">Submit medicine request</button></form></div>{% endif %}
{% endif %}
"""

BASKET = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Medicine Basket Intelligence</div><h2>Your medicine basket</h2><div class="muted">Compare exact strength and dosage-form matches only. Listed stock and prices remain estimates until a pharmacist verifies them.</div></div><a class="btn" href="{{ url_for('search') }}">Find medicine</a></div>
<div class="card"><form method="get" action="{{ url_for('basket') }}"><div class="form-row"><div><label>Fulfilment preference</label><select name="fulfillment" onchange="this.form.submit()"><option value="pickup" {% if fulfillment_method=='pickup' %}selected{% endif %}>Pickup</option><option value="delivery" {% if fulfillment_method=='delivery' %}selected{% endif %}>Delivery</option></select></div><div><label>Comparison basis</label><div class="pill" style="margin-top:7px">{{ 'Delivery charges included where configured' if fulfillment_method=='delivery' else 'Pickup only; no delivery charge added' }}</div></div></div><noscript><button class="btn btn-small" style="margin-top:10px">Update comparison</button></noscript></form></div>
<div class="grid-2" style="margin-top:18px"><div class="card"><h3>Add a medicine manually</h3><p class="muted small">Choose an exact catalogue medicine for a prescription entry. This does not interpret a prescription or authorize a substitution.</p><form method="post" action="{{ url_for('basket_add') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><input type="hidden" name="source" value="manual"><label>Medicine, strength and form</label><select name="medicine_id" required><option value="">Choose exact medicine</option>{% for medicine in catalog_medicines %}<option value="{{ medicine.id }}">{{ medicine.name }} - {{ medicine.strength }} {{ medicine.form }}</option>{% endfor %}</select><label>Required quantity</label><input type="number" name="quantity" min="1" max="999" value="1" required><button class="btn btn-small" style="margin-top:12px">Add to basket</button></form></div><div class="card"><h3>Prescription safety</h3><p class="muted small">Entries are marked unverified until a pharmacist confirms stock, the final price, and suitability to dispense. Prescription file upload is not offered because this project does not yet have a protected upload workflow.</p><span class="badge warn">No automatic substitutions</span></div></div>
{% if basket_items %}
<div class="section-head"><div><h2>Selected medicines</h2><div class="muted">{{ basket_items|length }} exact medicine {{ 'entry' if basket_items|length==1 else 'entries' }}</div></div>{% if comparison.lowest %}<div class="stat" style="font-size:22px">From {{ money(comparison.lowest.total) }}</div>{% endif %}</div>
<div class="grid-2">{% for item in basket_items %}<div class="card"><div style="display:flex;justify-content:space-between;gap:12px"><div><h3>{{ item.name }}</h3><div class="muted small">{{ item.ingredient or 'Ingredient not specified' }} - {{ item.strength }} {{ item.form }}</div></div><span class="badge warn">{{ 'Manual entry' if item.source=='manual' else 'Selected from catalogue' }}</span></div><p class="small muted">Requires pharmacist verification before dispensing.</p><div style="display:flex;gap:8px;align-items:end;flex-wrap:wrap"><form method="post" action="{{ url_for('basket_update', item_id=item.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label>Quantity</label><input type="number" name="quantity" min="1" max="999" value="{{ item.quantity }}" style="width:88px"><button class="btn btn-small" style="margin-top:8px">Update</button></form><form method="post" action="{{ url_for('basket_remove', item_id=item.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn btn-small btn-danger">Remove</button></form></div></div>{% endfor %}</div>

<div class="section-head"><div><h2>Pharmacy comparison</h2><div class="muted">Availability requires enough reported units for the requested quantity.</div></div></div>
{% if comparison.unavailable %}<div class="flash warning"><strong>Unavailable for {{ fulfillment_method }}:</strong> {% for item in comparison.unavailable %}{{ item.name }} {{ item.strength }} {{ item.form }} ({{ item.quantity }}){{ ', ' if not loop.last else '' }}{% endfor %}. No participating pharmacy currently reports sufficient matching stock.</div>{% endif %}
{% if comparison.limited %}<div class="flash warning">The comparison used the 12 strongest participating pharmacy candidates to keep this request responsive.</div>{% endif %}
{% if comparison.pharmacies %}<div class="table-wrap"><table><tr><th>Pharmacy</th><th>Basket coverage</th><th>Medicine availability / listed price</th><th>Stock update</th></tr>{% for pharmacy in comparison.pharmacies %}<tr><td><strong>{{ pharmacy.name }}</strong><div class="small muted">{{ pharmacy.city }}{% if fulfillment_method=='delivery' %} - Delivery {{ money(pharmacy.delivery_charge or 0) }}{% endif %}</div></td><td><span class="badge {{ 'good' if pharmacy.covered_count==basket_items|length else 'warn' }}">{{ pharmacy.covered_count }}/{{ basket_items|length }} items</span></td><td>{% for item in pharmacy.summary_items %}<div class="small"><span class="badge {{ 'good' if item.available else 'bad' }}">{{ 'Available' if item.available else 'Not enough stock' }}</span> {{ item.name }} {{ item.strength }} - {% if item.price is not none %}{{ money(item.price) }} x {{ item.requested_quantity }} ({{ item.listed_quantity }} reported){% else %}No matching listing{% endif %}</div>{% endfor %}</td><td>{% for item in pharmacy.summary_items %}<div class="small muted">{% if item.updated_at %}{{ item.updated_at[:16].replace('T',' ') }}{% else %}No listing{% endif %}</div>{% endfor %}</td></tr>{% endfor %}</table></div>{% else %}<div class="card empty"><h3>No participating {{ fulfillment_method }} listings</h3><p>Try pickup, or ask pharmacies to configure and update their inventory.</p></div>{% endif %}

<div class="section-head"><div><h2>Recommendations</h2><div class="muted">Prices are estimates; sending a request never reserves inventory or creates a confirmed order.</div></div></div>
<div class="grid">{% for key,title,description,plan in recommendations %}<div class="card"><div class="eyebrow" style="color:#0b8c65">{{ title }}</div><h3 style="margin-top:7px">{% if plan %}{{ money(plan.total) }}{% else %}Not currently possible{% endif %}</h3><p class="muted small">{{ description }}</p>{% if plan %}<div class="small"><strong>{{ plan.pharmacy_names|join(', ') }}</strong><br>{{ plan.covered_count }}/{{ basket_items|length }} medicines - {{ plan.pharmacy_ids|length }} {{ 'pharmacy' if plan.pharmacy_ids|length==1 else 'pharmacies' }} required{% if fulfillment_method=='delivery' %}<br>Delivery: {{ money(plan.delivery_total) }}{% endif %}</div><ul class="small" style="padding-left:18px">{% for line in plan.assignments %}<li>{{ line.medicine_name }} {{ line.strength }}: {{ line.quantity }} x {{ money(line.unit_price) }} from {{ line.pharmacy_name }}</li>{% endfor %}</ul>{% if plan.complete %}<form method="post" action="{{ url_for('basket_request') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><input type="hidden" name="recommendation" value="{{ key }}"><input type="hidden" name="fulfillment_method" value="{{ fulfillment_method }}"><input type="hidden" name="submission_token" value="{{ submission_token }}">{% if fulfillment_method=='delivery' %}<label>Delivery address</label><textarea name="delivery_address" maxlength="250" required placeholder="Address shared only with assigned pharmacies after acceptance"></textarea>{% endif %}<button class="btn btn-small" style="margin-top:10px">Send basket request</button></form>{% else %}<span class="badge warn">Partial coverage only</span>{% endif %}{% else %}<p class="small muted">There is no complete matching-stock plan for this basket. Review the unavailable medicines above.</p>{% endif %}</div>{% endfor %}</div>
{% if recent_groups %}<div class="section-head"><div><h2>Recent basket requests</h2></div></div><div class="table-wrap"><table><tr><th>Submitted</th><th>Method</th><th>Pharmacies</th><th>Status</th></tr>{% for group in recent_groups %}<tr><td>{{ group.created_at[:16].replace('T',' ') }}</td><td>{{ group.fulfillment_method|title }}</td><td>{{ group.pharmacy_count }}</td><td><span class="badge {{ 'good' if group.status in ['Accepted','Ready','Fulfilled'] else ('bad' if group.status=='Needs customer review' else 'warn') }}">{{ group.status }}</span></td></tr>{% endfor %}</table></div>{% endif %}
{% else %}<div class="card empty" style="margin-top:18px"><div class="empty-icon">Basket</div><h3>Your basket is empty</h3><p>Search for a medicine and add an exact strength and form, or use the manual catalogue entry above.</p><a class="btn" href="{{ url_for('search') }}">Search medicines</a></div>{% endif %}
"""

CUSTOMER = r"""
<div class="card" style="margin-bottom:18px"><div style="display:flex;justify-content:space-between;gap:16px;align-items:center"><div><div class="eyebrow" style="color:#0b8c65">Medicine Basket Intelligence</div><h3 style="margin:7px 0">Compare your complete medicine list</h3><div class="muted">{{ basket_count }} medicine {{ 'item' if basket_count==1 else 'items' }} in your basket. Compare single and multi-pharmacy fulfilment without reserving stock.</div></div><a class="btn" href="{{ url_for('basket') }}">Open basket</a></div></div>
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Customer workspace</div><h2>Hello, {{ user.name }} 👋</h2><div class="muted">Search medicine listings and manage your enquiries.</div></div><a class="btn" href="{{ url_for('search') }}">＋ Find medicine</a></div>
<div class="grid"><div class="card"><div class="muted small">My enquiries</div><div class="stat">{{ enquiry_count }}</div><div class="muted small">Questions sent to pharmacies</div></div><div class="card"><div class="muted small">Medicine requests</div><div class="stat">{{ request_count }}</div><div class="muted small">Requests submitted by you</div></div><div class="card"><div class="muted small">Quick action</div><div style="margin:12px 0">Search current reported stock</div><a class="btn btn-small" href="{{ url_for('search') }}">Search now →</a></div></div>
<div class="grid-2" style="margin-top:18px"><div class="card premium"><div class="eyebrow">✨ MediFind Plus</div><h2 style="margin:8px 0">Premium customer experience</h2><p>Demo membership perks: priority enquiry handling, delivery-priority flag at participating pharmacies, and member-only offer tags.</p><a class="btn btn-light" href="{{ url_for('premium') }}">{{ 'View membership' if premium_active else 'Explore Premium' }}</a></div><div class="card"><div class="stat-icon">🤖</div><h3>Health information assistant</h3><p class="muted">Describe a symptom to receive general health information, safety guidance and advice on when to seek professional care. It does not prescribe medicines.</p><a class="btn btn-outline" href="{{ url_for('health_assistant') }}">Open assistant →</a></div></div>
<div class="section-head"><div><h2>Recent enquiries</h2></div></div>
{% if enquiries %}<div class="table-wrap"><table><tr><th>Pharmacy</th><th>Medicine</th><th>Status</th><th>Response</th><th>Date</th></tr>{% for e in enquiries %}<tr><td>{{ e.pharmacy_name }}</td><td>{{ e.medicine_name }}</td><td><span class="badge {{ 'good' if e.status=='Responded' else 'warn' }}">{{ e.status }}</span></td><td>{{ e.response or 'Awaiting response' }}</td><td>{{ e.created_at[:10] }}</td></tr>{% endfor %}</table></div>{% else %}<div class="card empty">No enquiries yet. Search for a medicine and contact a pharmacy.</div>{% endif %}
<div class="section-head"><div><h2>My medicine requests</h2></div></div>
{% if requests %}<div class="table-wrap"><table><tr><th>Medicine</th><th>Strength</th><th>Area</th><th>Status</th><th>Date</th></tr>{% for r in requests %}<tr><td>{{ r.medicine_name }}</td><td>{{ r.strength }}</td><td>{{ r.city }}</td><td><span class="badge">{{ r.status }}</span></td><td>{{ r.created_at[:10] }}</td></tr>{% endfor %}</table></div>{% else %}<div class="card empty">No medicine requests submitted.</div>{% endif %}
"""

PHARMACY = r"""
<div class="card" style="margin-bottom:18px"><div style="display:flex;justify-content:space-between;gap:16px;align-items:center"><div><div class="eyebrow" style="color:#0b8c65">Basket Order Requests</div><h3 style="margin:7px 0">{{ basket_pending }} request{{ '' if basket_pending==1 else 's' }} awaiting review</h3><div class="muted">Confirm actual stock and final prices before accepting. Basket comparison never reserves your inventory.</div></div><a class="btn" href="{{ url_for('pharmacy_basket_requests') }}">Review requests</a></div></div>
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Pharmacy workspace</div><h2>{{ pharmacy.name }}</h2><div class="muted">{{ pharmacy.address }}, {{ pharmacy.city }} · {{ pharmacy.phone }}</div></div><span class="badge {{ 'good' if pharmacy.verified else 'warn' }}">{{ 'Verified pharmacy' if pharmacy.verified else 'Awaiting admin verification' }}</span></div>
{% if not pharmacy.verified %}<div class="flash warning">Your pharmacy profile is awaiting administrator verification. Your listings will not appear in customer search until approved.</div>{% endif %}
<div class="grid"><div class="card"><div class="muted small">Inventory items</div><div class="stat">{{ inventory|length }}</div></div><div class="card"><div class="muted small">Low stock</div><div class="stat">{{ low_stock }}</div><div class="muted small">Quantity 5 or below</div></div><div class="card"><div class="muted small">Pending enquiries</div><div class="stat">{{ pending }}</div></div></div>
<div class="section-head"><div><h2>Fulfilment options</h2><div class="muted">These settings control whether basket comparisons can include your pharmacy for pickup or delivery.</div></div></div>
<div class="card"><form method="post" action="{{ url_for('save_delivery_settings') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><div class="form-row"><div><label><input type="checkbox" name="pickup_available" value="1" {% if pharmacy.pickup_available %}checked{% endif %} style="width:auto"> Pickup available</label><label><input type="checkbox" name="delivery_available" value="1" {% if pharmacy.delivery_available %}checked{% endif %} style="width:auto"> Delivery available</label></div><div><label>Delivery charge (INR)</label><input type="number" name="delivery_charge" min="0" step="0.01" value="{{ pharmacy.delivery_charge if pharmacy.delivery_charge is not none else '' }}" placeholder="Required when delivery is enabled"></div></div><button class="btn btn-small" style="margin-top:10px">Save fulfilment settings</button></form></div>
<div class="section-head"><div><h2>Add or update inventory</h2><div class="muted">Use the same name, strength and form to update an existing listing.</div></div></div>
<div class="card"><form method="post" action="{{ url_for('save_inventory') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}">
<div class="form-row"><div><label>Medicine name *</label><input name="name" required placeholder="e.g. Paracetamol"></div><div><label>Active ingredient</label><input name="ingredient" placeholder="e.g. Paracetamol"></div></div>
<div class="form-row"><div><label>Strength *</label><input name="strength" required placeholder="e.g. 500 mg"></div><div><label>Dosage form *</label><select name="form" required><option value="">Choose form</option><option>Tablet</option><option>Capsule</option><option>Syrup</option><option>Injection</option><option>Powder</option><option>Cream</option><option>Drops</option><option>Other</option></select></div></div>
<div class="form-row"><div><label>Category</label><input name="category" placeholder="e.g. Pain relief"></div><div><label>Quantity *</label><input type="number" name="quantity" min="0" required></div></div>
<label>Listed price (₹) *</label><input type="number" name="price" min="0.01" step="0.01" required><button class="btn" style="margin-top:16px">Save inventory</button></form></div>
<div class="section-head"><div><h2>Your inventory</h2></div></div>
{% if inventory %}<div class="table-wrap"><table><tr><th>Medicine</th><th>Strength / Form</th><th>Quantity</th><th>Price</th><th>Last updated</th></tr>{% for i in inventory %}<tr><td>{{ i.name }}</td><td>{{ i.strength }} / {{ i.form }}</td><td><span class="badge {{ 'bad' if i.quantity==0 else ('warn' if i.quantity<=5 else 'good') }}">{{ i.quantity }}</span></td><td>{{ money(i.price) }}</td><td>{{ i.updated_at[:16].replace('T',' ') }}</td></tr>{% endfor %}</table></div>{% else %}<div class="card empty">Your inventory is empty. Add your first medicine above.</div>{% endif %}
"""

ENQUIRIES = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Customer communication</div><h2>Customer enquiries</h2><div class="muted">Respond to availability questions from customers.</div></div></div>
{% if enquiries %}<div class="grid-2">{% for e in enquiries %}<div class="card"><div style="display:flex;justify-content:space-between;gap:10px"><h3>{{ e.medicine_name }} {{ e.strength }}</h3><span class="badge {{ 'good' if e.status=='Responded' else 'warn' }}">{{ e.status }}</span></div><p class="muted small">From {{ e.customer_name }} · {{ e.created_at[:16].replace('T',' ') }}</p>{% if e.message.startswith('[PREMIUM PRIORITY') %}<span class="badge blue">✨ Premium priority</span>{% endif %}<p>{{ e.message }}</p>{% if e.response %}<div class="flash">Your response: {{ e.response }}</div>{% endif %}<form method="post" action="{{ url_for('respond_enquiry', enquiry_id=e.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label>Response to customer</label><textarea name="response" required maxlength="500" placeholder="Confirm availability, price or other details">{{ e.response }}</textarea><button class="btn btn-small" style="margin-top:10px">Send response</button></form></div>{% endfor %}</div>{% else %}<div class="card empty">No customer enquiries yet.</div>{% endif %}
"""

BASKET_REQUESTS = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Basket Order Requests</div><h2>Incoming basket requests</h2><div class="muted">Confirm actual availability and your final unit price. No stock is reserved or deducted by this screen.</div></div><a class="btn btn-outline" href="{{ url_for('inventory') }}">Inventory</a></div>
{% if basket_requests %}<div class="grid-2">{% for br in basket_requests %}<div class="card"><div style="display:flex;justify-content:space-between;gap:10px"><div><h3>Request #{{ br.id }}</h3><div class="small muted">{{ br.created_at[:16].replace('T',' ') }} - {{ br.fulfillment_method|title }}</div></div><span class="badge {{ 'good' if br.status in ['Accepted','Ready','Fulfilled'] else ('bad' if br.status in ['Rejected','Needs customer review'] else 'warn') }}">{{ br.status }}</span></div>{% if br.show_customer %}<p class="small"><strong>Customer:</strong> {{ br.customer_name }}{% if br.fulfillment_method=='delivery' and br.delivery_address %}<br><strong>Delivery address:</strong> {{ br.delivery_address }}{% endif %}</p>{% else %}<p class="small muted">Customer identity and delivery details are withheld until you accept the request.</p>{% endif %}<form method="post" action="{{ url_for('respond_basket_request', request_id=br.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><div class="table-wrap"><table><tr><th>Medicine</th><th>Requested</th><th>Actual available</th><th>Final unit price</th></tr>{% for item in br.lines %}<tr><td>{{ item.name }}<div class="small muted">{{ item.strength }} {{ item.form }}{% if item.status!='Pending' %} - {{ item.status }}{% endif %}</div></td><td>{{ item.requested_quantity }}</td><td>{% if br.can_verify %}<input type="number" name="available_{{ item.id }}" min="0" max="{{ item.requested_quantity }}" value="{{ item.available_quantity if item.available_quantity is not none else item.requested_quantity }}" required>{% else %}{{ item.available_quantity if item.available_quantity is not none else 'Not confirmed' }}{% endif %}</td><td>{% if br.can_verify %}<input type="number" name="price_{{ item.id }}" min="0.01" step="0.01" value="{{ item.final_price if item.final_price is not none else '' }}" required>{% else %}{% if item.final_price is not none %}{{ money(item.final_price) }}{% else %}Not confirmed{% endif %}{% endif %}</td></tr>{% endfor %}</table></div>{% if br.can_verify %}<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:12px"><button class="btn btn-small btn-outline" name="action" value="confirm">Confirm stock and price</button><button class="btn btn-small" name="action" value="accept">Accept if all available</button><button class="btn btn-small btn-danger" name="action" value="reject">Reject request</button></div>{% elif br.status=='Accepted' %}<button class="btn btn-small" style="margin-top:12px" name="action" value="ready">Mark ready</button>{% elif br.status=='Ready' %}<button class="btn btn-small" style="margin-top:12px" name="action" value="fulfilled">Mark fulfilled</button>{% endif %}</form></div>{% endfor %}</div>{% else %}<div class="card empty"><div class="empty-icon">Requests</div><h3>No basket requests yet</h3><p>Customer basket requests assigned to this pharmacy will appear here.</p></div>{% endif %}
"""

ADMIN = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Platform administration</div><h2>Admin overview</h2><div class="muted">Review pharmacy registrations and monitor platform activity.</div></div></div>
<div class="grid"><div class="card"><div class="muted small">Registered users</div><div class="stat">{{ users }}</div></div><div class="card"><div class="muted small">Pharmacies</div><div class="stat">{{ pharmacies|length }}</div></div><div class="card"><div class="muted small">Inventory listings</div><div class="stat">{{ listings }}</div></div></div>
<div class="section-head"><div><h2>Pharmacy verification</h2><div class="muted">Only verified pharmacies appear in customer search.</div></div></div>
{% if pharmacies %}<div class="table-wrap"><table><tr><th>Pharmacy</th><th>Location</th><th>Contact</th><th>Owner email</th><th>Status</th><th>Action</th></tr>{% for p in pharmacies %}<tr><td>{{ p.name }}</td><td>{{ p.address }}, {{ p.city }}</td><td>{{ p.phone }}</td><td>{{ p.email }}</td><td><span class="badge {{ 'good' if p.verified else 'warn' }}">{{ 'Verified' if p.verified else 'Pending' }}</span></td><td>{% if not p.verified %}<form method="post" action="{{ url_for('verify_pharmacy', pharmacy_id=p.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn btn-small">Verify</button></form>{% else %}—{% endif %}</td></tr>{% endfor %}</table></div>{% else %}<div class="card empty">No pharmacies registered yet.</div>{% endif %}
"""


PREMIUM = r"""
<div class="card premium"><div class="eyebrow">✨ MediFind Plus</div><h1 style="margin:8px 0">A little more care. A lot more convenience.</h1><p>Illustrative membership for the project demo. Benefits depend on participating pharmacies and local delivery coverage.</p><div class="grid-2"><div><h3>🚀 Priority delivery requests</h3><p>Premium orders can be marked for priority handling by participating pharmacies. Delivery timing is confirmed by the pharmacy.</p></div><div><h3>🏷️ Member offers</h3><p>Demo offer: 5% off eligible listed items, subject to pharmacy participation and applicable terms.</p></div><div><h3>⚡ Faster enquiry handling</h3><p>Premium enquiries receive a priority label in this prototype.</p></div><div><h3>💚 Premium support</h3><p>Dedicated membership status and access to member-only offer labels.</p></div></div></div>
<div class="card" style="margin-top:18px"><h2>{{ 'Your Premium membership is active' if active else 'Unlock MediFind Plus' }}</h2><p class="muted">{{ ('Active until ' ~ until[:10]) if active else 'Activate the demo membership for 30 days. No real payment is collected.' }}</p>{% if not active %}<form method="post"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn">Activate demo Premium · ₹99 / 30 days</button></form>{% else %}<span class="badge good">Premium active</span>{% endif %}<p class="small muted" style="margin-top:12px">Academic prototype only: payment is simulated. Discounts and delivery speed are not guaranteed real-world services.</p></div>
"""

HEALTH_ASSISTANT = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">🤖 Health information assistant</div><h2>Tell me what you're experiencing</h2><div class="muted">Get general guidance and safety information — not a diagnosis or prescription.</div></div></div>
<div class="card"><form method="post"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label>Describe your symptoms</label><textarea name="symptoms" required maxlength="1200" placeholder="Example: I have had a mild headache since this morning..."></textarea><button class="btn" style="margin-top:12px">Get general guidance</button></form></div>
{% if answer %}<div class="card" style="margin-top:18px"><h3>Assistant response</h3><div class="chat-answer">{{ answer }}</div></div>{% endif %}
<div class="card" style="margin-top:18px"><h3>Important safety note</h3><p class="muted">This prototype does not diagnose illness, recommend or select medicines, calculate doses, or check drug interactions. For medicine choices, consult a registered doctor or pharmacist who can consider your age, medical history, allergies, pregnancy status and current medicines. For severe or rapidly worsening symptoms, seek urgent medical care.</p></div>
"""

@app.template_filter("unused")
def unused_filter(value):
    return value

@app.route("/")
def home():
    return page("Home", HOME)

@app.route("/register", methods=["GET", "POST"])
def register():
    selected_role = request.args.get("role", "customer")
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        role = request.form.get("role", "customer")
        if role not in ("customer", "pharmacy"):
            flash("Invalid account type.", "error")
            return redirect(url_for("register"))
        if not name or not email or len(password) < 8:
            flash("Enter all required details. Password must be at least 8 characters.", "error")
            return redirect(url_for("register", role=role))
        try:
            with get_db() as db:
                cur = db.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                                 (name,email,generate_password_hash(password),role,now()))
                user_id = cur.lastrowid
                if role == "pharmacy":
                    pname = request.form.get("pharmacy_name", "").strip()
                    address = request.form.get("address", "").strip()
                    city = request.form.get("city", "").strip()
                    phone = request.form.get("phone", "").strip()
                    if not all([pname,address,city,phone]):
                        raise ValueError("Please complete all pharmacy details.")
                    db.execute("INSERT INTO pharmacies(owner_id,name,address,city,phone,created_at) VALUES(?,?,?,?,?,?)",
                               (user_id,pname,address,city,phone,now()))
            flash("Account created. You can now log in.")
            return redirect(url_for("login"))
        except sqlite3.IntegrityError:
            flash("That email address is already registered.", "error")
        except ValueError as exc:
            flash(str(exc), "error")
    return page("Register", REGISTER, selected_role=selected_role)

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        with get_db() as db:
            user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user"] = {"id": user["id"], "name": user["name"], "email": user["email"], "role": user["role"], "premium_until": user["premium_until"] if "premium_until" in user.keys() else ""}
            flash("Welcome back, " + user["name"] + "!")
            return redirect(url_for("dashboard"))
        flash("Invalid email or password.", "error")
    return page("Log in", LOGIN)

@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.")
    return redirect(url_for("home"))

@app.route("/dashboard")
@login_required
def dashboard():
    role = current_user()["role"]
    if role == "customer":
        return redirect(url_for("customer_dashboard"))
    if role == "pharmacy":
        return redirect(url_for("pharmacy_dashboard"))
    return redirect(url_for("admin_dashboard"))

@app.route("/search")
def search():
    q = request.args.get("q", "").strip()
    city = request.args.get("city", "").strip()
    results = []
    if q:
        with get_db() as db:
            rows = db.execute("""
            SELECT i.id inventory_id,m.id medicine_id,m.name medicine_name,m.ingredient,m.strength,m.form,m.category,
                   p.name pharmacy_name,p.address,p.city,p.phone,i.quantity,i.price,i.updated_at
            FROM inventory i JOIN medicines m ON m.id=i.medicine_id
            JOIN pharmacies p ON p.id=i.pharmacy_id
            WHERE (m.name LIKE ? OR m.ingredient LIKE ?) AND p.verified=1
              AND (?='' OR p.city LIKE ?)
            ORDER BY i.price ASC, CASE WHEN i.quantity>0 THEN 0 ELSE 1 END, i.updated_at DESC
            """, (f"%{q}%",f"%{q}%",city,f"%{city}%")).fetchall()
        for row in rows:
            item = dict(row)
            try:
                dt = datetime.fromisoformat(item["updated_at"])
                item["age_hours"] = max(0, (datetime.now().astimezone()-dt).total_seconds()/3600)
            except Exception:
                item["age_hours"] = 9999
            results.append(item)
    premium_active = bool(current_user() and current_user()["role"] == "customer" and current_user().get("premium_until") and current_user()["premium_until"] > now())
    return page("Find medicine", SEARCH, q=q, city=city, results=results, premium_active=premium_active)


@app.route("/premium", methods=["GET", "POST"])
@role_required("customer")
def premium():
    if request.method == "POST":
        until = (datetime.now().astimezone() + timedelta(days=30)).isoformat(timespec="seconds")
        with get_db() as db:
            db.execute("UPDATE users SET premium_until=? WHERE id=?", (until, current_user()["id"]))
        session["user"]["premium_until"] = until
        flash("Demo Premium activated for 30 days. No payment was collected.")
        return redirect(url_for("premium"))
    with get_db() as db:
        row = db.execute("SELECT premium_until FROM users WHERE id=?", (current_user()["id"],)).fetchone()
    until = row["premium_until"] or ""
    active = bool(until and until > now())
    return page("MediFind Premium", PREMIUM, active=active, until=until)

@app.route("/health-assistant", methods=["GET", "POST"])
@role_required("customer")
def health_assistant():
    answer = ""
    if request.method == "POST":
        symptoms = request.form.get("symptoms", "").strip()
        if not symptoms:
            flash("Please describe your symptoms.", "warning")
        else:
            low = symptoms.lower()
            emergency_terms = ["chest pain", "difficulty breathing", "can't breathe", "cannot breathe", "severe bleeding", "unconscious", "fainting", "stroke", "seizure", "suicidal", "overdose", "severe allergic", "face swelling"]
            if any(term in low for term in emergency_terms):
                answer = ("⚠️ Your description may include a warning sign. Please seek emergency medical help now or contact your local emergency number (112 in India). Do not wait for an online response. If possible, have someone stay with you.")
            else:
                answer = ("Thank you for describing what you are experiencing. I can provide general information, but symptoms alone are not enough to identify an illness safely.\n\n" 
                          "• Note when the symptoms began, how they have changed, and anything that makes them better or worse.\n"
                          "• Stay hydrated and rest if appropriate, and monitor for worsening symptoms.\n"
                          "• Contact a registered doctor or pharmacist for an assessment and for advice about suitable medicines. Do not start antibiotics or prescription medicines without a clinician's advice.\n"
                          "• Seek urgent care if symptoms become severe, rapidly worsen, or include breathing difficulty, chest pain, confusion, fainting or severe dehydration.\n\n"
                          "I will not recommend a specific medicine or dose because that requires an individual clinical assessment.")
    return page("Health information assistant", HEALTH_ASSISTANT, answer=answer)

@app.route("/customer")
@role_required("customer")
def customer_dashboard():
    uid = current_user()["id"]
    with get_db() as db:
        enquiries = db.execute("""SELECT e.*,p.name pharmacy_name,m.name medicine_name
            FROM enquiries e JOIN pharmacies p ON p.id=e.pharmacy_id
            JOIN medicines m ON m.id=e.medicine_id WHERE e.customer_id=?
            ORDER BY e.id DESC LIMIT 20""", (uid,)).fetchall()
        requests = db.execute("SELECT * FROM medicine_requests WHERE customer_id=? ORDER BY id DESC LIMIT 20",(uid,)).fetchall()
        ec = db.execute("SELECT COUNT(*) n FROM enquiries WHERE customer_id=?",(uid,)).fetchone()["n"]
        rc = db.execute("SELECT COUNT(*) n FROM medicine_requests WHERE customer_id=?",(uid,)).fetchone()["n"]
        active_basket = get_or_create_basket(db, uid)
        bc = db.execute("SELECT COUNT(*) n FROM medicine_basket_items WHERE basket_id=?", (active_basket["id"],)).fetchone()["n"]
    return page("Customer dashboard", CUSTOMER, user=current_user(), enquiries=enquiries, requests=requests, enquiry_count=ec, request_count=rc, basket_count=bc, premium_active=bool(current_user().get("premium_until") and current_user()["premium_until"] > now()))

@app.route("/basket")
@role_required("customer")
def basket():
    fulfillment_method = request.args.get("fulfillment", "pickup")
    if fulfillment_method not in ("pickup", "delivery"):
        fulfillment_method = "pickup"
    customer_id = current_user()["id"]
    with get_db() as db:
        active_basket = get_or_create_basket(db, customer_id)
        items = basket_items(db, active_basket["id"])
        comparison = build_basket_comparison(db, items, fulfillment_method)
        catalog_medicines = db.execute("SELECT id,name,strength,form FROM medicines ORDER BY name,strength,form").fetchall()
        groups = db.execute("""
            SELECT g.*,COUNT(br.id) pharmacy_count FROM basket_request_groups g
            LEFT JOIN basket_requests br ON br.group_id=g.id
            WHERE g.customer_id=? GROUP BY g.id ORDER BY g.id DESC LIMIT 10
        """, (customer_id,)).fetchall()
    recommendations = [
        ("lowest", "Lowest total cost", "The least expensive complete exact-match plan, including configured delivery charges.", comparison["lowest"]),
        ("single", "Best single-pharmacy option", "The pharmacy that covers the most of your basket, prioritising one-stop convenience.", comparison["single"]),
        ("balanced", "Best balanced option", "Balances estimated cost, fewer pharmacies and fresher reported stock updates.", comparison["balanced"]),
    ]
    return page("Medicine basket", BASKET, basket_items=items, catalog_medicines=catalog_medicines,
                fulfillment_method=fulfillment_method, comparison=comparison, recommendations=recommendations,
                recent_groups=groups, submission_token=basket_submission_token(active_basket["id"]))

@app.route("/basket/add", methods=["POST"])
@role_required("customer")
def basket_add():
    try:
        medicine_id = int(request.form.get("medicine_id", ""))
        quantity = int(request.form.get("quantity", ""))
    except ValueError:
        flash("Choose a medicine and a whole-number quantity.", "error")
        return redirect(url_for("basket"))
    if quantity < 1 or quantity > 999:
        flash("Quantity must be between 1 and 999.", "error")
        return redirect(url_for("basket"))
    source = "manual" if request.form.get("source") == "manual" else "catalog"
    with get_db() as db:
        medicine = db.execute("SELECT id FROM medicines WHERE id=?", (medicine_id,)).fetchone()
        if not medicine:
            abort(404)
        active_basket = get_or_create_basket(db, current_user()["id"])
        existing = db.execute("SELECT * FROM medicine_basket_items WHERE basket_id=? AND medicine_id=?",
                              (active_basket["id"], medicine_id)).fetchone()
        if existing:
            new_quantity = existing["quantity"] + quantity
            if new_quantity > 999:
                flash("That basket item cannot exceed 999 units.", "error")
                return redirect(url_for("basket"))
            db.execute("UPDATE medicine_basket_items SET quantity=?,source=?,verification_status='unverified',updated_at=? WHERE id=?",
                       (new_quantity, source, now(), existing["id"]))
        else:
            timestamp = now()
            db.execute("""INSERT INTO medicine_basket_items
                       (basket_id,medicine_id,quantity,source,verification_status,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?)""",
                       (active_basket["id"], medicine_id, quantity, source, "unverified", timestamp, timestamp))
        db.execute("UPDATE medicine_baskets SET updated_at=? WHERE id=?", (now(), active_basket["id"]))
    invalidate_basket_submission_token(active_basket["id"])
    flash("Medicine added to your basket. Confirm the exact item with the pharmacist before dispensing.")
    return redirect(url_for("basket"))

@app.route("/basket/items/<int:item_id>", methods=["POST"])
@role_required("customer")
def basket_update(item_id):
    try:
        quantity = int(request.form.get("quantity", ""))
    except ValueError:
        quantity = 0
    if quantity < 1 or quantity > 999:
        flash("Quantity must be between 1 and 999.", "error")
        return redirect(url_for("basket"))
    with get_db() as db:
        item = db.execute("""
            SELECT bi.*,b.customer_id FROM medicine_basket_items bi
            JOIN medicine_baskets b ON b.id=bi.basket_id WHERE bi.id=? AND b.customer_id=?
        """, (item_id, current_user()["id"])).fetchone()
        if not item:
            abort(404)
        db.execute("UPDATE medicine_basket_items SET quantity=?,verification_status='unverified',updated_at=? WHERE id=?",
                   (quantity, now(), item_id))
        db.execute("UPDATE medicine_baskets SET updated_at=? WHERE id=?", (now(), item["basket_id"]))
    invalidate_basket_submission_token(item["basket_id"])
    flash("Basket quantity updated.")
    return redirect(url_for("basket"))

@app.route("/basket/items/<int:item_id>/remove", methods=["POST"])
@role_required("customer")
def basket_remove(item_id):
    with get_db() as db:
        item = db.execute("""
            SELECT bi.*,b.customer_id FROM medicine_basket_items bi
            JOIN medicine_baskets b ON b.id=bi.basket_id WHERE bi.id=? AND b.customer_id=?
        """, (item_id, current_user()["id"])).fetchone()
        if not item:
            abort(404)
        db.execute("DELETE FROM medicine_basket_items WHERE id=?", (item_id,))
        db.execute("UPDATE medicine_baskets SET updated_at=? WHERE id=?", (now(), item["basket_id"]))
    invalidate_basket_submission_token(item["basket_id"])
    flash("Medicine removed from your basket.")
    return redirect(url_for("basket"))

@app.route("/basket/request", methods=["POST"])
@role_required("customer")
def basket_request():
    fulfillment_method = request.form.get("fulfillment_method", "")
    recommendation = request.form.get("recommendation", "")
    submitted_token = request.form.get("submission_token", "")
    if fulfillment_method not in ("pickup", "delivery") or recommendation not in ("lowest", "single", "balanced"):
        abort(400, "Invalid basket request.")
    delivery_address = request.form.get("delivery_address", "").strip()
    if fulfillment_method == "delivery" and not delivery_address:
        flash("A delivery address is required for delivery requests.", "error")
        return redirect(url_for("basket", fulfillment=fulfillment_method))
    if len(delivery_address) > 250:
        flash("Delivery address must be 250 characters or fewer.", "error")
        return redirect(url_for("basket", fulfillment=fulfillment_method))
    customer_id = current_user()["id"]
    try:
        with get_db() as db:
            active_basket = get_or_create_basket(db, customer_id)
            existing_group = db.execute("""
                SELECT id FROM basket_request_groups
                WHERE customer_id=? AND basket_id=? AND idempotency_key=?
            """, (customer_id, active_basket["id"], submitted_token)).fetchone()
            if existing_group:
                flash("This basket request was already submitted; it was not sent twice.", "warning")
                return redirect(url_for("basket", fulfillment=fulfillment_method))
            expected_token = session.get("basket_request_tokens", {}).get(str(active_basket["id"]), "")
            if not expected_token or not secrets.compare_digest(submitted_token, expected_token):
                flash("That basket request form has expired. Refresh the basket and try again.", "warning")
                return redirect(url_for("basket", fulfillment=fulfillment_method))
            items = basket_items(db, active_basket["id"])
            comparison = build_basket_comparison(db, items, fulfillment_method)
            plan = comparison[recommendation]
            if not plan or not plan["complete"]:
                flash("This recommendation is no longer fully available. Review the updated comparison.", "warning")
                return redirect(url_for("basket", fulfillment=fulfillment_method))
            group_cur = db.execute("""
                INSERT INTO basket_request_groups
                (customer_id,basket_id,fulfillment_method,delivery_address,recommendation,idempotency_key,created_at)
                VALUES(?,?,?,?,?,?,?)
            """, (customer_id, active_basket["id"], fulfillment_method, delivery_address, recommendation,
                  submitted_token, now()))
            group_id = group_cur.lastrowid
            assignments_by_pharmacy = {}
            for assignment in plan["assignments"]:
                assignments_by_pharmacy.setdefault(assignment["pharmacy_id"], []).append(assignment)
            for pharmacy_id, assignments in assignments_by_pharmacy.items():
                request_cur = db.execute("""
                    INSERT INTO basket_requests(group_id,customer_id,pharmacy_id,status,created_at)
                    VALUES(?,?,?,?,?)
                """, (group_id, customer_id, pharmacy_id, "Pending", now()))
                for assignment in assignments:
                    db.execute("""
                        INSERT INTO basket_request_items(basket_request_id,medicine_id,requested_quantity)
                        VALUES(?,?,?)
                    """, (request_cur.lastrowid, assignment["medicine_id"], assignment["quantity"]))
    except sqlite3.IntegrityError:
        # The idempotency key has a database unique constraint, so a concurrent repeat
        # submission cannot create a duplicate pharmacy request.
        flash("This basket request was already submitted; it was not sent twice.", "warning")
        return redirect(url_for("basket", fulfillment=fulfillment_method))
    invalidate_basket_submission_token(active_basket["id"])
    flash("Basket request sent to the selected pharmacy or pharmacies. Stock and final prices still require pharmacist confirmation.")
    return redirect(url_for("basket", fulfillment=fulfillment_method))

@app.route("/medicine-request", methods=["POST"])
@role_required("customer")
def medicine_request():
    name = request.form.get("medicine_name","").strip()
    if not name:
        flash("Medicine name is required.", "error")
        return redirect(url_for("search"))
    with get_db() as db:
        db.execute("""INSERT INTO medicine_requests(customer_id,medicine_name,strength,city,notes,created_at)
                      VALUES(?,?,?,?,?,?)""",
                   (current_user()["id"],name,request.form.get("strength","").strip(),
                    request.form.get("request_city","").strip(),request.form.get("notes","").strip(),now()))
    flash("Your medicine request has been submitted.")
    return redirect(url_for("customer_dashboard"))

@app.route("/enquiry/<int:inventory_id>", methods=["POST"])
@role_required("customer")
def enquiry(inventory_id):
    with get_db() as db:
        item = db.execute("""SELECT i.*,p.verified FROM inventory i JOIN pharmacies p ON p.id=i.pharmacy_id WHERE i.id=?""",(inventory_id,)).fetchone()
        if not item or not item["verified"]:
            abort(404)
        db.execute("""INSERT INTO enquiries(customer_id,pharmacy_id,medicine_id,message,created_at)
                      VALUES(?,?,?,?,?)""",
                   (current_user()["id"],item["pharmacy_id"],item["medicine_id"],
                    ("[PREMIUM PRIORITY] Please confirm current stock availability and listed price." if (current_user().get("premium_until") and current_user()["premium_until"] > now()) else "Please confirm current stock availability and listed price."),now()))
    flash("Enquiry sent to the pharmacy.")
    return redirect(url_for("customer_dashboard"))

@app.route("/pharmacy")
@role_required("pharmacy")
def pharmacy_dashboard():
    return redirect(url_for("inventory"))

@app.route("/inventory")
@role_required("pharmacy")
def inventory():
    uid = current_user()["id"]
    with get_db() as db:
        p = db.execute("""SELECT p.*,COALESCE(fo.pickup_available,1) pickup_available,
                          COALESCE(fo.delivery_available,0) delivery_available,fo.delivery_charge
                          FROM pharmacies p LEFT JOIN pharmacy_fulfilment_options fo ON fo.pharmacy_id=p.id
                          WHERE p.owner_id=?""",(uid,)).fetchone()
        if not p:
            abort(404)
        items = db.execute("""SELECT i.*,m.name,m.strength,m.form FROM inventory i
                              JOIN medicines m ON m.id=i.medicine_id WHERE i.pharmacy_id=?
                              ORDER BY m.name""",(p["id"],)).fetchall()
        low = sum(1 for i in items if i["quantity"] <= 5)
        pending = db.execute("SELECT COUNT(*) n FROM enquiries WHERE pharmacy_id=? AND status='Pending'",(p["id"],)).fetchone()["n"]
        basket_pending = db.execute("""SELECT COUNT(*) n FROM basket_requests
                                     WHERE pharmacy_id=? AND status IN ('Pending','Stock confirmed','Needs customer review')""",
                                    (p["id"],)).fetchone()["n"]
    return page("Pharmacy inventory", PHARMACY, pharmacy=p, inventory=items, low_stock=low, pending=pending, basket_pending=basket_pending)

@app.route("/pharmacy/fulfilment-settings", methods=["POST"])
@role_required("pharmacy")
def save_delivery_settings():
    pickup_available = 1 if request.form.get("pickup_available") == "1" else 0
    delivery_available = 1 if request.form.get("delivery_available") == "1" else 0
    raw_charge = request.form.get("delivery_charge", "").strip()
    if not pickup_available and not delivery_available:
        flash("Enable pickup or delivery so customers have a fulfilment option.", "error")
        return redirect(url_for("inventory"))
    try:
        delivery_charge = float(raw_charge) if raw_charge else None
    except ValueError:
        delivery_charge = -1
    if delivery_available and (delivery_charge is None or delivery_charge < 0 or delivery_charge > 100000):
        flash("Enter a valid delivery charge when delivery is enabled.", "error")
        return redirect(url_for("inventory"))
    with get_db() as db:
        pharmacy = db.execute("SELECT id FROM pharmacies WHERE owner_id=?", (current_user()["id"],)).fetchone()
        if not pharmacy:
            abort(404)
        existing = db.execute("SELECT pharmacy_id FROM pharmacy_fulfilment_options WHERE pharmacy_id=?", (pharmacy["id"],)).fetchone()
        if existing:
            db.execute("""UPDATE pharmacy_fulfilment_options
                          SET pickup_available=?,delivery_available=?,delivery_charge=?,updated_at=? WHERE pharmacy_id=?""",
                       (pickup_available, delivery_available, delivery_charge if delivery_available else None, now(), pharmacy["id"]))
        else:
            db.execute("""INSERT INTO pharmacy_fulfilment_options
                          (pharmacy_id,pickup_available,delivery_available,delivery_charge,updated_at) VALUES(?,?,?,?,?)""",
                       (pharmacy["id"], pickup_available, delivery_available,
                        delivery_charge if delivery_available else None, now()))
    flash("Fulfilment settings saved.")
    return redirect(url_for("inventory"))

@app.route("/inventory/save", methods=["POST"])
@role_required("pharmacy")
def save_inventory():
    name = request.form.get("name","").strip()
    ingredient = request.form.get("ingredient","").strip()
    strength = request.form.get("strength","").strip()
    form = request.form.get("form","").strip()
    category = request.form.get("category","").strip()
    try:
        quantity = int(request.form.get("quantity",""))
        price = float(request.form.get("price",""))
    except ValueError:
        flash("Enter a valid quantity and price.", "error")
        return redirect(url_for("inventory"))
    if not name or not strength or not form or quantity < 0 or price <= 0:
        flash("Complete all required fields. Quantity cannot be negative and price must be positive.", "error")
        return redirect(url_for("inventory"))
    with get_db() as db:
        p = db.execute("SELECT * FROM pharmacies WHERE owner_id=?",(current_user()["id"],)).fetchone()
        med = db.execute("SELECT * FROM medicines WHERE lower(name)=lower(?) AND lower(strength)=lower(?) AND lower(form)=lower(?)",(name,strength,form)).fetchone()
        if med:
            med_id = med["id"]
            db.execute("UPDATE medicines SET ingredient=?,category=? WHERE id=?",(ingredient,category,med_id))
        else:
            cur = db.execute("INSERT INTO medicines(name,ingredient,strength,form,category) VALUES(?,?,?,?,?)",(name,ingredient,strength,form,category))
            med_id = cur.lastrowid
        old = db.execute("SELECT * FROM inventory WHERE pharmacy_id=? AND medicine_id=?",(p["id"],med_id)).fetchone()
        if old:
            old_qty = old["quantity"]
            db.execute("UPDATE inventory SET quantity=?,price=?,updated_at=? WHERE id=?",(quantity,price,now(),old["id"]))
            inv_id = old["id"]
        else:
            old_qty = 0
            cur = db.execute("INSERT INTO inventory(pharmacy_id,medicine_id,quantity,price,updated_at) VALUES(?,?,?,?,?)",(p["id"],med_id,quantity,price,now()))
            inv_id = cur.lastrowid
        db.execute("INSERT INTO stock_history(inventory_id,old_quantity,new_quantity,updated_at) VALUES(?,?,?,?)",(inv_id,old_qty,quantity,now()))
    flash("Inventory saved successfully.")
    return redirect(url_for("inventory"))

@app.route("/pharmacy/enquiries")
@role_required("pharmacy")
def pharmacy_enquiries():
    with get_db() as db:
        p = db.execute("SELECT id FROM pharmacies WHERE owner_id=?",(current_user()["id"],)).fetchone()
        rows = db.execute("""SELECT e.*,u.name customer_name,m.name medicine_name,m.strength
            FROM enquiries e JOIN users u ON u.id=e.customer_id JOIN medicines m ON m.id=e.medicine_id
            WHERE e.pharmacy_id=? ORDER BY e.id DESC""",(p["id"],)).fetchall()
    return page("Customer enquiries", ENQUIRIES, enquiries=rows)

@app.route("/pharmacy/enquiries/<int:enquiry_id>/respond", methods=["POST"])
@role_required("pharmacy")
def respond_enquiry(enquiry_id):
    response = request.form.get("response","").strip()
    if not response:
        flash("Response cannot be empty.", "error")
        return redirect(url_for("pharmacy_enquiries"))
    with get_db() as db:
        p = db.execute("SELECT id FROM pharmacies WHERE owner_id=?",(current_user()["id"],)).fetchone()
        cur = db.execute("""UPDATE enquiries SET response=?,status='Responded',responded_at=?
                            WHERE id=? AND pharmacy_id=?""",(response,now(),enquiry_id,p["id"]))
        if cur.rowcount == 0:
            abort(404)
    flash("Response sent to customer.")
    return redirect(url_for("pharmacy_enquiries"))

@app.route("/pharmacy/basket-requests")
@role_required("pharmacy")
def pharmacy_basket_requests():
    with get_db() as db:
        pharmacy = db.execute("SELECT id FROM pharmacies WHERE owner_id=?", (current_user()["id"],)).fetchone()
        if not pharmacy:
            abort(404)
        rows = db.execute("""
            SELECT br.*,g.fulfillment_method,g.delivery_address,g.status group_status,u.name customer_name
            FROM basket_requests br
            JOIN basket_request_groups g ON g.id=br.group_id
            JOIN users u ON u.id=br.customer_id
            WHERE br.pharmacy_id=? ORDER BY br.id DESC
        """, (pharmacy["id"],)).fetchall()
        requests_for_view = []
        for row in rows:
            basket_request = dict(row)
            basket_request["lines"] = db.execute("""
                SELECT bri.*,m.name,m.strength,m.form,m.ingredient
                FROM basket_request_items bri JOIN medicines m ON m.id=bri.medicine_id
                WHERE bri.basket_request_id=? ORDER BY bri.id
            """, (row["id"],)).fetchall()
            basket_request["can_verify"] = row["status"] in ("Pending", "Stock confirmed", "Needs customer review")
            basket_request["show_customer"] = row["status"] in ("Accepted", "Ready", "Fulfilled")
            requests_for_view.append(basket_request)
    return page("Basket order requests", BASKET_REQUESTS, basket_requests=requests_for_view)

@app.route("/pharmacy/basket-requests/<int:request_id>/respond", methods=["POST"])
@role_required("pharmacy")
def respond_basket_request(request_id):
    action = request.form.get("action", "")
    if action not in ("confirm", "accept", "reject", "ready", "fulfilled"):
        abort(400, "Invalid basket request action.")
    with get_db() as db:
        pharmacy = db.execute("SELECT id FROM pharmacies WHERE owner_id=?", (current_user()["id"],)).fetchone()
        if not pharmacy:
            abort(404)
        basket_request = db.execute("""
            SELECT br.*,g.id group_id FROM basket_requests br
            JOIN basket_request_groups g ON g.id=br.group_id
            WHERE br.id=? AND br.pharmacy_id=?
        """, (request_id, pharmacy["id"])).fetchone()
        if not basket_request:
            abort(404)
        lines = db.execute("SELECT * FROM basket_request_items WHERE basket_request_id=?", (request_id,)).fetchall()
        if action in ("confirm", "accept"):
            if basket_request["status"] not in ("Pending", "Stock confirmed", "Needs customer review"):
                flash("This request can no longer be changed from its current status.", "warning")
                return redirect(url_for("pharmacy_basket_requests"))
            all_available = True
            changes = []
            for line in lines:
                try:
                    available_quantity = int(request.form.get(f"available_{line['id']}", ""))
                    final_price = float(request.form.get(f"price_{line['id']}", ""))
                except ValueError:
                    flash("Enter a whole available quantity and a final price for every medicine.", "error")
                    return redirect(url_for("pharmacy_basket_requests"))
                if available_quantity < 0 or available_quantity > line["requested_quantity"] or final_price <= 0 or final_price > 1000000:
                    flash("Availability or final price is outside the allowed range.", "error")
                    return redirect(url_for("pharmacy_basket_requests"))
                is_available = available_quantity >= line["requested_quantity"]
                all_available = all_available and is_available
                changes.append((available_quantity, final_price, "Confirmed" if is_available else "Insufficient stock", line["id"]))
            for change in changes:
                db.execute("UPDATE basket_request_items SET available_quantity=?,final_price=?,status=? WHERE id=?", change)
            if action == "accept" and all_available:
                status = "Accepted"
                message = "Basket request accepted. Customer details are now available only for fulfilment."
            elif all_available:
                status = "Stock confirmed"
                message = "Actual stock and final prices confirmed. Accept the request when ready."
            else:
                status = "Needs customer review"
                message = "Insufficient stock was recorded. The customer will be asked to review the basket."
            db.execute("UPDATE basket_requests SET status=?,responded_at=? WHERE id=?", (status, now(), request_id))
        elif action == "reject":
            if basket_request["status"] in ("Fulfilled", "Ready"):
                flash("A ready or fulfilled request cannot be rejected from this screen.", "warning")
                return redirect(url_for("pharmacy_basket_requests"))
            db.execute("UPDATE basket_requests SET status='Rejected',responded_at=? WHERE id=?", (now(), request_id))
            db.execute("UPDATE basket_request_items SET status='Rejected' WHERE basket_request_id=?", (request_id,))
            message = "Basket request rejected."
        elif action == "ready":
            if basket_request["status"] != "Accepted":
                flash("Only an accepted request can be marked ready.", "warning")
                return redirect(url_for("pharmacy_basket_requests"))
            db.execute("UPDATE basket_requests SET status='Ready',responded_at=? WHERE id=?", (now(), request_id))
            message = "Basket request marked ready for fulfilment."
        else:  # fulfilled
            if basket_request["status"] != "Ready":
                flash("Only a ready request can be marked fulfilled.", "warning")
                return redirect(url_for("pharmacy_basket_requests"))
            db.execute("UPDATE basket_requests SET status='Fulfilled',responded_at=? WHERE id=?", (now(), request_id))
            message = "Basket request marked fulfilled. Inventory was not changed automatically."
        refresh_basket_group_status(db, basket_request["group_id"])
    flash(message)
    return redirect(url_for("pharmacy_basket_requests"))

@app.route("/admin")
@role_required("admin")
def admin_dashboard():
    with get_db() as db:
        pharmacies = db.execute("""SELECT p.*,u.email FROM pharmacies p JOIN users u ON u.id=p.owner_id ORDER BY p.id DESC""").fetchall()
        users = db.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        listings = db.execute("SELECT COUNT(*) n FROM inventory").fetchone()["n"]
    return page("Admin dashboard", ADMIN, pharmacies=pharmacies, users=users, listings=listings)

@app.route("/admin/verify/<int:pharmacy_id>", methods=["POST"])
@role_required("admin")
def verify_pharmacy(pharmacy_id):
    with get_db() as db:
        cur = db.execute("UPDATE pharmacies SET verified=1 WHERE id=?",(pharmacy_id,))
        if cur.rowcount == 0:
            abort(404)
    flash("Pharmacy verified. Its listings can now appear in customer search.")
    return redirect(url_for("admin_dashboard"))

@app.errorhandler(403)
def forbidden(_):
    return page("Access denied", "<div class='card empty'><div class='empty-icon'>🔒</div><h2>Access denied</h2><p>Your account does not have permission to view this page.</p><a class='btn' href='/dashboard'>Back to dashboard</a></div>"), 403

@app.errorhandler(404)
def not_found(_):
    return page("Not found", "<div class='card empty'><div class='empty-icon'>🔎</div><h2>Page not found</h2><p>The page or record could not be found.</p><a class='btn' href='/'>Go home</a></div>"), 404

@app.errorhandler(413)
def too_large(_):
    return page("File too large", "<div class='card empty'><h2>Upload too large</h2><p>Maximum request size is 5 MB.</p></div>"), 413

def create_admin():
    email = input("Admin email: ").strip().lower()
    password = input("Admin password (minimum 12 characters): ")
    name = input("Admin name: ").strip() or "MediFind Administrator"
    if len(password) < 12:
        print("Password must be at least 12 characters.")
        return
    try:
        with get_db() as db:
            db.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                       (name,email,generate_password_hash(password),"admin",now()))
        print("Admin account created. Start the app with: python app.py")
    except sqlite3.IntegrityError:
        print("That email is already registered.")

if __name__ == "__main__":
    init_db()
    if len(sys.argv) > 1 and sys.argv[1] == "--create-admin":
        create_admin()
    else:
        app.run(host="127.0.0.1", port=5000, debug=True)
