import tempfile
import unittest
import io
import os
from pathlib import Path
from unittest.mock import patch

import app as medifind
from werkzeug.security import generate_password_hash
from PIL import Image
from werkzeug.datastructures import FileStorage


class BasketFeatureTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.original_paths = (
            medifind.BASE_DIR, medifind.DATA_DIR, medifind.DB_PATH,
            medifind.UPLOAD_DIR, medifind.PRESCRIPTION_DIR,
        )
        self.original_demo_data_file = os.environ.get("MEDIFIND_DEMO_DATA_FILE")
        os.environ["MEDIFIND_DEMO_DATA_FILE"] = str(
            Path(__file__).resolve().with_name("demo_pharmacies.json"),
        )
        test_data_dir = Path(self.tempdir.name)
        medifind.BASE_DIR = test_data_dir
        medifind.DATA_DIR = test_data_dir
        medifind.DB_PATH = test_data_dir / "test-medifind.db"
        medifind.UPLOAD_DIR = test_data_dir / "uploads"
        medifind.PRESCRIPTION_DIR = medifind.UPLOAD_DIR / "prescriptions"
        medifind.PRESCRIPTION_DIR.mkdir(parents=True)
        medifind.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        with patch.dict(os.environ, {"MEDIFIND_ENABLE_DEMO_DATA": "1"}):
            medifind.init_db()
        with medifind.get_db() as db:
            db.execute("UPDATE users SET email=replace(email,'.invalid','.test') WHERE email LIKE '%.invalid'")
            db.execute("UPDATE inventory SET verification_status='verified'")
            db.execute("UPDATE medicine_price_history SET is_verified=1,is_simulated=0")

    def tearDown(self):
        (
            medifind.BASE_DIR, medifind.DATA_DIR, medifind.DB_PATH,
            medifind.UPLOAD_DIR, medifind.PRESCRIPTION_DIR,
        ) = self.original_paths
        if self.original_demo_data_file is None:
            os.environ.pop("MEDIFIND_DEMO_DATA_FILE", None)
        else:
            os.environ["MEDIFIND_DEMO_DATA_FILE"] = self.original_demo_data_file
        self.tempdir.cleanup()

    def create_customer(self, email):
        with medifind.get_db() as db:
            cur = db.execute(
                "INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                ("Test Customer", email, generate_password_hash("password123"), "customer", medifind.now()),
            )
            return cur.lastrowid

    def create_pharmacy(self, email, name="Test Pharmacy"):
        with medifind.get_db() as db:
            cur = db.execute(
                "INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                (name, email, generate_password_hash("password123"), "pharmacy", medifind.now()),
            )
            owner_id = cur.lastrowid
            pharmacy = db.execute("""
                INSERT INTO pharmacies(owner_id,name,address,city,phone,verified,created_at)
                VALUES(?,?,?,?,?,1,?)""",
                (owner_id, name, "1 Verified Road", "Bengaluru", "08000000123", medifind.now()))
            return owner_id, pharmacy.lastrowid

    def pharmacy_client(self, owner_id, email="pharmacy@example.test"):
        client = medifind.app.test_client()
        with client.session_transaction() as session:
            session["_csrf"] = "test-csrf"
            session["user"] = {
                "id": owner_id, "name": "Test Pharmacy", "email": email,
                "role": "pharmacy", "premium_until": "",
            }
        return client

    def customer_client(self, customer_id, email="customer@example.test"):
        client = medifind.app.test_client()
        with client.session_transaction() as session:
            session["_csrf"] = "test-csrf"
            session["user"] = {
                "id": customer_id, "name": "Test Customer", "email": email,
                "role": "customer", "premium_until": "",
            }
        return client

    @staticmethod
    def csrf_data(**data):
        return {"_csrf": "test-csrf", **data}

    def medicine_ids(self):
        with medifind.get_db() as db:
            rows = db.execute("SELECT id,name FROM medicines WHERE name IN ('Paracetamol','Cetirizine') ORDER BY name").fetchall()
        return {row["name"]: row["id"] for row in rows}

    def add(self, client, medicine_id, quantity=1):
        return client.post("/basket/add", data=self.csrf_data(medicine_id=medicine_id, quantity=quantity))

    def request_basket(self, client, method="pickup", recommendation="lowest"):
        client.get(f"/basket?fulfillment={method}")
        with client.session_transaction() as session:
            token = session["basket_request_tokens"]
            token = next(iter(token.values()))
        data = self.csrf_data(
            fulfillment_method=method, recommendation=recommendation, submission_token=token,
        )
        if method == "delivery":
            data["delivery_address"] = "12 Test Street"
        return client.post("/basket/request", data=data), data

    def test_customer_basket_lifecycle_and_exact_comparison(self):
        customer_id = self.create_customer("one@example.test")
        client = self.customer_client(customer_id, "one@example.test")
        medicines = self.medicine_ids()
        self.assertEqual(self.add(client, medicines["Paracetamol"], 1).status_code, 302)
        self.add(client, medicines["Cetirizine"], 2)
        self.add(client, medicines["Paracetamol"], 1)
        with medifind.get_db() as db:
            basket = medifind.get_or_create_basket(db, customer_id)
            items = medifind.basket_items(db, basket["id"])
            comparison = medifind.build_basket_comparison(db, items, "pickup")
            paracetamol = next(item for item in items if item["name"] == "Paracetamol")
        self.assertEqual(paracetamol["quantity"], 2)
        self.assertIsNotNone(comparison["lowest"])
        self.assertTrue(comparison["lowest"]["complete"])
        self.assertTrue(all(line["medicine_id"] in medicines.values() for line in comparison["lowest"]["assignments"]))
        original_total = comparison["lowest"]["total"]
        self.assertEqual(client.post(f"/basket/items/{paracetamol['id']}", data=self.csrf_data(quantity=3)).status_code, 302)
        with medifind.get_db() as db:
            basket = medifind.get_or_create_basket(db, customer_id)
            items = medifind.basket_items(db, basket["id"])
            updated_comparison = medifind.build_basket_comparison(db, items, "pickup")
        self.assertGreater(updated_comparison["lowest"]["total"], original_total)
        refreshed_page = client.get("/basket")
        self.assertIn(b'value="3"', refreshed_page.data)
        self.assertEqual(client.post(f"/basket/items/{paracetamol['id']}/remove", data=self.csrf_data()).status_code, 302)
        page = client.get("/basket")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Cetirizine", page.data)

    def test_basket_and_search_work_without_pharmacy_inventory(self):
        customer_id = self.create_customer("catalogue-only@example.test")
        client = self.customer_client(customer_id, "catalogue-only@example.test")
        with medifind.get_db() as db:
            medicine = db.execute("""
                INSERT INTO medicines(name,brand_name,ingredient,strength,form,category)
                VALUES(?,?,?,?,?,?)""",
                ("Stockless Catalogue Medicine", "Stockless Brand", "Stockless Ingredient",
                 "17 mg", "Tablet", "Test"))
            medicine_id = medicine.lastrowid

        search = client.get("/search?q=stockless%20brand")
        self.assertEqual(search.status_code, 200)
        self.assertIn(b"Stockless Catalogue Medicine", search.data)
        self.assertIn(b"0 verified pharmacy offer(s)", search.data)
        self.assertIn(b"Add to basket", search.data)
        self.assertIsNone(client.get("/api/medicine-search?q=stockless%20brand").get_json()["results"][0]["lowest_verified_price"])

        self.assertEqual(self.add(client, medicine_id, quantity=2).status_code, 302)
        basket_page = client.get("/basket")
        self.assertEqual(basket_page.status_code, 200)
        self.assertIn(b"Stockless Catalogue Medicine", basket_page.data)
        self.assertIn(b"No participating pickup listings", basket_page.data)
        self.assertIn(b"1 medicine item in your basket", client.get("/customer").data)
        with medifind.get_db() as db:
            basket = medifind.get_or_create_basket(db, customer_id)
            item = medifind.basket_items(db, basket["id"])[0]
        self.assertEqual(client.post(
            f"/basket/items/{item['id']}", data=self.csrf_data(quantity=4),
        ).status_code, 302)
        refreshed_page = client.get("/basket")
        self.assertIn(b"Stockless Catalogue Medicine", refreshed_page.data)
        self.assertIn(b'value="4"', refreshed_page.data)
        self.assertEqual(client.post(
            f"/basket/items/{item['id']}/remove", data=self.csrf_data(),
        ).status_code, 302)
        self.assertIn(b"Your basket is empty", client.get("/basket").data)

    def test_demo_mode_is_explicitly_labelled(self):
        with patch.dict(os.environ, {"MEDIFIND_ENABLE_LOCALITY_DEMO": "1"}):
            client = medifind.app.test_client()
            started = client.get("/demo")
            self.assertEqual(started.status_code, 302)
            page = client.get("/demo/search")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"DEMO MODE:", page.data)
        self.assertIn(b"not real listings or verified offers.", page.data)

    def test_demo_locality_search_inventory_map_and_real_search_separation(self):
        with patch.dict(os.environ, {"MEDIFIND_ENABLE_LOCALITY_DEMO": "1"}):
            client = medifind.app.test_client()
            self.assertEqual(client.get("/demo").status_code, 302)
            page = client.get("/demo/search")
            self.assertEqual(page.status_code, 200)
            with medifind.get_db() as db:
                inventory_count_before = db.execute("SELECT COUNT(*) FROM inventory").fetchone()[0]
            self.assertIn(b"demo-show-map", page.data)
            self.assertIn(b"demo-show-list", page.data)
            self.assertIn(b"DEMO pharmacy map", page.data)
            self.assertNotIn(b"navigator.geolocation", page.data)
            locality_names = {
                item["name"] for item in medifind.load_demo_dataset()["localities"]
            }
            self.assertEqual(locality_names, {
                "Jayanagar", "JP Nagar", "BTM Layout", "Koramangala", "HSR Layout",
                "Electronic City", "Bannerghatta Road", "Begur", "Silk Board",
                "Indiranagar", "Whitefield", "Rajajinagar",
            })

            jayanagar = client.get("/api/demo-pharmacies?locality=Jayanagar").get_json()
            self.assertTrue(jayanagar["supported"])
            self.assertEqual(len(jayanagar["pharmacies"]), 2)
            self.assertTrue(all(row["label"] == "DEMO" for row in jayanagar["pharmacies"]))
            self.assertTrue(all(row["distance_km"] is not None for row in jayanagar["pharmacies"]))
            self.assertTrue(all("DEMO" in row["name"] and "DEMO" in row["contact"] for row in jayanagar["pharmacies"]))
            self.assertTrue(all(item["label"] == "DEMO" for row in jayanagar["pharmacies"] for item in row["inventory"]))
            self.assertTrue(all("not real stock" in item["availability"] for row in jayanagar["pharmacies"] for item in row["inventory"]))

            jp_nagar = client.get("/api/demo-pharmacies?locality=JP%20Nagar").get_json()
            self.assertNotEqual(
                {row["id"] for row in jayanagar["pharmacies"]},
                {row["id"] for row in jp_nagar["pharmacies"]},
            )
            filtered = client.get("/api/demo-pharmacies?locality=Jayanagar&q=paracetamol").get_json()
            self.assertTrue(filtered["pharmacies"])
            self.assertTrue(all(
                all(item["medicine_name"] == "Paracetamol" for item in row["inventory"])
                for row in filtered["pharmacies"]
            ))
            missing_medicine = client.get(
                "/api/demo-pharmacies?locality=Jayanagar&q=not-a-demo-medicine",
            ).get_json()
            self.assertFalse(missing_medicine["pharmacies"])
            self.assertIn("No DEMO inventory matched", missing_medicine["message"])
            unsupported = client.get("/api/demo-pharmacies?locality=Atlantis").get_json()
            self.assertFalse(unsupported["supported"])
            self.assertIn("Supported DEMO localities", unsupported["message"])

            with client.session_transaction() as session:
                session["_csrf"] = "test-csrf"
            self.assertEqual(client.get("/api/medicine-search?q=paracetamol").status_code, 403)
            self.assertEqual(client.get("/api/nearby-pharmacies?lat=12.9&lon=77.5").status_code, 403)

            with client.session_transaction() as session:
                demo_email = session["user"]["email"]
            second_client = medifind.app.test_client()
            self.assertEqual(second_client.get("/demo").status_code, 302)
            with second_client.session_transaction() as second_session:
                second_demo_email = second_session["user"]["email"]
                second_demo_user_id = second_session["user"]["id"]
            self.assertNotEqual(demo_email, second_demo_email)

        with medifind.get_db() as db:
            demo_user = db.execute(
                "SELECT id,role FROM users WHERE email=?", (demo_email,),
            ).fetchone()
            self.assertEqual(demo_user["role"], "customer")
            demo_baskets = db.execute(
                "SELECT customer_id FROM medicine_baskets WHERE customer_id IN (?,?)",
                (demo_user["id"], second_demo_user_id),
            ).fetchall()
            self.assertEqual({row["customer_id"] for row in demo_baskets}, {demo_user["id"], second_demo_user_id})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM inventory").fetchone()[0], inventory_count_before)

    def test_demo_basket_persists_updates_and_never_submits_real_requests(self):
        with patch.dict(os.environ, {"MEDIFIND_ENABLE_LOCALITY_DEMO": "1"}):
            client = medifind.app.test_client()
            self.assertEqual(client.get("/demo").status_code, 302)
            self.assertEqual(client.get("/demo/search").status_code, 200)
            locality = client.get("/api/demo-pharmacies?locality=Jayanagar").get_json()
            medicine_id = next(
                item["medicine_id"]
                for pharmacy in locality["pharmacies"]
                for item in pharmacy["inventory"]
                if item["medicine_name"] == "Paracetamol"
            )
            with client.session_transaction() as session:
                csrf = session["_csrf"]
                demo_user_id = session["user"]["id"]
            added = client.post(
                "/basket/add",
                data={"_csrf": csrf, "medicine_id": medicine_id, "quantity": "1"},
            )
            self.assertEqual(added.status_code, 302)
            page = client.get("/basket")
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"Your DEMO basket", page.data)
            self.assertIn(b"DEMO estimated total", page.data)
            self.assertIn(b"Paracetamol", page.data)
            with medifind.get_db() as db:
                basket = medifind.get_or_create_basket(db, demo_user_id)
                item = medifind.basket_items(db, basket["id"])[0]
                self.assertEqual(item["source"], "catalog")
                comparison = medifind.build_demo_basket_comparison(
                    db, [item], medifind.load_demo_dataset(), "Jayanagar",
                )
            self.assertEqual(comparison["lowest"]["total"], 20.5)

            updated = client.post(
                f"/basket/items/{item['id']}",
                data={"_csrf": csrf, "quantity": "3"},
            )
            self.assertEqual(updated.status_code, 302)
            refreshed = client.get("/basket")
            self.assertIn(b'value="3"', refreshed.data)
            self.assertIn(b"61.50", refreshed.data)

            self.assertEqual(client.post(
                f"/basket/items/{item['id']}/remove", data={"_csrf": csrf},
            ).status_code, 302)
            self.assertIn(b"Your DEMO basket is empty", client.get("/basket").data)
            self.assertEqual(client.post("/basket/request", data={"_csrf": csrf}).status_code, 403)
            self.assertEqual(client.post("/alerts/preferences", data={"_csrf": csrf}).status_code, 403)
            self.assertEqual(client.post("/medicine-request", data={"_csrf": csrf}).status_code, 403)
            self.assertEqual(client.post("/basket/prescription/upload", data={"_csrf": csrf}).status_code, 403)
            self.assertEqual(client.get("/alerts").status_code, 403)
            with medifind.get_db() as db:
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM basket_request_groups WHERE customer_id=?", (demo_user_id,),
                ).fetchone()[0], 0)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM medicine_price_alerts WHERE customer_id=?", (demo_user_id,),
                ).fetchone()[0], 0)

    def test_demo_seed_is_idempotent(self):
        original_data_dir, original_db_path = medifind.DATA_DIR, medifind.DB_PATH
        isolated_dir = Path(self.tempdir.name) / "idempotent-demo-seed"
        isolated_dir.mkdir()
        medifind.DATA_DIR = isolated_dir
        medifind.DB_PATH = isolated_dir / "medifind.db"
        try:
            with patch.dict(os.environ, {"MEDIFIND_ENABLE_DEMO_DATA": "1"}):
                medifind.init_db()
                with medifind.get_db() as db:
                    first_counts = {
                        table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                        for table in ("users", "pharmacies", "medicines", "inventory", "medicine_price_history")
                    }
                medifind.init_db()
                with medifind.get_db() as db:
                    second_counts = {
                        table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                        for table in ("users", "pharmacies", "medicines", "inventory", "medicine_price_history")
                    }
            self.assertEqual(first_counts, second_counts)
        finally:
            medifind.DATA_DIR, medifind.DB_PATH = original_data_dir, original_db_path

    def test_health_endpoint_checks_database(self):
        client = medifind.app.test_client()
        healthy = client.get("/healthz")
        self.assertEqual(healthy.status_code, 200)
        self.assertEqual(healthy.get_json(), {"status": "ok"})
        with patch.object(medifind, "get_db", side_effect=medifind.sqlite3.OperationalError("database is locked")):
            unhealthy = client.get("/healthz")
        self.assertEqual(unhealthy.status_code, 503)

    def test_legacy_database_migrates_without_overwriting_existing_data(self):
        original_base_dir = medifind.BASE_DIR
        original_data_dir = medifind.DATA_DIR
        original_db_path = medifind.DB_PATH
        legacy_dir = Path(self.tempdir.name) / "legacy"
        data_dir = Path(self.tempdir.name) / "persistent"
        legacy_dir.mkdir()
        data_dir.mkdir()
        try:
            medifind.BASE_DIR = legacy_dir
            medifind.DATA_DIR = legacy_dir
            medifind.DB_PATH = legacy_dir / "medifind.db"
            with patch.dict(os.environ, {"MEDIFIND_ENABLE_DEMO_DATA": "0"}):
                medifind.init_db()
            customer_id = self.create_customer("legacy-customer@example.test")
            with medifind.get_db() as db:
                medicine_id = db.execute("""
                    INSERT INTO medicines(name,strength,form) VALUES(?,?,?)""",
                    ("Legacy Basket Medicine", "5 mg", "Capsule")).lastrowid
                basket = medifind.get_or_create_basket(db, customer_id)
                db.execute("""
                    INSERT INTO medicine_basket_items
                        (basket_id,medicine_id,quantity,source,verification_status,created_at,updated_at)
                    VALUES(?,?,?,'catalog','unverified',?,?)""",
                    (basket["id"], medicine_id, 2, medifind.now(), medifind.now()))

            medifind.DATA_DIR = data_dir
            medifind.DB_PATH = data_dir / "medifind.db"
            with patch.dict(os.environ, {"MEDIFIND_ENABLE_DEMO_DATA": "0"}):
                medifind.init_db()
            self.assertTrue((legacy_dir / "medifind.db").is_file())
            with medifind.get_db() as db:
                migrated_items = db.execute("""
                    SELECT bi.quantity,m.name FROM medicine_basket_items bi
                    JOIN medicines m ON m.id=bi.medicine_id""").fetchall()
                self.assertEqual([(row["quantity"], row["name"]) for row in migrated_items],
                                 [(2, "Legacy Basket Medicine")])
                db.execute("""
                    INSERT INTO users(name,email,password_hash,role,created_at)
                    VALUES(?,?,?,?,?)""",
                    ("New target user", "target@example.test", "hash", "customer", medifind.now()))
            self.assertFalse(medifind.migrate_legacy_database())
            with medifind.get_db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM users").fetchone()[0], 2)
        finally:
            medifind.BASE_DIR = original_base_dir
            medifind.DATA_DIR = original_data_dir
            medifind.DB_PATH = original_db_path

    def test_multi_pharmacy_and_unavailable_comparisons(self):
        customer_id = self.create_customer("two@example.test")
        client = self.customer_client(customer_id, "two@example.test")
        medicines = self.medicine_ids()
        with medifind.get_db() as db:
            pharmacy_ids = [row["id"] for row in db.execute("SELECT id FROM pharmacies ORDER BY id LIMIT 2").fetchall()]
            db.execute("UPDATE inventory SET quantity=0")
            db.execute("UPDATE inventory SET quantity=5 WHERE pharmacy_id=? AND medicine_id=?", (pharmacy_ids[0], medicines["Paracetamol"]))
            db.execute("UPDATE inventory SET quantity=5 WHERE pharmacy_id=? AND medicine_id=?", (pharmacy_ids[1], medicines["Cetirizine"]))
            db.execute("""
                UPDATE medicine_price_history SET quantity=5
                WHERE inventory_id IN (
                    SELECT i.id FROM inventory i WHERE i.quantity=5
                )""")
        self.add(client, medicines["Paracetamol"])
        self.add(client, medicines["Cetirizine"])
        with medifind.get_db() as db:
            basket = medifind.get_or_create_basket(db, customer_id)
            items = medifind.basket_items(db, basket["id"])
            comparison = medifind.build_basket_comparison(db, items, "pickup")
            self.assertEqual(len(comparison["lowest"]["pharmacy_ids"]), 2)
            db.execute("UPDATE inventory SET quantity=0 WHERE medicine_id=?", (medicines["Cetirizine"],))
            db.execute("""
                UPDATE medicine_price_history SET quantity=0
                WHERE inventory_id IN (
                    SELECT i.id FROM inventory i WHERE i.medicine_id=? AND i.quantity=0
                )""", (medicines["Cetirizine"],))
            unavailable = medifind.build_basket_comparison(db, items, "pickup")
        self.assertEqual(unavailable["unavailable"][0]["name"], "Cetirizine")
        self.assertIsNone(unavailable["lowest"])

    def test_delivery_comparison_includes_configured_charge(self):
        customer_id = self.create_customer("delivery@example.test")
        client = self.customer_client(customer_id, "delivery@example.test")
        medicine_id = self.medicine_ids()["Paracetamol"]
        with medifind.get_db() as db:
            pharmacy = db.execute("SELECT id FROM pharmacies ORDER BY id LIMIT 1").fetchone()
            db.execute("""INSERT INTO pharmacy_fulfilment_options
                       (pharmacy_id,pickup_available,delivery_available,delivery_charge,updated_at)
                       VALUES(?,?,?,?,?)""", (pharmacy["id"], 1, 1, 40, medifind.now()))
        self.add(client, medicine_id)
        with medifind.get_db() as db:
            basket = medifind.get_or_create_basket(db, customer_id)
            comparison = medifind.build_basket_comparison(db, medifind.basket_items(db, basket["id"]), "delivery")
        self.assertEqual(comparison["lowest"]["delivery_total"], 40)
        self.assertAlmostEqual(comparison["lowest"]["total"], comparison["lowest"]["item_total"] + 40, places=2)

    def test_request_is_idempotent_and_pharmacy_can_reject_or_report_short_stock(self):
        customer_id = self.create_customer("three@example.test")
        client = self.customer_client(customer_id, "three@example.test")
        medicine_id = self.medicine_ids()["Paracetamol"]
        self.add(client, medicine_id, 2)
        response, submitted = self.request_basket(client)
        self.assertEqual(response.status_code, 302)
        # A replay of the same form cannot create a second request.
        self.assertEqual(client.post("/basket/request", data=submitted).status_code, 302)
        with medifind.get_db() as db:
            group_count = db.execute("SELECT COUNT(*) n FROM basket_request_groups WHERE customer_id=?", (customer_id,)).fetchone()["n"]
            basket_request = db.execute("SELECT * FROM basket_requests WHERE customer_id=?", (customer_id,)).fetchone()
            line = db.execute("SELECT * FROM basket_request_items WHERE basket_request_id=?", (basket_request["id"],)).fetchone()
            owner = db.execute("SELECT u.* FROM pharmacies p JOIN users u ON u.id=p.owner_id WHERE p.id=?", (basket_request["pharmacy_id"],)).fetchone()
        self.assertEqual(group_count, 1)
        pharmacy_client = medifind.app.test_client()
        with pharmacy_client.session_transaction() as session:
            session["_csrf"] = "test-csrf"
            session["user"] = {"id": owner["id"], "name": owner["name"], "email": owner["email"], "role": "pharmacy", "premium_until": ""}
        self.assertEqual(pharmacy_client.get("/pharmacy/basket-requests").status_code, 200)
        short = pharmacy_client.post(
            f"/pharmacy/basket-requests/{basket_request['id']}/respond",
            data=self.csrf_data(action="accept", **{f"available_{line['id']}": 1, f"price_{line['id']}": "20.00"}),
        )
        self.assertEqual(short.status_code, 302)
        with medifind.get_db() as db:
            request_status = db.execute("SELECT status FROM basket_requests WHERE id=?", (basket_request["id"],)).fetchone()["status"]
            item_status = db.execute("SELECT status FROM basket_request_items WHERE id=?", (line["id"],)).fetchone()["status"]
        self.assertEqual(request_status, "Needs customer review")
        self.assertEqual(item_status, "Insufficient stock")
        rejected = pharmacy_client.post(
            f"/pharmacy/basket-requests/{basket_request['id']}/respond",
            data=self.csrf_data(action="reject"),
        )
        self.assertEqual(rejected.status_code, 302)
        with medifind.get_db() as db:
            self.assertEqual(db.execute("SELECT status FROM basket_requests WHERE id=?", (basket_request["id"],)).fetchone()["status"], "Rejected")

    def test_customer_cannot_change_another_customers_basket(self):
        first = self.create_customer("first@example.test")
        second = self.create_customer("second@example.test")
        second_client = self.customer_client(second, "second@example.test")
        self.add(second_client, self.medicine_ids()["Paracetamol"])
        with medifind.get_db() as db:
            basket = medifind.get_or_create_basket(db, second)
            item = medifind.basket_items(db, basket["id"])[0]
        first_client = self.customer_client(first, "first@example.test")
        response = first_client.post(f"/basket/items/{item['id']}", data=self.csrf_data(quantity=4))
        self.assertEqual(response.status_code, 404)

    def test_existing_login_flow_still_authenticates_customer(self):
        customer_id = self.create_customer("login@example.test")
        client = medifind.app.test_client()
        client.get("/login")
        with client.session_transaction() as session:
            csrf = session["_csrf"]
        response = client.post("/login", data={"_csrf": csrf, "email": "login@example.test", "password": "password123"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/dashboard")
        self.assertIsNotNone(customer_id)

    def test_two_customers_create_independent_requests(self):
        first = self.create_customer("request-one@example.test")
        second = self.create_customer("request-two@example.test")
        medicine_id = self.medicine_ids()["Paracetamol"]
        for customer_id, email in ((first, "request-one@example.test"), (second, "request-two@example.test")):
            client = self.customer_client(customer_id, email)
            self.add(client, medicine_id)
            response, _ = self.request_basket(client)
            self.assertEqual(response.status_code, 302)
        with medifind.get_db() as db:
            group_count = db.execute("SELECT COUNT(*) n FROM basket_request_groups WHERE customer_id IN (?,?)", (first, second)).fetchone()["n"]
            basket_request = db.execute("SELECT * FROM basket_requests WHERE customer_id=?", (first,)).fetchone()
            line = db.execute("SELECT * FROM basket_request_items WHERE basket_request_id=?", (basket_request["id"],)).fetchone()
            owner = db.execute("SELECT u.* FROM pharmacies p JOIN users u ON u.id=p.owner_id WHERE p.id=?", (basket_request["pharmacy_id"],)).fetchone()
        self.assertEqual(group_count, 2)
        pharmacy_client = medifind.app.test_client()
        with pharmacy_client.session_transaction() as session:
            session["_csrf"] = "test-csrf"
            session["user"] = {"id": owner["id"], "name": owner["name"], "email": owner["email"], "role": "pharmacy", "premium_until": ""}
        self.assertEqual(pharmacy_client.post(
            f"/pharmacy/basket-requests/{basket_request['id']}/respond",
            data=self.csrf_data(action="accept", **{f"available_{line['id']}": line["requested_quantity"], f"price_{line['id']}": "25.00"}),
        ).status_code, 302)
        self.assertEqual(pharmacy_client.post(
            f"/pharmacy/basket-requests/{basket_request['id']}/respond", data=self.csrf_data(action="ready"),
        ).status_code, 302)
        self.assertEqual(pharmacy_client.post(
            f"/pharmacy/basket-requests/{basket_request['id']}/respond", data=self.csrf_data(action="fulfilled"),
        ).status_code, 302)
        with medifind.get_db() as db:
            self.assertEqual(db.execute("SELECT status FROM basket_requests WHERE id=?", (basket_request["id"],)).fetchone()["status"], "Fulfilled")

    def test_existing_login_flow_still_authenticates_pharmacy(self):
        with medifind.get_db() as db:
            user = db.execute(
                "INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                ("Test Pharmacy", "pharmacy-login@example.test", generate_password_hash("password123"), "pharmacy", medifind.now()),
            )
            db.execute(
                "INSERT INTO pharmacies(owner_id,name,address,city,phone,created_at) VALUES(?,?,?,?,?,?)",
                (user.lastrowid, "Login Pharmacy", "1 Test Road", "Bengaluru", "08000000999", medifind.now()),
            )
        client = medifind.app.test_client()
        client.get("/login")
        with client.session_transaction() as session:
            csrf = session["_csrf"]
        response = client.post("/login", data={"_csrf": csrf, "email": "pharmacy-login@example.test", "password": "password123"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/dashboard")
        self.assertEqual(client.get("/inventory").status_code, 200)

    def test_invalid_prescription_is_rejected_and_valid_png_is_private(self):
        customer_id = self.create_customer("prescription@example.test")
        client = self.customer_client(customer_id, "prescription@example.test")
        invalid = client.post(
            "/basket/prescription/upload",
            data=self.csrf_data(prescription=FileStorage(stream=io.BytesIO(b"not-a-real-image"), filename="bad.png")),
        )
        self.assertEqual(invalid.status_code, 302)
        with medifind.get_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) n FROM prescriptions").fetchone()["n"], 0)

        image_buffer = io.BytesIO()
        Image.new("RGB", (100, 100), "white").save(image_buffer, format="PNG")
        image_buffer.seek(0)
        valid = client.post(
            "/basket/prescription/upload",
            data=self.csrf_data(prescription=FileStorage(stream=image_buffer, filename="prescription.png")),
        )
        self.assertEqual(valid.status_code, 302)
        with medifind.get_db() as db:
            prescription = db.execute("SELECT * FROM prescriptions WHERE customer_id=?", (customer_id,)).fetchone()
        self.assertIsNotNone(prescription)
        preview = client.get(f"/basket/prescription/{prescription['id']}/file")
        self.assertEqual(preview.status_code, 200)
        preview.close()
        other = self.create_customer("other-prescription@example.test")
        other_client = self.customer_client(other)
        self.assertEqual(other_client.get(f"/basket/prescription/{prescription['id']}/file").status_code, 404)
        self.assertEqual(client.post(f"/basket/prescription/{prescription['id']}/delete", data=self.csrf_data()).status_code, 302)

        jpg_buffer = io.BytesIO()
        Image.new("RGB", (100, 100), "white").save(jpg_buffer, format="JPEG")
        jpg_buffer.seek(0)
        jpg_response = client.post(
            "/basket/prescription/upload",
            data=self.csrf_data(prescription=FileStorage(stream=jpg_buffer, filename="prescription.jpg")),
        )
        self.assertEqual(jpg_response.status_code, 302)
        with medifind.get_db() as db:
            jpg_record = db.execute(
                "SELECT id FROM prescriptions WHERE customer_id=? AND mime_type='image/jpeg' ORDER BY id DESC LIMIT 1",
                (customer_id,),
            ).fetchone()
        self.assertEqual(client.post(
            f"/basket/prescription/{jpg_record['id']}/delete", data=self.csrf_data(),
        ).status_code, 302)
        jpeg_buffer = io.BytesIO()
        Image.new("RGB", (100, 100), "white").save(jpeg_buffer, format="JPEG")
        jpeg_buffer.seek(0)
        jpeg_response = client.post(
            "/basket/prescription/upload",
            data=self.csrf_data(prescription=FileStorage(stream=jpeg_buffer, filename="prescription.jpeg")),
        )
        self.assertEqual(jpeg_response.status_code, 302)
        with medifind.get_db() as db:
            jpeg_record = db.execute(
                "SELECT id,mime_type FROM prescriptions WHERE customer_id=? AND original_filename='prescription.jpeg'",
                (customer_id,),
            ).fetchone()
        self.assertEqual(jpeg_record["mime_type"], "image/jpeg")
        self.assertEqual(client.post(
            f"/basket/prescription/{jpeg_record['id']}/delete", data=self.csrf_data(),
        ).status_code, 302)
        import pymupdf
        document = pymupdf.open()
        page = document.new_page()
        page.insert_text((72, 72), "Paracetamol 500 mg Tablet 1-0-1")
        pdf_buffer = io.BytesIO(document.tobytes())
        document.close()
        pdf_response = client.post(
            "/basket/prescription/upload",
            data=self.csrf_data(prescription=FileStorage(stream=pdf_buffer, filename="prescription.pdf")),
        )
        self.assertEqual(pdf_response.status_code, 302)
        with medifind.get_db() as db:
            pdf_record = db.execute(
                "SELECT * FROM prescriptions WHERE customer_id=? AND mime_type='application/pdf'",
                (customer_id,),
            ).fetchone()
            self.assertEqual(pdf_record["ocr_status"], "extracted")
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM prescription_medicines WHERE prescription_id=?",
                (pdf_record["id"],),
            ).fetchone()[0], 1)
        self.assertEqual(client.post(
            f"/basket/prescription/{pdf_record['id']}/delete", data=self.csrf_data(),
        ).status_code, 302)

    def test_price_alert_create_pause_enable_and_delete(self):
        customer_id = self.create_customer("alerts@example.test")
        client = self.customer_client(customer_id, "alerts@example.test")
        medicine_id = self.medicine_ids()["Paracetamol"]
        saved = client.post(
            "/alerts/save",
            data=self.csrf_data(medicine_id=medicine_id, target_price="30", drop_percentage="", locality="Bengaluru", cooldown_hours="24"),
        )
        self.assertEqual(saved.status_code, 302)
        with medifind.get_db() as db:
            alert = db.execute("SELECT * FROM medicine_price_alerts WHERE customer_id=?", (customer_id,)).fetchone()
        self.assertIsNotNone(alert)
        self.assertEqual(client.post(f"/alerts/{alert['id']}/toggle", data=self.csrf_data(action="pause")).status_code, 302)
        self.assertEqual(client.post(f"/alerts/{alert['id']}/toggle", data=self.csrf_data(action="enable")).status_code, 302)
        self.assertEqual(client.post(f"/alerts/{alert['id']}/delete", data=self.csrf_data()).status_code, 302)
        with medifind.get_db() as db:
            self.assertIsNone(db.execute("SELECT * FROM medicine_price_alerts WHERE id=?", (alert["id"],)).fetchone())

    def test_search_finds_brand_and_only_shows_verified_recent_inventory(self):
        owner_id, pharmacy_id = self.create_pharmacy("verified-search@example.test", "Verified Search Pharmacy")
        client = self.pharmacy_client(owner_id, "verified-search@example.test")
        response = client.post("/inventory/save", data=self.csrf_data(
            name="SearchTest Medicine", brand_name="SearchTest Brand",
            ingredient="Verified Composition", strength="25 mg", form="Tablet",
            category="Test", quantity="8", price="27.50",
        ))
        self.assertEqual(response.status_code, 302)
        search = medifind.app.test_client().get("/search?q=searchtest%20brand")
        self.assertEqual(search.status_code, 200)
        self.assertIn(b"SearchTest Medicine", search.data)
        self.assertIn(b"Verified Search Pharmacy", search.data)
        self.assertIn(b"27.50", search.data)
        self.assertEqual(medifind.app.test_client().get("/search?q=does-not-exist").status_code, 200)
        self.assertIn(b"No matching medicines found", medifind.app.test_client().get("/search?q=does-not-exist").data)
        with medifind.get_db() as db:
            inventory = db.execute("SELECT * FROM inventory WHERE pharmacy_id=?", (pharmacy_id,)).fetchone()
            self.assertEqual(inventory["verification_status"], "verified")
            db.execute("UPDATE inventory SET updated_at='2000-01-01T00:00:00+00:00' WHERE id=?",
                       (inventory["id"],))
        stale = medifind.app.test_client().get("/search?q=searchtest%20brand")
        self.assertIn(b"No recent verified price", stale.data)
        self.assertNotIn(b"Verified Search Pharmacy", stale.data)

    def test_nearby_api_distinguishes_registered_stock_from_unverified_osm(self):
        owner_id, pharmacy_id = self.create_pharmacy("nearby@example.test", "Nearby Verified Pharmacy")
        pharmacy_client = self.pharmacy_client(owner_id, "nearby@example.test")
        pharmacy_client.post("/pharmacy/location", data=self.csrf_data(latitude="12.9716", longitude="77.5946"))
        pharmacy_client.post("/inventory/save", data=self.csrf_data(
            name="Nearby Medicine", brand_name="Nearby Brand", ingredient="Composition",
            strength="10 mg", form="Capsule", quantity="4", price="15.25",
        ))
        osm_listing = {
            "id": "osm-node-1", "name": "Independent Pharmacy", "address": "Nearby address",
            "phone": "", "latitude": 12.972, "longitude": 77.595,
            "participating": False, "source": "OpenStreetMap",
            "availability": "Stock availability not verified — contact pharmacy.",
            "price": None, "updated_at": "",
        }
        with patch.object(medifind, "osm_nearby_pharmacies", return_value=[dict(osm_listing)]):
            response = medifind.app.test_client().get(
                "/api/nearby-pharmacies?lat=12.9716&lon=77.5946&radius=2&q=Nearby%20Brand")
        self.assertEqual(response.status_code, 200)
        rows = response.get_json()["pharmacies"]
        participating = next(row for row in rows if row["participating"])
        independent = next(row for row in rows if not row["participating"])
        self.assertIn("Recent verified stock", participating["availability"])
        self.assertEqual(participating["price"], 15.25)
        self.assertIn("not verified", independent["availability"])
        self.assertIsNone(independent["price"])
        self.assertEqual(
            medifind.app.test_client().get("/api/nearby-pharmacies?lat=0&lon=0&radius=3").status_code,
            400,
        )

    def test_search_page_contains_map_and_manual_locality_controls(self):
        response = medifind.app.test_client().get("/search")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"nearby-map", response.data)
        self.assertIn(b"nearby-locality", response.data)
        self.assertIn(b"OpenStreetMap contributors", response.data)

    def test_manual_locality_geocoding_returns_coordinates_or_clear_configuration_error(self):
        client = medifind.app.test_client()
        with patch.object(medifind, "geocode_locality", return_value={
            "latitude": 12.97, "longitude": 77.59, "display_name": "Bengaluru",
        }):
            response = client.get("/api/geocode-locality?q=Bengaluru")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["latitude"], 12.97)
        with patch.object(medifind, "geocode_locality", side_effect=RuntimeError("Set MEDIFIND_CONTACT_EMAIL.")):
            unavailable = client.get("/api/geocode-locality?q=Test%20Locality")
        self.assertEqual(unavailable.status_code, 503)
        self.assertIn("MEDIFIND_CONTACT_EMAIL", unavailable.get_json()["error"])

    def test_ocr_extracts_multiple_candidates_and_reports_empty_result(self):
        image_path = Path(self.tempdir.name) / "ocr.png"
        Image.new("RGB", (200, 100), "white").save(image_path)
        import pytesseract
        text = "Paracetamol 500 mg Tablet 1-0-1 for 5 days Qty:10\nCetirizine 10 mg Tablet once daily for 3 days"
        with patch("pytesseract.image_to_string", return_value=text):
            extracted, status, error = medifind.extract_prescription_text(str(image_path), "image/png")
        self.assertEqual(status, "extracted")
        self.assertEqual(error, "")
        candidates = medifind.prescription_candidates(extracted)
        self.assertEqual(len(candidates), 2)
        self.assertEqual(candidates[0]["strength"], "500 mg")
        self.assertEqual(candidates[0]["quantity"], 10)
        with patch("pytesseract.image_to_string", return_value=""):
            empty_text, empty_status, empty_error = medifind.extract_prescription_text(str(image_path), "image/png")
        self.assertEqual(empty_text, "")
        self.assertEqual(empty_status, "failed")
        self.assertEqual(empty_error, "no_text_detected")

    def test_scanned_pdf_pages_and_cloud_ocr_configuration(self):
        import pymupdf
        import urllib.request
        document = pymupdf.open()
        for line in ("Paracetamol 500 mg Tablet 1-0-1", "Cetirizine 10 mg Tablet"):
            page = document.new_page()
            page.insert_text((72, 72), line)
        pdf_path = Path(self.tempdir.name) / "two-page.pdf"
        document.save(pdf_path)
        document.close()
        extracted, status, error = medifind.extract_prescription_text(str(pdf_path), "application/pdf")
        self.assertEqual(status, "extracted")
        self.assertEqual(error, "")
        self.assertEqual(len(medifind.prescription_candidates(extracted)), 2)

        image_buffer = io.BytesIO()
        Image.new("RGB", (200, 100), "white").save(image_buffer, format="PNG")
        document = pymupdf.open()
        for _ in range(2):
            page = document.new_page()
            page.insert_image(page.rect, stream=image_buffer.getvalue())
        scanned_pdf_path = Path(self.tempdir.name) / "scanned-two-page.pdf"
        document.save(scanned_pdf_path)
        document.close()
        with patch("pytesseract.image_to_string", side_effect=[
            "Paracetamol 500 mg Tablet", "Cetirizine 10 mg Tablet",
        ]) as local_ocr:
            scanned_text, scanned_status, _ = medifind.extract_prescription_text(
                str(scanned_pdf_path), "application/pdf",
            )
        self.assertEqual(scanned_status, "extracted")
        self.assertEqual(local_ocr.call_count, 2)
        self.assertEqual(len(medifind.prescription_candidates(scanned_text)), 2)

        with patch.dict(os.environ, {"GOOGLE_VISION_API_KEY": ""}):
            no_key = medifind._google_vision_text([b"image"])
        self.assertEqual(no_key[1:], ("needs_configuration", "google_vision_not_configured"))

        response_body = io.BytesIO(b'{"responses":[{"fullTextAnnotation":{"text":"Medicine 20 mg"}}]}')
        with patch.dict(os.environ, {"GOOGLE_VISION_API_KEY": "test-key"}):
            with patch("urllib.request.urlopen", return_value=response_body) as request:
                cloud_text, cloud_status, cloud_error = medifind._google_vision_text([b"image"])
        self.assertEqual(cloud_text, "Medicine 20 mg")
        self.assertEqual(cloud_status, "extracted")
        self.assertEqual(cloud_error, "")
        self.assertIsInstance(request.call_args.args[0], urllib.request.Request)

    def test_new_database_does_not_seed_fictional_inventory_by_default(self):
        original_db_path = medifind.DB_PATH
        medifind.DB_PATH = Path(self.tempdir.name) / "empty-production.db"
        try:
            with patch.dict(os.environ, {"MEDIFIND_ENABLE_DEMO_DATA": "0"}):
                medifind.init_db()
            with medifind.get_db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM medicines").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM pharmacies").fetchone()[0], 0)
                medicine_columns = {row[1] for row in db.execute("PRAGMA table_info(medicines)")}
                pharmacy_columns = {row[1] for row in db.execute("PRAGMA table_info(pharmacies)")}
                self.assertIn("brand_name", medicine_columns)
                self.assertIn("latitude", pharmacy_columns)
            client = self.customer_client(self.create_customer("empty-catalogue@example.test"))
            empty_search = client.get("/search?q=unavailable")
            self.assertIn(b"No medicine catalogue is loaded", empty_search.data)
            self.assertTrue(client.get("/api/medicine-search?q=unavailable").get_json()["catalogue_empty"])
            self.assertIn(b"The medicine catalogue is empty", client.get("/basket").data)
            with patch.dict(os.environ, {"MEDIFIND_ENABLE_LOCALITY_DEMO": "1"}):
                normal_page = client.get("/basket")
                self.assertNotIn(b"DEMO MODE:", normal_page.data)
                self.assertEqual(client.get("/demo").status_code, 302)
        finally:
            medifind.DB_PATH = original_db_path

    def test_authorized_catalog_import_adds_searchable_medicines_without_stock(self):
        catalog_path = Path(self.tempdir.name) / "authorized-catalog.csv"
        catalog_path.write_text(
            "name,brand_name,ingredient,strength,form,category\n"
            "Imported Medicine,Verified Brand,Imported Composition,7 mg,Tablet,Imported\n",
            encoding="utf-8",
        )
        self.assertEqual(medifind.import_medicine_catalog(catalog_path), 1)
        with medifind.get_db() as db:
            medicine = db.execute("SELECT * FROM medicines WHERE name='Imported Medicine'").fetchone()
            self.assertEqual(medicine["brand_name"], "Verified Brand")
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM inventory WHERE medicine_id=?", (medicine["id"],),
            ).fetchone()[0], 0)
        self.assertIn(b"Imported Medicine", medifind.app.test_client().get("/search?q=Verified%20Brand").data)
        catalog_path.write_text(
            "name,brand_name,ingredient,strength,form,category\n"
            "imported medicine,,,7 MG,tablet,\n",
            encoding="utf-8",
        )
        self.assertEqual(medifind.import_medicine_catalog(catalog_path), 1)
        with medifind.get_db() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM medicines WHERE lower(name)='imported medicine'",
            ).fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT brand_name FROM medicines WHERE lower(name)='imported medicine'",
            ).fetchone()[0], "Verified Brand")
        with self.assertRaises(ValueError):
            invalid_catalog = Path(self.tempdir.name) / "invalid-catalog.csv"
            invalid_catalog.write_text("label,description\nMedicine,Not a catalogue\n", encoding="utf-8")
            medifind.import_medicine_catalog(invalid_catalog)

    def test_voice_search_api_reuses_verified_search_and_keeps_catalogue_only_results(self):
        owner_id, _ = self.create_pharmacy("voice-search@example.test", "Voice Search Pharmacy")
        pharmacy_client = self.pharmacy_client(owner_id, "voice-search@example.test")
        pharmacy_client.post("/inventory/save", data=self.csrf_data(
            name="Voice Search Product", brand_name="Voice Brand",
            ingredient="Voice Generic", strength="33 mg", form="Tablet",
            quantity="4", price="81.50",
        ))
        with medifind.get_db() as db:
            db.execute("""
                INSERT INTO medicines(name,brand_name,ingredient,strength,form,category)
                VALUES(?,?,?,?,?,?)""",
                ("Catalogue Only Product", "No Stock Brand", "Catalogue Generic",
                 "9 mg", "Capsule", "Test"))
        client = self.customer_client(self.create_customer("voice-customer@example.test"))
        voice_page = client.get("/voice-assistant")
        self.assertEqual(voice_page.status_code, 200)
        self.assertIn(b"Start voice input", voice_page.data)
        self.assertIn(b"kn-IN", voice_page.data)
        self.assertEqual(medifind.app.test_client().get("/voice-assistant").status_code, 302)

        by_brand = client.get("/api/medicine-search?q=voice%20br")
        self.assertEqual(by_brand.status_code, 200)
        result = by_brand.get_json()["results"][0]
        self.assertEqual(result["name"], "Voice Search Product")
        self.assertEqual(result["available_pharmacy_count"], 1)
        self.assertEqual(result["lowest_verified_price"], 81.5)
        by_composition = client.get("/api/medicine-search?q=voice%20generic")
        self.assertEqual(by_composition.get_json()["results"][0]["id"], result["id"])
        catalogue_only = client.get("/api/medicine-search?q=no%20stock%20brand").get_json()["results"][0]
        self.assertEqual(catalogue_only["available_pharmacy_count"], 0)
        self.assertIsNone(catalogue_only["lowest_verified_price"])
        self.assertEqual(catalogue_only["offers"], [])
        self.assertEqual(client.get("/api/medicine-search").status_code, 400)

    def test_search_reports_database_unavailability_in_html_and_api(self):
        client = medifind.app.test_client()
        with patch.object(medifind, "get_db", side_effect=medifind.sqlite3.OperationalError("database is locked")):
            html = client.get("/search?q=medicine")
        self.assertEqual(html.status_code, 503)
        self.assertIn(b"database is temporarily unavailable", html.data)
        with patch.object(medifind, "get_db", side_effect=medifind.sqlite3.OperationalError("database is locked")):
            api = client.get("/api/medicine-search?q=medicine")
        self.assertEqual(api.status_code, 503)
        self.assertIn("database is temporarily unavailable", api.get_json()["error"])

    def test_ajax_prescription_upload_supports_camera_and_shows_ocr_configuration(self):
        customer_id = self.create_customer("camera-upload@example.test")
        client = self.customer_client(customer_id, "camera-upload@example.test")
        image_buffer = io.BytesIO()
        Image.new("RGB", (100, 100), "white").save(image_buffer, format="PNG")
        image_buffer.seek(0)
        with patch.object(medifind, "extract_prescription_text", return_value=(
            "", "needs_configuration", "tesseract_binary_missing",
        )):
            response = client.post(
                "/basket/prescription/upload",
                data=self.csrf_data(prescription_camera=FileStorage(
                    stream=image_buffer, filename="camera-prescription.png",
                )),
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["redirect"], "/basket")
        basket_page = client.get(response.get_json()["redirect"])
        self.assertIn(b"Server-side Tesseract is not installed", basket_page.data)
        self.assertIn(b"prescription-upload-progress", basket_page.data)
        self.assertIn(b"prescription-remove", basket_page.data)
        with medifind.get_db() as db:
            prescription = db.execute(
                "SELECT id FROM prescriptions WHERE customer_id=?", (customer_id,),
            ).fetchone()
        self.assertEqual(client.post(
            f"/basket/prescription/{prescription['id']}/delete", data=self.csrf_data(),
        ).status_code, 302)

        invalid = client.post(
            "/basket/prescription/upload",
            data=self.csrf_data(prescription=FileStorage(
                stream=io.BytesIO(b"invalid"), filename="invalid.png",
            )),
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("file contents do not match", invalid.get_json()["error"])

    def test_prescription_confirmation_requires_exact_strength_form_quantity_and_is_idempotent(self):
        customer_id = self.create_customer("prescription-confirm@example.test")
        client = self.customer_client(customer_id, "prescription-confirm@example.test")
        with medifind.get_db() as db:
            prescription_id = db.execute("""
                INSERT INTO prescriptions
                (customer_id,original_filename,storage_name,mime_type,size_bytes,ocr_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (customer_id, "review.png", "review-test.png", "image/png", 1, "extracted",
                 medifind.now(), medifind.now())).lastrowid
            wrong_strength_id = db.execute("""
                INSERT INTO prescription_medicines
                (prescription_id,raw_name,strength,dosage_form,quantity,review_status,created_at)
                VALUES(?,?,?,?,?,?,?)""",
                (prescription_id, "Paracetamol", "250 mg", "Tablet", 10,
                 "needs_confirmation", medifind.now())).lastrowid
            missing_quantity_id = db.execute("""
                INSERT INTO prescription_medicines
                (prescription_id,raw_name,strength,dosage_form,quantity,review_status,created_at)
                VALUES(?,?,?,?,?,?,?)""",
                (prescription_id, "Paracetamol", "500 mg", "Tablet", None,
                 "needs_confirmation", medifind.now())).lastrowid

        review = client.get("/basket")
        self.assertIn(b'placeholder="Enter confirmed quantity"', review.data)
        client.post("/basket/prescription/confirm", data=self.csrf_data(medicine_ids=wrong_strength_id))
        client.post("/basket/prescription/confirm", data=self.csrf_data(medicine_ids=missing_quantity_id))
        with medifind.get_db() as db:
            basket = medifind.get_or_create_basket(db, customer_id)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM medicine_basket_items WHERE basket_id=?", (basket["id"],),
            ).fetchone()[0], 0)

        client.post(
            f"/basket/prescription-medicine/{wrong_strength_id}/update",
            data=self.csrf_data(
                raw_name="Paracetamol", brand_name="", strength="500 mg",
                dosage_form="Tablet", dosage_instructions="", frequency="",
                duration="", quantity="10",
            ),
        )
        confirm = self.csrf_data(medicine_ids=wrong_strength_id)
        self.assertEqual(client.post("/basket/prescription/confirm", data=confirm).status_code, 302)
        self.assertEqual(client.post("/basket/prescription/confirm", data=confirm).status_code, 302)
        with medifind.get_db() as db:
            basket = medifind.get_or_create_basket(db, customer_id)
            item = db.execute(
                "SELECT * FROM medicine_basket_items WHERE basket_id=?", (basket["id"],),
            ).fetchone()
            medicine = db.execute("SELECT id FROM medicines WHERE name='Paracetamol' AND strength='500 mg'").fetchone()
        self.assertEqual(item["medicine_id"], medicine["id"])
        self.assertEqual(item["quantity"], 10)

    def test_inventory_rejects_non_finite_price_without_creating_catalogue_or_stock(self):
        owner_id, pharmacy_id = self.create_pharmacy("finite-price@example.test")
        client = self.pharmacy_client(owner_id, "finite-price@example.test")
        response = client.post("/inventory/save", data=self.csrf_data(
            name="Invalid Numeric Product", strength="1 mg", form="Tablet",
            quantity="1", price="nan",
        ))
        self.assertEqual(response.status_code, 302)
        with medifind.get_db() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM medicines WHERE name='Invalid Numeric Product'",
            ).fetchone()[0], 0)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM inventory WHERE pharmacy_id=?", (pharmacy_id,),
            ).fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
