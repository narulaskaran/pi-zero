"""Shared test helpers and fixtures for subway_train_times."""
import io
import os
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import subway_server as server

WEATHER = {
    'current': {'temperature_2m': 53, 'apparent_temperature': 47, 'weather_code': 0},
    'daily': {
        'time': ['2026-11-08', '2026-11-09', '2026-11-10'],
        'temperature_2m_max': [61, 56, 57],
        'temperature_2m_min': [46, 43, 42],
        'precipitation_probability_max': [17, 4, 8],
        'sunrise': ['2026-11-08T06:34', '2026-11-09T06:35', '2026-11-10T06:36'],
        'sunset': ['2026-11-08T16:44', '2026-11-09T16:43', '2026-11-10T16:42'],
    },
}
NOW = datetime(2026, 11, 9, 18, 0)


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def artifact_dir(name):
    """Return a writable directory for test render artifacts.

    Honors EINK_ARTIFACT_DIR when set (e.g. /opt/data/artifacts/eink), and
    falls back to a writable temp directory so tests run out of the box on any
    machine.
    """
    base = Path(os.environ.get("EINK_ARTIFACT_DIR") or (Path(tempfile.gettempdir()) / "eink-test-artifacts"))
    path = base / name
    path.mkdir(parents=True, exist_ok=True)
    return path


class FieldNotesTestMixin:
    """Shared isolated Flask test client and overlay fixtures (not a TestCase)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.patches = [
            patch.object(server, 'load_config', return_value={}),
            patch.object(server.overlay_store, 'OVERLAY_FILE', self.state / 'overlays.json'),
            patch.object(server.overlay_store, 'IMAGE_DIR', self.state / 'images'),
            patch.object(server, 'get_air_quality', return_value=37),
            patch.object(server, 'get_weather', return_value=WEATHER),
            patch.object(server, 'datetime', FixedDateTime),
            patch.object(server.overlay_store, '_now', return_value=NOW),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = server.app.test_client()

    def post(self, id, slot='banner', title=None, text=None, priority=0, **kwargs):
        body = {
            'id': id,
            'slot': slot,
            'title': title or id,
            'text': text or 'Shared reminder text',
            'priority': priority,
            'ttl_seconds': 3600,
        }
        body.update(kwargs)
        r = self.client.post('/overlay', json=body)
        self.assertEqual(r.status_code, 201, r.data)
        return r.json

    def bitmap(self):
        response = self.client.get('/display.bmp')
        self.assertEqual(response.status_code, 200)
        image = Image.open(io.BytesIO(response.data))
        self.assertEqual((image.size, image.mode), ((800, 480), '1'))
        return image
