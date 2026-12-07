import os
import sys
from pathlib import Path


APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
SETTINGS_FILE = APP_DIR / ".env"


def load_settings(path=SETTINGS_FILE):
    """Read literal key=value lines. Explicit environment values take precedence."""
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, sep, value = line.partition("=")
            key = key.strip()
            if sep and value and (key.startswith("AQIS_") or key in {
                "VISION_API_URL", "VISION_INGEST_KEY", "REQUESTS_CA_BUNDLE"
            }):
                os.environ.setdefault(key, value)


def require_setting(key):
    value = os.getenv(key)
    if not value:
        raise SystemExit(f"{SETTINGS_FILE} 파일의 {key}= 항목을 채워주세요.")
    return value
