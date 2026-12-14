# MediFind — Updated Project

## What's included
- Global Back button on every page, with browser-history navigation and a safe fallback.
- MediFind Plus demo membership: 30-day activation, a displayed 5% sample offer, and priority labels on customer enquiries.
- Health information assistant prototype. It gives general safety guidance and emergency signposting; it does **not** diagnose or recommend medicines/doses.
- 15 sample medicines and 6 sample Bengaluru pharmacies with illustrative prices and stock quantities. Search results are sorted by listed price to make comparisons easier.

## Important demo-data and medical-safety notes
The six preloaded pharmacies, their prices, quantities and availability are fictional sample data for demonstration. They are not real pharmacy listings. Do not use them to make a real purchase or healthcare decision. Confirm real stock and price directly with a pharmacy.

The assistant is a local rule-based prototype, not a connected generative-AI medical service. It must not be used for diagnosis, prescribing, dosage selection or emergency triage. Consult a registered doctor or pharmacist for medicine decisions. For emergencies in India, call 112.

Premium activation and the ₹99/30-day label are simulated; no payment is processed. Delivery prioritisation is a flag for participating pharmacies, not a guaranteed delivery service.

## Run in VS Code (Windows)
Open this folder in VS Code. In the integrated terminal run:

```powershell
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python app.py --create-admin
python app.py
```

Open http://127.0.0.1:5000 in your browser. Create a customer account to test search, Premium and the assistant. Create an admin account using the CLI prompt to verify real pharmacy registrations.

The app creates `medifind.db` automatically. If you already have a previous MediFind database, keep it in the same folder; the app adds the Premium column automatically and seeds missing demo catalogue/pharmacy data without deleting existing records.

For production deployment, disable debug mode, use a persistent strong `MEDIFIND_SECRET`, HTTPS, rate limiting, a production WSGI server and real verified pharmacy integrations. Never publish demo inventory as real availability.
