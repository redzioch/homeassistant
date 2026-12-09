# Tronity Integration for Home Assistant

The Tronity Integration is a custom integration developed for Home Assistant, designed to enable you to monitor and 
utilize the data provided by Tronity. By integrating Tronity with Home Assistant, you can easily monitor your vehicle's 
data and create automations based on it.

## Installation

#### HACS Installation Way
1. Open HACS
2. Select Integrations, then select the 3-dots in the upper-right corner, then select Custom Repositories.
3. Put the Reposity URL in the Repository field, then select Integration in the Category dropdown list and click Add.
4. Now you can search for Tronity in HACS and install it
5. After the installation you need to restart Home Assistent
6. Now you can skip Configuration and proceed with Usage

#### Normalway
1. Download or clone the Tronity Integration to your local machine.
2. Navigate to the custom_components directory in your Home Assistant installation directory.
3. Create a new directory called tronity.
4. Copy the files from the downloaded Tronity Integration to the tronity directory.
5. Restart Home Assistant.

## Configuration

This integration is configured via Home Assistant UI (Config Flow).

1. Open Settings > Devices & Services.
2. Click Add Integration.
3. Search for Tronity and select it.
4. Enter your Tronity Client ID, Client Secret, and Vehicle ID.

No configuration in configuration.yaml is required.

## Usage

1. Navigate to the Setting section and click on Devices & Services.
2. Click on the Add Integration button.
3. Search for Tronity and select it.
4. In order to complete the integration setup, you will need to provide your Tronity client ID, Client Secret, and Vehicle ID. You can find this information on the Tronity Platform website: https://app.tronity.tech/.
5. Once the integration is set up, you can add Tronity sensors to your Home Assistant dashboard to monitor your vehicle's data.

### Setting up multiple vehicles
To monitor data for multiple vehicles, you can set up multiple instances of Tronity in Home Assistant. Follow the same steps as above for each vehicle you want to monitor. Once you have set up the integrations for all your vehicles, you can add the corresponding Tronity sensors to your dashboard to view the data for each vehicle.

### How to implement the Tronity example_dashboard YAML file
1. Navigate to the Setting section and click on Dashboards.
2. Click on the Add Dashboard.
4. Select your newly created Dashboard.
3. Press the three dots on the top right, click on Edit Dashboard and select "Start with an empty dashboard". 
4. Click the Add Card button and select "Manual Card" from the list of card types and paste the example_dashboard YAML file into the card's configuration text box.
5. Customize the configuration for your specific sensors by following the comments in the YAML file.
6. Optionally, replace the friendly names and icons in the YAML file with your own preferences.
7. Click Save to save the changes to the dashboard.

## Vehicle state detection

Many vehicles deliver no speed, driving, ignition or gear data through TRONITY
(checked for a VW ID.4 in December 2026, which gets a new `last_record` about every
180 seconds, parked or driving). The integration therefore derives the vehicle state
from what changes between two consecutive records: the odometer and the position.

| Entity | Meaning |
|---|---|
| `vehicle_state` | `parked`, `ready`, `moving`, `temporary_stop`, `stationary`, `undetermined` or `stale` |
| `moving` | Odometer or position changed between the last two records |
| `vehicle_on` | Car switched on, for vehicles that withdraw their parking position while on (see below) |
| `average_speed` | Straight-line distance over the last record interval, so it reads low on winding roads |
| `last_trip` | Distance of the last finished trip, with its summary as attributes (see below) |
| `last_record_timestamp` | Time of the last TRONITY record (when TRONITY last asked the car) |
| `vehicle_last_update` | Time of the car's own data (option "vehicle data time", one extra request per record) |
| `last_api_update`, `data_age`, `data_fresh` | When Home Assistant last fetched data and how old the record was |

`speed`, `power`, `gear`, `consumption`, `driving`, `ignition` and `ready` entities are
created only when the API delivers these fields for your vehicle.

Some vehicles (VW) report only a parking position: latitude and longitude are null
while the car is switched on and return when it is parked and off. After the first
record that shows driving without a position, the integration uses this as an on/off
signal: position back means `parked` at once (no waiting for the trip end timeout),
position missing without movement means `ready`, or `temporary_stop` during a trip.

The integration also learns how long TRONITY takes to serve a record after its
timestamp (about 40 to 100 seconds for the VW ID.4) and times its polls accordingly.

Limits: the resolution is one record interval. A stop shorter than that (a red light) is
not visible. Without the position signal a car that is switched on but standing cannot be
told from a parked one.

### Trips

TRONITY does not offer its trip history through the API (`/trips` answers 404), so the
integration records trips itself. A trip starts with the first record that shows
movement (its start is the record before) and ends when the car is parked: position
back (VW), plugged in, or no movement for the trip end timeout. Times are accurate to
one record interval, and a trip shorter than one interval may be missed. The trip end
timeout counts in record time: if the car stops sending records, the trip stays open
(the state turns `stale`) until the next record arrives. A trip that is open when Home
Assistant restarts is resumed, unless its last movement is older than the trip end
timeout by then; such a trip is not reported. Odometer readings of zero, running
backwards or implying more than 250 km/h are treated as bad data. With the VW
position signal a single kilometre on the odometer while the car is on already counts,
so short trips of one or two kilometres are recorded too.

The `last_trip` sensor shows the distance; its attributes, which are also the data of
the `tronity_trip_ended` event fired when a trip ends, are:

| Attribute | Meaning |
|---|---|
| `start`, `end` | Start of the trip and its last record with movement |
| `distance_km` | Odometer difference (whole kilometres) |
| `duration_minutes`, `driving_minutes` | Whole trip, and the record intervals with movement |
| `stops` | Times the trip went on after at least one interval standing still |
| `average_speed_kmh` | Distance over driving time |
| `start_level_percent`, `end_level_percent`, `level_used_percent`, `level_per_100km_percent` | Battery level |
| `start_odometer_km`, `end_odometer_km`, `range_used_km` | Odometer and range |

The event also carries `config_entry_id` and `vehicle` (the display name). Positions are
never included. Example automation trigger:

```yaml
triggers:
  - trigger: event
    event_type: tronity_trip_ended
```

Options (Settings > Devices & Services > Tronity > Configure):

- **Time polls to TRONITY record cadence**: polls shortly after a new record is expected.
  Polls are never closer together than the poll interval, and an overdue record is
  retried at that interval. With a poll interval shorter than the cadence this means fewer requests than fixed
  polling; with a longer interval it never polls more often than the interval you set.
- **Movement threshold**, **trip end timeout**, **stale after**: thresholds of the state machine.
- **Read the car's own data time**: off by default, costs one request per new record.
- **Diagnostic log**: one JSON line per poll in `/config/tronity_diag/<entry_id>.jsonl`,
  without VIN, token or position, for analysing a test drive.

HTTP 429 responses are honoured (`Retry-After`), other errors back off exponentially up
to 15 minutes. Home Assistant 2024.11 or newer is required.

## Contributing

If you would like to contribute to this custom integration, feel free to submit a pull request with your changes.

## Feedback

If you encounter any issues or have any feedback on this custom integration, please raise an issue on the GitHub repository for this integration.


