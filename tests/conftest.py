import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in ("services/common", "services/route_exporter", "services/enricher_worker",
          "services/ingest_consumer", "services/geoip_updater", "services/web_ui", "collectors"):
    sys.path.insert(0, str(ROOT / p))
