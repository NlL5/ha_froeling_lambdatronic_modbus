# Froeling Lambdatronic Modbus

Home Assistant integration for Fröling Lambdatronic heating systems via Modbus. Currently supports Modbus TCP via a Serial‑to‑Ethernet bridge.

## 🚀 Features

With this integration, you can:

- Read real-time sensor data from your Fröling system (temperatures, states, pump speeds, consumption, etc.).
- Monitor boiler operation (e.g., Kesselzustand, Anlagenzustand).
- Configure parameters via writable Number entities, using input boxes.
- Control modes via Select entities (e.g., HK01/HK02 Betriebsart with Aus/Automatik/Extraheizen/Absenken/Dauerabsenken/Partybetrieb).
- Inspect the boiler error buffers.

---

## 💻 Requirements

You need a Modbus-to-TCP device. This integration has been tested with the Waveshare RS232/RS485 to Ethernet Converter; other Serial-to-Ethernet adapters should work.

The integration uses Home Assistant's built-in Modbus connection manager, so integrations configured with the same TCP connection can share and serialize access to the device.

> ⚠️ **Important – RS232 & Nullmodem cable required**
>
> Fröling Lambdatronic systems communicate via **Modbus RTU over RS232** on **COM2**.
>
> - ❌ **RS485-only adapters will NOT work**
> - ✔ You must use an **RS232-capable Serial-to-Ethernet converter**
> - 🔁 A **nullmodem (crossed) RS232 cable** is required (direct / straight RS232 cables will not work)

### 🔧 Enabling Modbus RTU on the Boiler

To enable Modbus RTU on your Fröling boiler:

1. Click the user icon and enter code `-7`.
2. Adjust the following settings:
   - **Settings > General Settings > MODBUS Settings > Modbus Protokoll RTU** → `Set to 1`
   - **Settings > General Settings > MODBUS Settings > Use Modbus Protokoll 2014** → `Yes`
   - **Settings > General Settings > MODBUS Settings > Use COM2 as MODBUS Interface** → `Yes`

---

## 🛠️ Hardware Setup

Use a Serial-to-Ethernet converter between the boiler’s COM2 and your network.

### Example 1: Waveshare RS232/RS485 to Ethernet Converter

- Converter connected via RS232 to COM2 on the boiler.
- Example configuration screenshot:

  ![Waveshare RS232/RS485 to Ethernet Converter configuration](docs/image.png)

### Example 2: Waveshare RS232/485/422 TO POE ETH (B) Converter

- Converter connected via RS232 to COM2 on the boiler.
- Example configuration screenshot:

  ![Waveshare RS232/485/422 TO POE ETH (B) configuration](docs/Waveshare_RS232_485_422_TO_POE_ETH_B.png)

Other Serial-to-Ethernet converters should also work.

If you're looking for a way to power your Serial Ethernet converter directly from your Fröling board, check this out:
[Power Supply](docs/power_supply.md)

---

## 📦 Installation

### HACS (recommended)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=GyroGearl00se&repository=ha_froeling_lambdatronic_modbus&category=Dashboard)

- Ensure [HACS](https://hacs.xyz/) is installed.
- Search for “Froeling Lambdatronic Modbus” and install.
- Restart Home Assistant.

### Manual

- Download the latest release from: https://github.com/GyroGearl00se/ha_froeling_lambdatronic_modbus/releases
- Copy custom_components/froeling_lambdatronic_modbus into your Home Assistant custom_components folder.
- Restart Home Assistant.
- Add the integration via the Home Assistant UI.

---

## 🛠️ Setup

1. Settings → Integrations → “+ Add Integration”.
2. Select “Froeling Lambdatronic Modbus”.
3. Fill out the form:
   - Device name (Default: Froeling)
   - Hostname/IP of your Modbus TCP device
   - Port (Default: 502)
   - Update Interval (Default: 60s)
   - Select installed components on your unit:
     - Kessel (Boiler)
     - Fehlerpuffer (Error Buffer)
     - Boiler 01 (DHW Boiler)
     - Heizkreis 01 (Heating Circuit)
     - Heizkreis 02 (Heating Circuit)
     - Austragung (Feed System)
     - Puffer 01 (Buffer)
     - Zirkulationspumpe (Circulation Pump)
     - Zweitkessel (Second Boiler)
4. Submit and wait for entities to appear.

---

## 📊 Entities Overview

- Sensors:
  - Temperatures (e.g., Kesseltemperatur, Abgastemperatur, HK Vorlauf), loads, consumption, etc.
- Text Sensors:
  - Anlagenzustand, Kesselzustand (mapped from numeric states).
  - Boiler error buffers (20 slots)
- Numbers:
  - Writable setpoints and parameters (e.g., Kessel_Solltemperatur).
  - Proper step sizes and input box UI.
- Selects:
  - Betriebsart for heating circuits (e.g., HK01/HK02), options: Aus, Automatik, Extraheizen, Absenken, Dauerabsenken, Partybetrieb.

## 🎛️ Remote control (Kesselfernsteuerung)

The Lambdatronic accepts setpoints for heating circuits and hot water tanks in the registers 48001–48046. Writing any of them switches **all** installed circuits and tanks to these setpoints, and the controller returns to its own regulation two minutes after the last write.

The integration takes care of both: it rewrites the setpoints every 60 seconds while anything is overridden, and it sends values that mimic the normal behaviour for every circuit and tank you did not override. So you can, for example, charge the hot water tank with surplus solar power while the heating circuits keep running as usual.

Entities per installed heating circuit and tank:

- `select` **HK*n* Fernsteuerung**: Automatik / Vorlauf fest / Aus, plus a number for the fixed flow temperature
- `select` **Boiler *n* Fernsteuerung**: Automatik / Laden / Nicht laden, plus a number for the target temperature
- `button` **Boiler *n* einmal laden**: charges the tank once to the target temperature, then returns to Automatik (at the latest after 4 hours). It is refused with a message if the tank is already warm enough or too warm to start a charge (see below).
- `binary_sensor` **Fernsteuerung aktiv**: on while the integration keeps the override alive; attributes show the last write, when the controller drops it and the phases of the circuits on Automatik

For automations there is one action:

```yaml
action: froeling_lambdatronic_modbus.charge_once
target:
  entity_id: button.froeling_boiler_1_einmal_laden
data:
  target_temperature: 60
```

How circuits and tanks on Automatik are mimicked while the override runs:

- Heating circuits keep what they did under the controller's own regulation: heating with the heating curve, setback (curve minus the setback reduction) or idle. The controller ignores the time program during an override, so the integration pauses the override once an hour for about four to five minutes and reads the phases again once the controller's setpoints are steady. A change of the time program therefore applies with up to one hour delay. There is no pause while no circuit is on Automatik, and none within 10 minutes after a change.
- The outside temperature heating limit, which the controller ignores during an override, is applied by the integration.
- Hot water tanks are charged by their desired temperature and reload hysteresis, but without the charging time windows.

Limits of the controller: the override accepts tank setpoints up to 65 °C, and a charge only starts below setpoint − (desired − reload below), e.g. below 65 − (56 − 48) = 57 °C. A warmer tank cannot be charged further by the override.

The existing entities for the registers 48001–48046 now use the same mechanism, so their values no longer expire after two minutes. They stay in effect until the circuit or tank is set back to Automatik with its Fernsteuerung select. The operating mode (Betriebsart, 48047+) is a persistent setting and is not affected.

## 🧩 Visualization

- Lovelace: Checkout the Fröling Card (HACS): https://github.com/GyroGearl00se/lovelace-froeling-card
- Example:
  ![image](https://github.com/user-attachments/assets/077fbc1d-9ca0-475b-b266-77067cb2650f)

## 🧡 Contributing

Contributions are welcome!

1. **[Fork this repository](https://docs.github.com/en/get-started/quickstart/fork-a-repo).**
2. Make changes within your fork.
3. **[Create a pull request](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/proposing-changes-to-your-work-with-pull-requests/creating-a-pull-request).**

I’ll do my best to review and merge contributions.

---

## Disclaimer

This project is not affiliated with or endorsed by Fröling. All trademarks are property of their respective owners.
