# MediFind — Updated Project

## What's included
- Global Back button on every page, with browser-history navigation and a safe fallback.
- MediFind Plus demo membership: 30-day activation, a displayed 5% sample offer, and priority labels on customer enquiries.
- Health information assistant prototype. It gives general safety guidance and emergency signposting; it does **not** diagnose or recommend medicines/doses.
- Catalogue-first medicine search, private prescription upload/review, verified inventory comparison and responsive pharmacy map/list views.
- English/Kannada browser voice assistant with text fallback. Speech recognition and Kannada speech output depend on browser and device support.
- Optional illustrative sample medicines and pharmacies for local development; demo data is disabled by default.

## Important demo-data and medical-safety notes

The new Bengaluru locality finder is a separate, disabled-by-default DEMO experience. Enable it with `MEDIFIND_ENABLE_LOCALITY_DEMO=1`; it loads `demo_pharmacies.json` or the file specified by `MEDIFIND_DEMO_DATA_FILE`. Its supported localities are Jayanagar, JP Nagar, BTM Layout, Koramangala, HSR Layout, Electronic City, Bannerghatta Road, Begur, Silk Board, Indiranagar, Whitefield and Rajajinagar. The dataset contains clearly labelled illustrative pharmacies, coordinates, sample quantities and prices. It uses exact existing catalogue matches and does not create pharmacy or inventory rows in SQL. If those catalogue matches are absent, it reports a configuration error rather than inventing medicines. The reserved DEMO customer uses the existing basket tables; DEMO basket requests, prescriptions, real-pharmacy enquiries, price alerts and SMS are blocked. Its coordinates/distances are approximate locality examples, not verified business premises or your device location. Never enable the locality demo or legacy SQL seed as live inventory in production.
Any existing demo pharmacies, prices, quantities and availability are fictional sample data for demonstration. They are not real pharmacy listings and are excluded from verified results. New demo records are opt-in only (`MEDFIND_ENABLE_DEMO_DATA=1`). Do not use demo data to make a real purchase or healthcare decision. Confirm real stock and price directly with a pharmacy.

The assistant is a local rule-based prototype, not a connected generative-AI medical service. It must not be used for diagnosis, prescribing, dosage selection or emergency triage. Consult a registered doctor or pharmacist for medicine decisions. For emergencies in India, call 112.

Premium activation and the ₹99/30-day label are simulated; no payment is processed. Delivery prioritisation is a flag for participating pharmacies, not a guaranteed delivery service.

## Run in VS Code (Windows)
Open this folder in VS Code. In the integrated terminal run:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py --create-admin
python app.py
```

Open http://127.0.0.1:5000 in your browser. Create a customer account to test search, voice input, Premium and the health assistant. Create an admin account using the CLI prompt to verify pharmacy registrations.

The app creates `medifind.db` automatically and applies additive migrations without deleting existing records. If `MEDIFIND_DATA_DIR` points to a new directory and the original app directory still has `medifind.db`, startup makes a one-time SQLite snapshot into the new location without changing the source or overwriting an existing target database. An already-existing target, even an empty one, is never replaced; restore or merge it from a backup explicitly. New installations do not seed catalogue, pharmacies, stock or prices. Import an authorized medicine catalogue for real search; for isolated local testing only, set `$env:MEDIFIND_ENABLE_DEMO_DATA='1'` before running the app. Demo mode is visibly labelled in the UI, and simulated stock/prices are excluded from verified offers.

### Run the Bengaluru locality DEMO

The demo requires exact catalogue rows for the four sample items in `demo_pharmacies.json` (Paracetamol 500 mg Tablet, Cetirizine 10 mg Tablet, ORS Standard Powder and Omeprazole 20 mg Capsule). It never inserts these medicines or simulated pharmacy stock into SQL. If your existing catalogue lacks one, import a properly authorized catalogue containing exact name/strength/form matches, or use an isolated test database; do not enable the legacy SQL seed against a production database.

In PowerShell, enable only the locality experience and start the existing app:

```powershell
$env:MEDIFIND_ENABLE_LOCALITY_DEMO = "1"
python app.py
```

Open the DEMO locality finder from the home page and search a locality. To use a custom dataset, set `$env:MEDIFIND_DEMO_DATA_FILE` to its path. No geocoder or location permission is used for the demo. Leaflet is loaded from unpkg and map tiles use OpenStreetMap with attribution; both require network access and remain subject to provider terms and availability. Keep `MEDIFIND_ENABLE_LOCALITY_DEMO=0` in production.

Run regression tests with:

```powershell
.venv\Scripts\python.exe -m unittest -v
```

For production deployment, disable debug mode, use a persistent strong `MEDIFIND_SECRET`, HTTPS, rate limiting, a production WSGI server and real verified pharmacy integrations. Never publish demo inventory as real availability.

## Added feature setup

The application includes protected prescription upload/OCR, verified price history, basket savings, customer price alerts and an MSG91 SMS outbox. Database tables are created safely by `init_db()` on startup; it uses `CREATE TABLE IF NOT EXISTS` and additive migrations only, and does not delete existing records.

### OCR

Customers do not install OCR software. The server processes JPG/JPEG/PNG files and PDFs (up to 10 pages). Upload from a gallery or take a photo on mobile; the basket provides preview, upload progress, retry/remove controls and a review step. Configure server-side OCR using one of these options:

```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
winget install --id UB-Mannheim.TesseractOCR
```

After installing Tesseract, open a new PowerShell terminal and set the executable path for the app process:

```powershell
$env:TESSERACT_CMD = (Get-Command tesseract.exe).Source
$env:TESSERACT_LANG = "eng"
python app.py
```

Docker builds install Tesseract automatically. Alternatively configure the explicitly consented Google Vision provider below. `Pillow` validates image content and `PyMuPDF` validates PDF content. Prescriptions are stored privately and served only to the owning customer or an assigned pharmacy.

### MSG91 SMS

Configure the following environment variables only after registering the required TRAI DLT entity, sender ID and approved MSG91 flow template:

- `MSG91_AUTHKEY`
- `MSG91_FLOW_TEMPLATE_ID`
- `MSG91_VAR_MEDICINE` (default `VAR1`)
- `MSG91_VAR_PRICE` (default `VAR2`)
- `MSG91_VAR_PHARMACY` (default `VAR3`)
- `MSG91_VAR_LOCALITY` (default `VAR4`)

SMS is sent only for verified phones with explicit consent. Demo and unverified pharmacies never trigger alerts. Start the worker locally or as a separate deployed process:

```powershell
.venv\Scripts\python.exe app.py --sms-worker
```

Docker Compose starts a dedicated `medifind-sms-worker` service. Process a one-time outbox batch with:

```powershell
.venv\Scripts\python.exe app.py --process-sms
```

Do not send live SMS during tests. Use test prices and SMS-provider test credentials where available.

### Docker data and uploads

Set `MEDIFIND_DATA_DIR` to a persistent directory. Docker Compose uses `/data`, with SQLite and private prescriptions stored on the `medifind_data` volume.

## OCR, medicine search and nearby pharmacy map

### OCR troubleshooting and configuration

The previous OCR code depended on `pytesseract`, which is only a Python wrapper and does not install the Tesseract executable. It also swallowed engine errors and reported blank OCR output as successful. The current implementation returns an explicit configuration/error status, logs only sanitized error types, and handles scanned multi-page PDFs (up to 10 pages).

- Docker installs the Tesseract executable as part of the image.
- For a Windows local install, install Tesseract OCR and set `TESSERACT_CMD` to the installed `tesseract.exe` path if it is not on `PATH`.
- Set `TESSERACT_LANG` (default `eng`) to installed language packs.
- Optional cloud alternative: Google Cloud Vision. Enable the Vision API and billing for a Google Cloud project, create a restricted API key, then set `GOOGLE_VISION_API_KEY` on the server. Image and scanned PDF pages are transmitted to Google only when the customer explicitly selects Google Vision and checks the consent box. Google Cloud Vision is usage-billed; rates depend on region and request volume. Do not select cloud OCR without appropriate privacy review and customer consent.

If neither local Tesseract nor a configured and consented Google Vision provider is available, extraction does not claim success. Customers can still correct fields or add medicines manually.

### Voice assistant

The customer-only voice assistant uses browser speech recognition when available and speech synthesis for spoken responses. It supports `en-IN` and `kn-IN` language selection, text search fallback, nearby pharmacy lookup, basket and prescription navigation, and explicit confirmation before adding a medicine. Search and stock data reuse the same database-backed API as the main search. Microphone and geolocation permissions are requested by the browser; use HTTPS in production. Kannada recognition/voice availability depends on the device's browser and installed speech voices.

### Search and pharmacy inventory

Search now reads the medicine catalogue independently from inventory, and matches name, brand, composition, strength and dosage form. A medicine match does not imply local stock. A price/availability offer requires an admin-verified pharmacy, recent inventory (72 hours or newer), a verified inventory update and a matching non-simulated price-history record.

Pharmacy coordinates are optional and can be saved from the pharmacy dashboard after login. Pharmacies can use browser location or enter coordinates. Existing coordinates are not inferred or fabricated. Legacy inventory is migrated as `unverified`; a pharmacy should confirm it in its dashboard before it appears as a verified live offer.

The application no longer seeds fictional medicine and pharmacy records by default. Existing demo records are retained, but demo `.invalid` pharmacies and simulated prices are excluded from verified search, basket comparisons, and nearby inventory claims. To opt in to illustrative local demo data only, set `MEDIFIND_ENABLE_DEMO_DATA=1`; never use this for production.

For an authorized catalogue, prepare a UTF-8 CSV with `name,strength,form` headers and optional `brand_name,ingredient,category` columns, then run:

```powershell
.venv\Scripts\python.exe app.py --import-medicine-catalog C:\path\to\authorized-medicines.csv
```

The import is idempotent and adds catalogue entries only; it never creates availability, stock or prices. Confirm the source license and data accuracy before importing.

### Nearby map and geocoding providers

- The interactive map uses Leaflet and OpenStreetMap tiles; attribution is shown on the page.
- Leaflet initializes only after the map view is opened, resizes on layout changes, reports tile failures and retains a list fallback.
- Nearby independent pharmacy place listings come from the OpenStreetMap Overpass API and are explicitly marked as non-participating/unverified. Overpass is free but community-operated and rate-limited; set `OSM_OVERPASS_URL` to an appropriate hosted or self-hosted instance for production workloads.
- Manual locality/PIN lookup uses the public Nominatim geocoder. Set `MEDIFIND_CONTACT_EMAIL` to identify the application. The implementation rate-limits uncached lookups and caches results in process memory; do not bulk geocode. For higher traffic, use a hosted geocoding service or self-hosted OSM data and comply with its terms.
- Browser geolocation requires HTTPS in production (localhost is allowed by browsers). If permission is denied, use the manual locality/PIN field.

### Deploy updated version

Back up the persistent database volume and prescription storage before updating. Then deploy only to the intended environment; no automatic deployment is performed:

```powershell
docker compose build
docker compose up -d
docker compose logs --tail=100 medifind
docker compose logs --tail=100 medifind-sms-worker
```

Set `MEDIFIND_SECRET`, `MEDIFIND_CONTACT_EMAIL`, and optionally `GOOGLE_VISION_API_KEY` in the deployment environment. Do not publish API keys in browser code or commit them to source control. The schema migration is additive and keeps existing records.
