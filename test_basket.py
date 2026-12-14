import tempfile
import unittest
from pathlib import Path

import app as medifind
from werkzeug.security import generate_password_hash


class BasketFeatureTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        medifind.DB_PATH = Path(self.tempdir.name) / "test-medifind.db"
        medifind.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        medifind.init_db()

    def tearDown(self):
        self.tempdir.cleanup()

    def create_customer(self, email):
        with medifind.get_db() as db:
            cur = db.execute(
                "INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                ("Test Customer", email, generate_password_hash("password123"), "customer", medifind.now()),
            )
            return cur.lastrowid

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
        self.assertEqual(client.post(f"/basket/items/{paracetamol['id']}", data=self.csrf_data(quantity=3)).status_code, 302)
        self.assertEqual(client.post(f"/basket/items/{paracetamol['id']}/remove", data=self.csrf_data()).status_code, 302)
        page = client.get("/basket")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Cetirizine", page.data)

    def test_multi_pharmacy_and_unavailable_comparisons(self):
        customer_id = self.create_customer("two@example.test")
        client = self.customer_client(customer_id, "two@example.test")
        medicines = self.medicine_ids()
        with medifind.get_db() as db:
            pharmacy_ids = [row["id"] for row in db.execute("SELECT id FROM pharmacies ORDER BY id LIMIT 2").fetchall()]
            db.execute("UPDATE inventory SET quantity=0")
            db.execute("UPDATE inventory SET quantity=5 WHERE pharmacy_id=? AND medicine_id=?", (pharmacy_ids[0], medicines["Paracetamol"]))
            db.execute("UPDATE inventory SET quantity=5 WHERE pharmacy_id=? AND medicine_id=?", (pharmacy_ids[1], medicines["Cetirizine"]))
        self.add(client, medicines["Paracetamol"])
        self.add(client, medicines["Cetirizine"])
        with medifind.get_db() as db:
            basket = medifind.get_or_create_basket(db, customer_id)
            items = medifind.basket_items(db, basket["id"])
            comparison = medifind.build_basket_comparison(db, items, "pickup")
            self.assertEqual(len(comparison["lowest"]["pharmacy_ids"]), 2)
            db.execute("UPDATE inventory SET quantity=0 WHERE medicine_id=?", (medicines["Cetirizine"],))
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
