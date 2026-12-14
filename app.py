import os
import sys
import sqlite3
import csv
import secrets
import hashlib
import io
import json
import base64
import math
import re
import time
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from itertools import combinations
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import (
    Flask, request, redirect, url_for, session, flash,
    render_template_string, abort, send_file, jsonify
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("MEDIFIND_DATA_DIR", str(BASE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "medifind.db"
UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
PRESCRIPTION_DIR = UPLOAD_DIR / "prescriptions"
PRESCRIPTION_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("MEDIFIND_SECRET", secrets.token_hex(32))
app.config["PRESCRIPTION_MAX_BYTES"] = 5 * 1024 * 1024
app.config["MAX_CONTENT_LENGTH"] = app.config["PRESCRIPTION_MAX_BYTES"] + 128 * 1024
app.config["UPLOAD_FOLDER"] = str(UPLOAD_DIR)
app.config["PRESCRIPTION_MAX_PAGES"] = 10
app.config["SMS_MAX_ATTEMPTS"] = 3
ALLOWED_EXTENSIONS = {"pdf", "png", "jpg", "jpeg"}
INVENTORY_STALE_HOURS = 72
DEMO_CUSTOMER_EMAIL_PREFIX = "demo+"
DEMO_CUSTOMER_EMAIL_SUFFIX = "@medifind.invalid"
_GEOCODE_CACHE = {}
_GEOCODE_LOCK = threading.Lock()
_GEOCODE_LAST_REQUEST = 0.0
_OSM_CACHE = {}
_OSM_LOCK = threading.Lock()
_OSM_LAST_REQUEST = 0.0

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

def migrate_legacy_database():
    legacy_path = BASE_DIR / "medifind.db"
    if DB_PATH.resolve() == legacy_path.resolve() or DB_PATH.exists() or not legacy_path.is_file():
        return False

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=".medifind-db-migration-", dir=DATA_DIR)
    os.close(fd)
    try:
        source = sqlite3.connect(legacy_path.resolve().as_uri() + "?mode=ro", uri=True)
        destination = sqlite3.connect(temporary_name)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()

        try:
            os.link(temporary_name, DB_PATH)
        except FileExistsError:
            if DB_PATH.exists():
                return False
            raise
        app.logger.info("Migrated the existing MediFind database to the configured data directory.")
        return True
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass

def init_db():
    migrate_legacy_database()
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
        migrations = {
            "medicines": {"brand_name": "TEXT NOT NULL DEFAULT ''"},
            "pharmacies": {
                "latitude": "REAL",
                "longitude": "REAL",
            },
            "inventory": {"verification_status": "TEXT NOT NULL DEFAULT 'unverified'"},
            "prescriptions": {"ocr_error": "TEXT NOT NULL DEFAULT ''"},
        }
        for table_name, columns in migrations.items():
            existing_columns = {row[1] for row in db.execute(f"PRAGMA table_info({table_name})").fetchall()}
            for column_name, declaration in columns.items():
                if column_name not in existing_columns:
                    db.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {declaration}")
        db.executescript("""
            CREATE INDEX IF NOT EXISTS idx_medicines_search
                ON medicines(name,brand_name,ingredient,strength,form);
            CREATE INDEX IF NOT EXISTS idx_pharmacies_location
                ON pharmacies(verified,latitude,longitude);
            CREATE INDEX IF NOT EXISTS idx_inventory_status_freshness
                ON inventory(pharmacy_id,medicine_id,verification_status,updated_at);
        """)

        if os.environ.get("MEDIFIND_ENABLE_DEMO_DATA") != "1":
            return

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

def inventory_is_fresh(updated_at):
    return hours_since(updated_at) <= INVENTORY_STALE_HOURS

def distance_km(lat1, lon1, lat2, lon2):
    earth_radius_km = 6371.0088
    lat1_rad, lat2_rad = math.radians(lat1), math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)
    value = math.sin(delta_lat / 2) ** 2 + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    return 2 * earth_radius_km * math.asin(math.sqrt(min(1.0, value)))

def demo_enabled():
    return os.environ.get("MEDIFIND_ENABLE_LOCALITY_DEMO") == "1"

def is_demo_customer(user=None):
    user = user or current_user()
    email = str(user.get("email", "")).casefold() if user else ""
    return bool(
        user and user.get("role") == "customer"
        and email.startswith(DEMO_CUSTOMER_EMAIL_PREFIX)
        and email.endswith(DEMO_CUSTOMER_EMAIL_SUFFIX)
    )

def is_reserved_demo_email(email):
    normalized = str(email or "").strip().casefold()
    return normalized.startswith(DEMO_CUSTOMER_EMAIL_PREFIX) and normalized.endswith(DEMO_CUSTOMER_EMAIL_SUFFIX)

def normalize_locality(value):
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).split())

def load_demo_dataset():
    dataset_path = Path(os.environ.get("MEDIFIND_DEMO_DATA_FILE", "demo_pharmacies.json"))
    if not dataset_path.is_absolute():
        dataset_path = BASE_DIR / dataset_path
    try:
        dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuntimeError("The configured DEMO pharmacy dataset could not be read.") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("The configured DEMO pharmacy dataset is not valid JSON.") from exc
    if not isinstance(dataset, dict) or dataset.get("data_label") != "DEMO":
        raise RuntimeError("The demo dataset must declare data_label as DEMO.")
    profiles = dataset.get("inventory_profiles")
    localities = dataset.get("localities")
    if not isinstance(profiles, dict) or not profiles or not isinstance(localities, list) or not localities:
        raise RuntimeError("The DEMO dataset must contain inventory profiles and localities.")

    pharmacy_ids = set()
    medicine_keys = set()
    for profile_name, inventory in profiles.items():
        if not isinstance(inventory, list):
            raise RuntimeError("Each DEMO inventory profile must be a list.")
        for item in inventory:
            if not isinstance(item, dict) or item.get("label") != "DEMO":
                raise RuntimeError("Every simulated inventory record must be explicitly labelled DEMO.")
            if not all(str(item.get(key, "")).strip() for key in ("medicine_name", "strength", "form")):
                raise RuntimeError("Each DEMO inventory record needs a medicine, strength and form.")
            quantity, price = item.get("quantity"), item.get("price")
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
                raise RuntimeError("DEMO inventory quantities must be non-negative integers.")
            if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
                raise RuntimeError("DEMO inventory prices must be finite positive numbers.")
            medicine_keys.add((
                item["medicine_name"].casefold(), item["strength"].casefold(), item["form"].casefold(),
            ))

    locality_names = set()
    for locality in localities:
        if not isinstance(locality, dict) or not str(locality.get("name", "")).strip():
            raise RuntimeError("Each DEMO locality needs a name.")
        locality_key = normalize_locality(locality["name"])
        if locality_key in locality_names:
            raise RuntimeError("DEMO locality names must be unique.")
        locality_names.add(locality_key)
        reference = locality.get("reference")
        if reference is not None and not valid_demo_coordinates(reference):
            raise RuntimeError("DEMO locality reference coordinates are invalid.")
        pharmacies = locality.get("pharmacies")
        if not isinstance(pharmacies, list):
            raise RuntimeError("Each DEMO locality must contain a pharmacies list.")
        for pharmacy in pharmacies:
            if not isinstance(pharmacy, dict):
                raise RuntimeError("Each DEMO pharmacy entry must be an object.")
            pharmacy_id = str(pharmacy.get("id", "")).strip()
            profile_name = pharmacy.get("inventory_profile")
            if not pharmacy_id or pharmacy_id in pharmacy_ids:
                raise RuntimeError("DEMO pharmacy ids must be present and unique.")
            pharmacy_ids.add(pharmacy_id)
            if profile_name not in profiles:
                raise RuntimeError("A DEMO pharmacy references a missing inventory profile.")
            for field in ("name", "address", "contact"):
                if "DEMO" not in str(pharmacy.get(field, "")).upper():
                    raise RuntimeError(f"DEMO pharmacy {field} values must be labelled DEMO.")
            coords = demo_pharmacy_coordinates(pharmacy)
            if coords is not None and not valid_demo_coordinates(coords):
                raise RuntimeError("DEMO pharmacy coordinates are invalid.")
    if not medicine_keys:
        raise RuntimeError("The DEMO dataset has no medicine inventory.")
    return dataset

def valid_demo_coordinates(coords):
    if not isinstance(coords, dict):
        return False
    latitude, longitude = coords.get("latitude"), coords.get("longitude")
    if isinstance(latitude, bool) or isinstance(longitude, bool):
        return False
    if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)):
        return False
    return math.isfinite(latitude) and math.isfinite(longitude) and -90 <= latitude <= 90 and -180 <= longitude <= 180

def demo_pharmacy_coordinates(pharmacy):
    if "latitude" not in pharmacy and "longitude" not in pharmacy:
        return None
    return {"latitude": pharmacy.get("latitude"), "longitude": pharmacy.get("longitude")}

def find_demo_locality(dataset, query):
    normalized = normalize_locality(query)
    if not normalized:
        return None
    for locality in dataset["localities"]:
        names = [locality["name"], *locality.get("aliases", [])]
        if normalized in {normalize_locality(name) for name in names}:
            return locality
    return None

def demo_catalogue_index(db, dataset):
    catalogue = {}
    for inventory in dataset["inventory_profiles"].values():
        for item in inventory:
            key = (item["medicine_name"].casefold(), item["strength"].casefold(), item["form"].casefold())
            if key in catalogue:
                continue
            row = db.execute("""
                SELECT id,name,brand_name,ingredient,strength,form,category
                FROM medicines
                WHERE lower(name)=lower(?) AND lower(strength)=lower(?) AND lower(form)=lower(?)
                ORDER BY id LIMIT 1
            """, (item["medicine_name"], item["strength"], item["form"])).fetchone()
            if not row:
                raise RuntimeError(
                    f"DEMO inventory medicine {item['medicine_name']} {item['strength']} {item['form']} "
                    "is not in the catalogue. Import an authorized catalogue or enable the local demo seed."
                )
            catalogue[key] = dict(row)
    return catalogue

def demo_pharmacy_results(db, dataset, locality_query, medicine_query=""):
    locality = find_demo_locality(dataset, locality_query)
    if not locality:
        supported = ", ".join(item["name"] for item in dataset["localities"])
        return {
            "supported": False, "locality": "", "pharmacies": [],
            "message": f"No DEMO pharmacy data for that locality. Supported DEMO localities: {supported}.",
        }

    catalogue = demo_catalogue_index(db, dataset)
    matched_ids = None
    if medicine_query:
        matched_ids = {row["id"] for row in medicine_search_rows(db, medicine_query)}
    reference = locality.get("reference")
    pharmacies = []
    for pharmacy in locality["pharmacies"]:
        inventory = []
        for item in dataset["inventory_profiles"][pharmacy["inventory_profile"]]:
            key = (item["medicine_name"].casefold(), item["strength"].casefold(), item["form"].casefold())
            medicine = catalogue[key]
            if matched_ids is not None and medicine["id"] not in matched_ids:
                continue
            inventory.append({
                "medicine_id": medicine["id"],
                "medicine_name": medicine["name"],
                "brand_name": medicine["brand_name"],
                "ingredient": medicine["ingredient"],
                "strength": medicine["strength"],
                "form": medicine["form"],
                "quantity": item["quantity"],
                "price": float(item["price"]),
                "availability": f"DEMO sample quantity: {item['quantity']} — not real stock",
                "label": "DEMO",
            })
        if medicine_query and not inventory:
            continue
        coords = demo_pharmacy_coordinates(pharmacy)
        distance = None
        if reference and coords and valid_demo_coordinates(reference) and valid_demo_coordinates(coords):
            distance = round(distance_km(
                reference["latitude"], reference["longitude"],
                coords["latitude"], coords["longitude"],
            ), 2)
        pharmacies.append({
            "id": pharmacy["id"],
            "name": pharmacy["name"],
            "address": pharmacy["address"],
            "locality": locality["name"],
            "contact": pharmacy["contact"],
            "latitude": coords["latitude"] if coords else None,
            "longitude": coords["longitude"] if coords else None,
            "distance_km": distance,
            "distance_label": "Approx. DEMO distance from locality centre" if distance is not None else "",
            "label": "DEMO",
            "inventory": inventory,
        })
    if medicine_query and not pharmacies:
        message = "No DEMO inventory matched that medicine in this locality."
    else:
        message = "DEMO pharmacies and inventory only; no live stock, prices or contacts are represented."
    return {"supported": True, "locality": locality["name"], "pharmacies": pharmacies, "message": message}

def medicine_search_rows(db, query, strength="", form=""):
    if not query:
        return []
    needle = f"%{query}%"
    strength_pattern = f"%{strength}%" if strength else "%"
    form_pattern = f"%{form}%" if form else "%"
    return db.execute("""
        SELECT id,name,brand_name,ingredient,strength,form,category
        FROM medicines
        WHERE (lower(name) LIKE lower(?) OR lower(brand_name) LIKE lower(?)
           OR lower(ingredient) LIKE lower(?) OR lower(strength) LIKE lower(?)
           OR lower(form) LIKE lower(?))
          AND lower(strength) LIKE lower(?) AND lower(form) LIKE lower(?)
        ORDER BY name,strength,form LIMIT 100
    """, (needle, needle, needle, needle, needle, strength_pattern, form_pattern)).fetchall()

def verified_inventory_rows(db, medicine_ids, city=""):
    if not medicine_ids:
        return []
    placeholders = ",".join("?" for _ in medicine_ids)
    rows = db.execute(f"""
        SELECT i.id inventory_id,i.pharmacy_id,i.medicine_id,i.quantity,i.price,i.updated_at,
               p.name pharmacy_name,p.address,p.city,p.phone,p.latitude,p.longitude,
               m.name medicine_name,m.brand_name,m.strength,m.form,
               h.recorded_at price_recorded_at
        FROM inventory i
        JOIN pharmacies p ON p.id=i.pharmacy_id
        JOIN users u ON u.id=p.owner_id
        JOIN medicines m ON m.id=i.medicine_id
        JOIN medicine_price_history h ON h.id=(
            SELECT h2.id FROM medicine_price_history h2
            WHERE h2.inventory_id=i.id ORDER BY h2.recorded_at DESC,h2.id DESC LIMIT 1
        )
        WHERE i.medicine_id IN ({placeholders})
          AND p.verified=1 AND i.verification_status='verified'
          AND u.email NOT LIKE '%.invalid'
          AND h.is_verified=1 AND h.is_simulated=0
          AND h.price=i.price AND h.quantity=i.quantity
          AND (?='' OR p.city LIKE ?)
        ORDER BY i.price,i.updated_at DESC
    """, (*medicine_ids, city, f"%{city}%")).fetchall()
    return [dict(row) for row in rows
            if inventory_is_fresh(row["updated_at"]) and inventory_is_fresh(row["price_recorded_at"])]

def medicine_search_results(db, query, strength="", form="", city=""):
    rows = medicine_search_rows(db, query, strength, form)
    verified_rows = verified_inventory_rows(db, [row["id"] for row in rows], city)
    offers_by_medicine = {}
    for listing in verified_rows:
        if listing["quantity"] > 0:
            listing["age_hours"] = hours_since(listing["updated_at"])
            offers_by_medicine.setdefault(listing["medicine_id"], []).append(listing)
    results = []
    for row in rows:
        item = dict(row)
        item["offers"] = offers_by_medicine.get(item["id"], [])
        item["available_pharmacy_count"] = len({offer["pharmacy_id"] for offer in item["offers"]})
        item["lowest_verified_price"] = min(
            (offer["price"] for offer in item["offers"]), default=None
        )
        results.append(item)
    return results

def geocode_locality(query):
    global _GEOCODE_LAST_REQUEST
    normalized_query = " ".join(query.split())
    cache_key = normalized_query.casefold()
    if cache_key in _GEOCODE_CACHE:
        return _GEOCODE_CACHE[cache_key]
    contact = os.environ.get("MEDIFIND_CONTACT_EMAIL", "").strip()
    if not contact:
        raise RuntimeError("Set MEDIFIND_CONTACT_EMAIL before enabling the public OpenStreetMap geocoder.")
    with _GEOCODE_LOCK:
        cached = _GEOCODE_CACHE.get(cache_key)
        if cached:
            return cached
        delay = 1.0 - (time.monotonic() - _GEOCODE_LAST_REQUEST)
        if delay > 0:
            time.sleep(delay)
        params = urllib.parse.urlencode({"format": "jsonv2", "limit": 1, "q": normalized_query})
        request_obj = urllib.request.Request(
            "https://nominatim.openstreetmap.org/search?" + params,
            headers={"User-Agent": f"MediFind/1.0 ({contact})"},
        )
        try:
            with urllib.request.urlopen(request_obj, timeout=12) as response:
                results = json.loads(response.read(256_000).decode("utf-8", "replace"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise RuntimeError("The OpenStreetMap geocoder is temporarily unavailable.") from exc
        finally:
            _GEOCODE_LAST_REQUEST = time.monotonic()
        if not results:
            return None
        location = {
            "latitude": float(results[0]["lat"]),
            "longitude": float(results[0]["lon"]),
            "display_name": str(results[0].get("display_name", ""))[:250],
        }
        _GEOCODE_CACHE[cache_key] = location
        return location

def osm_nearby_pharmacies(latitude, longitude, radius_km):
    global _OSM_LAST_REQUEST
    cache_key = (round(latitude, 3), round(longitude, 3), int(radius_km))
    cached = _OSM_CACHE.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    radius_meters = int(radius_km * 1000)
    query = (
        f'[out:json][timeout:15];('
        f'node["amenity"="pharmacy"](around:{radius_meters},{latitude},{longitude});'
        f'way["amenity"="pharmacy"](around:{radius_meters},{latitude},{longitude});'
        f'relation["amenity"="pharmacy"](around:{radius_meters},{latitude},{longitude});'
        f'node["healthcare"="pharmacy"](around:{radius_meters},{latitude},{longitude});'
        f'way["healthcare"="pharmacy"](around:{radius_meters},{latitude},{longitude});'
        f'relation["healthcare"="pharmacy"](around:{radius_meters},{latitude},{longitude});'
        f');out center tags;'
    )
    body = urllib.parse.urlencode({"data": query}).encode("utf-8")
    contact = os.environ.get("MEDIFIND_CONTACT_EMAIL", "").strip()
    user_agent = f"MediFind/1.0 ({contact})" if contact else "MediFind/1.0"
    request_obj = urllib.request.Request(
        os.environ.get("OSM_OVERPASS_URL", "https://overpass-api.de/api/interpreter"),
        data=body,
        method="POST",
        headers={"User-Agent": user_agent, "content-type": "application/x-www-form-urlencoded"},
    )
    with _OSM_LOCK:
        cached = _OSM_CACHE.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        delay = 1.0 - (time.monotonic() - _OSM_LAST_REQUEST)
        if delay > 0:
            time.sleep(delay)
        try:
            with urllib.request.urlopen(request_obj, timeout=20) as response:
                result = json.loads(response.read(2_000_000).decode("utf-8", "replace"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            app.logger.warning("OpenStreetMap nearby lookup failed: %s", type(exc).__name__)
            _OSM_LAST_REQUEST = time.monotonic()
            _OSM_CACHE[cache_key] = (time.monotonic() + 20, None)
            return None
        _OSM_LAST_REQUEST = time.monotonic()
        pharmacies = []
        for element in result.get("elements", [])[:300]:
            tags = element.get("tags", {})
            coords = element.get("center", element)
            if "lat" not in coords or "lon" not in coords:
                continue
            address_parts = [
                " ".join(part for part in (tags.get("addr:housenumber"), tags.get("addr:street")) if part),
                tags.get("addr:city") or tags.get("addr:suburb") or tags.get("addr:postcode", ""),
            ]
            pharmacies.append({
                "id": f"osm-{element.get('type')}-{element.get('id')}",
                "name": tags.get("name") or tags.get("brand") or "Pharmacy (OpenStreetMap listing)",
                "address": ", ".join(part for part in address_parts if part) or "Address not available",
                "phone": tags.get("phone") or tags.get("contact:phone") or "",
                "opening_status": tags.get("opening_hours", ""),
                "latitude": float(coords["lat"]),
                "longitude": float(coords["lon"]),
                "participating": False,
                "source": "OpenStreetMap",
                "availability": "Stock availability not verified — contact pharmacy.",
                "price": None,
                "updated_at": "",
            })
        if len(_OSM_CACHE) > 1000:
            now_monotonic = time.monotonic()
            for key, entry in list(_OSM_CACHE.items()):
                if entry[0] <= now_monotonic:
                    _OSM_CACHE.pop(key, None)
        _OSM_CACHE[cache_key] = (time.monotonic() + 60, pharmacies)
        return pharmacies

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
        "highest": None, "estimated_savings": 0.0, "savings_percentage": 0.0,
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
               i.medicine_id,i.quantity,i.price,i.updated_at,h.recorded_at price_recorded_at
        FROM inventory i JOIN pharmacies p ON p.id=i.pharmacy_id
        JOIN users u ON u.id=p.owner_id
        JOIN medicine_price_history h ON h.id=(
            SELECT h2.id FROM medicine_price_history h2
            WHERE h2.inventory_id=i.id ORDER BY h2.recorded_at DESC,h2.id DESC LIMIT 1
        )
        LEFT JOIN pharmacy_fulfilment_options fo ON fo.pharmacy_id=p.id
        WHERE p.verified=1 AND u.email NOT LIKE '%.invalid'
          AND i.verification_status='verified' AND h.is_verified=1 AND h.is_simulated=0
          AND h.price=i.price AND h.quantity=i.quantity
          AND {method_filter} AND i.medicine_id IN ({placeholders})
    """, medicine_ids).fetchall()
    pharmacies = {}
    for row in rows:
        record = dict(row)
        if not inventory_is_fresh(record["updated_at"]) or not inventory_is_fresh(record["price_recorded_at"]):
            continue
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
        comparison["highest"] = max(complete_plans, key=lambda plan: (plan["total"], len(plan["pharmacy_ids"]), plan["average_age_hours"]))
        comparison["estimated_savings"] = round(comparison["highest"]["total"] - comparison["lowest"]["total"], 2)
        comparison["savings_percentage"] = round(
            (comparison["estimated_savings"] / comparison["highest"]["total"] * 100)
            if comparison["highest"]["total"] else 0.0, 1)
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

def build_demo_basket_comparison(db, items, dataset, locality_query):
    comparison = {
        "fulfillment_method": "pickup", "pharmacies": [], "unavailable": [],
        "lowest": None, "single": None, "balanced": None, "limited": False,
        "highest": None, "estimated_savings": 0.0, "savings_percentage": 0.0,
    }
    if not items:
        return comparison

    locality = find_demo_locality(dataset, locality_query) or dataset["localities"][0]
    demo_results = demo_pharmacy_results(db, dataset, locality["name"])
    pharmacies = {}
    for row in demo_results["pharmacies"]:
        pharmacy = {
            "id": row["id"], "name": row["name"], "address": row["address"],
            "city": row["locality"], "phone": "", "delivery_charge": 0,
            "demo_label": "DEMO", "listings": {},
        }
        for item in row["inventory"]:
            listing = dict(
                item, pharmacy_id=row["id"], pharmacy_name=row["name"],
                age_hours=0, updated_at="",
            )
            pharmacy["listings"][item["medicine_id"]] = listing
        pharmacies[row["id"]] = pharmacy

    for item in items:
        sufficient = [
            pharmacy for pharmacy in pharmacies.values()
            if (listing := pharmacy["listings"].get(item["medicine_id"]))
            and listing["quantity"] >= item["quantity"]
        ]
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
                "updated_at": "", "age_hours": 0, "demo_label": "DEMO",
            })
        partial = _plan_for_pharmacies(pharmacies, items, [pharmacy["id"]], "pickup", require_complete=False)
        pharmacy["summary_items"] = summary_items
        pharmacy["covered_count"] = partial["covered_count"] if partial else 0
        pharmacy["partial_total"] = partial["total"] if partial else 0
        comparison["pharmacies"].append(pharmacy)
    comparison["pharmacies"].sort(
        key=lambda pharmacy: (-pharmacy["covered_count"], pharmacy["partial_total"], pharmacy["name"]),
    )
    if not pharmacies:
        return comparison

    pharmacy_ids = list(pharmacies)
    complete_plans = []
    for count in range(1, len(pharmacy_ids) + 1):
        for candidate_set in combinations(pharmacy_ids, count):
            plan = _plan_for_pharmacies(pharmacies, items, candidate_set, "pickup")
            if plan:
                complete_plans.append(plan)
    if complete_plans:
        comparison["lowest"] = min(complete_plans, key=lambda plan: (plan["total"], len(plan["pharmacy_ids"])))
        comparison["highest"] = max(complete_plans, key=lambda plan: (plan["total"], len(plan["pharmacy_ids"])))
        comparison["estimated_savings"] = round(comparison["highest"]["total"] - comparison["lowest"]["total"], 2)
        comparison["savings_percentage"] = round(
            comparison["estimated_savings"] / comparison["highest"]["total"] * 100
            if comparison["highest"]["total"] else 0.0, 1,
        )
        comparison["balanced"] = min(
            complete_plans,
            key=lambda plan: (
                plan["total"] + max(0, len(plan["pharmacy_ids"]) - 1) * 25,
                plan["total"],
            ),
        )
    partial_plans = [
        _plan_for_pharmacies(pharmacies, items, [pharmacy_id], "pickup", require_complete=False)
        for pharmacy_id in pharmacy_ids
    ]
    partial_plans = [plan for plan in partial_plans if plan and plan["covered_count"]]
    if partial_plans:
        comparison["single"] = min(
            partial_plans,
            key=lambda plan: (-plan["covered_count"], 0 if plan["complete"] else 1, plan["total"]),
        )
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
    if not raw or len(raw) > app.config["PRESCRIPTION_MAX_BYTES"]:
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
            import pymupdf as fitz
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

def _google_vision_text(image_contents):
    api_key = os.environ.get("GOOGLE_VISION_API_KEY", "").strip()
    if not api_key:
        return "", "needs_configuration", "google_vision_not_configured"
    payload = {
        "requests": [{
            "image": {"content": base64.b64encode(content).decode("ascii")},
            "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
        } for content in image_contents],
    }
    request_data = json.dumps(payload).encode("utf-8")
    request_obj = urllib.request.Request(
        "https://vision.googleapis.com/v1/images:annotate?key=" + urllib.parse.quote(api_key, safe=""),
        data=request_data,
        method="POST",
        headers={"content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request_obj, timeout=45) as response:
            response_data = json.loads(response.read(2_000_000).decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        app.logger.warning("Google Vision OCR request failed with HTTP %s", exc.code)
        return "", "failed", "google_vision_request_failed"
    except (urllib.error.URLError, TimeoutError, ValueError):
        app.logger.warning("Google Vision OCR request failed due to a transport or response error")
        return "", "failed", "google_vision_request_failed"
    responses = response_data.get("responses", [])
    page_text = []
    for result in responses:
        if result.get("error"):
            app.logger.warning("Google Vision OCR returned an error for a page")
            return "", "failed", "google_vision_processing_failed"
        annotation = result.get("fullTextAnnotation", {})
        text = annotation.get("text", "")
        if not text and result.get("textAnnotations"):
            text = result["textAnnotations"][0].get("description", "")
        if text.strip():
            page_text.append(text.strip())
    combined = "\n".join(page_text)[:12000]
    if not combined:
        return "", "failed", "no_text_detected"
    return combined, "extracted", ""

def extract_prescription_text(path, mime_type, provider="local"):
    """Extract prescription text locally or through an explicitly selected cloud OCR."""
    try:
        import pymupdf as fitz
        from PIL import Image, ImageOps
        if mime_type == "application/pdf":
            document = fitz.open(path)
            try:
                embedded_text = "\n".join(page.get_text("text") for page in document).strip()
                if embedded_text:
                    return embedded_text[:12000], "extracted", ""
                image_contents = [
                    page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False).tobytes("png")
                    for page in document
                ]
            finally:
                document.close()
        else:
            with Image.open(path) as source:
                normalized = ImageOps.autocontrast(source.convert("L"))
                image_buffer = io.BytesIO()
                normalized.save(image_buffer, format="PNG")
                image_contents = [image_buffer.getvalue()]

        if provider == "google_vision":
            return _google_vision_text(image_contents)
        if provider != "local":
            return "", "failed", "unsupported_ocr_provider"
        import pytesseract
        tesseract_path = os.environ.get("TESSERACT_CMD", "").strip()
        if tesseract_path:
            pytesseract.pytesseract.tesseract_cmd = tesseract_path
        pages = []
        language = os.environ.get("TESSERACT_LANG", "eng").strip() or "eng"
        for content in image_contents:
            with Image.open(io.BytesIO(content)) as image:
                pages.append(pytesseract.image_to_string(image, lang=language))
        combined = "\n".join(pages).strip()[:12000]
        if not combined:
            return "", "failed", "no_text_detected"
        return combined, "extracted", ""
    except ImportError as exc:
        app.logger.warning("Prescription OCR dependency is unavailable: %s", type(exc).__name__)
        return "", "needs_configuration", "python_ocr_dependency_missing"
    except Exception as exc:
        missing_engine = exc.__class__.__name__ in ("TesseractNotFoundError", "TesseractError") and (
            "not installed" in str(exc).lower() or "not found" in str(exc).lower()
        )
        if isinstance(exc, OSError) or missing_engine:
            app.logger.warning("Prescription OCR engine is unavailable: %s", type(exc).__name__)
            return "", "needs_configuration", "tesseract_binary_missing"
        app.logger.warning("Prescription OCR processing failed: %s", type(exc).__name__)
        return "", "failed", "ocr_processing_failed"

def prescription_ocr_message(error_code):
    messages = {
        "tesseract_binary_missing": "Server-side Tesseract is not installed. Install Tesseract or configure Google Cloud Vision and consent to cloud processing.",
        "python_ocr_dependency_missing": "Server OCR dependencies are missing. Install the requirements for Pillow, PyMuPDF and pytesseract.",
        "google_vision_not_configured": "Google Cloud Vision is not configured. Set GOOGLE_VISION_API_KEY on the server, or choose local OCR.",
        "no_text_detected": "No readable text was detected. Try a clearer image or enter the medicine details manually.",
        "google_vision_request_failed": "Google Cloud Vision could not process this upload. Retry later or choose local OCR.",
        "google_vision_processing_failed": "Google Cloud Vision could not read one or more pages. Retry or enter the medicine details manually.",
        "ocr_processing_failed": "OCR could not process this file. Review it and enter medicine details manually.",
    }
    return messages.get(error_code or "", "")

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
        instructions_match = re.search(r"\b\d+\s*-\s*\d+\s*-\s*\d+\b", line)
        if not instructions_match:
            instructions_match = re.search(
                r"\b(?:take|tab|tablet|cap|capsule)\s+[\w./-]{1,24}(?:\s+(?:after|before|with)\s+\w+)?",
                line, re.I,
            )
        brand_match = re.search(r"\bbrand\s*[:=-]\s*([A-Za-z0-9][A-Za-z0-9 -]{1,60})", line, re.I)
        raw_name = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|%|iu)\b.*$", "", line, flags=re.I).strip(" -,:;")
        if len(raw_name) < 3:
            raw_name = line[:120]
        candidates.append({
            "raw_name": raw_name[:120], "brand_name": brand_match.group(1).strip()[:60] if brand_match else "",
            "dosage_form": form_match.group(0).title() if form_match else "",
            "strength": strength_match.group(0) if strength_match else "",
            "dosage_instructions": instructions_match.group(0) if instructions_match else "",
            "frequency": frequency_match.group(0) if frequency_match else "",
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
.navlinks{display:flex;gap:20px;align-items:center;color:#53635d;font-size:14px;min-width:0}.navlinks a:hover{color:var(--green)}.wrap{max-width:1180px;margin:0 auto;padding:32px 22px 70px}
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
@media(max-width:800px){.hero{grid-template-columns:1fr;padding:34px}.hero-art{display:none}.grid{grid-template-columns:1fr 1fr}.navlinks{gap:10px;overflow-x:auto;max-width:70vw;white-space:nowrap;scrollbar-width:none}.navlinks::-webkit-scrollbar{display:none}.navlinks .hide-mobile{display:none}}
@media(max-width:560px){.wrap{padding:20px 14px 50px}.nav{padding:0 14px;height:64px}.brand{font-size:20px;flex-shrink:0}.navlinks{max-width:calc(100vw - 130px);gap:10px}.navlinks a{flex-shrink:0}.grid,.grid-2,.form-row{grid-template-columns:1fr}.hero{border-radius:18px;padding:28px 22px}.hero h1{font-size:37px}.section-head{align-items:start;flex-direction:column}.form-card{padding:22px 17px}.searchbar{flex-direction:column}}
"""

BASE = r"""
<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ title }} · MediFind</title><style>{{ css|safe }}</style></head><body>
<nav class="nav"><a class="brand" href="{{ url_for('home') }}"><span class="brand-mark">✚</span>MediFind</a>
<div class="navlinks" role="navigation" aria-label="Main navigation">
{% if user %}
<a href="{{ url_for('dashboard') }}">Dashboard</a>
{% if user.role == 'customer' and demo_user %}<a href="{{ url_for('demo_search_page') }}">DEMO locality finder</a><a href="{{ url_for('basket') }}">DEMO basket</a>
{% elif user.role == 'customer' %}<a href="{{ url_for('search') }}">Find medicine</a><a href="{{ url_for('voice_assistant') }}">Voice assistant</a><a href="{{ url_for('basket') }}">Basket</a><a href="{{ url_for('customer_alerts') }}">Price alerts</a><a href="{{ url_for('premium') }}">Premium</a><a href="{{ url_for('health_assistant') }}">Health assistant</a>{% endif %}
{% if user.role == 'pharmacy' %}<a href="{{ url_for('inventory') }}">Inventory</a><a href="{{ url_for('pharmacy_basket_requests') }}">Basket requests</a><a href="{{ url_for('pharmacy_enquiries') }}">Enquiries</a>{% endif %}
{% if user.role == 'admin' %}<a href="{{ url_for('admin_dashboard') }}">Admin</a>{% endif %}
<span class="hide-mobile">{{ user.name }}</span><a class="btn btn-small" href="{{ url_for('logout') }}">Log out</a>
{% else %}<a href="{{ url_for('login') }}">Log in</a><a class="btn btn-small" href="{{ url_for('register') }}">Get started</a>{% endif %}
</div></nav>
<main class="wrap">
<div class="back-row"><button class="back-btn" type="button" onclick="if(history.length>1){history.back()}else{location.href='{{ url_for('dashboard') if user else url_for('home') }}'}">← Back</button></div>
{% with messages = get_flashed_messages(with_categories=true) %}{% for category,message in messages %}<div class="flash {{ category }}">{{ message }}</div>{% endfor %}{% endwith %}
{% if demo_mode %}<div class="flash warning" role="status"><strong>DEMO MODE:</strong> Pharmacy locations, contacts, inventory, quantities and prices are illustrative only. They are not real listings or verified offers.</div>{% endif %}
{{ content|safe }}
</main><script>function mfBack(){if(history.length>1){history.back()}else{location.href="/"}}</script><div class="footer">MediFind · Medicine availability discovery platform · Always confirm stock and price with the pharmacy.</div>
</body></html>
"""

def page(title, template, **context):
    context.setdefault("user", current_user())
    inner = render_template_string(template, **context)
    demo_user = is_demo_customer()
    return render_template_string(
        BASE, title=title, content=inner, css=CSS, user=current_user(),
        demo_mode=demo_user, demo_user=demo_user, demo_feature_enabled=demo_enabled(),
    )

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
<div class="card"><h3>🏥 I manage a pharmacy</h3><p class="muted">Register your pharmacy, maintain inventory and respond to customer enquiries.</p><a class="btn btn-outline" href="{{ url_for('register', role='pharmacy') }}">Register pharmacy</a></div>
{% if demo_feature_enabled %}<div class="card"><h3>DEMO locality finder</h3><p class="muted">Explore clearly labelled simulated Bengaluru pharmacies, sample inventory and a separate demo basket. No real orders or SMS are sent.</p><a class="btn btn-outline" href="{{ url_for('demo_start') }}">Open DEMO experience</a></div>{% endif %}</div>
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
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Medicine discovery</div><h2>Search medicines and nearby pharmacies</h2><div class="muted">Catalogue matches do not imply stock. Only recent inventory from verified MedFind pharmacies is shown as verified.</div></div></div>
<form class="card" method="get" action="{{ url_for('search') }}"><div class="form-row"><div><label>Medicine, brand or composition</label><input name="q" value="{{ q }}" placeholder="Name, brand or ingredient"></div><div><label>Area (optional inventory filter)</label><input name="city" value="{{ city }}" placeholder="City / locality"></div></div><div class="form-row"><div><label>Strength</label><input name="strength" value="{{ strength }}" placeholder="e.g. 500 mg"></div><div><label>Dosage form</label><input name="form" value="{{ form }}" placeholder="e.g. tablet"></div></div><button class="btn" style="margin-top:15px">Search medicines</button></form>
{% if q %}<div class="section-head"><div><h2>Medicine results</h2><div class="muted">{{ results|length }} catalogue match(es) for “{{ q }}”</div></div></div>
{% if results %}<div class="grid-2">{% for r in results %}<div class="card"><h3>{{ r.name }}{% if r.brand_name %} <span class="muted" style="font-weight:500">({{ r.brand_name }})</span>{% endif %}</h3><div class="muted">{{ r.strength }} {{ r.form }}{% if r.ingredient %} · Composition: {{ r.ingredient }}{% endif %}</div><div class="small muted" style="margin-top:8px">{{ r.available_pharmacy_count }} verified pharmacy offer(s) with recent stock</div><div class="stat" style="font-size:20px;margin-top:8px">{% if r.lowest_verified_price is not none %}Lowest verified price {{ money(r.lowest_verified_price) }}{% else %}No recent verified price{% endif %}</div><span class="badge {{ 'good' if r.available_pharmacy_count else 'warn' }}">{{ 'Recent stock reported' if r.available_pharmacy_count else 'Stock availability not verified' }}</span><div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px">{% if user and user.role=='customer' %}<form method="post" action="{{ url_for('basket_add') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><input type="hidden" name="medicine_id" value="{{ r.id }}"><input type="number" name="quantity" min="1" max="999" value="1" aria-label="Quantity" style="width:65px;padding:8px"><button class="btn btn-small">Add to basket</button></form><a class="btn btn-small btn-outline" href="{{ url_for('customer_alerts') }}">Track price</a>{% endif %}<a class="btn btn-small btn-outline" href="{{ url_for('medicine_price_history', medicine_id=r.id) }}">Price history</a></div>
{% if r.offers %}<div style="margin-top:12px"><strong class="small">Verified participating offers</strong>{% for offer in r.offers %}<div class="pharmacy-card"><div><strong>{{ offer.pharmacy_name }}</strong><div class="small muted">{{ offer.address }}, {{ offer.city }}</div><div class="small">{{ offer.quantity }} in reported stock · updated {{ offer.updated_at[:16].replace('T',' ') }}</div></div><div style="text-align:right"><strong>{{ money(offer.price) }}</strong>{% if user and user.role=='customer' %}<form method="post" action="{{ url_for('enquiry', inventory_id=offer.inventory_id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn btn-small btn-outline" style="margin-top:5px">Ask pharmacy</button></form>{% endif %}</div></div>{% endfor %}</div>{% endif %}</div>{% endfor %}</div>
{% else %}<div class="card empty">{% if catalogue_empty %}<h3>No medicine catalogue is loaded</h3><p>Search works independently of pharmacy stock, but this database has no catalogue records yet. Import an authorized catalogue, or enable demo data only in an isolated test environment.</p>{% else %}<h3>No matching medicines found</h3><p>Try a shorter name or search by brand, composition, strength or dosage form. Search results do not depend on pharmacy inventory.</p>{% endif %}</div>{% endif %}{% endif %}
<div class="section-head"><div><h2>Nearby pharmacy discovery</h2><div class="muted">OpenStreetMap locations are independent listings, not MedFind partners. Their stock is never represented as verified.</div></div></div>
<div class="card"><div class="form-row"><div><label>Search radius</label><select id="nearby-radius"><option value="2">2 km</option><option value="5" selected>5 km</option><option value="10">10 km</option><option value="20">20 km</option></select></div><div><label>Manual locality or PIN code</label><div class="searchbar"><input id="nearby-locality" maxlength="120" placeholder="Enter area or PIN code"><button class="btn btn-outline" id="nearby-find" type="button">Find area</button></div></div></div><button class="btn btn-small btn-outline" id="nearby-location" type="button" style="margin-top:10px">Use my current location</button><span id="nearby-status" class="small muted" style="display:block;margin-top:8px">Requesting device location…</span><div style="display:flex;gap:8px;margin-top:14px"><button class="btn btn-small" id="nearby-show-list" type="button">List view</button><button class="btn btn-small btn-outline" id="nearby-show-map" type="button">Map view</button></div><div id="nearby-map" role="region" aria-label="Nearby pharmacy map" style="position:relative;width:100%;height:420px;min-height:320px;max-height:65vh;margin-top:12px;border-radius:12px;display:none"><div id="nearby-map-error" role="status" hidden style="position:absolute;z-index:1000;top:10px;left:10px;right:10px;background:#fff4df;color:#805600;padding:10px;border-radius:8px;box-shadow:0 2px 8px #0002;pointer-events:none"></div></div><div id="nearby-list" class="grid-2" style="margin-top:12px"></div></div>
<div class="small muted" style="margin-top:8px">Map data © OpenStreetMap contributors. Map tiles © OpenStreetMap. Registered pharmacies require verified coordinates; other nearby pins are unverified OpenStreetMap listings.</div>
{% if user and user.role=='customer' and q %}<div class="card" style="margin-top:18px"><h3>Can't find your medicine?</h3><form method="post" action="{{ url_for('medicine_request') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><div class="form-row"><div><label>Medicine name</label><input name="medicine_name" required value="{{ q }}"></div><div><label>Strength (optional)</label><input name="strength" value="{{ strength }}"></div></div><label>City / area</label><input name="request_city" value="{{ city }}" placeholder="Your area"><label>Additional details (optional)</label><textarea name="notes" maxlength="500"></textarea><button class="btn" style="margin-top:12px">Submit medicine request</button></form></div>{% endif %}
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<script>
(function(){
  const status=document.getElementById("nearby-status"), list=document.getElementById("nearby-list"), mapNode=document.getElementById("nearby-map"), mapError=document.getElementById("nearby-map-error");
  let position=null, map=null, markers=null, customerMarker=null, lastRows=[], requestNumber=0;
  const radius=document.getElementById("nearby-radius");
  function showMessage(message){status.textContent=message;}
  function showMapError(message){mapError.textContent=message;mapError.hidden=false;}
  function validCoordinates(place){return Number.isFinite(Number(place.latitude))&&Number.isFinite(Number(place.longitude))&&Number(place.latitude)>=-90&&Number(place.latitude)<=90&&Number(place.longitude)>=-180&&Number(place.longitude)<=180;}
  function renderMarkers(){
    if(!map||!markers)return;
    markers.clearLayers();
    if(position&&validCoordinates(position)){
      if(customerMarker)map.removeLayer(customerMarker);
      customerMarker=window.L.circleMarker([position.latitude,position.longitude],{radius:8,color:"#2563eb",fillColor:"#60a5fa",fillOpacity:1}).addTo(map).bindPopup("Your location");
    }else if(customerMarker){
      map.removeLayer(customerMarker);customerMarker=null;
    }
    lastRows.filter(validCoordinates).forEach(function(pharmacy){
      const marker=window.L.circleMarker([Number(pharmacy.latitude),Number(pharmacy.longitude)],{radius:8,color:pharmacy.participating?"#087f5b":"#64748b",fillColor:pharmacy.participating?"#10a37f":"#94a3b8",fillOpacity:.9}).addTo(markers);
      const popup=document.createElement("div");
      appendText(popup,"strong",pharmacy.name);
      appendText(popup,"div",pharmacy.address||"Address not available");
      appendText(popup,"div",Number(pharmacy.distance_km||0).toFixed(1)+" km away");
      appendText(popup,"div",pharmacy.availability||"Stock availability not verified — contact pharmacy.");
      if(pharmacy.price!==null&&pharmacy.price!==undefined)appendText(popup,"strong","Verified price: ₹"+Number(pharmacy.price).toFixed(2));
      if(pharmacy.updated_at)appendText(popup,"div","Inventory updated "+String(pharmacy.updated_at).slice(0,16).replace("T"," "));
      const directions=document.createElement("a");
      directions.href="https://www.google.com/maps/dir/?api=1&destination="+encodeURIComponent(pharmacy.latitude+","+pharmacy.longitude);
      directions.target="_blank";directions.rel="noopener";directions.textContent="Directions";popup.appendChild(directions);
      marker.bindPopup(popup);
    });
    if(position&&validCoordinates(position)){
      const bounds=[];
      markers.eachLayer(function(layer){bounds.push(layer.getLatLng());});
      bounds.push(customerMarker.getLatLng());
      map.fitBounds(bounds,{padding:[25,25],maxZoom:14});
    }else if(!markers.getLayers().length){
      map.setView([20.5937,78.9629],5);
    }
  }
  function mapReady(){
    if(!window.L){showMapError("Map library could not load. Use the nearby list instead.");showMessage("Map library could not load. The nearby list is still available.");return false;}
    if(!map){
      try{
        map=window.L.map(mapNode).setView([20.5937,78.9629],5);
        const tiles=window.L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",{maxZoom:19,attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'});
        tiles.on("tileerror",function(){showMapError("Map tiles could not be loaded. Check your connection or use the nearby list.");});
        tiles.on("tileload",function(){mapError.hidden=true;});
        tiles.addTo(map);
        markers=window.L.layerGroup().addTo(map);
        map.on("load",renderMarkers);
      }catch(error){
        if(map)map.remove();
        map=null;
        markers=null;
        showMapError("The map could not be initialized. Use the nearby list instead.");
        showMessage("The map could not be initialized. The nearby list is still available.");
        return false;
      }
    }
    window.requestAnimationFrame(function(){if(map){map.invalidateSize();renderMarkers();}});
    return true;
  }
  function appendText(parent, tag, text, className){const el=document.createElement(tag);el.textContent=text;if(className)el.className=className;parent.appendChild(el);return el;}
  function render(rows){
    lastRows=rows;list.replaceChildren();
    if(!rows.length)appendText(list,"div","No pharmacy locations found in this radius.","card empty");
    rows.forEach(function(pharmacy){
      const card=document.createElement("article");card.className="card";
      appendText(card,"h3",pharmacy.name);appendText(card,"div",pharmacy.address||"Address not available","small muted");
      appendText(card,"div",(Number(pharmacy.distance_km||0).toFixed(1))+" km away · "+(pharmacy.participating?"Verified MedFind pharmacy":"OpenStreetMap listing; not a MedFind participant"),"small");
      if(pharmacy.opening_status)appendText(card,"div",(pharmacy.participating?"Opening status: ":"Reported opening hours (not verified): ")+pharmacy.opening_status,"small muted");
      else if(pharmacy.participating)appendText(card,"div","Opening status not provided.","small muted");
      appendText(card,"div",pharmacy.availability||"Stock availability not verified — contact pharmacy.","small muted");
      if(pharmacy.price!==null&&pharmacy.price!==undefined)appendText(card,"strong","Verified price: ₹"+Number(pharmacy.price).toFixed(2));
      if(pharmacy.updated_at)appendText(card,"div","Inventory updated "+String(pharmacy.updated_at).slice(0,16).replace("T"," "),"small muted");
      if(pharmacy.phone){const tel=document.createElement("a");tel.href="tel:"+pharmacy.phone;tel.textContent="Call "+pharmacy.phone;tel.className="btn btn-small btn-outline";tel.style.marginTop="8px";card.appendChild(tel);}
      const directions=document.createElement("a");directions.href="https://www.google.com/maps/dir/?api=1&destination="+encodeURIComponent(pharmacy.latitude+","+pharmacy.longitude);directions.target="_blank";directions.rel="noopener";directions.textContent="Directions";directions.className="btn btn-small";directions.style.margin="8px";card.appendChild(directions);list.appendChild(card);
    });
    if(map&&mapNode.style.display!=="none")renderMarkers();
  }
  async function loadNearby(){
    if(!position)return;showMessage("Loading pharmacies from participating MedFind records and OpenStreetMap…");
    const thisRequest=++requestNumber;
    const params=new URLSearchParams({lat:position.latitude,lon:position.longitude,radius:radius.value,q:{{ q|tojson }}});
    try{const response=await fetch("{{ url_for('nearby_pharmacies_api') }}?"+params.toString());const data=await response.json();if(!response.ok)throw new Error(data.error||"Nearby search failed.");if(thisRequest!==requestNumber)return;render(data.pharmacies||[]);let text=(data.pharmacies||[]).length+" location(s) found within "+radius.value+" km.";if(data.message)text+=" "+data.message;showMessage(text);}
    catch(error){if(thisRequest!==requestNumber)return;render([]);showMessage(error.message||"Nearby search failed. Try again or enter a locality.");}
  }
  function requestLocation(){if(!navigator.geolocation){showMessage("Device location is unavailable. Enter a locality or PIN code.");return;}showMessage("Waiting for location permission…");navigator.geolocation.getCurrentPosition(function(result){position={latitude:result.coords.latitude,longitude:result.coords.longitude};loadNearby();},function(){showMessage("Location permission denied or unavailable. Enter a locality or PIN code.");},{enableHighAccuracy:true,timeout:12000,maximumAge:60000});}
  document.getElementById("nearby-location").addEventListener("click",requestLocation);
  radius.addEventListener("change",loadNearby);
  document.getElementById("nearby-show-list").addEventListener("click",function(){mapNode.style.display="none";list.style.display="grid";});
  document.getElementById("nearby-show-map").addEventListener("click",function(){mapNode.style.display="block";list.style.display="none";if(mapReady()){if(position)loadNearby();}else{mapNode.style.display="none";list.style.display="grid";}});
  document.getElementById("nearby-find").addEventListener("click",async function(){const query=document.getElementById("nearby-locality").value.trim();if(query.length<3){showMessage("Enter a locality or PIN code with at least 3 characters.");return;}showMessage("Finding locality…");try{const response=await fetch("{{ url_for('geocode_locality_api') }}?q="+encodeURIComponent(query));const data=await response.json();if(!response.ok)throw new Error(data.error||"Locality lookup failed.");position={latitude:data.latitude,longitude:data.longitude};loadNearby();}catch(error){showMessage(error.message||"Locality lookup failed.");}});
  window.addEventListener("resize",function(){if(map&&mapNode.style.display!=="none")map.invalidateSize();});
  requestLocation();
})();
</script>
"""

DEMO_SEARCH = r"""
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<div class="section-head"><div><div class="eyebrow" style="color:#a96b08">DEMO pharmacy finder</div><h2>Explore simulated Bengaluru pharmacies</h2><div class="muted">Every pharmacy, contact, coordinate, quantity and price here is illustrative. Nothing is live or verified.</div></div></div>
<form id="demo-search-form" class="card"><div class="form-row"><div><label for="demo-locality">Bengaluru locality</label><input id="demo-locality" name="locality" list="demo-locality-options" value="{{ selected_locality }}" required autocomplete="off" placeholder="e.g. Jayanagar"><datalist id="demo-locality-options">{% for locality in localities %}<option value="{{ locality }}">{% endfor %}</datalist></div><div><label for="demo-medicine-query">Medicine (optional)</label><input id="demo-medicine-query" name="q" placeholder="Name, generic or composition"></div></div><button class="btn" style="margin-top:12px">Search DEMO locality</button></form>
<div id="demo-status" class="small muted" role="status" aria-live="polite" style="margin-top:12px">Enter a supported locality. This demo does not request device location.</div>
<div style="display:flex;gap:8px;margin-top:14px"><button class="btn btn-small" id="demo-show-list" type="button">List view</button><button class="btn btn-small btn-outline" id="demo-show-map" type="button">Map view</button></div>
<div id="demo-map" role="region" aria-label="DEMO pharmacy map" style="position:relative;width:100%;height:420px;min-height:320px;max-height:65vh;margin-top:12px;border-radius:12px;display:none"><div id="demo-map-error" role="status" hidden style="position:absolute;z-index:1000;top:10px;left:10px;right:10px;background:#fff4df;color:#805600;padding:10px;border-radius:8px;pointer-events:none"></div></div>
<div id="demo-list" class="grid-2" style="margin-top:12px"></div>
<div class="small muted" style="margin-top:8px">DEMO coordinates are approximate locality examples. Map tiles © OpenStreetMap contributors.</div>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<script>
(function(){
  const form=document.getElementById("demo-search-form"), localityInput=document.getElementById("demo-locality"), queryInput=document.getElementById("demo-medicine-query");
  const status=document.getElementById("demo-status"), list=document.getElementById("demo-list"), mapNode=document.getElementById("demo-map"), mapError=document.getElementById("demo-map-error");
  const api={{ url_for('demo_pharmacies_api')|tojson }}, csrf={{ csrf_token()|tojson }};
  let map=null, layer=null, rows=[], reference=null;
  function text(parent,tag,value,className){const element=document.createElement(tag);element.textContent=value;if(className)element.className=className;parent.appendChild(element);return element;}
  function validCoordinates(place){
    if(!place||place.latitude===null||place.longitude===null||place.latitude===undefined||place.longitude===undefined||place.latitude===""||place.longitude==="")return false;
    const latitude=Number(place.latitude),longitude=Number(place.longitude);
    return Number.isFinite(latitude)&&Number.isFinite(longitude)&&latitude>=-90&&latitude<=90&&longitude>=-180&&longitude<=180;
  }
  function renderList(){
    list.replaceChildren();
    if(!rows.length){text(list,"div","No DEMO pharmacy results for this locality or medicine.","card empty");return;}
    rows.forEach(function(pharmacy){
      const card=document.createElement("article");card.className="card";
      text(card,"span","DEMO","badge warn");
      text(card,"h3",pharmacy.name);
      text(card,"div",pharmacy.address+" · "+pharmacy.locality,"small muted");
      text(card,"div",pharmacy.contact,"small muted");
      if(pharmacy.distance_km!==null&&Number.isFinite(Number(pharmacy.distance_km)))text(card,"div",Number(pharmacy.distance_km).toFixed(2)+" km · "+pharmacy.distance_label,"small muted");
      const inventory=document.createElement("div");inventory.style.marginTop="10px";
      pharmacy.inventory.forEach(function(item){
        const row=document.createElement("div");row.className="pharmacy-card";
        const details=document.createElement("div");
        text(details,"strong","DEMO · "+item.medicine_name+" "+item.strength+" "+item.form);
        text(details,"div",item.availability,"small muted");
        const price=document.createElement("strong");price.textContent="DEMO price ₹"+Number(item.price).toFixed(2);row.appendChild(details);row.appendChild(price);inventory.appendChild(row);
        const addForm=document.createElement("form");addForm.method="post";addForm.action={{ url_for('basket_add')|tojson }};addForm.style.marginTop="6px";
        [[ "_csrf",csrf ],[ "medicine_id",String(item.medicine_id) ],[ "quantity","1" ]].forEach(function(pair){const input=document.createElement("input");input.type="hidden";input.name=pair[0];input.value=pair[1];addForm.appendChild(input);});
        const button=document.createElement("button");button.type="submit";button.className="btn btn-small btn-outline";button.textContent="Add to DEMO basket";addForm.appendChild(button);inventory.appendChild(addForm);
      });
      card.appendChild(inventory);list.appendChild(card);
    });
  }
  function mapReady(){
    if(!window.L){mapError.hidden=false;mapError.textContent="Map library could not load. Use the DEMO list instead.";return false;}
    if(!map){
      try{
        map=window.L.map(mapNode).setView([0,0],2);
        const tiles=window.L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",{maxZoom:19,attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'});
        tiles.on("tileerror",function(){mapError.hidden=false;mapError.textContent="Map tiles could not load. Use the DEMO list instead.";});
        tiles.on("tileload",function(){mapError.hidden=true;});
        tiles.addTo(map);layer=window.L.layerGroup().addTo(map);
      }catch(error){if(map)map.remove();map=null;layer=null;mapError.hidden=false;mapError.textContent="DEMO map could not initialize. Use the list instead.";return false;}
    }
    window.requestAnimationFrame(function(){if(map){map.invalidateSize();renderMarkers();}});
    return true;
  }
  function renderMarkers(){
    if(!map||!layer)return;
    layer.clearLayers();
    const points=[];
    if(reference&&validCoordinates(reference)){
      const localityMarker=window.L.circleMarker([Number(reference.latitude),Number(reference.longitude)],{radius:8,color:"#805600",fillColor:"#ffc44d",fillOpacity:0.9}).addTo(layer);
      const localityPopup=document.createElement("div");text(localityPopup,"strong","DEMO locality reference");text(localityPopup,"div","Approximate locality centre only — not your device location.");localityMarker.bindPopup(localityPopup);
      points.push([Number(reference.latitude),Number(reference.longitude)]);
    }
    rows.filter(validCoordinates).forEach(function(pharmacy){
      const marker=window.L.marker([Number(pharmacy.latitude),Number(pharmacy.longitude)]).addTo(layer);
      const popup=document.createElement("div");text(popup,"strong","DEMO · "+pharmacy.name);text(popup,"div",pharmacy.address);text(popup,"div",pharmacy.contact);
      if(pharmacy.distance_km!==null)text(popup,"div",pharmacy.distance_km.toFixed(2)+" km · "+pharmacy.distance_label);
      pharmacy.inventory.forEach(function(item){text(popup,"div","DEMO "+item.medicine_name+" "+item.strength+" "+item.form+" · "+item.quantity+" sample units · ₹"+Number(item.price).toFixed(2));});
      marker.bindPopup(popup);points.push(marker.getLatLng());
    });
    if(points.length)map.fitBounds(points,{padding:[25,25],maxZoom:15});
  }
  async function search(){
    const locality=localityInput.value.trim();if(locality.length<2){status.textContent="Enter a supported Bengaluru locality.";return;}
    status.textContent="Loading DEMO locality data…";
    const params=new URLSearchParams({locality:locality,q:queryInput.value.trim()});
    try{
      const response=await fetch(api+"?"+params.toString());const data=await response.json();
      if(!response.ok)throw new Error(data.error||"DEMO locality search failed.");
      rows=data.pharmacies||[];reference=data.reference_location||null;renderList();
      status.textContent=data.message||"DEMO data loaded.";
      if(map&&mapNode.style.display!=="none")renderMarkers();
    }catch(error){rows=[];renderList();status.textContent=error.message||"DEMO locality search failed.";}
  }
  form.addEventListener("submit",function(event){event.preventDefault();search();});
  document.getElementById("demo-show-list").addEventListener("click",function(){mapNode.style.display="none";list.style.display="grid";});
  document.getElementById("demo-show-map").addEventListener("click",function(){mapNode.style.display="block";list.style.display="none";if(mapReady())renderMarkers();else{mapNode.style.display="none";list.style.display="grid";}});
  window.addEventListener("resize",function(){if(map&&mapNode.style.display!=="none")map.invalidateSize();});
  search();
})();
</script>
"""

VOICE_ASSISTANT = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Voice medicine assistant</div><h2>Search and navigate by voice or text</h2><div class="muted">Medicine results and pharmacy details come from the same verified MedFind search APIs.</div></div></div>
<div class="card"><label for="voice-language">Assistant language</label><select id="voice-language"><option value="en-IN">English</option><option value="kn-IN">Kannada</option></select>
<form id="voice-search-form"><label for="voice-command">Medicine or command</label><div class="searchbar"><input id="voice-command" autocomplete="off" placeholder="Search a medicine, e.g. paracetamol"><button class="btn" type="submit">Search</button></div></form>
<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:12px"><button class="btn btn-outline" id="voice-listen" type="button">Start voice input</button><button class="btn btn-outline" id="voice-open-basket" type="button">Open basket</button><button class="btn btn-outline" id="voice-open-prescription" type="button">Upload prescription</button><button class="btn btn-outline" id="voice-nearby" type="button">Find nearby pharmacies</button></div>
<div id="voice-status" class="small muted" role="status" aria-live="polite" style="margin-top:12px">Use text search if microphone access or speech recognition is unavailable.</div><p class="small muted">Kannada voice recognition and speech output depend on browser and device language support. You can correct the transcript before searching.</p></div>
<div id="voice-results" class="grid-2" style="margin-top:16px"></div>
<div class="section-head"><div><h2>Nearby pharmacies</h2><div class="muted">Only participating pharmacies can show verified stock or prices.</div></div></div>
<div class="card"><div class="form-row"><div><label for="voice-radius">Search radius</label><select id="voice-radius"><option value="2">2 km</option><option value="5" selected>5 km</option><option value="10">10 km</option><option value="20">20 km</option></select></div><div><label for="voice-locality">Locality or PIN code</label><div class="searchbar"><input id="voice-locality" maxlength="120" placeholder="Enter area or PIN code"><button class="btn btn-outline" id="voice-find-locality" type="button">Find area</button></div></div></div><div id="voice-pharmacies" class="grid-2" style="margin-top:12px"></div></div>
<script>
(function(){
  const commandInput=document.getElementById("voice-command");
  const language=document.getElementById("voice-language");
  const status=document.getElementById("voice-status");
  const resultsNode=document.getElementById("voice-results");
  const pharmaciesNode=document.getElementById("voice-pharmacies");
  const recognitionType=window.SpeechRecognition||window.webkitSpeechRecognition;
  const basketUrl={{ url_for('basket')|tojson }};
  const searchApi={{ url_for('medicine_search_api')|tojson }};
  const nearbyApi={{ url_for('nearby_pharmacies_api')|tojson }};
  const geocodeApi={{ url_for('geocode_locality_api')|tojson }};
  const addUrl={{ url_for('basket_add')|tojson }};
  const csrf={{ csrf_token()|tojson }};
  let recognition=null, currentResults=[], currentLocation=null, currentMedicineQuery="";
  function setStatus(message){status.textContent=message;}
  function addText(parent,tag,text,className){const element=document.createElement(tag);element.textContent=text;if(className)element.className=className;parent.appendChild(element);return element;}
  function speak(message){
    setStatus(message);
    if(!("speechSynthesis" in window)||!("SpeechSynthesisUtterance" in window))return;
    window.speechSynthesis.cancel();
    const utterance=new SpeechSynthesisUtterance(message);
    utterance.lang=language.value;
    const prefix=language.value.toLowerCase().split("-")[0];
    const voice=window.speechSynthesis.getVoices().find(function(candidate){return candidate.lang.toLowerCase().startsWith(prefix);});
    if(voice)utterance.voice=voice;
    window.speechSynthesis.speak(utterance);
  }
  function renderMedicines(rows,emptyMessage){
    resultsNode.replaceChildren();
    currentResults=rows;
    if(!rows.length){addText(resultsNode,"div",emptyMessage,"card empty");return;}
    rows.forEach(function(medicine){
      const card=document.createElement("article");card.className="card";
      addText(card,"h3",medicine.name+(medicine.brand_name?" ("+medicine.brand_name+")":""));
      addText(card,"div",medicine.strength+" "+medicine.form+(medicine.ingredient?" · Composition: "+medicine.ingredient:""),"small muted");
      addText(card,"div",medicine.available_pharmacy_count+" verified pharmacy offer(s) with recent stock","small muted");
      addText(card,"div",medicine.lowest_verified_price===null?"No recent verified price":"Lowest verified price ₹"+Number(medicine.lowest_verified_price).toFixed(2),"stat");
      addText(card,"div",medicine.available_pharmacy_count?"Recent stock reported":"Stock availability not verified — contact pharmacy.","small");
      if(medicine.offers.length){
        medicine.offers.forEach(function(offer){
          addText(card,"div",offer.pharmacy_name+" · "+offer.quantity+" reported · ₹"+Number(offer.price).toFixed(2)+" · updated "+String(offer.updated_at).slice(0,16).replace("T"," "),"small muted");
        });
      }
      const addButton=document.createElement("button");addButton.type="button";addButton.className="btn btn-small";addButton.textContent="Confirm and add to basket";
      addButton.addEventListener("click",function(){confirmAdd(medicine);});card.appendChild(addButton);
      resultsNode.appendChild(card);
    });
  }
  async function searchMedicines(query){
    currentMedicineQuery=query;
    const params=new URLSearchParams({q:query});
    setStatus("Searching the MedFind medicine catalogue…");
    try{
      const response=await fetch(searchApi+"?"+params.toString());
      const data=await response.json();
      if(!response.ok)throw new Error(data.error||"Medicine search failed.");
      const emptyMessage=data.catalogue_empty
        ?"No medicine catalogue is loaded. Import an authorized catalogue."
        :"No catalogue matches. Try a shorter name or check the spelling.";
      renderMedicines(data.results||[],emptyMessage);
      const count=(data.results||[]).length;
      const first=(data.results||[])[0];
      let responseText;
      if(language.value==="kn-IN"){
        responseText=count?count+" ಔಷಧ ಫಲಿತಾಂಶಗಳು ಕಂಡುಬಂದಿವೆ.":(data.catalogue_empty?"ಔಷಧ ಕ್ಯಾಟಲಾಗ್ ಲಭ್ಯವಿಲ್ಲ. ಅಧಿಕೃತ ಕ್ಯಾಟಲಾಗ್ ಆಮದುಮಾಡಿ.":"ಯಾವುದೇ ಔಷಧ ಹೊಂದಾಣಿಕೆ ಕಂಡುಬಂದಿಲ್ಲ.");
        if(first&&first.lowest_verified_price!==null)responseText+=" "+first.name+" ಗೆ ಇತ್ತೀಚಿನ ಪರಿಶೀಲಿತ ಕಡಿಮೆ ಬೆಲೆ "+Number(first.lowest_verified_price).toFixed(2)+" ರೂಪಾಯಿ.";
        else if(first)responseText+=" ಲಭ್ಯತೆ ಪರಿಶೀಲಿತವಾಗಿಲ್ಲ. ಔಷಧಾಲಯವನ್ನು ಸಂಪರ್ಕಿಸಿ.";
      }else{
        responseText=count+" catalogue match(es) found.";
        if(!count)responseText=data.catalogue_empty?"No medicine catalogue is loaded. Import an authorized catalogue.":"No matching medicines found.";
        if(first&&first.lowest_verified_price!==null)responseText+=" Lowest recent verified price for "+first.name+" is "+Number(first.lowest_verified_price).toFixed(2)+" rupees.";
        else if(first)responseText+=" Stock availability is not verified.";
      }
      speak(responseText);
    }catch(error){resultsNode.replaceChildren();setStatus(error.message||"Search failed. Check your connection and try again.");}
  }
  function confirmAdd(medicine){
    const label=medicine.name+" "+medicine.strength+" "+medicine.form;
    const confirmation=language.value==="kn-IN"?"ಈ ನಿಖರ ಔಷಧವನ್ನು ಬುಟ್ಟಿಗೆ ಸೇರಿಸಬೇಕೇ? ಇದು ನಿಮ್ಮಿಗೆ ಸೂಕ್ತವೆಂದು ದೃಢೀಕರಿಸುವುದಿಲ್ಲ: "+label:"Add this exact catalogue item to your basket? This does not confirm that it is suitable for you: "+label;
    if(!window.confirm(confirmation))return;
    const form=document.createElement("form");form.method="post";form.action=addUrl;
    [[ "_csrf",csrf ],[ "medicine_id",String(medicine.id) ],[ "quantity","1" ]].forEach(function(pair){
      const input=document.createElement("input");input.type="hidden";input.name=pair[0];input.value=pair[1];form.appendChild(input);
    });
    document.body.appendChild(form);form.submit();
  }
  function renderPharmacies(rows){
    pharmaciesNode.replaceChildren();
    if(!rows.length){addText(pharmaciesNode,"div","No pharmacy locations found in this radius.","card empty");return;}
    rows.forEach(function(pharmacy){
      const card=document.createElement("article");card.className="card";
      addText(card,"h3",pharmacy.name);
      addText(card,"div",pharmacy.address||"Address not available","small muted");
      addText(card,"div",Number(pharmacy.distance_km).toFixed(1)+" km · "+(pharmacy.participating?"Verified MedFind pharmacy":"Independent OpenStreetMap listing; not a participant"),"small");
      addText(card,"div",pharmacy.availability||"Stock availability not verified — contact pharmacy.","small muted");
      if(pharmacy.price!==null&&pharmacy.price!==undefined)addText(card,"strong","Verified price ₹"+Number(pharmacy.price).toFixed(2));
      const directions=document.createElement("a");directions.href="https://www.google.com/maps/dir/?api=1&destination="+encodeURIComponent(pharmacy.latitude+","+pharmacy.longitude);directions.target="_blank";directions.rel="noopener";directions.textContent="Directions";directions.className="btn btn-small btn-outline";card.appendChild(directions);
      pharmaciesNode.appendChild(card);
    });
  }
  async function loadPharmacies(latitude,longitude){
    currentLocation={latitude:latitude,longitude:longitude};
    const params=new URLSearchParams({lat:latitude,lon:longitude,radius:document.getElementById("voice-radius").value,q:currentMedicineQuery});
    setStatus("Finding nearby pharmacy locations…");
    try{
      const response=await fetch(nearbyApi+"?"+params.toString());const data=await response.json();
      if(!response.ok)throw new Error(data.error||"Nearby pharmacy search failed.");
      const rows=data.pharmacies||[];renderPharmacies(rows);
      const partners=rows.filter(function(row){return row.participating;}).length;
      const offers=rows.filter(function(row){return row.participating&&row.price!==null&&row.price!==undefined;}).length;
      const medicineSummary=currentMedicineQuery?(language.value==="kn-IN"?currentMedicineQuery+" ಗಾಗಿ "+offers+" ಪಾಲುದಾರ ಔಷಧಾಲಯಗಳಲ್ಲಿ ಇತ್ತೀಚಿನ ಪರಿಶೀಲಿತ ಬೆಲೆಗಳಿವೆ. ":"For "+currentMedicineQuery+", "+offers+" participating pharmacies report recent verified prices. "):"";
      speak(language.value==="kn-IN"?medicineSummary+rows.length+" ಔಷಧಾಲಯ ಸ್ಥಳಗಳು ಕಂಡುಬಂದಿವೆ. "+partners+" ಮೆಡಿಫೈಂಡ್ ಪರಿಶೀಲಿತ ಪಾಲುದಾರರು. ಇತರ ಸ್ಥಳಗಳ ಔಷಧ ಸಂಗ್ರಹ ಪರಿಶೀಲಿತವಲ್ಲ.":medicineSummary+rows.length+" pharmacy location(s) found. "+partners+" are verified MedFind participants. Other listings do not have verified stock.");
    }catch(error){pharmaciesNode.replaceChildren();setStatus(error.message||"Nearby pharmacy search failed.");}
  }
  async function useLocation(){
    if(!navigator.geolocation){setStatus("Device location is unavailable. Enter a locality or PIN code.");return;}
    setStatus("Waiting for location permission…");
    navigator.geolocation.getCurrentPosition(function(result){loadPharmacies(result.coords.latitude,result.coords.longitude);},function(){setStatus("Location permission was denied or unavailable. Enter a locality or PIN code.");},{enableHighAccuracy:true,timeout:12000,maximumAge:60000});
  }
  async function findLocality(){
    const query=document.getElementById("voice-locality").value.trim();
    if(query.length<3){setStatus("Enter a locality or PIN code with at least 3 characters.");return;}
    setStatus("Finding the locality…");
    try{
      const response=await fetch(geocodeApi+"?q="+encodeURIComponent(query));const location=await response.json();
      if(!response.ok)throw new Error(location.error||"Locality lookup failed.");
      loadPharmacies(location.latitude,location.longitude);
    }catch(error){setStatus(error.message||"Locality lookup failed.");}
  }
  function handleCommand(raw){
    const text=raw.trim();
    if(!text)return;
    commandInput.value=text;
    if(/(basket|cart|ಬಾಸ್ಕೆಟ್|ಕಾರ್ಟ್)/iu.test(text)&&/(open|go|show|take me|ಬಾಸ್ಕೆಟ್|ಕಾರ್ಟ್)/iu.test(text)){window.location.href=basketUrl;return;}
    if(/(prescription|ಪ್ರಿಸ್ಕ್ರಿಪ್ಷನ್|ಔಷಧ ಚೀಟಿ)/iu.test(text)){window.location.href=basketUrl+"#upload-prescription";return;}
    if(/(nearby|near me|pharmacy|chemist|ಹತ್ತಿರ|ಔಷಧಾಲಯ|ಫಾರ್ಮಸಿ)/iu.test(text)){useLocation();return;}
    const addMatch=text.match(/^(?:add|put|ಸೇರಿಸಿ|ಸೇರಿಸು)\s+(.+?)(?:\s+to\s+(?:my\s+)?(?:basket|cart))?$/iu);
    if(addMatch){
      const requested=addMatch[1].trim().toLocaleLowerCase();
      const matches=currentResults.filter(function(item){
        const names=[item.name,item.brand_name,item.name+" "+item.strength+" "+item.form].filter(Boolean).map(function(name){return name.toLocaleLowerCase();});
        return names.includes(requested);
      });
      if(matches.length===1){confirmAdd(matches[0]);return;}
      speak("Search for and select the exact medicine before adding it to your basket.");return;
    }
    const query=text.replace(/^(?:please\s+)?(?:find|search(?:\s+for)?|look\s+for|show\s+me)\s+(?:a\s+)?(?:medicine\s+)?/i,"").replace(/\s+(?:ಹುಡುಕಿ|ಹುಡುಕಲು)$/u,"").trim();
    searchMedicines(query||text);
  }
  document.getElementById("voice-search-form").addEventListener("submit",function(event){event.preventDefault();handleCommand(commandInput.value);});
  document.getElementById("voice-open-basket").addEventListener("click",function(){window.location.href=basketUrl;});
  document.getElementById("voice-open-prescription").addEventListener("click",function(){window.location.href=basketUrl+"#upload-prescription";});
  document.getElementById("voice-nearby").addEventListener("click",useLocation);
  document.getElementById("voice-find-locality").addEventListener("click",findLocality);
  document.getElementById("voice-radius").addEventListener("change",function(){if(currentLocation)loadPharmacies(currentLocation.latitude,currentLocation.longitude);else useLocation();});
  const listenButton=document.getElementById("voice-listen");
  if(recognitionType){
    recognition=new recognitionType();recognition.interimResults=false;recognition.maxAlternatives=1;
    recognition.onresult=function(event){const transcript=event.results[0][0].transcript;commandInput.value=transcript;handleCommand(transcript);};
    recognition.onerror=function(){setStatus("Voice input was unavailable. Type your request instead.");};
    recognition.onend=function(){listenButton.disabled=false;};
    listenButton.addEventListener("click",function(){recognition.lang=language.value;listenButton.disabled=true;setStatus("Listening…");recognition.start();});
  }else{
    listenButton.disabled=true;listenButton.textContent="Voice input unsupported";
    setStatus("Speech recognition is not supported in this browser. Text search and navigation are available.");
  }
})();
</script>
"""

BASKET = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Medicine Basket Intelligence</div><h2>Your medicine basket</h2><div class="muted">Compare exact strength and dosage-form matches only. Listed stock and prices remain estimates until a pharmacist verifies them.</div></div><a class="btn" href="{{ url_for('search') }}">Find medicine</a></div>
<div class="card"><form method="get" action="{{ url_for('basket') }}"><div class="form-row"><div><label>Fulfilment preference</label><select name="fulfillment" onchange="this.form.submit()"><option value="pickup" {% if fulfillment_method=='pickup' %}selected{% endif %}>Pickup</option><option value="delivery" {% if fulfillment_method=='delivery' %}selected{% endif %}>Delivery</option></select></div><div><label>Comparison basis</label><div class="pill" style="margin-top:7px">{{ 'Delivery charges included where configured' if fulfillment_method=='delivery' else 'Pickup only; no delivery charge added' }}</div></div></div><noscript><button class="btn btn-small" style="margin-top:10px">Update comparison</button></noscript></form></div>
<div class="grid-2" style="margin-top:18px"><div class="card"><h3>Add a medicine manually</h3><p class="muted small">Choose an exact catalogue medicine. This does not interpret a prescription or authorize a substitution.</p>{% if not catalog_medicines %}<p class="small muted">The medicine catalogue is empty. Import an authorized catalogue, or enable demo data only in an isolated test environment.</p>{% endif %}<form method="post" action="{{ url_for('basket_add') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><input type="hidden" name="source" value="manual"><label>Medicine, strength and form</label><select name="medicine_id" required {% if not catalog_medicines %}disabled{% endif %}><option value="">Choose exact medicine</option>{% for medicine in catalog_medicines %}<option value="{{ medicine.id }}">{{ medicine.name }} - {{ medicine.strength }} {{ medicine.form }}</option>{% endfor %}</select><label>Required quantity</label><input type="number" name="quantity" min="1" max="999" value="1" required {% if not catalog_medicines %}disabled{% endif %}><button class="btn btn-small" style="margin-top:12px" {% if not catalog_medicines %}disabled{% endif %}>Add to basket</button></form></div>
<div class="card" id="upload-prescription"><h3>Upload Prescription</h3><p class="muted small">JPG, JPEG, PNG or PDF (up to 10 pages). Files remain private to you and authorized pharmacies handling your request.</p><form id="prescription-upload-form" method="post" action="{{ url_for('prescription_upload') }}" enctype="multipart/form-data"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label for="prescription-file">Choose a file from your gallery or device</label><input id="prescription-file" type="file" name="prescription" accept=".jpg,.jpeg,.png,.pdf,image/jpeg,image/png,application/pdf"><label class="small">Or take a photo</label><input id="prescription-camera" type="file" name="prescription_camera" accept="image/*" capture="environment"><div id="prescription-preview" style="display:none;margin-top:12px"></div><button id="prescription-remove" class="btn btn-small btn-outline" type="button" style="display:none;margin-top:8px">Remove selected file</button><label>OCR method</label><select name="ocr_provider"><option value="local">On this server (private local OCR)</option><option value="google_vision" {% if not google_vision_configured %}disabled{% endif %}>Google Cloud Vision {% if not google_vision_configured %}(not configured){% else %}(external processing){% endif %}</option></select><label><input type="checkbox" name="external_ocr_consent" value="1" style="width:auto"> If using Google Vision, I consent to sending this prescription to Google for OCR.</label><div id="prescription-upload-status" class="small muted" role="status" aria-live="polite" style="margin-top:10px"></div><progress id="prescription-upload-progress" value="0" max="100" style="display:none;width:100%;margin-top:8px"></progress><button id="prescription-upload-submit" class="btn btn-small" style="margin-top:12px">Upload and extract</button></form><script>
(function(){
  const form=document.getElementById("prescription-upload-form"), gallery=document.getElementById("prescription-file"), camera=document.getElementById("prescription-camera");
  const preview=document.getElementById("prescription-preview"), remove=document.getElementById("prescription-remove"), status=document.getElementById("prescription-upload-status");
  const progress=document.getElementById("prescription-upload-progress"), submit=document.getElementById("prescription-upload-submit");
  let previewUrl="";
  function selectedFile(){return gallery.files[0]||camera.files[0]||null;}
  function releasePreview(){if(previewUrl){URL.revokeObjectURL(previewUrl);previewUrl="";}}
  function updatePreview(){
    releasePreview();preview.replaceChildren();
    const file=selectedFile();
    preview.style.display=file?"block":"none";remove.style.display=file?"inline-flex":"none";
    if(!file)return;
    status.textContent="Selected: "+file.name;
    previewUrl=URL.createObjectURL(file);
    if(file.type==="application/pdf"){
      const frame=document.createElement("iframe");frame.src=previewUrl;frame.title="Prescription PDF preview";frame.style.cssText="width:100%;height:280px;border:1px solid #dce7e1;border-radius:8px";preview.appendChild(frame);
    }else if(file.type.indexOf("image/")===0){
      const image=document.createElement("img");image.src=previewUrl;image.alt="Selected prescription image preview";image.style.cssText="max-width:100%;max-height:300px;object-fit:contain;border-radius:8px";preview.appendChild(image);
    }
  }
  gallery.addEventListener("change",function(){if(gallery.files.length)camera.value="";updatePreview();});
  camera.addEventListener("change",function(){if(camera.files.length)gallery.value="";updatePreview();});
  remove.addEventListener("click",function(){gallery.value="";camera.value="";releasePreview();preview.replaceChildren();preview.style.display="none";remove.style.display="none";progress.style.display="none";progress.value=0;status.textContent="Selected file removed.";});
  form.addEventListener("submit",function(event){
    event.preventDefault();
    if(!selectedFile()){status.textContent="Choose a prescription file or take a photo before uploading.";return;}
    submit.disabled=true;progress.style.display="block";progress.value=0;status.textContent="Uploading prescription…";
    const xhr=new XMLHttpRequest();xhr.open("POST",form.action);xhr.setRequestHeader("X-Requested-With","XMLHttpRequest");
    xhr.upload.addEventListener("progress",function(uploadEvent){if(uploadEvent.lengthComputable){const percent=Math.round(uploadEvent.loaded/uploadEvent.total*100);progress.value=percent;status.textContent="Uploading prescription… "+percent+"%";}});
    xhr.addEventListener("load",function(){
      let data={};try{data=JSON.parse(xhr.responseText);}catch(_error){}
      if(xhr.status>=200&&xhr.status<300&&data.redirect){status.textContent="Upload complete. Opening prescription review…";window.location.assign(data.redirect);return;}
      status.textContent=data.error||"Upload failed ("+xhr.status+"). Check the file or connection and retry.";
      status.className="small flash error";submit.disabled=false;progress.style.display="none";
    });
    xhr.addEventListener("error",function(){status.textContent="Upload failed because the connection was interrupted. Your file is still selected; retry when online.";status.className="small flash error";submit.disabled=false;progress.style.display="none";});
    xhr.send(new FormData(form));
  });
})();
</script><span class="badge warn">Customer confirmation required</span></div></div>
{% if prescriptions or prescription_entries %}<div class="section-head"><div><h2>Prescription review</h2><div class="muted">Edit unclear fields, then confirm only the medicines you want to add.</div></div></div>
{% for prescription in prescriptions %}<div class="card" style="margin-top:12px"><div style="display:flex;justify-content:space-between;gap:12px;align-items:start"><div><h3>{{ prescription.original_filename }}</h3><div class="small muted">Uploaded {{ prescription.created_at[:16].replace('T',' ') }} · OCR: {{ prescription.ocr_status|replace('_',' ') }}</div>{% if prescription.ocr_message %}<div class="flash error" style="margin-top:10px">{{ prescription.ocr_message }}</div>{% elif prescription.ocr_status=='extracted' and prescription.medicine_count==0 %}<div class="flash warning" style="margin-top:10px">Text was read, but medicine fields could not be confidently identified. Enter them manually below.</div>{% endif %}</div><div><a class="btn btn-small btn-outline" target="_blank" rel="noopener" href="{{ url_for('prescription_file', prescription_id=prescription.id) }}">Preview</a><form method="post" action="{{ url_for('prescription_delete', prescription_id=prescription.id) }}" style="display:inline"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn btn-small btn-danger">Delete</button></form></div></div></div>{% endfor %}
{% if prescription_entries %}<div class="grid-2" style="margin-top:12px">{% for entry in prescription_entries %}<div class="card"><form method="post" action="{{ url_for('prescription_medicine_update', medicine_row_id=entry.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><div class="form-row"><div><label>Medicine name</label><input name="raw_name" value="{{ entry.raw_name }}" required></div><div><label>Brand name</label><input name="brand_name" value="{{ entry.brand_name }}"></div></div><div class="form-row"><div><label>Strength</label><input name="strength" value="{{ entry.strength }}" placeholder="Needs confirmation"></div><div><label>Dosage form</label><input name="dosage_form" value="{{ entry.dosage_form }}" placeholder="Needs confirmation"></div></div><div class="form-row"><div><label>Frequency</label><input name="frequency" value="{{ entry.frequency }}"></div><div><label>Duration</label><input name="duration" value="{{ entry.duration }}"></div></div><label>Dosage instructions</label><input name="dosage_instructions" value="{{ entry.dosage_instructions }}"><label>Quantity</label><input type="number" name="quantity" min="1" max="999" value="{{ entry.quantity if entry.quantity is not none else '' }}" placeholder="Enter confirmed quantity" required><button class="btn btn-small" style="margin-top:10px">Save corrections</button></form><div style="display:flex;gap:8px;margin-top:8px"><form method="post" action="{{ url_for('prescription_confirm') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><input type="hidden" name="medicine_ids" value="{{ entry.id }}"><button class="btn btn-small">Confirm &amp; Add to Basket</button></form><form method="post" action="{{ url_for('prescription_medicine_remove', medicine_row_id=entry.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn btn-small btn-danger">Remove incorrect entry</button></form></div></div>{% endfor %}</div>{% endif %}{% endif %}
{% if basket_items %}
<div class="section-head"><div><h2>Selected medicines</h2><div class="muted">{{ basket_items|length }} exact medicine {{ 'entry' if basket_items|length==1 else 'entries' }}</div></div>{% if comparison.lowest %}<div class="stat" style="font-size:22px">From {{ money(comparison.lowest.total) }}</div>{% endif %}</div>
<div class="grid-2">{% for item in basket_items %}<div class="card"><div style="display:flex;justify-content:space-between;gap:12px"><div><h3>{{ item.name }}</h3><div class="muted small">{{ item.ingredient or 'Ingredient not specified' }} - {{ item.strength }} {{ item.form }}</div></div><span class="badge warn">{{ 'Manual entry' if item.source=='manual' else 'Selected from catalogue' }}</span></div><p class="small muted">Requires pharmacist verification before dispensing.</p><div style="display:flex;gap:8px;align-items:end;flex-wrap:wrap"><form method="post" action="{{ url_for('basket_update', item_id=item.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label>Quantity</label><input type="number" name="quantity" min="1" max="999" value="{{ item.quantity }}" style="width:88px"><button class="btn btn-small" style="margin-top:8px">Update</button></form><form method="post" action="{{ url_for('basket_remove', item_id=item.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn btn-small btn-danger">Remove</button></form></div></div>{% endfor %}</div>

<div class="section-head"><div><h2>Pharmacy comparison</h2><div class="muted">Availability requires enough reported units for the requested quantity.</div></div></div>
{% if comparison.unavailable %}<div class="flash warning"><strong>Unavailable for {{ fulfillment_method }}:</strong> {% for item in comparison.unavailable %}{{ item.name }} {{ item.strength }} {{ item.form }} ({{ item.quantity }}){{ ', ' if not loop.last else '' }}{% endfor %}. No participating pharmacy currently reports sufficient matching stock.</div>{% endif %}
{% if comparison.limited %}<div class="flash warning">The comparison used the 12 strongest participating pharmacy candidates to keep this request responsive.</div>{% endif %}
{% if comparison.pharmacies %}<div class="table-wrap"><table><tr><th>Pharmacy</th><th>Basket coverage</th><th>Medicine availability / listed price</th><th>Stock update</th></tr>{% for pharmacy in comparison.pharmacies %}<tr><td><strong>{{ pharmacy.name }}</strong><div class="small muted">{{ pharmacy.city }}{% if fulfillment_method=='delivery' %} - Delivery {{ money(pharmacy.delivery_charge or 0) }}{% endif %}</div></td><td><span class="badge {{ 'good' if pharmacy.covered_count==basket_items|length else 'warn' }}">{{ pharmacy.covered_count }}/{{ basket_items|length }} items</span></td><td>{% for item in pharmacy.summary_items %}<div class="small"><span class="badge {{ 'good' if item.available else 'bad' }}">{{ 'Available' if item.available else 'Not enough stock' }}</span> {{ item.name }} {{ item.strength }} - {% if item.price is not none %}{{ money(item.price) }} x {{ item.requested_quantity }} ({{ item.listed_quantity }} reported){% else %}No matching listing{% endif %}</div>{% endfor %}</td><td>{% for item in pharmacy.summary_items %}<div class="small muted">{% if item.updated_at %}{{ item.updated_at[:16].replace('T',' ') }}{% else %}No listing{% endif %}</div>{% endfor %}</td></tr>{% endfor %}</table></div>{% else %}<div class="card empty"><h3>No participating {{ fulfillment_method }} listings</h3><p>Try pickup, or ask pharmacies to configure and update their inventory.</p></div>{% endif %}

<div class="section-head"><div><h2>Recommendations</h2><div class="muted">Prices are estimates; sending a request never reserves inventory or creates a confirmed order.</div></div></div>
<div class="grid">{% for key,title,description,plan in recommendations %}<div class="card"><div class="eyebrow" style="color:#0b8c65">{{ title }}</div><h3 style="margin-top:7px">{% if plan %}{{ money(plan.total) }}{% else %}Not currently possible{% endif %}</h3><p class="muted small">{{ description }}</p>{% if plan %}<div class="small"><strong>{{ plan.pharmacy_names|join(', ') }}</strong><br>{{ plan.covered_count }}/{{ basket_items|length }} medicines - {{ plan.pharmacy_ids|length }} {{ 'pharmacy' if plan.pharmacy_ids|length==1 else 'pharmacies' }} required{% if fulfillment_method=='delivery' %}<br>Delivery: {{ money(plan.delivery_total) }}{% endif %}</div><ul class="small" style="padding-left:18px">{% for line in plan.assignments %}<li>{{ line.medicine_name }} {{ line.strength }}: {{ line.quantity }} x {{ money(line.unit_price) }} from {{ line.pharmacy_name }}</li>{% endfor %}</ul>{% if plan.complete %}<form method="post" action="{{ url_for('basket_request') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><input type="hidden" name="recommendation" value="{{ key }}"><input type="hidden" name="fulfillment_method" value="{{ fulfillment_method }}"><input type="hidden" name="submission_token" value="{{ submission_token }}">{% if fulfillment_method=='delivery' %}<label>Delivery address</label><textarea name="delivery_address" maxlength="250" required placeholder="Address shared only with assigned pharmacies after acceptance"></textarea>{% endif %}<button class="btn btn-small" style="margin-top:10px">Send basket request</button></form>{% else %}<span class="badge warn">Partial coverage only</span>{% endif %}{% else %}<p class="small muted">There is no complete matching-stock plan for this basket. Review the unavailable medicines above.</p>{% endif %}</div>{% endfor %}</div>
{% if comparison.lowest and comparison.highest %}<div class="card" style="margin-top:18px"><div class="eyebrow" style="color:#0b8c65">Basket savings</div><h3>{{ money(comparison.estimated_savings) }} potential savings ({{ comparison.savings_percentage }}%)</h3><p class="muted small">Compared with the highest complete exact-match pharmacy plan. Lowest complete plan: {{ money(comparison.lowest.total) }}; highest complete plan: {{ money(comparison.highest.total) }}. Delivery charges are included when selected.</p></div>{% endif %}
{% if recent_groups %}<div class="section-head"><div><h2>Recent basket requests</h2></div></div><div class="table-wrap"><table><tr><th>Submitted</th><th>Method</th><th>Pharmacies</th><th>Status</th></tr>{% for group in recent_groups %}<tr><td>{{ group.created_at[:16].replace('T',' ') }}</td><td>{{ group.fulfillment_method|title }}</td><td>{{ group.pharmacy_count }}</td><td><span class="badge {{ 'good' if group.status in ['Accepted','Ready','Fulfilled'] else ('bad' if group.status=='Needs customer review' else 'warn') }}">{{ group.status }}</span></td></tr>{% endfor %}</table></div>{% endif %}
{% else %}<div class="card empty" style="margin-top:18px"><div class="empty-icon">Basket</div><h3>Your basket is empty</h3><p>Search for a medicine and add an exact strength and form, or use the manual catalogue entry above.</p><a class="btn" href="{{ url_for('search') }}">Search medicines</a></div>{% endif %}
"""

DEMO_BASKET = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#a96b08">DEMO Medicine Basket</div><h2>Your DEMO basket</h2><div class="muted">Items persist for this isolated demo customer. Prices and quantities below are illustrative and are never sent as real pharmacy requests.</div></div><a class="btn" href="{{ url_for('demo_search_page') }}">Find DEMO medicine</a></div>
{% if basket_items %}
<div class="stat" style="font-size:20px;margin-bottom:16px">{% if comparison.lowest %}DEMO estimated total: {{ money(comparison.lowest.total) }}{% else %}DEMO total unavailable for these quantities{% endif %}</div>
<div class="grid-2">{% for item in basket_items %}<div class="card"><span class="badge warn">DEMO</span><h3>{{ item.name }}</h3><div class="muted small">{{ item.ingredient or 'Ingredient not specified' }} · {{ item.strength }} {{ item.form }}</div><p class="small muted">Illustrative inventory only; not a real stock indication.</p><div style="display:flex;gap:8px;align-items:end;flex-wrap:wrap"><form method="post" action="{{ url_for('basket_update', item_id=item.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label>Quantity</label><input type="number" name="quantity" min="1" max="999" value="{{ item.quantity }}" style="width:88px"><button class="btn btn-small" style="margin-top:8px">Update</button></form><form method="post" action="{{ url_for('basket_remove', item_id=item.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn btn-small btn-danger">Remove</button></form></div></div>{% endfor %}</div>
<div class="section-head"><div><h2>DEMO pharmacy price comparison</h2><div class="muted">Sample data only — not a quote, reservation, or verified offer.</div></div></div>
{% if comparison.unavailable %}<div class="flash warning">DEMO sample quantity is insufficient for: {% for item in comparison.unavailable %}{{ item.name }} {{ item.strength }} {{ item.form }} ({{ item.quantity }}){{ ', ' if not loop.last else '' }}{% endfor %}.</div>{% endif %}
<div class="grid-2">{% for pharmacy in comparison.pharmacies %}<div class="card"><span class="badge warn">DEMO</span><h3>{{ pharmacy.name }}</h3><div class="small muted">{{ pharmacy.address }} · {{ pharmacy.city }}</div>{% for item in pharmacy.summary_items %}<div class="pharmacy-card" style="margin-top:8px"><div><strong>DEMO · {{ item.name }} {{ item.strength }} {{ item.form }}</strong><div class="small muted">Sample quantity: {{ item.listed_quantity }} · {{ 'Sample amount covers requested quantity' if item.available else 'Sample amount does not cover requested quantity' }}</div></div><strong>{% if item.price is not none %}DEMO {{ money(item.price) }} × {{ item.requested_quantity }}{% else %}Not in sample inventory{% endif %}</strong></div>{% endfor %}{% if pharmacy.partial_total %}<div class="small" style="margin-top:8px">DEMO partial sample total: {{ money(pharmacy.partial_total) }}</div>{% endif %}</div>{% endfor %}</div>
{% else %}<div class="card empty"><div class="empty-icon">DEMO</div><h3>Your DEMO basket is empty</h3><p>Search a supported locality and add one of its sample catalogue medicines.</p><a class="btn" href="{{ url_for('demo_search_page') }}">Browse DEMO pharmacies</a></div>{% endif %}
"""

CUSTOMER = r"""
<div class="card" style="margin-bottom:18px"><div style="display:flex;justify-content:space-between;gap:16px;align-items:center"><div><div class="eyebrow" style="color:#0b8c65">Medicine Basket Intelligence</div><h3 style="margin:7px 0">Compare your complete medicine list</h3><div class="muted">{{ basket_count }} medicine {{ 'item' if basket_count==1 else 'items' }} in your basket. Compare single and multi-pharmacy fulfilment without reserving stock.</div></div><a class="btn" href="{{ url_for('basket') }}">Open basket</a></div></div>
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Customer workspace</div><h2>Hello, {{ user.name }} 👋</h2><div class="muted">Search medicine listings and manage your enquiries.</div></div><a class="btn" href="{{ url_for('search') }}">＋ Find medicine</a></div>
<div class="grid"><div class="card"><div class="muted small">My enquiries</div><div class="stat">{{ enquiry_count }}</div><div class="muted small">Questions sent to pharmacies</div></div><div class="card"><div class="muted small">Medicine requests</div><div class="stat">{{ request_count }}</div><div class="muted small">Requests submitted by you</div></div><div class="card"><div class="muted small">Quick action</div><div style="margin:12px 0">Search current reported stock</div><a class="btn btn-small" href="{{ url_for('search') }}">Search now →</a></div></div>
<div class="grid-2" style="margin-top:18px"><div class="card premium"><div class="eyebrow">✨ MediFind Plus</div><h2 style="margin:8px 0">Premium customer experience</h2><p>Demo membership perks: priority enquiry handling, delivery-priority flag at participating pharmacies, and member-only offer tags.</p><a class="btn btn-light" href="{{ url_for('premium') }}">{{ 'View membership' if premium_active else 'Explore Premium' }}</a></div><div class="card"><div class="stat-icon">🤖</div><h3>Health information assistant</h3><p class="muted">Describe a symptom to receive general health information, safety guidance and advice on when to seek professional care. It does not prescribe medicines.</p><a class="btn btn-outline" href="{{ url_for('health_assistant') }}">Open assistant →</a><p class="muted small" style="margin-top:12px">Want hands-free medicine search? <a style="color:#087f5b;font-weight:700" href="{{ url_for('voice_assistant') }}">Open voice assistant →</a></p></div></div>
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
<div class="section-head"><div><h2>Pharmacy map location</h2><div class="muted">Only set coordinates for your real pharmacy premises. Your location is shown only after verification.</div></div></div>
<div class="card"><form method="post" action="{{ url_for('save_pharmacy_location') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><div class="form-row"><div><label>Latitude</label><input id="pharmacy-latitude" name="latitude" type="number" min="-90" max="90" step="any" value="{{ pharmacy.latitude or '' }}" required></div><div><label>Longitude</label><input id="pharmacy-longitude" name="longitude" type="number" min="-180" max="180" step="any" value="{{ pharmacy.longitude or '' }}" required></div></div><button class="btn btn-small" type="button" onclick="navigator.geolocation.getCurrentPosition(function(p){document.getElementById('pharmacy-latitude').value=p.coords.latitude;document.getElementById('pharmacy-longitude').value=p.coords.longitude},function(){alert('Location unavailable; enter coordinates manually.')})">Use this device location</button><button class="btn btn-small" style="margin-left:6px">Save pharmacy coordinates</button></form></div>
<div class="section-head"><div><h2>Add or update inventory</h2><div class="muted">Use the same name, strength and form to update an existing listing.</div></div></div>
<div class="card"><form method="post" action="{{ url_for('save_inventory') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}">
<div class="form-row"><div><label>Medicine name *</label><input name="name" required placeholder="e.g. Paracetamol"></div><div><label>Brand name (optional)</label><input name="brand_name" placeholder="Only enter a verified brand"></div></div>
<div class="form-row"><div><label>Composition / active ingredient</label><input name="ingredient" placeholder="e.g. Paracetamol"></div><div><label>Category</label><input name="category" placeholder="e.g. Pain relief"></div></div>
<div class="form-row"><div><label>Strength *</label><input name="strength" required placeholder="e.g. 500 mg"></div><div><label>Dosage form *</label><select name="form" required><option value="">Choose form</option><option>Tablet</option><option>Capsule</option><option>Syrup</option><option>Injection</option><option>Powder</option><option>Cream</option><option>Drops</option><option>Other</option></select></div></div>
<div class="form-row"><div><label>Quantity *</label><input type="number" name="quantity" min="0" required></div><div><label>Batch / expiry details</label><div class="small muted">Not recorded per batch in this inventory model; confirm expiry before dispensing.</div></div></div>
<label>Listed price (₹) *</label><input type="number" name="price" min="0.01" step="0.01" required><button class="btn" style="margin-top:16px">Save inventory</button></form></div>
<div class="section-head"><div><h2>Your inventory</h2></div></div>
{% if inventory %}<div class="table-wrap"><table><tr><th>Medicine</th><th>Brand / Strength / Form</th><th>Quantity</th><th>Price</th><th>Last updated</th><th>Verification</th></tr>{% for i in inventory %}<tr><td>{{ i.name }}</td><td>{{ i.brand_name or 'Brand not specified' }} · {{ i.strength }} / {{ i.form }}</td><td><span class="badge {{ 'bad' if i.quantity==0 else ('warn' if i.quantity<=5 else 'good') }}">{{ i.quantity }}</span></td><td>{{ money(i.price) }}</td><td>{{ i.updated_at[:16].replace('T',' ') }}{% if i.age_hours > 72 %}<span class="badge warn">Stale</span>{% endif %}</td><td><span class="badge {{ 'good' if i.verification_status=='verified' else 'warn' }}">{{ i.verification_status }}</span></td></tr>{% endfor %}</table></div>{% else %}<div class="card empty">Your inventory is empty. Add your first medicine above.</div>{% endif %}
"""

ENQUIRIES = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Customer communication</div><h2>Customer enquiries</h2><div class="muted">Respond to availability questions from customers.</div></div></div>
{% if enquiries %}<div class="grid-2">{% for e in enquiries %}<div class="card"><div style="display:flex;justify-content:space-between;gap:10px"><h3>{{ e.medicine_name }} {{ e.strength }}</h3><span class="badge {{ 'good' if e.status=='Responded' else 'warn' }}">{{ e.status }}</span></div><p class="muted small">From {{ e.customer_name }} · {{ e.created_at[:16].replace('T',' ') }}</p>{% if e.message.startswith('[PREMIUM PRIORITY') %}<span class="badge blue">✨ Premium priority</span>{% endif %}<p>{{ e.message }}</p>{% if e.response %}<div class="flash">Your response: {{ e.response }}</div>{% endif %}<form method="post" action="{{ url_for('respond_enquiry', enquiry_id=e.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label>Response to customer</label><textarea name="response" required maxlength="500" placeholder="Confirm availability, price or other details">{{ e.response }}</textarea><button class="btn btn-small" style="margin-top:10px">Send response</button></form></div>{% endfor %}</div>{% else %}<div class="card empty">No customer enquiries yet.</div>{% endif %}
"""

BASKET_REQUESTS = r"""
<div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Basket Order Requests</div><h2>Incoming basket requests</h2><div class="muted">Confirm actual availability and your final unit price. No stock is reserved or deducted by this screen.</div></div><a class="btn btn-outline" href="{{ url_for('inventory') }}">Inventory</a></div>
{% if basket_requests %}<div class="grid-2">{% for br in basket_requests %}<div class="card"><div style="display:flex;justify-content:space-between;gap:10px"><div><h3>Request #{{ br.id }}</h3><div class="small muted">{{ br.created_at[:16].replace('T',' ') }} - {{ br.fulfillment_method|title }}</div></div><span class="badge {{ 'good' if br.status in ['Accepted','Ready','Fulfilled'] else ('bad' if br.status in ['Rejected','Needs customer review'] else 'warn') }}">{{ br.status }}</span></div>{% if br.show_customer %}<p class="small"><strong>Customer:</strong> {{ br.customer_name }}{% if br.fulfillment_method=='delivery' and br.delivery_address %}<br><strong>Delivery address:</strong> {{ br.delivery_address }}{% endif %}</p>{% else %}<p class="small muted">Customer identity and delivery details are withheld until you accept the request.</p>{% endif %}{% if br.prescriptions %}<p class="small"><strong>Submitted prescriptions:</strong></p>{% for prescription in br.prescriptions %}<a class="btn btn-small btn-outline" target="_blank" rel="noopener" href="{{ url_for('pharmacy_prescription_file', request_id=br.id, prescription_id=prescription.id) }}">Review {{ prescription.original_filename }}</a>{% endfor %}{% endif %}<form method="post" action="{{ url_for('respond_basket_request', request_id=br.id) }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><div class="table-wrap"><table><tr><th>Medicine</th><th>Requested</th><th>Actual available</th><th>Final unit price</th></tr>{% for item in br.lines %}<tr><td>{{ item.name }}<div class="small muted">{{ item.strength }} {{ item.form }}{% if item.status!='Pending' %} - {{ item.status }}{% endif %}</div></td><td>{{ item.requested_quantity }}</td><td>{% if br.can_verify %}<input type="number" name="available_{{ item.id }}" min="0" max="{{ item.requested_quantity }}" value="{{ item.available_quantity if item.available_quantity is not none else item.requested_quantity }}" required>{% else %}{{ item.available_quantity if item.available_quantity is not none else 'Not confirmed' }}{% endif %}</td><td>{% if br.can_verify %}<input type="number" name="price_{{ item.id }}" min="0.01" step="0.01" value="{{ item.final_price if item.final_price is not none else '' }}" required>{% else %}{% if item.final_price is not none %}{{ money(item.final_price) }}{% else %}Not confirmed{% endif %}{% endif %}</td></tr>{% endfor %}</table></div>{% if br.can_verify %}<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:12px"><button class="btn btn-small btn-outline" name="action" value="confirm">Confirm stock and price</button><button class="btn btn-small" name="action" value="accept">Accept if all available</button><button class="btn btn-small btn-danger" name="action" value="reject">Reject request</button></div>{% elif br.status=='Accepted' %}<button class="btn btn-small" style="margin-top:12px" name="action" value="ready">Mark ready</button>{% elif br.status=='Ready' %}<button class="btn btn-small" style="margin-top:12px" name="action" value="fulfilled">Mark fulfilled</button>{% endif %}</form></div>{% endfor %}</div>{% else %}<div class="card empty"><div class="empty-icon">Requests</div><h3>No basket requests yet</h3><p>Customer basket requests assigned to this pharmacy will appear here.</p></div>{% endif %}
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

@app.route("/healthz")
def healthz():
    with get_db() as db:
        db.execute("SELECT 1").fetchone()
    return jsonify(status="ok")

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
        if is_reserved_demo_email(email):
            flash("That email address is reserved for the isolated DEMO experience.", "error")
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
    if is_demo_customer():
        return redirect(url_for("demo_search_page"))
    role = current_user()["role"]
    if role == "customer":
        return redirect(url_for("customer_dashboard"))
    if role == "pharmacy":
        return redirect(url_for("pharmacy_dashboard"))
    return redirect(url_for("admin_dashboard"))

@app.route("/search")
def search():
    if is_demo_customer():
        return redirect(url_for("demo_search_page"))
    q = request.args.get("q", "").strip()[:100]
    city = request.args.get("city", "").strip()[:100]
    strength = request.args.get("strength", "").strip()[:50]
    form = request.args.get("form", "").strip()[:50]
    results = []
    catalogue_empty = False
    if q:
        with get_db() as db:
            results = medicine_search_results(db, q, strength, form, city)
            catalogue_empty = db.execute("SELECT 1 FROM medicines LIMIT 1").fetchone() is None
    premium_active = bool(current_user() and current_user()["role"] == "customer" and current_user().get("premium_until") and current_user()["premium_until"] > now())
    return page("Find medicine", SEARCH, q=q, city=city, strength=strength, form=form,
                results=results, premium_active=premium_active, catalogue_empty=catalogue_empty)

@app.route("/demo")
def demo_start():
    if not demo_enabled():
        abort(404)
    if current_user() and not is_demo_customer():
        flash("Log out of the real account before opening the separate DEMO experience.", "warning")
        return redirect(url_for("home"))
    try:
        dataset = load_demo_dataset()
        demo_email = (
            current_user()["email"] if is_demo_customer()
            else session.get("demo_customer_email")
        )
        if not is_reserved_demo_email(demo_email):
            demo_email = f"{DEMO_CUSTOMER_EMAIL_PREFIX}{secrets.token_urlsafe(18)}{DEMO_CUSTOMER_EMAIL_SUFFIX}"
        with get_db() as db:
            demo_catalogue_index(db, dataset)
            user = db.execute("SELECT * FROM users WHERE email=?", (demo_email,)).fetchone()
            if user and (user["role"] != "customer" or user["name"] != "DEMO Customer"):
                raise RuntimeError("The reserved DEMO account address is already in use; no account was changed.")
            if not user:
                cur = db.execute("""
                    INSERT INTO users(name,email,password_hash,role,created_at)
                    VALUES(?,?,?,?,?)""",
                    ("DEMO Customer", demo_email,
                     generate_password_hash(secrets.token_urlsafe(32)), "customer", now()))
                user = db.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
            get_or_create_basket(db, user["id"])
    except RuntimeError as exc:
        app.logger.error("DEMO experience is unavailable: %s", exc)
        flash(str(exc), "error")
        return redirect(url_for("home"))
    session["user"] = {
        "id": user["id"], "name": user["name"], "email": user["email"],
        "role": user["role"], "premium_until": user["premium_until"] or "",
    }
    session["demo_customer_email"] = user["email"]
    session.permanent = True
    if not find_demo_locality(dataset, session.get("demo_locality", "")):
        session["demo_locality"] = dataset["localities"][0]["name"]
    return redirect(url_for("demo_search_page"))

@app.route("/demo/search")
@role_required("customer")
def demo_search_page():
    if not demo_enabled() or not is_demo_customer():
        abort(403)
    try:
        dataset = load_demo_dataset()
        with get_db() as db:
            demo_catalogue_index(db, dataset)
    except RuntimeError as exc:
        app.logger.error("DEMO pharmacy finder is unavailable: %s", exc)
        flash(str(exc), "error")
        return redirect(url_for("home"))
    return page(
        "DEMO pharmacy finder", DEMO_SEARCH,
        localities=[locality["name"] for locality in dataset["localities"]],
        selected_locality=session.get("demo_locality", dataset["localities"][0]["name"]),
    )

@app.route("/api/demo-pharmacies")
@role_required("customer")
def demo_pharmacies_api():
    if not demo_enabled() or not is_demo_customer():
        abort(403)
    locality_query = request.args.get("locality", "").strip()[:120]
    medicine_query = request.args.get("q", "").strip()[:100]
    if not locality_query:
        return jsonify(error="Enter a supported DEMO locality."), 400
    try:
        dataset = load_demo_dataset()
        with get_db() as db:
            result = demo_pharmacy_results(db, dataset, locality_query, medicine_query)
    except RuntimeError as exc:
        app.logger.error("DEMO pharmacy search is unavailable: %s", exc)
        return jsonify(error=str(exc)), 503
    locality = find_demo_locality(dataset, locality_query)
    result["reference_location"] = locality.get("reference") if locality else None
    result["label"] = "DEMO"
    if locality:
        session["demo_locality"] = locality["name"]
    return jsonify(result)

@app.route("/api/medicine-search")
def medicine_search_api():
    if is_demo_customer():
        abort(403, "Use the separate DEMO pharmacy search.")
    q = request.args.get("q", "").strip()[:100]
    if not q:
        return jsonify(error="Enter a medicine name, brand or composition to search."), 400
    strength = request.args.get("strength", "").strip()[:50]
    form = request.args.get("form", "").strip()[:50]
    city = request.args.get("city", "").strip()[:100]
    with get_db() as db:
        results = medicine_search_results(db, q, strength, form, city)
        catalogue_empty = db.execute("SELECT 1 FROM medicines LIMIT 1").fetchone() is None
    return jsonify(results=[{
        "id": item["id"],
        "name": item["name"],
        "brand_name": item["brand_name"],
        "ingredient": item["ingredient"],
        "strength": item["strength"],
        "form": item["form"],
        "available_pharmacy_count": item["available_pharmacy_count"],
        "lowest_verified_price": item["lowest_verified_price"],
        "offers": [{
            "pharmacy_name": offer["pharmacy_name"],
            "quantity": offer["quantity"],
            "price": offer["price"],
            "updated_at": offer["updated_at"],
            "city": offer["city"],
        } for offer in item["offers"]],
    } for item in results], catalogue_empty=catalogue_empty)

@app.route("/voice-assistant")
@role_required("customer")
def voice_assistant():
    if is_demo_customer():
        return redirect(url_for("demo_search_page"))
    return page("Voice medicine assistant", VOICE_ASSISTANT)

@app.route("/api/geocode-locality")
def geocode_locality_api():
    if is_demo_customer():
        abort(403, "Location lookup is not used in the DEMO locality finder.")
    query = request.args.get("q", "").strip()[:120]
    if len(query) < 3:
        return jsonify(error="Enter a locality or PIN code with at least 3 characters."), 400
    try:
        location = geocode_locality(query)
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 503
    if not location:
        return jsonify(error="No matching locality was found."), 404
    return jsonify(location)

@app.route("/api/nearby-pharmacies")
def nearby_pharmacies_api():
    if is_demo_customer():
        abort(403, "Use the separate DEMO pharmacy finder.")
    try:
        latitude = float(request.args.get("lat", ""))
        longitude = float(request.args.get("lon", ""))
        radius_km = float(request.args.get("radius", "5"))
    except ValueError:
        return jsonify(error="Valid latitude, longitude and radius are required."), 400
    if not math.isfinite(latitude) or not math.isfinite(longitude) or not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
        return jsonify(error="Latitude or longitude is outside the valid range."), 400
    if radius_km not in (2, 5, 10, 20):
        return jsonify(error="Choose a search radius of 2, 5, 10 or 20 km."), 400
    query = request.args.get("q", "").strip()[:100]
    latitude_delta = radius_km / 111.045
    longitude_delta = min(
        180.0,
        radius_km / (111.045 * max(abs(math.cos(math.radians(latitude))), 0.000001)),
    )
    min_latitude, max_latitude = latitude - latitude_delta, latitude + latitude_delta
    min_longitude, max_longitude = longitude - longitude_delta, longitude + longitude_delta
    if min_longitude < -180:
        longitude_clause = "(p.longitude>=? OR p.longitude<=?)"
        longitude_parameters = (min_longitude + 360, max_longitude)
    elif max_longitude > 180:
        longitude_clause = "(p.longitude>=? OR p.longitude<=?)"
        longitude_parameters = (min_longitude, max_longitude - 360)
    else:
        longitude_clause = "p.longitude BETWEEN ? AND ?"
        longitude_parameters = (min_longitude, max_longitude)
    with get_db() as db:
        matching_medicines = medicine_search_rows(db, query)
        medicine_ids = [medicine["id"] for medicine in matching_medicines]
        inventory_rows = verified_inventory_rows(db, medicine_ids)
        registered_rows = db.execute(f"""
            SELECT p.id,p.name,p.address,p.city,p.phone,p.latitude,p.longitude
            FROM pharmacies p JOIN users u ON u.id=p.owner_id
            WHERE p.verified=1 AND u.email NOT LIKE '%.invalid'
              AND p.latitude IS NOT NULL AND p.longitude IS NOT NULL
              AND p.latitude BETWEEN ? AND ? AND {longitude_clause}
        """, (min_latitude, max_latitude, *longitude_parameters)).fetchall()
    offers_by_pharmacy = {}
    for offer in inventory_rows:
        offers_by_pharmacy.setdefault(offer["pharmacy_id"], []).append(offer)
    registered = []
    for row in registered_rows:
        distance = distance_km(latitude, longitude, row["latitude"], row["longitude"])
        if distance > radius_km:
            continue
        offers = [offer for offer in offers_by_pharmacy.get(row["id"], []) if offer["medicine_id"] in medicine_ids]
        in_stock = [offer for offer in offers if offer["quantity"] > 0]
        if not query:
            availability = "Stock availability not verified — contact pharmacy."
        elif in_stock:
            availability = "Recent verified stock: " + ", ".join(
                f"{offer['medicine_name']} {offer['strength']} ({offer['quantity']} reported)" for offer in in_stock
            )
        elif offers:
            availability = "No stock currently reported for this medicine."
        else:
            availability = "No recent verified listing for this medicine — contact pharmacy."
        registered.append({
            "id": f"medifind-{row['id']}",
            "name": row["name"],
            "address": ", ".join(part for part in (row["address"], row["city"]) if part),
            "phone": row["phone"],
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "distance_km": round(distance, 2),
            "participating": True,
            "source": "MedFind",
            "opening_status": "",
            "availability": availability,
            "price": min((offer["price"] for offer in in_stock), default=None),
            "updated_at": max((offer["updated_at"] for offer in in_stock), default=""),
        })
    osm_rows = osm_nearby_pharmacies(latitude, longitude, radius_km)
    message = ""
    if osm_rows is None:
        osm_rows = []
        message = "OpenStreetMap lookup is temporarily unavailable; showing participating pharmacies only."
    osm_within_radius = []
    for pharmacy in osm_rows:
        pharmacy["distance_km"] = round(
            distance_km(latitude, longitude, pharmacy["latitude"], pharmacy["longitude"]), 2
        )
        if pharmacy["distance_km"] <= radius_km:
            osm_within_radius.append(pharmacy)
    return jsonify(pharmacies=sorted(registered + osm_within_radius, key=lambda row: row["distance_km"]), message=message)


@app.route("/premium", methods=["GET", "POST"])
@role_required("customer")
def premium():
    if is_demo_customer():
        abort(403, "Premium features are unavailable for the DEMO customer.")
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
    if is_demo_customer():
        return redirect(url_for("demo_search_page"))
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
    if is_demo_customer():
        return redirect(url_for("demo_search_page"))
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
    if is_demo_customer():
        if not demo_enabled():
            abort(403)
        try:
            dataset = load_demo_dataset()
            with get_db() as db:
                demo_catalogue_index(db, dataset)
                active_basket = get_or_create_basket(db, current_user()["id"])
                items = basket_items(db, active_basket["id"])
                comparison = build_demo_basket_comparison(
                    db, items, dataset, session.get("demo_locality", ""),
                )
        except RuntimeError as exc:
            app.logger.error("DEMO basket is unavailable: %s", exc)
            flash(str(exc), "error")
            return redirect(url_for("demo_search_page"))
        return page(
            "DEMO medicine basket", DEMO_BASKET, basket_items=items,
            comparison=comparison, fulfillment_method="pickup",
        )
    fulfillment_method = request.args.get("fulfillment", "pickup")
    if fulfillment_method not in ("pickup", "delivery"):
        fulfillment_method = "pickup"
    customer_id = current_user()["id"]
    with get_db() as db:
        active_basket = get_or_create_basket(db, customer_id)
        items = basket_items(db, active_basket["id"])
        comparison = build_basket_comparison(db, items, fulfillment_method)
        catalog_medicines = db.execute("SELECT id,name,strength,form FROM medicines ORDER BY name,strength,form").fetchall()
        prescriptions = db.execute("""
            SELECT p.*,COUNT(pm.id) medicine_count FROM prescriptions p
            LEFT JOIN prescription_medicines pm ON pm.prescription_id=p.id
            WHERE p.customer_id=? GROUP BY p.id ORDER BY p.id DESC
        """, (customer_id,)).fetchall()
        prescription_entries = db.execute("""
            SELECT pm.*,p.original_filename FROM prescription_medicines pm
            JOIN prescriptions p ON p.id=pm.prescription_id
            WHERE p.customer_id=? AND pm.review_status!='added_to_basket'
            ORDER BY pm.id DESC LIMIT 40
        """, (customer_id,)).fetchall()
        groups = db.execute("""
            SELECT g.*,COUNT(br.id) pharmacy_count FROM basket_request_groups g
            LEFT JOIN basket_requests br ON br.group_id=g.id
            WHERE g.customer_id=? GROUP BY g.id ORDER BY g.id DESC LIMIT 10
        """, (customer_id,)).fetchall()
    prescriptions = [dict(row, ocr_message=prescription_ocr_message(row["ocr_error"])) for row in prescriptions]
    recommendations = [
        ("lowest", "Lowest total cost", "The least expensive complete exact-match plan, including configured delivery charges.", comparison["lowest"]),
        ("single", "Best single-pharmacy option", "The pharmacy that covers the most of your basket, prioritising one-stop convenience.", comparison["single"]),
        ("balanced", "Best balanced option", "Balances estimated cost, fewer pharmacies and fresher reported stock updates.", comparison["balanced"]),
    ]
    return page("Medicine basket", BASKET, basket_items=items, catalog_medicines=catalog_medicines,
                fulfillment_method=fulfillment_method, comparison=comparison, recommendations=recommendations,
                recent_groups=groups, prescriptions=prescriptions, prescription_entries=prescription_entries,
                google_vision_configured=bool(os.environ.get("GOOGLE_VISION_API_KEY", "").strip()),
                submission_token=basket_submission_token(active_basket["id"]))

@app.route("/basket/add", methods=["POST"])
@role_required("customer")
def basket_add():
    demo_customer = is_demo_customer()
    if demo_customer and not demo_enabled():
        abort(403)
    try:
        medicine_id = int(request.form.get("medicine_id", ""))
        quantity = int(request.form.get("quantity", ""))
    except ValueError:
        flash("Choose a medicine and a whole-number quantity.", "error")
        return redirect(url_for("basket"))
    if quantity < 1 or quantity > 999:
        flash("Quantity must be between 1 and 999.", "error")
        return redirect(url_for("basket"))
    source = "manual" if not demo_customer and request.form.get("source") == "manual" else "catalog"
    with get_db() as db:
        medicine = db.execute("SELECT id FROM medicines WHERE id=?", (medicine_id,)).fetchone()
        if not medicine:
            abort(404)
        if demo_customer:
            dataset = load_demo_dataset()
            demo_medicine_ids = {
                item["id"] for item in demo_catalogue_index(db, dataset).values()
            }
            if medicine_id not in demo_medicine_ids:
                abort(403, "Only medicines in the DEMO dataset can be added to the DEMO basket.")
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
    if is_demo_customer():
        abort(403, "Basket requests are disabled for DEMO items.")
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
                prescription_sources = db.execute("""
                    SELECT DISTINCT pm.prescription_id
                    FROM basket_item_prescription_sources bip
                    JOIN prescription_medicines pm ON pm.id=bip.prescription_medicine_id
                    JOIN medicine_basket_items bi ON bi.id=bip.basket_item_id
                    JOIN medicine_baskets b ON b.id=bi.basket_id
                    WHERE b.id=? AND pm.prescription_id IS NOT NULL
                """, (active_basket["id"],)).fetchall()
                for source in prescription_sources:
                    db.execute("""INSERT OR IGNORE INTO basket_request_prescriptions
                                  (basket_request_id,prescription_id) VALUES(?,?)""",
                               (request_cur.lastrowid, source["prescription_id"]))
    except sqlite3.IntegrityError:
        # The idempotency key has a database unique constraint, so a concurrent repeat
        # submission cannot create a duplicate pharmacy request.
        flash("This basket request was already submitted; it was not sent twice.", "warning")
        return redirect(url_for("basket", fulfillment=fulfillment_method))
    invalidate_basket_submission_token(active_basket["id"])
    flash("Basket request sent to the selected pharmacy or pharmacies. Stock and final prices still require pharmacist confirmation.")
    return redirect(url_for("basket", fulfillment=fulfillment_method))

@app.route("/basket/prescription/upload", methods=["POST"])
@role_required("customer")
def prescription_upload():
    if is_demo_customer():
        abort(403, "Prescription uploads are disabled for the DEMO customer.")
    ajax_request = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def upload_error(message, status_code=400):
        if ajax_request:
            return jsonify(error=message), status_code
        flash(message, "error")
        return redirect(url_for("basket"))

    uploaded = next((candidate for candidate in (
        request.files.get("prescription"), request.files.get("prescription_camera")
    ) if candidate and candidate.filename), None)
    if not uploaded:
        return upload_error("Choose a JPG, JPEG, PNG or PDF prescription, or take a photo.")
    original_name = secure_filename(uploaded.filename)[:180] or "prescription"
    extension = Path(original_name).suffix.lower().lstrip(".")
    provider = request.form.get("ocr_provider", "local")
    if provider == "google_vision" and request.form.get("external_ocr_consent") != "1":
        return upload_error("Confirm that the prescription may be sent to Google Cloud Vision before selecting cloud OCR.")
    if provider == "google_vision" and not os.environ.get("GOOGLE_VISION_API_KEY", "").strip():
        return upload_error("Google Cloud Vision is not configured. Set GOOGLE_VISION_API_KEY or choose local OCR.", 503)
    if provider not in ("local", "google_vision"):
        return upload_error("Choose a supported OCR method.")
    try:
        raw = uploaded.read(app.config["PRESCRIPTION_MAX_BYTES"] + 1)
        mime_type = validate_prescription_upload(raw, extension)
    except (ValueError, RuntimeError) as exc:
        return upload_error(str(exc))
    storage_name = f"{secrets.token_hex(20)}.{extension}"
    storage_path = PRESCRIPTION_DIR / storage_name
    try:
        storage_path.write_bytes(raw)
        os.chmod(storage_path, 0o600)
    except OSError:
        return upload_error("The prescription could not be stored securely.", 500)
    ocr_text, ocr_status, ocr_error = extract_prescription_text(str(storage_path), mime_type, provider)
    try:
        with get_db() as db:
            cur = db.execute("""
                INSERT INTO prescriptions
                (customer_id,original_filename,storage_name,mime_type,size_bytes,ocr_status,ocr_text,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)
            """, (current_user()["id"], original_name, storage_name, mime_type, len(raw),
                  "uploaded", "", now(), now()))
            prescription_id = cur.lastrowid
            db.execute("UPDATE prescriptions SET ocr_status=?,ocr_text='',ocr_error=?,updated_at=? WHERE id=?",
                       (ocr_status, ocr_error, now(), prescription_id))
            for candidate in prescription_candidates(ocr_text):
                db.execute("""
                    INSERT INTO prescription_medicines
                    (prescription_id,raw_name,brand_name,strength,dosage_form,dosage_instructions,frequency,duration,quantity,review_status,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """, (prescription_id, candidate["raw_name"], candidate["brand_name"], candidate["strength"],
                      candidate["dosage_form"], candidate["dosage_instructions"], candidate["frequency"],
                      candidate["duration"], candidate["quantity"], "needs_confirmation", now()))
            candidates_count = db.execute(
                "SELECT COUNT(*) AS count FROM prescription_medicines WHERE prescription_id=?",
                (prescription_id,),
            ).fetchone()["count"]
    except sqlite3.Error:
        try:
            storage_path.unlink()
        except OSError:
            app.logger.exception("Failed to remove an unregistered prescription file after a database error")
        raise
    if ocr_status == "needs_configuration":
        message = prescription_ocr_message(ocr_error)
        category = "error"
    elif ocr_status == "failed":
        message = prescription_ocr_message(ocr_error)
        category = "warning" if ocr_error == "no_text_detected" else "error"
    elif not candidates_count:
        message = "Text was read, but medicine fields could not be confidently identified. Enter them manually below."
        category = "warning"
    else:
        message = "Prescription uploaded. Review every extracted field before adding it to the basket."
        category = "success"
    if ajax_request:
        return jsonify(redirect=url_for("basket"), message=message, category=category), 201
    flash(message, category)
    return redirect(url_for("basket"))

@app.route("/basket/prescription/<int:prescription_id>/file")
@role_required("customer")
def prescription_file(prescription_id):
    if is_demo_customer():
        abort(403, "Prescription access is disabled for the DEMO customer.")
    with get_db() as db:
        row = db.execute("SELECT * FROM prescriptions WHERE id=? AND customer_id=?",
                         (prescription_id, current_user()["id"])).fetchone()
    if not row:
        abort(404)
    path = PRESCRIPTION_DIR / row["storage_name"]
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype=row["mime_type"], as_attachment=False, download_name=row["original_filename"])

@app.route("/basket/prescription-medicine/<int:medicine_row_id>/update", methods=["POST"])
@role_required("customer")
def prescription_medicine_update(medicine_row_id):
    if is_demo_customer():
        abort(403, "Prescription review is disabled for the DEMO customer.")
    with get_db() as db:
        row = db.execute("""
            SELECT pm.* FROM prescription_medicines pm
            JOIN prescriptions p ON p.id=pm.prescription_id
            WHERE pm.id=? AND p.customer_id=?""",
            (medicine_row_id, current_user()["id"])).fetchone()
        if not row:
            abort(404)
        try:
            quantity = int(request.form.get("quantity", "") or 0)
        except ValueError:
            quantity = 0
        if quantity < 1 or quantity > 999:
            flash("Quantity must be between 1 and 999.", "error")
            return redirect(url_for("basket"))
        raw_name = request.form.get("raw_name", "").strip()[:120]
        if not raw_name:
            flash("Medicine name cannot be empty.", "error")
            return redirect(url_for("basket"))
        db.execute("""
            UPDATE prescription_medicines SET raw_name=?,brand_name=?,strength=?,dosage_form=?,
            dosage_instructions=?,frequency=?,duration=?,quantity=?,review_status='needs_confirmation'
            WHERE id=?""",
            (raw_name, request.form.get("brand_name", "").strip()[:120],
             request.form.get("strength", "").strip()[:50], request.form.get("dosage_form", "").strip()[:50],
             request.form.get("dosage_instructions", "").strip()[:500],
             request.form.get("frequency", "").strip()[:100], request.form.get("duration", "").strip()[:100],
             quantity, medicine_row_id))
    flash("Extracted medicine details updated. Confirm each field before adding.")
    return redirect(url_for("basket"))

@app.route("/basket/prescription-medicine/<int:medicine_row_id>/remove", methods=["POST"])
@role_required("customer")
def prescription_medicine_remove(medicine_row_id):
    if is_demo_customer():
        abort(403, "Prescription review is disabled for the DEMO customer.")
    with get_db() as db:
        row = db.execute("""
            SELECT pm.* FROM prescription_medicines pm JOIN prescriptions p ON p.id=pm.prescription_id
            WHERE pm.id=? AND p.customer_id=?""",
            (medicine_row_id, current_user()["id"])).fetchone()
        if not row:
            abort(404)
        db.execute("DELETE FROM prescription_medicines WHERE id=?", (medicine_row_id,))
    flash("Incorrect prescription medicine removed.")
    return redirect(url_for("basket"))

@app.route("/basket/prescription/confirm", methods=["POST"])
@role_required("customer")
def prescription_confirm():
    if is_demo_customer():
        abort(403, "Prescription review is disabled for the DEMO customer.")
    row_ids = [int(value) for value in request.form.getlist("medicine_ids") if value.isdigit()]
    if not row_ids:
        flash("Select at least one extracted medicine to confirm.", "warning")
        return redirect(url_for("basket"))
    with get_db() as db:
        active_basket = get_or_create_basket(db, current_user()["id"])
        placeholders = ",".join("?" for _ in row_ids)
        rows = db.execute(f"""
            SELECT pm.* FROM prescription_medicines pm JOIN prescriptions p ON p.id=pm.prescription_id
            WHERE pm.id IN ({placeholders}) AND p.customer_id=? AND pm.review_status='needs_confirmation'""",
            (*row_ids, current_user()["id"])).fetchall()
        if not rows:
            flash("These prescription entries were already processed or are no longer available.", "warning")
            return redirect(url_for("basket"))
        added = 0
        not_added = 0
        for row in rows:
            if not row["quantity"] or not row["strength"] or not row["dosage_form"]:
                not_added += 1
                continue
            matches = db.execute("""
                SELECT id FROM medicines
                WHERE lower(strength)=lower(?) AND lower(form)=lower(?)
                  AND (lower(name)=lower(?) OR lower(brand_name)=lower(?) OR lower(ingredient)=lower(?)
                       OR (?<>'' AND lower(brand_name)=lower(?)))
                LIMIT 2
            """, (row["strength"], row["dosage_form"], row["raw_name"],
                  row["raw_name"], row["raw_name"], row["brand_name"] or "",
                  row["brand_name"] or "")).fetchall()
            if len(matches) != 1:
                not_added += 1
                continue
            medicine_id = matches[0]["id"]
            quantity = row["quantity"]
            existing = db.execute("SELECT * FROM medicine_basket_items WHERE basket_id=? AND medicine_id=?",
                                  (active_basket["id"], medicine_id)).fetchone()
            if existing:
                new_quantity = existing["quantity"] + quantity
                if new_quantity > 999:
                    not_added += 1
                    continue
                db.execute("UPDATE medicine_basket_items SET quantity=?,source='catalog',updated_at=? WHERE id=?",
                           (new_quantity, now(), existing["id"]))
                basket_item_id = existing["id"]
            else:
                cur = db.execute("""
                    INSERT INTO medicine_basket_items
                    (basket_id,medicine_id,quantity,source,verification_status,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?)""",
                    (active_basket["id"], medicine_id, quantity, "catalog", "unverified", now(), now()))
                basket_item_id = cur.lastrowid
            db.execute("""INSERT OR IGNORE INTO basket_item_prescription_sources
                          (basket_item_id,prescription_medicine_id) VALUES(?,?)""",
                       (basket_item_id, row["id"]))
            db.execute("UPDATE prescription_medicines SET medicine_id=?,review_status='added_to_basket',confirmed_at=? WHERE id=?",
                       (medicine_id, now(), row["id"]))
            added += 1
        db.execute("UPDATE medicine_baskets SET updated_at=? WHERE id=?", (now(), active_basket["id"]))
    invalidate_basket_submission_token(active_basket["id"])
    if added:
        message = f"{added} confirmed prescription medicine(s) added to the basket."
        if not_added:
            message += f" {not_added} item(s) need a confirmed quantity, exact strength and dosage form before adding."
        flash(message, "warning" if not_added else "success")
    else:
        flash("No exact catalogue medicine with a confirmed quantity, strength and dosage form matched. Correct the extracted fields, then confirm again.", "warning")
    return redirect(url_for("basket"))

@app.route("/basket/prescription/<int:prescription_id>/delete", methods=["POST"])
@role_required("customer")
def prescription_delete(prescription_id):
    if is_demo_customer():
        abort(403, "Prescription access is disabled for the DEMO customer.")
    with get_db() as db:
        row = db.execute("SELECT * FROM prescriptions WHERE id=? AND customer_id=?",
                         (prescription_id, current_user()["id"])).fetchone()
        if not row:
            abort(404)
        linked_request = db.execute("""
            SELECT 1 FROM basket_request_prescriptions WHERE prescription_id=? LIMIT 1""",
            (prescription_id,)).fetchone()
        if linked_request:
            flash("This prescription is linked to a pharmacy basket request and cannot be deleted here.", "warning")
            return redirect(url_for("basket"))
        db.execute("DELETE FROM prescriptions WHERE id=?", (prescription_id,))
    path = PRESCRIPTION_DIR / row["storage_name"]
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    flash("Prescription and extracted entries deleted.")
    return redirect(url_for("basket"))

@app.route("/medicine/<int:medicine_id>/prices")
def medicine_price_history(medicine_id):
    if is_demo_customer():
        abort(403, "Verified price history is separate from the DEMO experience.")
    with get_db() as db:
        medicine = db.execute("SELECT * FROM medicines WHERE id=?", (medicine_id,)).fetchone()
        if not medicine:
            abort(404)
        history = db.execute("""
            SELECT h.*,p.name pharmacy_name,p.city, p.verified
            FROM medicine_price_history h JOIN pharmacies p ON p.id=h.pharmacy_id
            WHERE h.medicine_id=? AND h.is_verified=1 AND h.is_simulated=0
            ORDER BY h.recorded_at DESC LIMIT 100""", (medicine_id,)).fetchall()
    points = price_chart_points(history)
    template = r"""
    <div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">Verified price history</div><h2>{{ medicine.name }} {{ medicine.strength }} {{ medicine.form }}</h2><div class="muted">Only verified, non-demo pharmacy records are shown.</div></div></div>
    {% if history %}<div class="card"><h3>Recent trend</h3><svg viewBox="0 0 180 46" role="img" aria-label="Verified price trend" style="width:100%;max-height:180px"><polyline fill="none" stroke="#087f5b" stroke-width="3" points="{{ points }}"/></svg><div class="grid" style="margin-top:12px"><div><div class="muted small">Current lowest</div><div class="stat">{{ money(history[0].price) }}</div></div><div><div class="muted small">Lowest recorded</div><div class="stat">{{ money(history|map(attribute='price')|min) }}</div></div><div><div class="muted small">Highest recorded</div><div class="stat">{{ money(history|map(attribute='price')|max) }}</div></div></div></div>
    <div class="table-wrap" style="margin-top:18px"><table><tr><th>Pharmacy</th><th>Price</th><th>Stock</th><th>Recorded</th></tr>{% for row in history %}<tr><td>{{ row.pharmacy_name }}<div class="small muted">{{ row.city }}</div></td><td>{{ money(row.price) }}</td><td>{{ row.quantity }}</td><td>{{ row.recorded_at[:16].replace('T',' ') }}</td></tr>{% endfor %}</table></div>
    {% else %}<div class="card empty"><h3>No verified price history</h3><p>This medicine has no verified, non-demo dated price records.</p></div>{% endif %}
    """
    return page("Medicine price history", template, medicine=medicine, history=history, points=points)

@app.route("/alerts", methods=["GET", "POST"])
@role_required("customer")
def customer_alerts():
    if is_demo_customer():
        abort(403, "Price alerts and SMS are disabled for the DEMO customer.")
    uid = current_user()["id"]
    with get_db() as db:
        preferences = db.execute("SELECT * FROM customer_notification_preferences WHERE customer_id=?", (uid,)).fetchone()
        alerts = db.execute("""
            SELECT a.*,m.name,m.strength,m.form FROM medicine_price_alerts a
            JOIN medicines m ON m.id=a.medicine_id WHERE a.customer_id=? ORDER BY a.updated_at DESC""",
            (uid,)).fetchall()
        medicines = db.execute("SELECT id,name,strength,form FROM medicines ORDER BY name,strength,form").fetchall()
        notification_history = db.execute("""
            SELECT n.*,m.name medicine_name,p.name pharmacy_name FROM sms_notification_logs n
            JOIN medicines m ON m.id=n.medicine_id LEFT JOIN pharmacies p ON p.id=n.pharmacy_id
            WHERE n.customer_id=? ORDER BY n.id DESC LIMIT 50""", (uid,)).fetchall()
    template = r"""
    <div class="section-head"><div><div class="eyebrow" style="color:#0b8c65">SMS price alerts</div><h2>Track medicine prices</h2><div class="muted">SMS requires a verified phone number, explicit consent and an approved MSG91 setup.</div></div></div>
    <div class="grid-2"><div class="card"><h3>Create or update an alert</h3><form method="post" action="{{ url_for('save_price_alert') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label>Medicine</label><select name="medicine_id" required>{% for medicine in medicines %}<option value="{{ medicine.id }}">{{ medicine.name }} {{ medicine.strength }} {{ medicine.form }}</option>{% endfor %}</select><div class="form-row"><div><label>Target price (INR, optional)</label><input type="number" name="target_price" min="0.01" step="0.01"></div><div><label>Drop threshold (% optional)</label><input type="number" name="drop_percentage" min="0.1" max="100" step="0.1"></div></div><label>Preferred locality</label><input name="locality" maxlength="100" placeholder="e.g. Bengaluru"><label>Cooldown (hours)</label><input type="number" name="cooldown_hours" min="1" max="720" value="24"><button class="btn" style="margin-top:14px">Save alert</button></form></div>
    <div class="card"><h3>Notification preferences</h3><form method="post" action="{{ url_for('save_notification_preferences') }}"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><label>Indian mobile number</label><input name="phone" value="{{ preferences.phone if preferences else '' }}" placeholder="10-digit mobile number" required><label><input type="checkbox" name="sms_consent" value="1" {% if preferences and preferences.sms_consent %}checked{% endif %} style="width:auto"> I explicitly consent to receiving MedFind SMS price alerts</label><button class="btn btn-small" style="margin-top:12px">Save phone and consent</button></form><p class="small muted">Phone verification status: <strong>{{ 'Verified' if preferences and preferences.phone_verified else 'Not verified' }}</strong>. Phone verification must be completed by a configured deployment process before SMS is enabled.</p></div></div>
    <div class="section-head"><div><h2>Tracked medicines</h2></div></div>{% if alerts %}<div class="table-wrap"><table><tr><th>Medicine</th><th>Target / drop</th><th>Locality</th><th>Status</th><th>Actions</th></tr>{% for alert in alerts %}<tr><td>{{ alert.name }} {{ alert.strength }} {{ alert.form }}</td><td>{% if alert.target_price is not none %}{{ money(alert.target_price) }}{% endif %}{% if alert.drop_percentage is not none %} {{ alert.drop_percentage }}%{% endif %}</td><td>{{ alert.locality or 'Any' }}</td><td><span class="badge {{ 'good' if alert.status=='active' and alert.sms_enabled else 'warn' }}">{{ 'Active' if alert.status=='active' and alert.sms_enabled else 'Paused' }}</span></td><td><form method="post" action="{{ url_for('toggle_price_alert', alert_id=alert.id) }}" style="display:inline"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><input type="hidden" name="action" value="{{ 'pause' if alert.status=='active' and alert.sms_enabled else 'enable' }}"><button class="btn btn-small btn-outline">{{ 'Pause' if alert.status=='active' and alert.sms_enabled else 'Enable' }}</button></form> <form method="post" action="{{ url_for('delete_price_alert', alert_id=alert.id) }}" style="display:inline"><input type="hidden" name="_csrf" value="{{ csrf_token() }}"><button class="btn btn-small btn-danger">Delete</button></form></td></tr>{% endfor %}</table></div>{% else %}<div class="card empty">No medicine price alerts yet.</div>{% endif %}
    <div class="section-head"><div><h2>Notification history</h2></div></div>{% if notification_history %}<div class="table-wrap"><table><tr><th>Medicine</th><th>Pharmacy</th><th>Status</th><th>Attempts</th><th>Date</th></tr>{% for log in notification_history %}<tr><td>{{ log.medicine_name }}</td><td>{{ log.pharmacy_name or 'Unknown' }}</td><td><span class="badge {{ 'good' if log.status=='sent' else ('bad' if log.status=='failed' else 'warn') }}">{{ log.status }}</span></td><td>{{ log.attempts }}</td><td>{{ log.created_at[:16].replace('T',' ') }}</td></tr>{% endfor %}</table></div>{% else %}<div class="card empty">No SMS notification attempts yet.</div>{% endif %}
    """
    return page("Price alerts", template, preferences=preferences, alerts=alerts, medicines=medicines, notification_history=notification_history)

@app.route("/alerts/preferences", methods=["POST"])
@role_required("customer")
def save_notification_preferences():
    if is_demo_customer():
        abort(403, "Price alerts and SMS are disabled for the DEMO customer.")
    phone = normalized_phone(request.form.get("phone", ""))
    if not phone:
        flash("Enter a valid Indian 10-digit mobile number.", "error")
        return redirect(url_for("customer_alerts"))
    consent = 1 if request.form.get("sms_consent") == "1" else 0
    with get_db() as db:
        existing = db.execute("SELECT * FROM customer_notification_preferences WHERE customer_id=?",
                              (current_user()["id"],)).fetchone()
        if existing:
            db.execute("""UPDATE customer_notification_preferences
                          SET phone=?,phone_verified=CASE WHEN phone=? THEN phone_verified ELSE 0 END,
                          sms_consent=?,updated_at=? WHERE customer_id=?""",
                       (phone, phone, consent, now(), current_user()["id"]))
        else:
            db.execute("""INSERT INTO customer_notification_preferences
                          (customer_id,phone,phone_verified,sms_consent,updated_at) VALUES(?,?,?,?,?)""",
                       (current_user()["id"], phone, 0, consent, now()))
    flash("Notification preferences saved. SMS remains disabled until the phone is verified.")
    return redirect(url_for("customer_alerts"))

@app.route("/alerts/save", methods=["POST"])
@role_required("customer")
def save_price_alert():
    if is_demo_customer():
        abort(403, "Price alerts and SMS are disabled for the DEMO customer.")
    try:
        medicine_id = int(request.form.get("medicine_id", ""))
        target = float(request.form["target_price"]) if request.form.get("target_price","").strip() else None
        drop = float(request.form["drop_percentage"]) if request.form.get("drop_percentage","").strip() else None
        cooldown = int(request.form.get("cooldown_hours", "24"))
    except (ValueError, KeyError):
        flash("Enter valid alert values.", "error")
        return redirect(url_for("customer_alerts"))
    if target is None and drop is None:
        flash("Set a target price or percentage drop threshold.", "error")
        return redirect(url_for("customer_alerts"))
    if target is not None and (not math.isfinite(target) or target <= 0 or target > 1_000_000):
        flash("Target price must be positive.", "error")
        return redirect(url_for("customer_alerts"))
    if drop is not None and (not math.isfinite(drop) or not 0 < drop <= 100):
        flash("Drop percentage must be between 0 and 100.", "error")
        return redirect(url_for("customer_alerts"))
    if not 1 <= cooldown <= 720:
        flash("Cooldown must be between 1 and 720 hours.", "error")
        return redirect(url_for("customer_alerts"))
    with get_db() as db:
        if not db.execute("SELECT id FROM medicines WHERE id=?", (medicine_id,)).fetchone():
            abort(404)
        current = [row for row in verified_inventory_rows(db, [medicine_id]) if row["quantity"] > 0]
        baseline = min((float(row["price"]) for row in current), default=None)
        existing = db.execute("""
            SELECT id FROM medicine_price_alerts
            WHERE customer_id=? AND medicine_id=? LIMIT 1""",
            (current_user()["id"], medicine_id)).fetchone()
        timestamp = now()
        if existing:
            db.execute("""
                UPDATE medicine_price_alerts SET target_price=?,drop_percentage=?,baseline_price=?,
                locality=?,sms_enabled=1,status='active',cooldown_hours=?,last_notified_price=NULL,
                last_notified_at='',updated_at=? WHERE id=?""",
                (target, drop, baseline, request.form.get("locality", "").strip()[:100],
                 cooldown, timestamp, existing["id"]))
        else:
            db.execute("""
                INSERT INTO medicine_price_alerts
                (customer_id,medicine_id,target_price,drop_percentage,baseline_price,locality,sms_enabled,status,cooldown_hours,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (current_user()["id"], medicine_id, target, drop, baseline,
                 request.form.get("locality", "").strip()[:100], 1, "active", cooldown, timestamp, timestamp))
    flash("Price alert saved.")
    return redirect(url_for("customer_alerts"))

@app.route("/alerts/<int:alert_id>/toggle", methods=["POST"])
@role_required("customer")
def toggle_price_alert(alert_id):
    if is_demo_customer():
        abort(403, "Price alerts and SMS are disabled for the DEMO customer.")
    action = request.form.get("action", "")
    if action not in ("pause", "enable"):
        abort(400)
    with get_db() as db:
        cur = db.execute("""
            UPDATE medicine_price_alerts SET sms_enabled=?,status=?,updated_at=? WHERE id=? AND customer_id=?""",
            (1 if action == "enable" else 0, "active" if action == "enable" else "paused",
             now(), alert_id, current_user()["id"]))
        if cur.rowcount == 0:
            abort(404)
    flash("Price alert updated.")
    return redirect(url_for("customer_alerts"))

@app.route("/alerts/<int:alert_id>/delete", methods=["POST"])
@role_required("customer")
def delete_price_alert(alert_id):
    if is_demo_customer():
        abort(403, "Price alerts and SMS are disabled for the DEMO customer.")
    with get_db() as db:
        cur = db.execute("DELETE FROM medicine_price_alerts WHERE id=? AND customer_id=?",
                         (alert_id, current_user()["id"]))
        if cur.rowcount == 0:
            abort(404)
    flash("Price alert deleted.")
    return redirect(url_for("customer_alerts"))

@app.route("/medicine-request", methods=["POST"])
@role_required("customer")
def medicine_request():
    if is_demo_customer():
        abort(403, "Medicine requests are disabled for the DEMO customer.")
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
    if is_demo_customer():
        abort(403, "Real pharmacy enquiries are disabled for DEMO items.")
    with get_db() as db:
        item = db.execute("""
            SELECT i.*,p.verified,u.email FROM inventory i
            JOIN pharmacies p ON p.id=i.pharmacy_id JOIN users u ON u.id=p.owner_id
            WHERE i.id=?""", (inventory_id,)).fetchone()
        if (not item or not item["verified"] or item["verification_status"] != "verified"
                or item["email"].endswith(".invalid") or not inventory_is_fresh(item["updated_at"])):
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
        items = db.execute("""SELECT i.*,m.name,m.brand_name,m.strength,m.form FROM inventory i
                              JOIN medicines m ON m.id=i.medicine_id WHERE i.pharmacy_id=?
                              ORDER BY m.name""",(p["id"],)).fetchall()
        items = [dict(item, age_hours=hours_since(item["updated_at"])) for item in items]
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
    if delivery_available and (
        delivery_charge is None or not math.isfinite(delivery_charge)
        or delivery_charge < 0 or delivery_charge > 100000
    ):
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

@app.route("/pharmacy/location", methods=["POST"])
@role_required("pharmacy")
def save_pharmacy_location():
    try:
        latitude = float(request.form.get("latitude", ""))
        longitude = float(request.form.get("longitude", ""))
    except ValueError:
        flash("Enter valid latitude and longitude coordinates.", "error")
        return redirect(url_for("inventory"))
    if not math.isfinite(latitude) or not math.isfinite(longitude) or not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
        flash("Coordinates must be within valid latitude and longitude ranges.", "error")
        return redirect(url_for("inventory"))
    with get_db() as db:
        cur = db.execute("UPDATE pharmacies SET latitude=?,longitude=? WHERE owner_id=?",
                         (latitude, longitude, current_user()["id"]))
        if cur.rowcount == 0:
            abort(404)
    flash("Pharmacy coordinates saved. The location appears to customers only after pharmacy verification.")
    return redirect(url_for("inventory"))

@app.route("/inventory/save", methods=["POST"])
@role_required("pharmacy")
def save_inventory():
    name = request.form.get("name","").strip()
    brand_name = request.form.get("brand_name","").strip()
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
    if (
        not name or not strength or not form
        or len(name) > 150 or len(brand_name) > 150 or len(ingredient) > 250
        or len(strength) > 80 or len(form) > 80 or len(category) > 150
        or quantity < 0 or quantity > 1_000_000
        or not math.isfinite(price) or price <= 0 or price > 1_000_000
    ):
        flash("Complete required fields within their length limits. Quantity must be 0–1,000,000 and price must be a finite amount above zero.", "error")
        return redirect(url_for("inventory"))
    with get_db() as db:
        p = db.execute("SELECT * FROM pharmacies WHERE owner_id=?",(current_user()["id"],)).fetchone()
        if not p:
            abort(404)
        inventory_status = "verified" if p["verified"] and not pharmacy_is_simulated(db, p["id"]) else "unverified"
        med = db.execute("SELECT * FROM medicines WHERE lower(name)=lower(?) AND lower(strength)=lower(?) AND lower(form)=lower(?)",(name,strength,form)).fetchone()
        if med:
            med_id = med["id"]
            db.execute("UPDATE medicines SET brand_name=?,ingredient=?,category=? WHERE id=?",
                       (brand_name,ingredient,category,med_id))
        else:
            cur = db.execute("INSERT INTO medicines(name,brand_name,ingredient,strength,form,category) VALUES(?,?,?,?,?,?)",
                             (name,brand_name,ingredient,strength,form,category))
            med_id = cur.lastrowid
        old = db.execute("SELECT * FROM inventory WHERE pharmacy_id=? AND medicine_id=?",(p["id"],med_id)).fetchone()
        if old:
            old_qty = old["quantity"]
            db.execute("UPDATE inventory SET quantity=?,price=?,updated_at=?,verification_status=? WHERE id=?",
                       (quantity,price,now(),inventory_status,old["id"]))
            inv_id = old["id"]
        else:
            old_qty = 0
            cur = db.execute("""INSERT INTO inventory
                             (pharmacy_id,medicine_id,quantity,price,updated_at,verification_status)
                             VALUES(?,?,?,?,?,?)""",
                             (p["id"],med_id,quantity,price,now(),inventory_status))
            inv_id = cur.lastrowid
        db.execute("INSERT INTO stock_history(inventory_id,old_quantity,new_quantity,updated_at) VALUES(?,?,?,?)",(inv_id,old_qty,quantity,now()))
        history_id = record_price_history(db, inv_id, p["id"], med_id, price, quantity)
        queue_price_alerts(db, history_id)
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
            basket_request["prescriptions"] = db.execute("""
                SELECT p.* FROM basket_request_prescriptions brp
                JOIN prescriptions p ON p.id=brp.prescription_id
                WHERE brp.basket_request_id=? ORDER BY p.id
            """, (row["id"],)).fetchall()
            basket_request["can_verify"] = row["status"] in ("Pending", "Stock confirmed", "Needs customer review")
            basket_request["show_customer"] = row["status"] in ("Accepted", "Ready", "Fulfilled")
            requests_for_view.append(basket_request)
    return page("Basket order requests", BASKET_REQUESTS, basket_requests=requests_for_view)

@app.route("/pharmacy/basket-requests/<int:request_id>/prescriptions/<int:prescription_id>/file")
@role_required("pharmacy")
def pharmacy_prescription_file(request_id, prescription_id):
    with get_db() as db:
        pharmacy = db.execute("SELECT id FROM pharmacies WHERE owner_id=?", (current_user()["id"],)).fetchone()
        if not pharmacy:
            abort(404)
        assignment = db.execute("""
            SELECT br.id FROM basket_requests br
            JOIN basket_request_prescriptions brp ON brp.basket_request_id=br.id
            WHERE br.id=? AND br.pharmacy_id=? AND brp.prescription_id=?""",
            (request_id, pharmacy["id"], prescription_id)).fetchone()
        prescription = db.execute("SELECT * FROM prescriptions WHERE id=?", (prescription_id,)).fetchone()
    if not assignment or not prescription:
        abort(404)
    path = PRESCRIPTION_DIR / prescription["storage_name"]
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype=prescription["mime_type"], as_attachment=False,
                     download_name=prescription["original_filename"])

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
                if (
                    available_quantity < 0 or available_quantity > line["requested_quantity"]
                    or not math.isfinite(final_price) or final_price <= 0 or final_price > 1000000
                ):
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

@app.route("/admin/verify-phone/<int:customer_id>", methods=["POST"])
@role_required("admin")
def verify_customer_phone(customer_id):
    with get_db() as db:
        cur = db.execute("""
            UPDATE customer_notification_preferences SET phone_verified=1,updated_at=? WHERE customer_id=?""",
            (now(), customer_id))
        if cur.rowcount == 0:
            abort(404)
    flash("Customer phone marked as verified.")
    return redirect(url_for("admin_dashboard"))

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
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(error="The prescription exceeds the 5 MB upload limit."), 413
    return page("File too large", "<div class='card empty'><h2>Upload too large</h2><p>Maximum request size is 5 MB.</p></div>"), 413

@app.errorhandler(sqlite3.OperationalError)
def database_unavailable(error):
    app.logger.error(
        "Database operation failed: %s",
        type(error).__name__,
        exc_info=(type(error), error, error.__traceback__),
    )
    message = "The database is temporarily unavailable. Please retry shortly."
    if request.path.startswith("/api/"):
        return jsonify(error=message), 503
    content = "<div class='card empty'><h2>Service temporarily unavailable</h2><p>The database is temporarily unavailable. Please retry shortly.</p></div>"
    return page("Service temporarily unavailable", content), 503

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

def import_medicine_catalog(path):
    """Idempotently import a user-supplied, authorized catalogue CSV; never creates stock or prices."""
    imported = 0
    with open(path, "r", encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        required_columns = {"name", "strength", "form"}
        if reader.fieldnames:
            reader.fieldnames = [column.strip() for column in reader.fieldnames]
        columns = set(reader.fieldnames or [])
        if not required_columns.issubset(columns):
            raise ValueError("CSV headers must include name, strength and form.")
        with get_db() as db:
            for line_number, row in enumerate(reader, start=2):
                if line_number > 50002:
                    raise ValueError("Catalogue import is limited to 50,000 rows per run.")
                values = {
                    key: (row.get(key, "") or "").strip()[:limit]
                    for key, limit in (
                        ("name", 150), ("brand_name", 150), ("ingredient", 250),
                        ("strength", 80), ("form", 80), ("category", 150),
                    )
                }
                if not values["name"] or not values["strength"] or not values["form"]:
                    raise ValueError(f"CSV row {line_number} is missing name, strength or form.")
                existing = db.execute("""
                    SELECT id FROM medicines
                    WHERE lower(name)=lower(?) AND lower(strength)=lower(?) AND lower(form)=lower(?)
                    ORDER BY id LIMIT 1
                """, (values["name"], values["strength"], values["form"])).fetchone()
                if existing:
                    db.execute("""
                        UPDATE medicines SET
                            brand_name=CASE WHEN ?='' THEN brand_name ELSE ? END,
                            ingredient=CASE WHEN ?='' THEN ingredient ELSE ? END,
                            category=CASE WHEN ?='' THEN category ELSE ? END
                        WHERE id=?
                    """, (values["brand_name"], values["brand_name"], values["ingredient"],
                          values["ingredient"], values["category"], values["category"], existing["id"]))
                else:
                    db.execute("""
                        INSERT INTO medicines(name,brand_name,ingredient,strength,form,category)
                        VALUES(?,?,?,?,?,?)
                    """, (values["name"], values["brand_name"], values["ingredient"],
                          values["strength"], values["form"], values["category"]))
                imported += 1
    return imported

if __name__ == "__main__":
    init_db()
    if len(sys.argv) > 1 and sys.argv[1] == "--create-admin":
        create_admin()
    elif len(sys.argv) > 2 and sys.argv[1] == "--import-medicine-catalog":
        try:
            print(f"Imported or updated {import_medicine_catalog(sys.argv[2])} catalogue row(s). No inventory or prices were created.")
        except (OSError, ValueError) as exc:
            print(f"Catalogue import failed: {exc}")
            sys.exit(1)
    elif len(sys.argv) > 1 and sys.argv[1] == "--process-sms":
        print(f"Processed {process_pending_sms()} pending SMS notification(s).")
    elif len(sys.argv) > 1 and sys.argv[1] == "--sms-worker":
        print("Starting MediFind SMS outbox worker.")
        while True:
            process_pending_sms()
            time.sleep(60)
    else:
        app.run(host="127.0.0.1", port=5000, debug=True)
