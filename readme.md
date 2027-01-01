# EKZ Dynamic Tariffs

<!-- ha-marketplace:exclude-start -->
[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=schmidtfx&repository=ekz-tariffs&category=integration)
![GitHub Release](https://img.shields.io/github/v/release/schmidtfx/ekz-tariffs)
![GitHub License](https://img.shields.io/github/license/schmidtfx/ekz-tariffs)
<!-- ha-marketplace:exclude-end -->

The **EKZ Dynamic Tariffs** integration connects Home Assistant to the tariff API of **EKZ (Elektrizitätswerke des Kantons Zürich)**, a Swiss electricity utility. It retrieves 15-minute electricity consumption and solar feed-in prices for today and tomorrow, exposing them as sensors, binary sensors, a calendar, and buttons so you can monitor electricity costs and shift energy consumption to the cheapest hours.

## Use Cases

- **EV charging**: Automatically start charging your electric vehicle during the cheapest 2-hour or 4-hour consecutive window of the day.
- **Heat pump & hot water scheduling**: Boost thermal storage during the cheapest 25% of hours and pause during the most expensive peak hours.
- **Home battery optimization**: Charge batteries from the grid when prices drop and discharge during high-price windows.
- **Smart appliances**: Schedule dishwashers, washing machines, and dryers using the `Lowest 2h/4h window` or `In cheapest window` binary sensors.
- **Solar PV feed-in monitoring**: Track your 15-minute solar feed-in remuneration (`Einspeisevergütung`) alongside consumption prices.

## Supported Tariffs & Scope

This integration works exclusively for electricity tariffs published by **EKZ (Switzerland)** via `api.tariffs.ekz.ch`:

- **Public API (no login required)**:
  - Dynamic 2027 regional clusters: `400D1`, `400D2`, `400D3`, `400D4` (check your cluster in the [myEKZ portal](https://www.ekz.ch/de/privatkunden/service/meinekz/meinekz-oeffnen.html))
  - EKZ Einsiedeln dynamic tariff: `400D_E`
  - Standard & commercial tariffs: `400F`, `400ST`, `400WP`, `400L`, `400LS`, `16L`, `16LS`
  - Legacy `400D`: Expired on 2026-12-31 in the EKZ supply area; still selectable for existing entries so you can migrate cleanly (a repair issue warns you to switch to `400D1`–`400D4` or `400D_E`).
- **Customer Account (OAuth)**:
  - Personalized tariffs for any **myEKZ** customer account with approved OAuth credentials (both **Confidential** and **Public / PKCE** clients).
- **Not supported**: Utilities other than EKZ.

<!-- ha-marketplace:exclude-start -->
## Installation

### Home Assistant Marketplace (Recommended — Home Assistant 2026.11+)

This integration is listed in the official Home Assistant Marketplace catalog:

1. Click the badge at the top of this page, or open **Settings** → **Marketplace** in Home Assistant.
2. Search for **EKZ Dynamic Tariffs**.
3. Click **Install**.
4. Because this integration uses a UI config flow, it loads immediately on a first install — no restart is needed before adding it under **Settings** → **Devices & services**. (Updates and removals still require a restart.)

### HACS (Home Assistant 2026.6 – 2026.10)

On Home Assistant versions prior to 2026.11, install **EKZ Dynamic Tariffs** from the HACS default store and restart Home Assistant.

### Manual Installation

1. Open your Home Assistant configuration directory (the folder containing `configuration.yaml`).
2. Create a `custom_components` folder if it does not exist.
3. Copy `custom_components/ekz_tariffs/` from this repository into `custom_components/ekz_tariffs/`.
4. Restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Configuration

Configuration is done through the Home Assistant UI.

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=ekz_tariffs)

Or manually: go to **Settings** → **Devices & services**, click **+ Add integration**, and search for **EKZ Dynamic Tariffs**.

### Setup Parameters

When adding the integration, you choose an authentication method:

| Parameter | Auth Method | Required | Default | Description |
| :-------- | :---------- | :------- | :------ | :---------- |
| `auth_type` | Both | Yes | `public` | Choose **Public API** (select tariff manually) or **Customer Account (OAuth)** (personalized tariffs). |
| `tariff_name` | Public API | Yes | `400F` | Tariff plan (`400D1`–`400D4`, `400D_E`, `400F`, `400ST`, `400WP`, `400L`, `400LS`, `16L`, `16LS`, or legacy `400D`). |
| `include_vat` | Both | No | `false` | Add Swiss VAT (8.1%) to consumption prices. Feed-in prices always exclude VAT. |
| `regional_fee` | Public API | No | `none` | Regional fee surcharge (`none`, `regional_fees_lt500MWh_ZH`, `regional_fees_gt500MWh_ZH`, `regional_fees_Menzingen`, `regional_fees_Einsiedeln`). |
| `regional_fee` | OAuth | No | `false` | Boolean toggle to include the regional fees returned by EKZ for your metering point. |
| `oauth_client_type` | OAuth | Yes | `confidential` | Choose **Confidential** (Client ID + Client Secret via Application Credentials) or **Public / PKCE** (Client ID only). |
| `client_id` | OAuth (PKCE) | Yes | — | Public OAuth Client ID issued by EKZ (no secret required). |

The Public API flow tests connectivity to EKZ before creating the entry.

> **2027 400D regional clusters:** `400D` expired on 2026-12-31 in the EKZ service area and was replaced by four regional clusters (`400D1`–`400D4`, visible in the myEKZ portal; EKZ Einsiedeln uses `400D_E`). Existing Public API users can switch their tariff via **Reconfigure** or **Configure** without removing the integration. OAuth users are switched automatically.

### Customer Account (OAuth) Setup

**Prerequisites:**
- An active **myEKZ** customer account.
- OAuth credentials issued by EKZ (Client ID, and Client Secret if EKZ issued a confidential client).

📖 **[Complete OAuth Setup Guide](OAUTH_SETUP.md)** — Detailed architecture, PKCE details, API reference, and OAuth troubleshooting.

**Quick Start:**

1. **Request OAuth Credentials from EKZ**:
   - Submit EKZ's [official EMS request form](https://forms.office.com/Pages/ResponsePage.aspx?id=XqcHk8gVZkSibazU0UTTpczKnf9BpR1ErQgdpIRN1u1UNThURkhZTjI1TjhLV1pLUzJNR1M2OThWTiQlQCN0PWcu&r12784a0e65bd412da19fd29d26f2e4fc=https%3A%2F%2F).
   - Provide the redirect URI: `https://my.home-assistant.io/redirect/oauth`.
2. **Confidential Clients — Add Application Credentials**:
   - Go to **Settings** → **Devices & services** → **Application Credentials**, click **+ Add application credential**, select **EKZ Dynamic Tariffs**, and enter your Client ID and Client Secret.
   - *Public / PKCE clients (Client ID only):* skip this step; the setup flow will ask for your Client ID directly.
3. **Add the Integration**:
   - Choose **Customer Account (OAuth - personalized tariffs)**, select your client type, authorize with your myEKZ account, and complete the one-time EMS linking step.

### Options & Reconfiguration

You can adjust settings at any time without removing the integration (preserving entity customizations and history):

- **Reconfigure** (**Settings** → **Devices & services** → **EKZ Dynamic Tariffs** → ⋮ → **Reconfigure**): Change `tariff_name` (validated against EKZ before saving), `include_vat`, `regional_fee`, or (for PKCE OAuth entries) `client_id`.
- **Configure / Options** (**Settings** → **Devices & services** → **EKZ Dynamic Tariffs** → **Configure**): Adjust `tariff_name` (Public API), `include_vat`, and `regional_fee`.

## Data Updates

- **Scheduled fetch**: Tariffs are fetched once daily at **18:30 local time** (EKZ typically publishes next-day prices by 18:00).
- **Automatic retry**: Every **15 minutes**, the integration checks whether the previous fetch failed, today's slots have gaps, or (after 18:30) tomorrow's slots are still missing, and automatically retries until the schedule is complete.
- **Offline cache**: Fetched tariff slots and the publication timestamp are persisted locally in Home Assistant storage and restored immediately on startup.
- **Exact boundary updates**: Sensors and binary sensors update at exact 15-minute price boundaries, hourly boundaries, window boundaries, and local midnight without unnecessary polling.

## Supported Functionality

### Sensors

| Sensor | Unit / Device Class | Category | Enabled by Default | Description |
| :----- | :------------------ | :------- | :----------------- | :---------- |
| Current price | `CHF/kWh` | Primary | ✅ | Current electricity consumption price, plus `raw_today` and `raw_tomorrow` 15-minute arrays |
| Feed-in price | `CHF/kWh` | Primary | ✅ | Current solar feed-in price (always excl. VAT) with full `schedule` attribute |
| Next change | Timestamp | Diagnostic | ✅ | Timestamp of the next price change |
| Average price today | `CHF/kWh` | Primary | ✅ | Time-weighted average price for today with min/max timestamps, median, and quartiles |
| Average price tomorrow | `CHF/kWh` | Primary | ❌ | Time-weighted average price for tomorrow with statistics |
| Lowest 2h / 4h window today | `CHF/kWh` | Primary | ❌ | Average price and start/end times of the cheapest 2h or 4h consecutive window today |
| Lowest 2h / 4h window tomorrow | `CHF/kWh` | Primary | ❌ | Average price and start/end times of the cheapest 2h or 4h consecutive window tomorrow |
| Highest 2h / 4h window today | `CHF/kWh` | Primary | ❌ | Average price and start/end times of the most expensive 2h or 4h consecutive window today |
| Highest 2h / 4h window tomorrow | `CHF/kWh` | Primary | ❌ | Average price and start/end times of the most expensive 2h or 4h consecutive window tomorrow |
| EMS linking URL* | Enum | Diagnostic | ❌ | OAuth only: EMS link state (`link_required`, `link_unavailable`, `linked`) and `linking_url` attribute |

### Binary Sensors

| Binary Sensor | Device Class | Category | Enabled by Default | Description |
| :------------ | :----------- | :------- | :----------------- | :---------- |
| Cheapest 10% / 25% / 50% hours today | — | Primary | ❌ | `ON` when the current hour is in the cheapest X% of hours today |
| Most expensive 10% / 25% hours today | — | Primary | ❌ | `ON` when the current hour is in the most expensive X% of hours today |
| In cheapest 2h / 4h window today | — | Primary | ❌ | `ON` while currently inside today's cheapest consecutive 2h or 4h window |
| In most expensive 2h / 4h window today | — | Primary | ❌ | `ON` while currently inside today's most expensive consecutive 2h or 4h window |
| VAT included | — | Diagnostic | ❌ | `ON` if Swiss VAT (8.1%) is included in consumption prices |
| EMS link status* | Connectivity | Diagnostic | ✅ | OAuth only: `ON` when EMS link is established, `OFF` when linking is required or unavailable |

### Calendar

- **EKZ Tariffs** (`calendar.<device>_ekz_tariffs`): Exposes fused contiguous price blocks as calendar events and fires `ekz_tariffs_event` (`type: tariff_start`) on the Home Assistant event bus whenever a new price block starts (with `entry_id`, `start`, `end`, `price_chf_per_kwh`, and optional `tariff_name`).

### Buttons

| Button | Category | Enabled by Default | Description |
| :----- | :------- | :----------------- | :---------- |
| Refresh tariffs | Config | ✅ | Immediately fetches the latest tariffs from EKZ |
| Check EMS link status* | Config | ✅ | OAuth only: Checks EMS linking status and updates the EMS sensors |

*\*Only created for OAuth entries.*

### Diagnostics & Repair Issues

- **Diagnostics**: Download a redacted diagnostics report (with OAuth tokens, account IDs, client IDs, EMS instance IDs, and linking URLs redacted) from **Settings** → **Devices & services** → **EKZ Dynamic Tariffs** → ⋮ → **Download diagnostics**.
- **Repair Issues**:
  - Automatically alerts you under **Settings** → **System** → **Repairs** if a Public API entry is still configured with the expired `400D` tariff, and clears once switched to a 2027 regional cluster.
  - Automatically alerts you under **Settings** → **System** → **Repairs** when an OAuth entry requires EMS linking (directing you to the `linking_url` attribute of the EMS link status entity, keeping tokens out of diagnostics), and clears once linking is established.
- **Automatic Reauthentication**: When an EKZ OAuth refresh token expires or is revoked, Home Assistant automatically prompts you to reauthenticate from the UI without losing entities or history.

> [!NOTE]
> **Upgrading from v0.8.0 or earlier (Entity ID change):** The 11 binary sensors (quantile hours, consecutive windows, `vat_included`, and `ems_link_status`) were moved from the `sensor` platform to the `binary_sensor` platform. On startup, the integration automatically transfers existing registry settings (enabled/disabled state, custom names, icons, areas, labels, aliases, and object IDs) to `binary_sensor.*` and removes the obsolete `sensor.*` entries. If you had automations, scripts, or dashboards referencing the old `sensor.*` entity IDs, update the prefix from `sensor.` to `binary_sensor.`.

### Raw Price Arrays & Sensor Attributes

`sensor.<device>_current_price` exposes `raw_today` and `raw_tomorrow` as plain lists of 15-minute prices indexed from local midnight (`00:00 + i * 15min`), plus `publication_timestamp`, `schedule_date`, `next_change`, `slot_start`, `slot_end`, and (for Public API) `tariff_name`:

```yaml
publication_timestamp: '2026-10-28T18:30:12+01:00'
raw_today: [0.21195, 0.20723, 0.20677, ...]
raw_tomorrow: [null, null, null, ...]
```

- **Unpublished slots are `null`.** Filter on `typeof v === "number"` before plotting or averaging.
- **DST days are not 96 entries.** Spring-forward days have 92 entries and fall-back days have 100 entries.
- `raw_today`, `raw_tomorrow`, and feed-in `schedule` are excluded from the Home Assistant recorder to prevent database bloat.

`sensor.<device>_average_price_today` (and `..._tomorrow`) also expose `day`, `min_price_chf_per_kwh`, `min_price_start`, `min_price_end`, `max_price_chf_per_kwh`, `max_price_start`, `max_price_end`, `median_price_chf_per_kwh`, `q25_price_chf_per_kwh`, `q75_price_chf_per_kwh`, `slots_count`, and `covered_minutes`.

## Actions

| Action | Description | Parameters |
| :----- | :---------- | :--------- |
| `ekz_tariffs.refresh` | Fetch EKZ tariffs now and update calendar and sensors | `entry_id` (optional) |
| `ekz_tariffs.check_ems_link_status` | Check EMS linking status for OAuth entries | `entry_id` (optional) |

### `ekz_tariffs.refresh`

```yaml
action: ekz_tariffs.refresh
data:
  entry_id: "a1b2c3d4e5f6g7h8i9j0" # optional; omit to refresh all loaded entries
```

### `ekz_tariffs.check_ems_link_status`

```yaml
action: ekz_tariffs.check_ems_link_status
data:
  entry_id: "a1b2c3d4e5f6g7h8i9j0" # optional; omit to check all loaded OAuth entries
```

## Examples

### Start EV Charging During the Cheapest 4-Hour Window

First enable `binary_sensor.ekz_tariff_400d1_in_cheapest_4h_window_today` in the entity settings, then add an automation:

```yaml
alias: Charge EV during cheapest 4h window
triggers:
  - trigger: state
    entity_id: binary_sensor.ekz_tariff_400d1_in_cheapest_4h_window_today
actions:
  - choose:
      - conditions:
          - condition: state
            entity_id: binary_sensor.ekz_tariff_400d1_in_cheapest_4h_window_today
            state: "on"
        sequence:
          - action: switch.turn_on
            target:
              entity_id: switch.ev_charger
      - conditions:
          - condition: state
            entity_id: binary_sensor.ekz_tariff_400d1_in_cheapest_4h_window_today
            state: "off"
        sequence:
          - action: switch.turn_off
            target:
              entity_id: switch.ev_charger
```

### Notify When Electricity Price Drops Below a Threshold

```yaml
alias: Notify on cheap EKZ electricity
triggers:
  - trigger: numeric_state
    entity_id: sensor.ekz_tariff_400d1_current_price
    below: 0.15
actions:
  - action: notify.mobile_app_phone
    data:
      title: Cheap electricity right now
      message: >-
        EKZ price is {{ states('sensor.ekz_tariff_400d1_current_price') }} CHF/kWh
        until {{ state_attr('sensor.ekz_tariff_400d1_current_price', 'slot_end') }}.
```

### Plot Today and Tomorrow Prices with ApexCharts Card

Example [apexcharts-card](https://github.com/RomRider/apexcharts-card) configuration:

```yaml
type: custom:apexcharts-card
graph_span: 48h
span:
  start: day
header:
  show: true
  title: EKZ Dynamic Prices
series:
  - entity: sensor.ekz_tariff_400d1_current_price
    type: column
    data_generator: |
      const midnight = new Date(); midnight.setHours(0,0,0,0);
      const slot = 15 * 60 * 1000;
      const today = entity.attributes.raw_today || [];
      const tomorrow = entity.attributes.raw_tomorrow || [];
      const out = [];
      today.forEach((v, i) => {
        if (typeof v === "number") out.push([midnight.getTime() + i * slot, v]);
      });
      const t0 = midnight.getTime() + today.length * slot;
      tomorrow.forEach((v, i) => {
        if (typeof v === "number") out.push([t0 + i * slot, v]);
      });
      return out;
```

## Known Limitations

- **Publication time**: EKZ publishes next-day tariffs around 18:00 local time. Before publication, tomorrow's sensors report `unknown` and `raw_tomorrow` contains `null` entries.
- **OAuth token lifetime**: EKZ OAuth refresh tokens expire after 30 days or 10 refresh uses. When this occurs, Home Assistant prompts you to reauthenticate from the UI.
- **Manual EMS linking**: First-time OAuth setup requires opening the EKZ linking URL in your browser to approve your metering point.
- **Feed-in VAT**: Feed-in compensation (`sensor.*_feed_in_price`) is always reported without VAT (`exkl. MWST`), even when `include_vat` is enabled.
- **Recorder exclusions**: `raw_today`, `raw_tomorrow`, and feed-in `schedule` are excluded from the Home Assistant recorder and are therefore only available on the current state, not in historical recorder data.

## Troubleshooting

### Entities Show `unavailable`

- Verify your Home Assistant instance can reach `https://api.tariffs.ekz.ch/v2/tariffs` (or `/v1/tariffs`, used automatically as fallback until EKZ API v2 is enabled).
- If EKZ's API experiences a temporary outage, the integration retries automatically every 15 minutes and recovers once EKZ responds again.
- You can also press the **Refresh tariffs** button or run the `ekz_tariffs.refresh` action to retry immediately.

### Tomorrow's Prices Are Missing (`unknown` / `null`)

- EKZ publishes tomorrow's tariffs around 18:00 local time; the integration fetches them at 18:30 and retries every 15 minutes if still incomplete.

### Warning About Expired `400D` Tariff

- `400D` expired on 2026-12-31. Check your 2027 regional cluster (`400D1`–`400D4`, or `400D_E` for Einsiedeln) in the myEKZ portal, then open **Settings** → **Devices & services** → **EKZ Dynamic Tariffs** → ⋮ → **Reconfigure** and select your new cluster.

### OAuth Authentication Expired

- If your EKZ refresh token expires or is revoked, Home Assistant creates a **Reconfigure / Reauthenticate** prompt on the **EKZ Dynamic Tariffs** card under **Settings** → **Devices & services**. Click it to sign in again without deleting the integration.

### EMS Linking Required (OAuth)

- When **Settings** → **System** → **Repairs** reports that EMS linking is required, inspect the `linking_url` attribute on `binary_sensor.<device>_ems_link_status` (or `sensor.<device>_ems_linking_url`), open that URL to approve the link in myEKZ, and then press **Check EMS link status**.

### Debug Logging & Diagnostics

To collect logs for a bug report, add the following to `configuration.yaml` (or enable debug logging on the integration card in the UI):

```yaml
logger:
  default: info
  logs:
    custom_components.ekz_tariffs: debug
```

You can also download a redacted diagnostics file via **Settings** → **Devices & services** → **EKZ Dynamic Tariffs** → ⋮ → **Download diagnostics** and attach it to a [GitHub issue](https://github.com/schmidtfx/ekz-tariffs/issues).

## Removing the Integration

1. Go to **Settings** → **Devices & services** and select **EKZ Dynamic Tariffs**.
2. Click the three-dot menu (⋮) on the entry you want to remove and select **Delete**.
3. *(OAuth confidential clients only)* If you no longer need the credentials, go to **Settings** → **Devices & services** → **Application Credentials** and delete the **EKZ Dynamic Tariffs** entry.
4. *(Optional)* To uninstall the custom integration code, open **Settings** → **Marketplace**, select **EKZ Dynamic Tariffs**, click **Remove**, and restart Home Assistant.
