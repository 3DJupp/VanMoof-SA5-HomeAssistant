# VanMoof SA5 Home Assistant Integration

Home Assistant integration for the VanMoof S/A5 e-bike series. This custom integration exposes sensors, binary sensors and buttons for VanMoof S/A5 bikes so you can monitor bike state and interact with supported features from Home Assistant.

> **STATUS: BETA** — use at your own risk.

## Features

**Sensors**
- Battery and module battery, total distance, bike state (off / standby / on), lock state
- Find My status (diagnostic binary sensor, with the ready / paired / pairing / provisioned flags as attributes)
- Region and speed limit, firmware version
- Firmware update entity: shows when the bike reports a newer firmware (install it with the VanMoof app)
- Error count with the error map reported by the bike as attributes

**Controls**
- **Unlock** the bike (code protected, see below; the bike can only be locked with its own button)
- Assist level (off, 1 to 4), light mode (on / off / auto), bell sound
- Alarm, brake light mode, indicator light mode, riding display, start-up animation theme
- Touch unlock (proximity unlock) with selectable distance

**Connection**
- Works with local Bluetooth adapters and ESPHome Bluetooth proxies through the Home Assistant Bluetooth stack
- Every command connects, authenticates, applies the change and reads the new state back
- Passive presence detection: "In range" follows the bike's advertisements in real time, without connecting. While the bike is away the integration does not scan or connect, and it refreshes as soon as the bike comes back
- Bikes change their Bluetooth address now and then. If the known address is gone, unknown VanMoof bikes nearby are checked with your bike's certificate and the new address is remembered. Bikes that turn out not to be yours are left alone for 12 hours; "Refresh now" checks them again right away
- **Location** sensor: shows the area of the Bluetooth proxy that hears the bike best, smoothed so it does not jump. It uses the advertisements Home Assistant receives anyway, so it costs the bike no battery, and it follows the bike when its Bluetooth address changes
- The bike is read every 30 minutes by default while it is in range (configurable, 1 to 60 minutes). Every read opens a connection, so shorter intervals may cost battery. Installations from before 0.5.0 keep their stored interval
- Works without the VanMoof cloud as long as the stored bike certificate is valid

Disabled by default (enable them in the entity settings):
- `lock` entity: unlocking only works after you set an **unlock code** in the integration options, and the code is required on every `lock.unlock` call.
- Region select (EU 25 km/h, US 32, Japan 24, offroad unrestricted). Changing it also requires accepting the disclaimer in the integration options.

> **Disclaimer:** Changing the region changes the legal speed limit of the bike. In many countries an unrestricted e-bike is no longer a legal pedelec. Use it at your own risk; the authors take no responsibility.

Not exposed on purpose: the backup code and firmware flashing.

### Notes

- While the bike is away or a connection fails, the entities keep their last known values instead of turning unavailable, also after a restart of Home Assistant. The "In range", "Connection state" and "Last seen" entities show whether the values are current.
- The location sensor needs an area on your Bluetooth proxies. It can only tell places apart that have a proxy nearby. In the integration options you can rename places, for example the living room proxy to "Garden" if the bike is parked right outside. While the bike is away the sensor is `unknown`. Its `signals` attribute shows the signal per place, which helps to choose the names.
- The bike does not report the touch unlock settings, so both are `unknown` until you set them in Home Assistant, which then remembers them. Pick a distance first: the bike only takes the distance together with on/off, so the switch would otherwise overwrite the distance you chose in the VanMoof app. While touch unlock is off or unknown, a new distance is only remembered and is sent with the next use of the switch.
- Protocol details: [docs/PROTOCOL.md](docs/PROTOCOL.md)
- Only SA5/A5 bikes are supported. The S6 uses a different Bluetooth service.

### Diagnostics

Under **Settings → Devices & Services → VanMoof SA5 → ⋮ → Download diagnostics** you get a JSON file with the last fetched state and all raw topic values the bike sent. E-mail, password, tokens, certificates, keys, frame/serial numbers and the BLE address are redacted. This is useful to verify value mappings on other models or firmware versions.

### Security

Unlocking from Home Assistant is a physical security feature. It is off until you enable the lock entity and set an unlock code, and every unlock needs that code. Do not hard-code the code into automations that anyone else can read.

## Install via HACS

1. In Home Assistant, open **HACS**
2. Go to **Integrations** → three-dot menu → **Custom repositories**
3. Add: `https://github.com/3DJupp/VanMoof-SA5-HomeAssistant`
4. Category: **Integration**
5. Install and restart Home Assistant
6. Go to **Settings → Devices & Services → Add Integration** → search "VanMoof SA5"

## Requirements

- Home Assistant with Bluetooth support
- VanMoof S5 or A5 bike
- Recommended: ESP32-S3 as Bluetooth proxy near the bike for stable signal

## Special thanks

- [TimTheBeastNL](https://github.com/TimTheBeastNL/VanMoof-SA5-HomeAssistant), the original integration
- [j-o-a-c-h-i](https://github.com/j-o-a-c-h-i)
- [Victor Lagerfors](https://github.com/victorlagerfors/vanmoof-s5-homey), whose Homey app parts of the Bluetooth protocol code are ported from (ISC license, see the notice in `protocol.py` and `cbor.py`)
