# reMarkable Mouse & Keyboard

Transform your reMarkable tablet into a virtual mouse and keyboard for your Linux desktop! This toolkit includes two tools:
- **reMarkable Mouse**: Creates a virtual mouse device that translates pen movements and touches into mouse events
- **reMarkable Keyboard**: Creates a virtual keyboard device for the reMarkable Type Folio keyboard

> While the mouse is running it stops the reMarkable GUI (`xochitl`) so the tablet doesn't react to your pen, and restarts it automatically on exit — giving you an undisturbed input surface.

<img src="images/remarkable.png" alt="reMarkable Mouse" width="400"/>

## Features

### Mouse Features
- 🎯 **Absolute Positioning**: 1:1 tablet-to-screen mapping with no pointer acceleration — precise enough for drawing
- 🖥️ **Wayland & X11**: Presents as a QEMU-style absolute pointer, which compositors treat as a normal cursor
- ✨ **Hover Detection**: Move the cursor by hovering the pen above the tablet surface
- 🖱️ **Click Detection**: Pen touch = left click; pen-button + touch = right click
- 🔄 **Flexible Mapping**: Rotate (0/90/180/270°), stretch to fill the screen, or use a centered sub-area of the tablet for less hand movement
- 🌀 **Optional Smoothing**: Opt-in EMA filter to damp digitizer jitter
- 🔌 **Single SSH Session**: One multiplexed connection — enter the tablet password only once
- 🛑 **xochitl Management**: Stops the reMarkable GUI while running, restarts it on exit
- 🔁 **Auto-Reconnect**: Recovers automatically if the SSH stream drops
- 🔧 **Multiple reMarkable Models**: Supports reMarkable 2 (and probably 1)

### Keyboard Features
- ⌨️ **Full Keyboard Support**: Complete Type Folio keyboard functionality
- 🔧 **reMarkable 2 Only**: Requires Type Folio (reMarkable 2.0 only)
- ⚡ **Direct Key Mapping**: All keys mapped directly to Linux input events

## Requirements

### System Requirements
- **Linux** with **Wayland or X11** display server (tested under Ubuntu)
- **Ubuntu 18.04+** or equivalent Linux distribution
- **SSH access** to your reMarkable tablet
- **Root privileges** or proper udev rules for input device creation

### Dependencies
Install the required system package (pip version might not work):
```bash
sudo apt install python3-evdev
```

## Installation

### Option 1: Direct Download
```bash
# Download the scripts
wget https://raw.githubusercontent.com/valechelaru/remarkable-mouseNkeyboard/refs/heads/main/remarkable_mouse.py
wget https://raw.githubusercontent.com/valechelaru/remarkable-mouseNkeyboard/refs/heads/main/remarkable_keyboard.py
chmod +x remarkable_mouse.py remarkable_keyboard.py

# Run mouse
python3 remarkable_mouse.py

# Run keyboard (in separate terminal)
python3 remarkable_keyboard.py
```

### Option 2: Clone Repository
```bash
git clone https://github.com/valechelaru/remarkable-mouseNkeyboard.git
cd remarkable-mouseNkeyboard

# Run mouse
python3 remarkable_mouse.py

# Run keyboard (in separate terminal)
python3 remarkable_keyboard.py
```

## Setup

### 1. Enable SSH on reMarkable

On your reMarkable tablet (connect via USB or Wi-Fi):
1. Go to **Settings** → **Help** → **About**
2. Tap on **General Information** 
3. Tap on **Copyrights and Licenses**
5. Note the IP address shown (usually `10.11.99.1` when connected via USB)

## Usage

### Mouse Usage
The mouse needs root (for `/dev/uinput`) and runs `systemctl stop xochitl` on the
tablet at startup, restarting it on exit. The SSH password is requested only once
per session.
```bash
# Basic usage (you will be prompted for the tablet password once)
sudo python3 remarkable_mouse.py

# Known-good setup (your mileage may vary with screen size / aspect ratio)
sudo python3 remarkable_mouse.py --rotate 0 --area 0.2

# With custom options
sudo python3 remarkable_mouse.py --host root@192.168.1.100 --smoothing 0.5 --verbose

# Landscape / Type Folio: rotate 90 degrees and fill the whole screen
# (try --rotate 270 if the axes come out mirrored)
sudo python3 remarkable_mouse.py --rotate 90 --stretch

# Use only the centered 60% of the tablet, so less hand movement
sudo python3 remarkable_mouse.py --rotate 0 --stretch --area 0.6

# Leave the reMarkable GUI (xochitl) running
sudo python3 remarkable_mouse.py --no-xochitl
```

The tablet is portrait while most screens are landscape, so by default the
mapping is letterboxed — you reach a centered strip, not the screen edges. Use
`--rotate 90` (or `270`) for landscape use, and add `--stretch` to cover the
whole screen. If sweeping the full tablet to cross the screen feels like too
much hand movement, use `--area` to map just a centered patch of the tablet to
the whole screen (e.g. `--area 0.6`).

### Keyboard Usage
```bash
# Basic usage
python3 remarkable_keyboard.py

# With verbose output
python3 remarkable_keyboard.py --verbose --host root@192.168.1.100
```

### Command Line Options

#### Mouse Options
| Option | Description | Default |
|--------|-------------|---------|
| `--host` | reMarkable SSH host | `root@10.11.99.1` |
| `--remarkable-version` | reMarkable version (1 or 2) | `2` |
| `--rotate` | Rotate the mapping clockwise: `0`, `90`, `180`, `270` | `180` |
| `--stretch` | Stretch to fill the whole screen (ignores aspect ratio) | `False` |
| `--area` | Fraction of the tablet to use, centered (`0.0`–`1.0`) | `1.0` |
| `--smoothing` | EMA smoothing factor `0.0`–`0.95` (0 = off) | `0.0` |
| `--no-xochitl` | Do not stop/start xochitl on the tablet | `False` |
| `--verbose` | Enable verbose output | `False` |

#### Keyboard Options
| Option | Description | Default |
|--------|-------------|---------|
| `--host` | reMarkable SSH host | `root@10.11.99.1` |
| `--verbose` | Enable verbose output | `False` |

## How It Works

### Mouse
1. **SSH Connection**: Opens one multiplexed SSH connection (ControlMaster) to the tablet — the password is entered once and reused for the whole session
2. **xochitl**: Stops `xochitl` so the tablet GUI releases the digitizer; restarts it on exit
3. **Input Reading**: Streams pen events from `/dev/input/event1` (rM2) or `/dev/input/event0` (rM1), buffered and parsed per `SYN_REPORT`
4. **Virtual Device**: Creates a virtual absolute pointer — the same shape as a QEMU/VirtualBox "usb-tablet" (absolute X/Y + mouse buttons), so compositors treat it as a normal cursor
5. **Event Translation**: Rotates (`--rotate`) and scales reMarkable coordinates to screen pixels — centered/letterboxed by default, or `--stretch` to fill the screen
6. **Input Simulation**: Emits one batched absolute position update per pen sample, plus click/hover events

### Keyboard
1. **SSH Connection**: Connects to your reMarkable tablet via SSH
2. **Input Reading**: Reads keyboard events from `/dev/input/event3` (Type Folio)
3. **Virtual Device**: Creates a virtual keyboard input device on your Linux system
4. **Event Pass-through**: Directly forwards all keyboard events to your system

## Pen Behavior

- **Hovering**: Move pen above tablet surface → cursor moves without clicking
- **Touching**: Touch pen to tablet surface → left mouse button press
- **Pen Button**: Hold pen button while touching → right mouse button press
- **Dragging**: Keep pen pressed while moving → click and drag

## Security Notes

- The SSH password is entered once per session and held only by the SSH ControlMaster connection (never stored by this program)
- The control socket lives at `/tmp/rm-mouse-<uid>-<host>.sock` and is torn down on exit
- No data is stored or transmitted beyond the direct SSH connection
- The virtual input device is removed when the program exits

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Acknowledgments

- Inspired by the [pipes and paper](https://gitlab.com/afandian/pipes-and-paper) implementation of https://gitlab.com/jwass1 and by the reMarkable community's reverse engineering efforts
- Built using the excellent `python3-evdev` library

## Known/Unknown Issues

- Tested and working on both Wayland and X11 under Ubuntu
- Has not been tested on multiple monitors
- Has not been tested with a remarkable 1
- Has not been tested with reMarkable paper pro
- Some keys on the german type folio do not map correctly (ü, ß)

## Roadmap

- [x] X11 support (tested and working)
- [x] Wayland support (tested and working)
- [x] Keyboard support for Type Folio
- [x] Absolute positioning + SYN batching (drawing-grade precision)
- [x] Smoothing of cursor movement (opt-in EMA filter)
- [ ] Fix key mapping issues (ü, ß)
- [ ] Gnome appindicator support
- [ ] GUI configuration tool
- [ ] Windows support
- [ ] macOS support
- [ ] pip package for easy installation
- [ ] reMarkable paper pro support (?)
