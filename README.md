# Protocol Wizard for Home Assistant
[![Home Assistant](https://img.shields.io/badge/Home_Assistant-00A1DF?style=flat-square&logo=home-assistant&logoColor=white)](https://www.home-assistant.io)
[![Marketplace](https://img.shields.io/badge/Marketplace-Custom_repository-41BDF5?style=flat-square)](https://www.home-assistant.io/integrations/marketplace/)
[![Validation](https://img.shields.io/github/actions/workflow/status/partach/protocol_wizard/validate-hacs.yml?label=Validation&style=flat-square)](https://github.com/partach/protocol_wizard/actions/workflows/validate-hacs.yml)
[![License](https://img.shields.io/github/license/partach/protocol_wizard?color=ffca28&style=flat-square)](https://github.com/partach/protocol_wizard/blob/main/LICENSE)

The Protocol Wizard helps you build your home assistant devices without need for any yaml!<br>
See [DOCUMENTATION](https://github.com/partach/protocol_wizard/wiki) for details

**Configure and control devices entirely from the UI — no YAML, no restarts!**<br>

Protocol Wizard lets you discover, test, and integrate devices (Modbus, SNMP, MQTT, BACnet) directly in Home Assistant — all through a simple, powerful interface.<br>
All run-time!

<p align="center">
  <img src="https://github.com/partach/protocol_wizard/raw/main/pictures/pwz-config1.png" width="600" alt="Runtime entity configuration"/>
  <br><em>Add and configure sensors at runtime — no reboots required</em>
</p>

**Work in progress — actively developed and improving!**

## Features

- Supports already **MQTT, Modbus, SNMP, BACnet**
- **Zero YAML configuration** — everything done via the Home Assistant UI
- Device templates support! Just present your device as a json template! (see below)
- Full support for Modbus **serial (RS485/USB)** and **IP-based (TCP & UDP)**
- **Runtime entity management** — add, edit, or remove sensors without restarting HA
- Dedicated **Lovelace cards** for live reading/writing any register/ OID / Topic /etc. (perfect for testing and debugging)
- Create only the entities you need — keep your setup clean and efficient
- Modbus: **Multiple slaves** supported (up to 255 per bus/network) with individual slave IDs
- Modbus: **Multiple masters** possible (HA as master; coexists with other masters if no conflicts)
- Configurable refresh intervals per device
- Full automation support — use sensors in automations, scripts, and dashboards
- Advanced options: scaling, offset, byte/word order, endianness, bit handling, and more

<p align="center">
  <img src="https://github.com/partach/protocol_wizard/raw/main/pictures/pwz-card-modbus.png" width="330" alt="Modbus Wizard Card"/>
  <img src="https://github.com/partach/protocol_wizard/raw/main/pictures/pwz-card-snmp.png" width="350" alt="SNMP Wizard Card"/>
    <img src="https://github.com/partach/protocol_wizard/raw/main/pictures/pwz-card-mqtt.png" width="310" alt="MQTT Wizard Card"/>
  <br><em>Probe and control any register in real-time with the included card</em>
</p>

## Installation

### Option 1: Marketplace (Recommended)
The [Marketplace](https://www.home-assistant.io/integrations/marketplace/) is built into Home Assistant 2026.11 and newer. It replaces HACS.

Protocol Wizard is not in the default catalog yet, so add it with its link. The Marketplace asks you to connect a (free) GitHub account for this.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=partach&repository=protocol_wizard&category=integration)

Use the button above, or do it by hand:
1. Go to **Settings → Marketplace** and select **Add from link** (upper-right corner)
2. Under **GitHub link**, enter `https://github.com/partach/protocol_wizard` and select **Add**
3. Open the **Protocol Wizard** page and select **Install**
4. Restart Home Assistant if it asks for it (see **Settings → System → Repairs**)
5. Go to **Settings → Devices & Services → + Add Integration** → search for **Protocol Wizard**

**Coming from HACS?** You don't need to do anything: Home Assistant 2026.11 moves your installation to the Marketplace, and updates keep coming.<br>
**Home Assistant older than 2026.11?** There is no Marketplace yet; use Option 2, or add the same link as a custom repository in HACS.

### Option 2: Manual Install
1. Download the [latest release](https://github.com/partach/protocol_wizard/releases/latest) (Source code) and unpack it
2. Copy the folder `custom_components/protocol_wizard` to the `custom_components` folder in your Home Assistant configuration folder
3. **Restart Home Assistant**
4. Go to **Settings → Devices & Services → + Add Integration** → search for **Protocol Wizard**

You have to repeat steps 1-3 yourself for every update.

> The included Lovelace card is automatically registered on startup.  
> A browser refresh may be needed the first time to see it.

## Setup Guide

### RS485 Termination Note for Modbus devices
For reliable serial Modbus (RS485), install **120Ω termination resistors** at **both ends** of the bus only.  
Too many resistors degrade the signal; none can cause reflections and errors.

<p align="center">
  <img src="https://github.com/partach/ha_modbus_wizard/raw/main/120ohm.png" width="600" alt="120 ohm"/>
  <br><em>how to apply the 120 ohm resistor with multiple devices attached on the bus</em>
</p>

### Step 1: Select your protocol
1. Click **+ Add Integration** → Choose **Protocol Wizard**
2. Select Modbus / SNMP / etc.

<p align="center">
  <img src="https://github.com/partach/protocol_wizard/raw/main/pictures/pwz-config3.png" width="600" alt="Runtime entity configuration"/>
  <br><em>Choose Protocol - no restarts required</em>
</p>

### Step 2: Add Your Device (Modbus Example shown)
1. Select connection type: **Serial** or **IP (TCP/UDP)**
2. Enter:
   - Slave ID (usually 1)
   - A test register address (often 0 or 30001 → use 0 in the integration)
   - Test register size (usually 1 or 2)
3. Provide connection details (port, baudrate, host, etc.)
4. The integration will auto-test connectivity

→ Success? You're ready!

<p align="center">
  <img src="https://github.com/partach/protocol_wizard/raw/main/pictures/pwz-config4.png" width="300" alt="Step 1"/>
  <img src="https://github.com/partach/protocol_wizard/raw/main/pictures/pwz-config8.png" width="400" alt="Step 2"/>
  <br><em>Simple device setup</em>
</p>

### Changing the Address of an Existing Hub
Did your device get another IP address (or serial port)? No need to add it again:
**Settings → Devices & Services → Protocol Wizard → ⋮ (next to the hub) → Reconfigure**.
Devices, entities and their history are kept. The device must be reachable at the new address, because the connection is tested first.

### Step 3: Explore with the Card (Recommended for Discovery)
Add the **Protocol Wizard Card** to a dashboard:
- Edit dashboard → Add card → Search for **"Protocol Wizard Card"**
- Select your device (depending on type of device the UI of the card adapts)
! You need to have a card per device (To ensure you are communicating with the right device)

Now you can:
- Read any register instantly
- Write values to test device behavior
- Experiment with data types, byte order, and scaling

Perfect for reverse-engineering undocumented devices!

### Step 4: Create Permanent Sensors
Once you know which registers you want:
- Go to your Protocol Wizard device → **Configure** → **Add register**

<p align="center">
  <img src="https://github.com/partach/protocol_wizard/raw/main/pictures/pwz-config5.png" width="600" alt="Runtime entity configuration"/>
  <br><em>Add and/or configure your device, add/delete/edit entities</em>
</p>
- Fill in name, address, data type, unit, scaling, etc.
- Advanced options available (click "Show advanced options")

<p align="center">
  <img src="https://github.com/partach/protocol_wizard/raw/main/pictures/pwz-config6.png" width="400" alt="Add register form"/>
  <br><em>Full control over sensor configuration</em>
</p>

Your new sensors appear immediately — no restart needed.  
You can later edit or delete them from the same options menu.

## Device Templates
Via the hub configuration (gear symbol) you can read device templates (in standard JSON format).
These are easy to make (AI can be your friend) and help you import your device (or change) run-time with a few clicks.
SDM630 basic profile is provided in the code. Just feed this to Grok, ChatGPT, Claude, etc. And ask to get this for device X/Y.
Then add to the template directory of the integration `/custom_components/protocol_wizard/templates/mydevicename.json
Also send them to me so i can possibly add them for a next release :)

The Format (entry per register)
```
[
  {
    "name": "Phase 1 Voltage",
    "address": 0,
    "data_type": "float32",
    "register_type": "input",
    "rw": "read",
    "unit": "V",
    "scale": 1.0,
    "offset": 0.0,
    "byte_order": "big",
    "word_order": "big",
    "allow_bits": false
  }
]
```
SNMP example
```
[
  {
    "name": "System Description",
    "address": "1.3.6.1.2.1.1.1.0",
    "data_type": "string",
    "read_mode": "get"
  },
  {
    "name": "System Uptime",
    "address": "1.3.6.1.2.1.1.3.0",
    "data_type": "integer",
    "read_mode": "get"
  },
  {
    "name": "System Name",
    "address": "1.3.6.1.2.1.1.5.0",
    "data_type": "string",
    "read_mode": "get"
  },
  {
    "name": "Interface Speeds",
    "address": "1.3.6.1.2.1.2.2.1.5",
    "read_mode": "walk"
  }
]
```

## Register Configuration Fields (Modbus)

When adding or editing a register, the following fields are available:

| Field              | Required | Default       | Description                                                                                                      |
|--------------------|----------|---------------|------------------------------------------------------------------------------------------------------------------|
| **name**           | Yes      | -             | Human-readable name for the entity                                                                               |
| **address**        | Yes      | -             | Modbus register address (0–65535)                                                                                |
| **data_type**      | Yes      | `uint16`      | How to decode the value: `uint16`, `int16`, `uint32`, `int32`, `float32`, `uint64`, `int64`, `string`              |
| **size**           | No       | `1`           | Number of registers. Only used for `string` (2 characters per register); other types have a fixed size          |
| **register_type**  | Yes      | `input`       | Function code: `auto`, `holding`, `input`, `coil`, `discrete`                                                    |
| **rw**             | Yes      | `read`        | Entity type: `read` (sensor), `write` (number), `rw` (both)                                                       |
| **unit**           | No       | -             | Unit of measurement (e.g., "V", "A", "W")                                                                        |
| **scale**          | No       | `1.0`         | Multiplier applied after decoding (`value × scale + offset`)                                                     |
| **offset**         | No       | `0.0`         | Additive offset after scaling                                                                                    |
| **options**        | No       | -             | JSON mapping for select/dropdown entity (e.g., `{"0": "Off", "1": "Heat", "2": "Cool"}`)                         |
| **switch_options** | No       | -             | Creates a switch instead of select for 2-state values (e.g., `{"on_value": "1", "off_value": "0"}`)              |
| **byte_order**     | No       | `big`         | Byte order within each word (big/little)                                                                         |
| **word_order**     | No       | `big`         | Order of the 16-bit words (big/little) for multi-register values                                                 |
| **format**         | No       | -             | Display format: `{value}` (e.g. `{value:.1f} V`), `{d}d {h}h {m}m {s}s` for seconds, `{upper}` / `{lower}` for text |
| **min**            | No       | fits data type | Minimum value for writeable number entities (empty: the lowest value the data type allows)                       |
| **max**            | No       | fits data type | Maximum value for writeable number entities (empty: the highest value the data type allows)                      |
| **step**           | No       | `1` / `0.1`   | Step size for number entity adjustments (0.1 for `float32`)                                                      |

Entity names must be unique per device: an entity's value is looked up by its name.

### Quick Tips for Common Use Cases
- **Voltages/Currents**: `data_type = "uint16"`, `scale = 0.1` or `0.01`, unit "V"/"A"
- **Power**: Often `uint32` or `float32` with appropriate scaling
- **Status bits**: Use `coil`/`discrete` + `options` JSON for friendly names
- **On/Off toggle**: Use `switch_options` for a simple switch instead of a dropdown:
  ```json
  {"name": "Pump", "address": 100, "rw": "rw", "switch_options": {"on_value": "1", "off_value": "0"}}
  ```

## Why Choose Protocol Wizard?

- **No more YAML hell** — perfect for devices with poor documentation
- **Fast iteration** — test registers live, then save only what you need
- **Beginner-friendly** yet powerful for advanced users
- **Full control** — bit-level access, custom scaling, endianness, raw mode

## Roadmap & Planned Features
- More **Templates for common devices**: More templates pre-loaded with the integration
- KNX

## Support & Feedback

This integration is under active development. Found a bug? Have a feature request?

→ Open an issue on GitHub: https://github.com/partach/protocol_wizard/issues

Contributions welcome!

### Discussion
Join the conversation: [GitHub Discussions](https://github.com/partach/protocol_wizard/discussions)

### Changelog
See [CHANGELOG.md](https://github.com/partach/protocol_wizard/blob/main/CHANGELOG.md)

### Support Development
If you find Protocol Wizard useful, consider buying me a coffee! ☕

[![Donate](https://img.shields.io/badge/Donate-PayPal-green.svg?style=flat-square)](https://paypal.me/therealbean)

---

**Made with ❤️ for the Home Assistant community**
