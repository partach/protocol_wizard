## Changelog

### [Unreleased] - Change the address of an existing hub
- New "Reconfigure" option for every hub: change the IP address, port, serial port or login without adding the hub again. Devices, entities and their history are kept
- The new connection is tested first; if the test fails nothing is changed
- Hubs that are named after their address (SNMP, MQTT, BACnet) get the new address in their name, unless you renamed them

### [0.7.8] - Bug and security fixes
Please check after updating
- Modbus entities with word order "little" show different values: the setting was ignored before and now works
- Offline devices show "unavailable" instead of "unknown"; check automations that test for "unknown"
- Users who are not administrators can no longer call the services, also not through a script they start themselves. Automations keep working
- Writable BACnet binary objects are now a switch instead of a number
- Format strings with anything other than the supported placeholders are ignored

Security
- The services (read/write register, SNMP, MQTT, BACnet, add entity) can only be called by administrators and automations, and now validate their input
- Format strings are restricted to `{value}`, `{d} {h} {m} {s}`, `{upper}` and `{lower}`; anything else is ignored
- The card no longer loads its Lit library from a CDN: it is shipped with the integration (`lit.min.js`)
- MQTT: optional TLS; publishing to wildcard topics is refused; every hub uses its own client ID
- pymodbus / Home Assistant log levels are no longer changed globally

Fixes
- Changes made in the options (entities, slaves, templates, update interval) were sometimes not saved or not applied
- When a device is offline its entities become "unavailable" instead of "unknown"; an offline device no longer blocks start-up
- Modbus: word order "little" was ignored, `string` registers, negative `int16` writes, UDP (ran as TCP), register type `auto` (entity ended up on the wrong platform after a restart), baud rates up to 115200, slave ID 0-255, a silent slave no longer disconnects the other slaves on the same bus
- Modbus: writable numbers are no longer limited to 0-100 by default; the limits follow the data type
- SNMP: writing to vendor OIDs (typed values), reading a single value through the service/card, missing OIDs no longer show an error text as value
- BACnet: several hubs can share the BACnet/IP port, a refused write is reported as failed, an error reply from a device no longer breaks the update, the connection test during setup is released again, writable binary objects become a switch
- MQTT: scale/offset, QoS and retain of an entity are used, unused subscriptions are removed, JSON payloads on normal topics, a wrong password fails quickly
- Card: BACnet errors are shown, a failed read no longer offers "Create entity", detected Modbus register type is used
- Entity names must be unique per device (they showed each other's value); optional fields can be emptied again when editing
- Missing texts for errors and messages in the configuration dialogs
- Browsers load the new card after an update without clearing the cache (the version is part of the card's URL)

### [0.7.7] - Duplicate dashboard resource fix
- Fixes a second card resource being added on every restart with HA 2026.11, where the Marketplace moves `/hacsfiles/...` to `/local/community/...`
- Duplicates left behind by earlier versions are now cleaned up automatically on restart
- Card registers under `/local/community/`, which works with and without HACS/Marketplace
- No more "protocol_wizard-card has already been used" errors in the browser console
- Silenced the `async_get_device` deprecation warning from HA 2026.11
- Thanks to @user45876 for the detailed report (#82)

### [0.7.4] - Ehanced Template Handling
- if you come from 0.7.0 or before: Needs re-install of your devices (should be less painfull then it sounds)
- fixes for drop down / options
- Bacnet working
  
### [0.7.3] - Ehanced Template Handling
- Needs re-install of your devices (should be less painfull then it sounds)
     - Make sure you export your exotic device to a template if you have not done so first!
- Multimaster for modbus serial should now be functional.
- Better hub and multi-device setup for Modbus
- Ground work for adding BACNET. Partly functional atm.

### [0.7.0] - Ehanced Template Handling
- User specific template can be chosen and store separately
- User templates will not be deleted at update (are stored elsewhere)
- Ability to delete User Template
- Poplular language files added
 
### [0.6.0] - MQTT added
- Adding MQTT protocol support
- Includes full read / write with card
  
### [0.5.0] - Entity creation from card
- Adds ability to create entity right from the card after successfull read
- Adds protocol settings attribute to sensors (great for debugging)
- browser cache needs to be emptied for card updates (CTRL-SHIFT-R in browser window)

### [0.4.8] - Nr entity error message fix

### [0.4.7] - Bug in selecting Device_class, state_class, entity_class
- Also bug in translation file (json doet allow braces character)
  
### [0.4.6] - Device_class, state_class and icon
- Added support in integration and template for device_class, state_class and icon
- Update some templates with device_class, state_class and icons
- Added 'detele all' option to delete all entities

### [0.4.5] - Template export added
- Template export function

### [0.4.4] - Small fix
- Fix for first issue for new installs
  
### [0.4.3] - About templates...
- Installation via template possible
- Added several base templates

### [0.4.1] - Update
- Error in en.json
- wrong card version
  
### [0.4.0] - Stable release
- SNMP and Modbus now fully support also in card and templates
- several bugs fixed
- More hardening of non happy flows.

### [0.3.0] - Public Release
- Tried and tested

### [0.2.1] - Device tamplates and other Major additions
- Added format strings
  
### [0.2.0] - Device tamplates and other Major additions
- Fully tested and working Modbus and SNMP support
- Many improvements
- Ready for addtional protocols
  
### [0.1.1] - Device tamplates and other Major additions
- Add SNMP in framework
- rework Modbus
  
### [0.1.0] - Early release
- Architecture setup
