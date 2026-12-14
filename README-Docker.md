# Run MediFind with Docker

This package runs the supplied single-file Flask application with Gunicorn. SQLite data is stored in a named Docker volume, so it remains available when the container is rebuilt or restarted.

## Requirements

- Docker Engine
- Docker Compose v2 (`docker compose`)

## Start the application

1. Copy `.env.example` to `.env`.
2. Replace the sample `MEDIFIND_SECRET` in `.env` with a strong random value. Generate one with:

   ```bash
   python -c "import secrets; print(secrets.token_hex(32))"
   ```

3. From this directory, build and start MediFind:

   ```bash
   docker compose up --build -d
   ```

4. Open <http://localhost:5000>.

## Useful commands

View logs:

```bash
docker compose logs -f
```

Stop the application (the SQLite data volume is retained):

```bash
docker compose down
```

Create an administrator account interactively:

```bash
docker compose exec medifind python app.py --create-admin
```

Remove the application and its persistent database volume (this permanently deletes the stored database data):

```bash
docker compose down -v
```

## Notes

- The app listens on port `5000` inside the container; Compose publishes it as `http://localhost:5000` on the host.
- SQLite and the uploads directory are stored under `/data` in the container and persisted in the `medifind_data` volume.
- If `/data/medifind.db` does not yet exist and `/app/medifind.db` is present, startup snapshots the legacy database into `/data`; it leaves the source untouched and never overwrites an existing target database. Back up the old database and prescription files before replacing a legacy container: files held only in its writable layer are not carried into a newly created container.
- Demo catalogue data is disabled by default. To load clearly fictional local demo records, explicitly set `MEDIFIND_ENABLE_DEMO_DATA=1`; never enable this for production.
- The image installs server-side Tesseract. `GOOGLE_VISION_API_KEY` is optional and is only used when a customer selects cloud OCR and consents to external processing.
- The browser map uses Leaflet/OpenStreetMap; independent place listings use the rate-limited Overpass API. Set `MEDIFIND_CONTACT_EMAIL` for Nominatim locality lookups.
- Browser geolocation and voice features require HTTPS outside localhost. Speech recognition and Kannada speech output vary by browser/device; text search remains available.
- Back up the `medifind_data` volume and prescription files before updates. Startup migrations are additive and do not reset existing records.
- Do not use the sample secret from the Compose fallback in a public deployment.
- The supplied app contains its UI markup and CSS inline in `app.py`; `demo_pharmacies.json` is copied into the image for the optional locality demo. No separate frontend build is needed.

## Deploy on Render with Docker

Create one **Web Service** from the repository using the **Docker** runtime. Use the repository root as the Docker context and `./Dockerfile` as the Dockerfile path. Do not set a separate build command or Docker start command: Render builds the Dockerfile, and its `CMD` starts `gunicorn wsgi:app`. The command binds to `0.0.0.0:$PORT` (Render supplies `PORT`; its default is `10000`). Configure the Render HTTP health-check path as `/healthz`; it returns success only after a SQLite query succeeds.

Attach a Render **persistent disk** at exactly `/data` (persistent disks require a paid service). Set these service environment variables:

- `MEDIFIND_DATA_DIR=/data`
- `MEDIFIND_SECRET` to a long, stable random secret; do not use the example Compose fallback.
- `MEDIFIND_ENABLE_DEMO_DATA=0`
- `MEDIFIND_ENABLE_LOCALITY_DEMO=0`
- `TESSERACT_LANG=eng` (the image installs the `tesseract-ocr` executable)

`PORT` is supplied by Render; do not hard-code it. `MEDIFIND_DEMO_DATA_FILE` is optional and defaults to the included `demo_pharmacies.json`. Optional integrations: set `MEDIFIND_CONTACT_EMAIL` for Nominatim locality lookups; set `GOOGLE_VISION_API_KEY` only if you intend to offer consent-based cloud OCR; set the `MSG91_*` values only after configuring an approved SMS flow and phone verification. Without MSG91 configuration, queued notifications remain pending configuration and are not sent.

The app uses **SQLite via Python's built-in `sqlite3` module**, not Flask-SQLAlchemy. The database path is `/data/medifind.db`; prescription files are stored under `/data/uploads/prescriptions`. Both survive restarts only when written to the mounted disk. The image intentionally excludes the repository's `medifind.db` and `uploads` directory: they can contain customer and prescription data. A new Render disk starts empty and `wsgi.py` creates the schema automatically. To preserve existing records, securely back up and restore the existing database **and its uploads directory** to those mounted paths before directing customer traffic to the new service. The application's legacy-copy helper cannot find the repository database in the image. Never put customer databases, prescriptions, or `.env` secrets in the image or Git.

`MEDIFIND_ENABLE_DEMO_DATA=1` is supported and idempotent (`INSERT OR IGNORE` plus unique constraints), but it inserts illustrative catalogue rows and simulated pharmacy/inventory records into the SQL database. Leave it disabled for production; it does not refresh existing sample prices or quantities on subsequent starts. The separate JSON locality demo also defaults off.

**Do not create a Render Background Worker for `python app.py --sms-worker` with this SQLite deployment.** Render persistent disks are accessible to only one service instance and cannot be shared between the web service and a worker service. Giving the worker its own `/data` disk creates a different database, so it will not see the web service's SMS outbox. The current Compose setup works differently because both containers share a local named volume. Keep the Render worker disabled until the application is deliberately migrated to a shared database/queue design; do not point two services at independent SQLite files. A Render disk also limits the web service to one instance and disables zero-downtime deploys.

The project has no `render.yaml`; create the service and disk in the Render Dashboard using the settings above. The Docker build could not be run in this workspace because the Docker CLI/engine is unavailable. Validate the first image build, disk write permissions, `/healthz`, OCR executable, and secure database/uploads restore in Render before treating deployment as ready.
