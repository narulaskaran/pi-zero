"""Last-rendered timestamp regression checks through the real BMP compositor."""
import io
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from PIL import Image, ImageChops
import home_edit
import subway_server as server
from test_support import FieldNotesTestMixin, WEATHER, artifact_dir

class UpdatedTimeTests(FieldNotesTestMixin, unittest.TestCase):
    def test_updated_all_states_preserves_every_other_pixel(self):
        orig_text = home_edit._text

        def without_updated(d, x, y, value, *args, **kwargs):
            if str(value).startswith('UPDATED '):
                return
            return orig_text(d, x, y, value, *args, **kwargs)

        out = artifact_dir('last-updated')
        for count in (0, 1, 2, 3, 4, 7):
            server.overlay_store.clear()
            for i in range(count):
                self.post(f'item{i}', title=f'Reminder {i}', text=f'Useful detail {i}')
            for battery in ('', '?battery=73'):
                with patch.object(home_edit, '_text', side_effect=without_updated):
                    before = Image.open(io.BytesIO(self.client.get('/display.bmp' + battery).data)).convert('L')
                response = self.client.get('/display.bmp' + battery)
                raw = Image.open(io.BytesIO(response.data))
                self.assertEqual((raw.size, raw.mode), ((800, 480), '1'))
                delta = ImageChops.difference(before, raw.convert('L'))
                bounds = delta.getbbox()
                self.assertIsNotNone(bounds)
                assert bounds is not None
                self.assertTrue(280 <= bounds[0] < bounds[2] <= 520, bounds)
                self.assertTrue(36 <= bounds[1] < bounds[3] < 54, bounds)
                raw.save(out / f'state-{count}{"-battery" if battery else ""}.png')
        self.post('full', slot='fullscreen', title='Special occasion', text='A fullscreen message')
        with patch.object(home_edit, '_text', wraps=home_edit._text) as text:
            self.bitmap()
        self.assertIn('UPDATED 6:00 PM ET', [c.args[3] for c in text.call_args_list])

    def test_updated_timezone_and_minutes(self):
        for moment, expected in ((datetime(2026, 11, 10, 0, 4, tzinfo=timezone.utc), 'UPDATED 7:04 PM ET'),
                                 (datetime(2026, 7, 10, 0, 4, tzinfo=timezone.utc), 'UPDATED 8:04 PM ET')):
            with patch.object(home_edit, '_text', wraps=home_edit._text) as text:
                home_edit.render(moment, WEATHER)
            self.assertIn(expected, [c.args[3] for c in text.call_args_list])
