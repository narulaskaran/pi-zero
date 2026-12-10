# MTA Subway Train Times

Real-time NYC subway train arrival information from the MTA GTFS feed.

## Features

- Fetches real-time train arrivals for configured stations
- Consolidates all trains by station and direction
- Sorts trains by arrival time
- Supports all NYC subway lines
- Simple YAML configuration

## Installation

```bash
# Create and activate virtual environment
python3 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

## Configuration

Copy the example config and edit it with your stations:

```bash
cp config.example.yaml config.yaml
```

Then edit `config.yaml` to configure your stations:

```yaml
stations:
  - name: "Your Station Name"
    stop_id: "A21"  # Base stop ID without N/S suffix
    routes: ["B", "C"]  # Train routes to display
    directions:
      uptown: "UPTOWN"
      downtown: "DOWNTOWN"
```

Find stop IDs at: http://web.mta.info/developers/data/nyct/subway/Stations.csv

## Usage

```bash
# Activate virtual environment if not already active
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Run the script
python get_train_times.py
```

## Example Output

```
Fetching MTA train times...
Time: 11:48 AM

======================================================================
Station: Times Square - 42nd St
======================================================================

UPTOWN:
----------------------------------------------------------------------
  1 Train: Arriving
  2 Train: 2 min
  1 Train: 5 min
  3 Train: 8 min
  2 Train: 12 min

DOWNTOWN:
----------------------------------------------------------------------
  3 Train: 1 min
  1 Train: 3 min
  2 Train: 6 min
  1 Train: 9 min

======================================================================
```

## reTerminal E-ink Display Setup

The Flask server generates the 800×480 Field Notes weather and reminder board
for a reTerminal e-ink screen. It shows weekday artwork and uses shared phone
presence to select its refresh interval. Although the service is named
`subway-display`, it no longer fetches or displays subway arrivals. The
`get_train_times.py` command documented above remains available for transit data.

### Features

- **Adaptive Refresh Rates**: 30-minute updates when shared presence says someone is home; 90-minute updates when away or during night hours
- **Night Mode**: Reduced updates between configured New York local-time hours (default 1am-7am; overnight ranges supported)
- **Shared Phone Presence**: Reads the Waveshare display's shared cache; stale or unavailable state falls back to 30 minutes without triggering a network scan
- **Battery Monitoring**: Optional battery percentage display (top middle)
- **OTA Updates**: Update Arduino firmware wirelessly (no USB needed after initial flash)
- **Zero-Touch Deployment**: Automatic updates via git pull + cron

### Initial Setup

#### 1. Configure the Server (on Raspberry Pi)

```bash
# Clone/pull the repository
cd ~/pi-zero
git pull origin main

# Copy and edit config
cp subway_train_times/config.example.yaml subway_train_times/config.yaml
nano subway_train_times/config.yaml
```

Add your phone's MAC address(es) and configure server settings:

```yaml
# Server configuration
server:
  host: "0.0.0.0"
  port: 5000

# Dynamic refresh rate configuration
refresh_rate:
  devices:
    - "AA:BB:CC:DD:EE:FF"    # Your phone MAC address
    - "11:22:33:44:55:66"    # Partner's phone MAC (optional)
  intervals:
    fast: 30     # Fixed policy: minutes when shared presence says someone is home
    slow: 90     # Fixed policy: minutes when shared presence says everyone is away
    night: 90    # Fixed policy: minutes during night hours, regardless of presence
  night_hours:
    start: 1     # New York local time; night starts at 1am (inclusive)
    end: 7       # Night ends at 7am (exclusive); overnight ranges such as 23-7 work

# The refresh policy reads fresh shared presence only. Stale, missing, or
# unreadable state uses the 30-minute home interval; it does not run arp-scan.
# Legacy interval values (for example fast: 1, slow: 30) are not applied.
```


**Finding MAC Addresses:**
- Router: Admin page → Connected Devices
- iPhone: Settings → General → About → WiFi Address
- Android: Settings → About Phone → Status → WiFi MAC
- macOS: System Preferences → Network → Advanced → Hardware
- Linux: `ip link show`

#### 2. Install Dependencies

```bash
# Install arp-scan for phone presence detection
sudo apt-get update
sudo apt-get install -y arp-scan
```

**Sudo Access for arp-scan:**
- If your systemd service runs as a **root/privileged user** (e.g., `User=root` or `User=<USER>` where <USER> is admin), no additional configuration needed ✅
- If your service runs as a **non-privileged user** (e.g., `User=pi`), you need to configure sudo access:
  ```bash
  sudo visudo
  ```
  Add this line:
  ```
  pi ALL=(ALL) NOPASSWD: /usr/sbin/arp-scan
  ```

**Alternative**: Use `detection_method: "dhcp-leases"` in config (no sudo required, but may be less reliable)

#### 3. Set Up Systemd Service

```bash
# Copy service file
sudo cp ~/pi-zero/subway_train_times/subway-display.service /etc/systemd/system/

# Edit to replace <USER> with your username
sudo nano /etc/systemd/system/subway-display.service
```

**Replace `<USER>` with your actual username:**
- If you're the primary/admin user (e.g., `<USER>`), use that - sudo access included ✅
- If you're using the default `pi` user, replace with `pi` - may need sudoers rule for arp-scan

**Example for user `<USER>`:**
```ini
User=<USER>
Group=<USER>
WorkingDirectory=/home/<USER>/pi-zero/subway_train_times
ExecStart=/usr/bin/python3 /home/<USER>/pi-zero/subway_train_times/subway_server.py
```

```bash
# Enable and start service
sudo systemctl daemon-reload
sudo systemctl enable subway-display
sudo systemctl start subway-display

# Check status
sudo systemctl status subway-display
```

#### 4. Flash Arduino Firmware (ONE TIME - via USB)

On your development machine:

```bash
cd /path/to/pi-zero/subway_train_times/reterminal-sketch/

# Copy example to working file
cp reterminal-sketch.ino.example reterminal-sketch.ino

# Edit with your WiFi credentials and Pi IP
nano reterminal-sketch.ino
```

Update these lines:
```cpp
const char* WIFI_SSID     = "YOUR_WIFI_SSID";
const char* WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";
const char* PI_SERVER_URL = "http://YOUR_PI_IP:5000";  // Use your Pi's IP
```

Upload via Arduino IDE:
- Tools → Board → ESP32 Arduino → ESP32S3 Dev Module
- Tools → Port → Select USB port
- Click Upload
- **Disconnect USB - never needed again!**

#### 5. Optional: Set Up OTA Updates (Recommended)

For future firmware updates without USB, you can upload wirelessly from your development machine.

**⚠️ Note for Pi Zero Users**: Pi Zero (512MB RAM) cannot run arduino-cli due to memory constraints during ESP32 compilation. Use your laptop/desktop instead.

**On your laptop/desktop (with Arduino IDE):**

1. **Install Arduino IDE** (if not already installed):
   - Download from: https://www.arduino.cc/en/software
   - Install ESP32 board support:
     - File → Preferences → Additional Board Manager URLs
     - Add: `https://raw.githubusercontent.com/espressif/arduino-esp32/gh-pages/package_esp32_index.json`
     - Tools → Board → Boards Manager → Search "esp32" → Install

2. **Future firmware updates**:
   ```bash
   # Edit your local .ino file
   cd /path/to/pi-zero/subway_train_times/reterminal-sketch/
   # Make your changes...

   # Open in Arduino IDE
   open reterminal-sketch.ino

   # Upload via OTA:
   # - Tools → Board → ESP32 Arduino → ESP32S3 Dev Module
   # - Tools → Port → Network Ports → reterminal-display
   # - Click Upload
   ```

**Alternative: Using arduino-cli on laptop** (faster):
```bash
# One-time setup on laptop
curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh | sh
sudo mv bin/arduino-cli /usr/local/bin/
arduino-cli config init
arduino-cli core update-index
arduino-cli core install esp32:esp32

# Future updates
cd /path/to/pi-zero/subway_train_times/reterminal-sketch/
arduino-cli compile --fqbn esp32:esp32:esp32s3 .
arduino-cli upload --fqbn esp32:esp32:esp32s3 -p reterminal-display.local .
```

**Automatic Pull-OTA (Recommended — zero-touch over Wi-Fi):**
Stage a compiled `.bin` on the Pi and the reTerminal will automatically download, verify MD5, flash, and reboot on its next scheduled wake (or green-button tap):
```bash
# On laptop/build machine:
arduino-cli compile --fqbn esp32:esp32:esp32s3 --output-dir /tmp/reterminal-ota \
  subway_train_times/reterminal-sketch
MD5=$(md5sum /tmp/reterminal-ota/reterminal-sketch.ino.bin | awk '{print $1}')
scp /tmp/reterminal-ota/reterminal-sketch.ino.bin <PI>:~/pi-zero/subway_train_times/firmware/reterminal.bin
ssh <PI> "printf '{\"version\": \"<NEW_FW_VERSION>\", \"md5\": \"%s\"}\n' '$MD5' > ~/pi-zero/subway_train_times/firmware/metadata.json"
```

**Button controls & push-OTA fallback:**
- **Tap Green button**: instant manual screen refresh (also triggers pull-OTA if newer firmware is staged)
- **Hold Green button (~1.5s, 3 fast LED blinks)**: opens a 20-second `ArduinoOTA` push-OTA window (`reterminal-display.local`)
- If OTA fails repeatedly, fallback to USB upload

### Testing

```bash
# Test presence detection
python3 -c "
from presence_detector import PresenceDetector
import yaml
with open('config.yaml') as f:
    config = yaml.safe_load(f)
detector = PresenceDetector(config)
print(f'Anyone home? {detector.is_anyone_home()}')
"

# Test refresh rate endpoint
curl http://localhost:5000/refresh-rate

# Test battery display (if enabled)
curl http://localhost:5000/display.bmp?battery=75 > test.bmp
```

### Configuration Reference

**WiFi Credentials**: Arduino .ino file only (gitignored, one-time setup)
**Server Port**: `config.yaml` → `server.port` (default: 5000)
**Station Configuration**: `config.yaml` → `stations`
**Refresh Rate Settings**: `config.yaml` → `refresh_rate`

### Troubleshooting

**Presence detection not working:**
- Verify MAC address is correct: `arp -a` after phone connects
- Check arp-scan works: `sudo arp-scan --localnet`
- Check sudoers rule is configured
- Try `detection_method: "dhcp-leases"` as fallback

**Display not updating:**
- Check service status: `sudo systemctl status subway-display`
- Check server logs: `sudo journalctl -u subway-display -f`
- Verify Arduino can reach server: Check Serial Monitor at 115200 baud

**OTA upload fails:**
- reTerminal must be awake (happens every 1-30 minutes)
- OTA window is 10 seconds after wake - be quick or retry
- Fallback: Use USB upload if OTA repeatedly fails

## Agent Overlays (Hermes integration)

External agents can push short-lived content cards ("overlays") onto the
display — reminders, jokes, images — via an HTTP API on the Flask server.
Overlays composite on top of the normal dashboard and expire automatically;
the core time/battery header is never covered.

**Slots:**

| Slot | Region it takes over |
|---|---|
| `banner` | Footer forecast strip (full width, 800×120) |
| `sidebar` | Right column (240×245) |
| `fullscreen` | Everything below the time/weather header |

One overlay renders per slot (highest `priority`, then newest). An active
`fullscreen` overlay suppresses the other slots.

**API:**

```bash
# Push a reminder for 2 hours to the footer
curl -X POST http://pi:5000/overlay -H 'Content-Type: application/json' -d '{
  "slot": "banner", "title": "Reminder",
  "text": "Cancun deposit due Sep 1", "ttl_seconds": 7200
}'

# Push an image card (base64 PNG/JPEG, dithered to 1-bit on render)
curl -X POST http://pi:5000/overlay -d '{"slot": "fullscreen",
  "title": "Happy Birthday!", "image_b64": "<base64>", "ttl_seconds": 3600}'

curl http://pi:5000/overlays            # list unexpired (?active=1 for rendering now)
curl -X DELETE http://pi:5000/overlay/<id>   # remove one
curl -X DELETE http://pi:5000/overlays       # clear all
```

**Behavior notes:**

- Every overlay expires: `ttl_seconds` (default 1 h, capped at 7 days) or an
  ISO `expires_at`. `starts_at` schedules future cards.
- Re-posting the same `id` replaces that overlay (idempotent updates).
- State lives in `overlays.json` + `overlay_images/` (both gitignored);
  expired entries are pruned automatically.
- The e-ink display picks changes up on its next poll: ~1 min when someone
  is home, up to 30 min when away or during night hours — size TTLs
  accordingly.
- Overlay rendering failures never break the base dashboard (fail-open).
