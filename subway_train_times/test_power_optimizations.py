"""Isolated tests for Pi Zero server power/latency optimizations."""
import base64
import copy
import io
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image
import home_edit
import subway_server as server
from test_support import FixedDateTime, NOW, WEATHER


class PowerOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        server._weather_cache.clear()
        server._air_cache.clear()
        self.patches = [
            patch.object(server, 'load_config', return_value={}),
            patch.object(server.overlay_store, 'OVERLAY_FILE', self.state / 'overlays.json'),
            patch.object(server.overlay_store, 'IMAGE_DIR', self.state / 'images'),
            patch.object(server, 'get_air_quality', return_value=37),
            patch.object(server, 'get_weather', return_value=copy.deepcopy(WEATHER)),
            patch.object(server, 'datetime', FixedDateTime),
            patch.object(server.overlay_store, '_now', return_value=NOW),
            patch.object(server.SharedPresenceState, 'read_state', return_value=(True, None, False)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = server.app.test_client()

    def test_weather_cache_hits_for_15_minutes_and_short_caches_errors(self):
        server._weather_cache.clear()
        mock_resp = MagicMock()
        mock_resp.json.return_value = WEATHER
        mock_resp.raise_for_status.return_value = None

        clock = [1000.0]
        with patch.object(server.requests, 'get', return_value=mock_resp) as req_get, \
             patch.object(server.time, 'monotonic', side_effect=lambda: clock[0]):
            first = server.get_weather.__wrapped__(40.78, -73.97) if hasattr(server.get_weather, '__wrapped__') else None
            self.assertIsNone(first)  # sanity: real function is unpatched outside self.patches

        # Call the real get_weather directly by stopping the get_weather patch
        self.patches[4].stop()
        with patch.object(server.requests, 'get', return_value=mock_resp) as req_get, \
             patch.object(server.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(server.get_weather(40.78, -73.97), WEATHER)
            clock[0] += 899.0
            self.assertEqual(server.get_weather(40.78, -73.97), WEATHER)
            self.assertEqual(req_get.call_count, 1)

            # After 900s (15 min), cache expires and refetches
            clock[0] += 2.0
            self.assertEqual(server.get_weather(40.78, -73.97), WEATHER)
            self.assertEqual(req_get.call_count, 2)

        # Error short-caching (60s)
        server._weather_cache.clear()
        with patch.object(server.requests, 'get', side_effect=OSError('offline')) as req_get, \
             patch.object(server.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertIsNone(server.get_weather(40.78, -73.97))
            clock[0] += 30.0
            self.assertIsNone(server.get_weather(40.78, -73.97))
            self.assertEqual(req_get.call_count, 1)
            clock[0] += 35.0
            self.assertIsNone(server.get_weather(40.78, -73.97))
            self.assertEqual(req_get.call_count, 2)
        self.patches[4].start()

    def test_load_config_caches_by_mtime_and_reloads_on_change(self):
        import config_loader
        self.patches[0].stop()
        cfg_file = self.state / 'config.yaml'
        cfg_file.write_text('server:\n  port: 5000\n')
        config_loader.clear_config_cache()

        with patch.object(server, 'SCRIPT_DIR', self.state), \
             patch.object(config_loader.yaml, 'safe_load', wraps=config_loader.yaml.safe_load) as safe_load:
            self.assertEqual(server.load_config()['server']['port'], 5000)
            self.assertEqual(server.load_config()['server']['port'], 5000)
            self.assertEqual(safe_load.call_count, 1)

            # Change file contents (size changes) -> reloads
            cfg_file.write_text('server:\n  port: 5050\n  host: "0.0.0.0"\n')
            self.assertEqual(server.load_config()['server']['port'], 5050)
            self.assertEqual(safe_load.call_count, 2)

            # Missing config file -> returns {}
            cfg_file.unlink()
            self.assertEqual(server.load_config(), {})

            # Fallback candidate resolution
            fallback = self.state / 'fallback.yaml'
            fallback.write_text('display:\n  version: V3\n')
            self.assertEqual(
                config_loader.load_yaml_config(cfg_file, fallback)['display']['version'],
                'V3',
            )
        self.patches[0].start()

    def test_refresh_rate_error_falls_back_to_30_minutes(self):
        with patch.object(server, 'calculate_refresh_rate', side_effect=RuntimeError('boom')):
            resp = self.client.get('/refresh-rate')
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json['refresh_minutes'], 30)

    def test_display_bmp_returns_etag_refresh_header_and_304_skips_render(self):
        first = self.client.get('/display.bmp?battery=74')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers['X-Refresh-Minutes'], '30')
        etag = first.headers['ETag']
        self.assertTrue(etag.startswith('"') and etag.endswith('"'))

        # Matching If-None-Match skips home_edit.render and returns 304 + refresh header
        with patch.object(home_edit, 'render', side_effect=AssertionError('should not render on 304')):
            cached = self.client.get('/display.bmp?battery=74', headers={'If-None-Match': etag})
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached.data, b'')
        self.assertEqual(cached.headers['ETag'], etag)
        self.assertEqual(cached.headers['X-Refresh-Minutes'], '30')

        # Weak ETag format also matches
        with patch.object(home_edit, 'render', side_effect=AssertionError('should not render on weak match')):
            weak = self.client.get('/display.bmp?battery=74', headers={'If-None-Match': f'W/{etag}'})
        self.assertEqual(weak.status_code, 304)

    def test_etag_ignores_clock_and_small_battery_jitter_but_invalidates_on_content_change(self):
        r1 = self.client.get('/display.bmp?battery=74')
        etag1 = r1.headers['ETag']

        # Advancing clock by 30 minutes (same day) keeps ETag identical -> 304
        later = datetime(2026, 11, 9, 18, 30)
        class LaterClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return later

        with patch.object(server, 'datetime', LaterClock):
            r_later = self.client.get('/display.bmp?battery=71', headers={'If-None-Match': etag1})
        self.assertEqual(r_later.status_code, 304)

        # Crossing 5% battery bucket (74 -> 69) invalidates ETag -> 200
        r_bat = self.client.get('/display.bmp?battery=69', headers={'If-None-Match': etag1})
        self.assertEqual(r_bat.status_code, 200)
        self.assertNotEqual(r_bat.headers['ETag'], etag1)

        # Low battery (<= 10%) tracks 1% steps
        r_low9 = self.client.get('/display.bmp?battery=9')
        r_low8 = self.client.get('/display.bmp?battery=8', headers={'If-None-Match': r_low9.headers['ETag']})
        self.assertEqual(r_low8.status_code, 200)

        # Adding a reminder invalidates ETag -> 200
        self.client.post('/overlay', json={'id': 'rem1', 'slot': 'banner', 'title': 'Buy milk', 'ttl_seconds': 3600})
        r_rem = self.client.get('/display.bmp?battery=74', headers={'If-None-Match': etag1})
        self.assertEqual(r_rem.status_code, 200)
        self.assertNotEqual(r_rem.headers['ETag'], etag1)

        # Weather change invalidates ETag -> 200
        hotter = copy.deepcopy(WEATHER)
        hotter['current']['temperature_2m'] = 65
        with patch.object(server, 'get_weather', return_value=hotter):
            r_wx = self.client.get('/display.bmp?battery=74', headers={'If-None-Match': r_rem.headers['ETag']})
        self.assertEqual(r_wx.status_code, 200)

    def test_canvas_never_dithered_and_overlay_images_dithered_in_isolation(self):
        # Capture all convert('1', dither=...) calls paired with image size.
        seen = []
        orig_convert = Image.Image.convert

        def spy_convert(self_img, mode=None, *args, **kwargs):
            if mode == '1' and 'dither' in kwargs:
                seen.append((self_img.size, kwargs['dither']))
            return orig_convert(self_img, mode, *args, **kwargs)

        with patch.object(Image.Image, 'convert', spy_convert):
            resp = self.client.get('/display.bmp')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(seen, [((800, 480), Image.Dither.NONE)])
        base_bmp = Image.open(io.BytesIO(resp.data))

        # With a mid-gray overlay image, ONLY the small thumbnail is Floyd-Steinberg
        # dithered; the full 800x480 canvas still uses Dither.NONE so text stays crisp.
        seen.clear()
        thumb = Image.new('L', (24, 24), 128)
        buf = io.BytesIO()
        thumb.save(buf, format='PNG')
        self.client.post('/overlay', json={
            'id': 'img-ov',
            'slot': 'banner',
            'title': 'Photo',
            'image_b64': base64.b64encode(buf.getvalue()).decode(),
            'ttl_seconds': 3600,
        })
        with patch.object(Image.Image, 'convert', spy_convert):
            resp2 = self.client.get('/display.bmp')
        self.assertEqual(resp2.status_code, 200)
        self.assertIn(((24, 24), Image.Dither.FLOYDSTEINBERG), seen)
        self.assertIn(((800, 480), Image.Dither.NONE), seen)
        self.assertNotIn(((800, 480), Image.Dither.FLOYDSTEINBERG), seen)

        # Thumbnail region contains dithered mix of black & white pixels, while header
        # text outside the reminder area is completely untouched.
        with_img = Image.open(io.BytesIO(resp2.data))
        thumb_vals = set(with_img.crop((28, 399, 52, 423)).get_flattened_data())
        self.assertEqual(thumb_vals, {0, 255})
        self.assertEqual(
            base_bmp.crop((0, 0, 800, 54)).tobytes(),
            with_img.crop((0, 0, 800, 54)).tobytes(),
        )

    def test_native_mono_text_medium_font_and_png_mono_preview(self):
        # IBMPlexMono-Medium.ttf is selected when weight >= 500
        self.assertEqual(home_edit.font(16, 'mono', weight=400).getname(), ('IBM Plex Mono', 'Regular'))
        self.assertEqual(home_edit.font(16, 'mono', weight=500).getname(), ('IBM Plex Mono', 'Medium'))

        # Rendered canvas has strictly binary pixels (no anti-aliased gray fringes)
        rendered = home_edit.render(NOW, WEATHER, aqi=37, battery_percent=74)
        self.assertEqual(set(rendered.get_flattened_data()), {0, 255})

        # /display.png?mono=1 returns a 1-bit PNG matching /display.bmp pixel-for-pixel
        bmp = Image.open(io.BytesIO(self.client.get('/display.bmp').data))
        png_mono = Image.open(io.BytesIO(self.client.get('/display.png?mono=1').data))
        self.assertEqual((png_mono.size, png_mono.mode), ((800, 480), '1'))
        self.assertEqual(png_mono.tobytes(), bmp.tobytes())

    def test_refresh_upstream_caches_warms_and_preserves_last_good_value_on_error(self):
        weather_resp = MagicMock()
        weather_resp.json.return_value = WEATHER
        weather_resp.raise_for_status.return_value = None

        aqi_resp = MagicMock()
        aqi_resp.json.return_value = {'current': {'us_aqi': 42}}
        aqi_resp.raise_for_status.return_value = None

        self.patches[3].stop()  # real get_air_quality
        self.patches[4].stop()  # real get_weather

        clock = [1000.0]
        with patch.object(server.requests, 'get', side_effect=[weather_resp, aqi_resp]) as req_get, \
             patch.object(server.time, 'monotonic', side_effect=lambda: clock[0]):
            server.refresh_upstream_caches()
            self.assertEqual(req_get.call_count, 2)

            # Subsequent request path hits warm caches without upstream HTTP calls
            self.assertEqual(server.get_weather(40.78, -73.97), WEATHER)
            self.assertEqual(server.get_air_quality(40.78, -73.97), 42)
            self.assertEqual(req_get.call_count, 2)

        # A failed forced refresh preserves the last known good value
        clock[0] += 720.0
        with patch.object(server.requests, 'get', side_effect=server.requests.RequestException('timeout')), \
             patch.object(server.time, 'monotonic', side_effect=lambda: clock[0]):
            server.refresh_upstream_caches()
            self.assertEqual(server.get_weather(40.78, -73.97), WEATHER)
            self.assertEqual(server.get_air_quality(40.78, -73.97), 42)

    def test_pull_ota_headers_and_firmware_bin_route(self):
        import hashlib
        import json

        fw_dir = self.state / 'firmware'
        fw_dir.mkdir()
        payload = b'\xe9' + (b'A' * 70000)
        expected_md5 = hashlib.md5(payload).hexdigest()

        with patch.object(server, 'FIRMWARE_DIR', fw_dir):
            server._firmware_cache['sig'] = None
            # No staged firmware yet -> 404 and no headers
            self.assertEqual(self.client.get('/firmware.bin').status_code, 404)
            r_none = self.client.get('/display.bmp?battery=80&fw=old-v1')
            self.assertNotIn('X-Firmware-Version', r_none.headers)

            # Stage firmware binary + metadata
            (fw_dir / 'reterminal.bin').write_bytes(payload)
            (fw_dir / 'metadata.json').write_text(json.dumps({
                'version': '2026.12.10-pull-ota-v2',
                'md5': expected_md5,
            }))

            # Older device receives pull-OTA headers on both 200 and 304
            r_old = self.client.get('/display.bmp?battery=80&fw=old-v1')
            self.assertEqual(r_old.status_code, 200)
            self.assertEqual(r_old.headers.get('X-Firmware-Version'), '2026.12.10-pull-ota-v2')
            self.assertEqual(r_old.headers.get('X-Firmware-MD5'), expected_md5)

            r_304 = self.client.get(
                '/display.bmp?battery=80&fw=old-v1',
                headers={'If-None-Match': r_old.headers['ETag']},
            )
            self.assertEqual(r_304.status_code, 304)
            self.assertEqual(r_304.headers.get('X-Firmware-Version'), '2026.12.10-pull-ota-v2')
            self.assertEqual(r_304.headers.get('X-Firmware-MD5'), expected_md5)

            # Up-to-date device or caller without fw param gets no OTA headers
            r_same = self.client.get('/display.bmp?battery=80&fw=2026.12.10-pull-ota-v2')
            self.assertNotIn('X-Firmware-Version', r_same.headers)
            r_nofw = self.client.get('/display.bmp?battery=80')
            self.assertNotIn('X-Firmware-Version', r_nofw.headers)

            # /firmware.bin serves exact staged binary with headers
            with self.client.get('/firmware.bin') as r_bin:
                self.assertEqual(r_bin.status_code, 200)
                self.assertEqual(r_bin.data, payload)
                self.assertEqual(r_bin.headers.get('X-Firmware-MD5'), expected_md5)

            # /status reports staged firmware metadata
            st = self.client.get('/status').get_json()
            self.assertEqual(st['staged_firmware']['version'], '2026.12.10-pull-ota-v2')
            self.assertEqual(st['staged_firmware']['md5'], expected_md5)

    def test_reterminal_sketch_power_mesh_and_ota_invariants(self):
        sketch = (Path(__file__).resolve().parent / 'reterminal-sketch' / 'reterminal-sketch.ino.example').read_text()
        code_only = '\n'.join(
            line for line in sketch.splitlines() if not line.lstrip().startswith('//')
        )
        # Keep modem sleep off during the ~2s active window to avoid ARP/SYN drops
        self.assertIn('WiFi.setSleep(false);', code_only)
        # Persist working AP BSSID to NVS + scan alternate APs on mesh LAN failure
        self.assertIn('#include <Preferences.h>', code_only)
        self.assertIn('loadPreferredBssidFromNvs()', code_only)
        self.assertIn('findAlternateAPs(', code_only)
        # Announce L2 MAC via thread-safe Gratuitous ARP and retry same AP before roaming
        self.assertIn('etharp_gratuitous(netif_default)', code_only)
        self.assertIn('tcpip_callback(gratuitousArpCallback', code_only)
        self.assertIn('fetchDisplayWithRetry(', code_only)
        self.assertIn('blinkErrorLed(2);', code_only)
        # Never re-introduce deep-sleep GPIO holds that wake the EPD out of 1 uA hibernation
        self.assertNotIn('gpio_deep_sleep_hold_en()', code_only)
        self.assertNotIn('gpio_hold_en(', code_only)
        # Green button tap = instant refresh; hold = push-OTA fallback
        self.assertIn('pushOtaRequested', code_only)
        # Pull-OTA MD5 verification remains enforced
        self.assertIn('Update.setMD5(', code_only)


if __name__ == '__main__':
    unittest.main(verbosity=2)
