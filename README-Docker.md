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
- The supplied app currently contains all UI markup and CSS inline in `app.py`; no separate frontend build is needed.
