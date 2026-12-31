# History and electricity reports

## Sidebar dashboard

Open [Switcher](panel.md) as an administrator. The panel reads cached Home Assistant state and local Recorder data. Choose today, seven days, thirty days, three or twelve calendar months, or any inclusive range up to 366 days ending today or earlier. Calendar comparisons include the current month through now. Ranges over 31 days use monthly bars and keep the chosen partial months. Select a bar for its estimated energy, cost with a saved tariff, drawing time and coverage.

**Completed runs** groups the newest 90 complete switch or light runs by start date. A recorded off → on → off sequence counts once. Unknown states interrupt a run. A switch already on at the start of the range can contribute to total on time without supplying a completed run. **Changes** shows up to 90 recent state changes. An HA user label requires user context in the recorded event. The panel never infers who pressed a physical switch.

## Report actions

Open **Developer Tools → Actions** as an administrator. Choose **Switcher Cloud → Manage Switcher groups → List devices** to get the device's decimal `did`. For a multi-circuit panel, also copy the selected circuit's `line_no`. Select the same Switcher account in the report action. Each action returns data that an automation can capture with `response_variable`.

The actions use calendar dates in Home Assistant's configured time zone. Both endpoints are inclusive. Omit the end date to use today. The start date defaults to the period shown below.

| Action | Default period | Response |
| --- | --- | --- |
| `switcher_cloud.get_history` | 90 days | A page of up to 20 control records, or local state changes. Start at `page: 1` and request the next page while `page_full` is true. |
| `switcher_cloud.get_cost_report` | 7 days | Switcher's `cost_ils` and `opening_seconds`, or an explicitly requested local estimate. |
| `switcher_cloud.get_monthly_costs` | Current and previous two months | Up to 12 calendar months. Each item of `months` contains `month` (YYYY-MM) and either `cost_ils` from Switcher or the local estimates and coverage described below. Missing months are omitted only for cloud reports. |

## Local history and estimates

Set `source: home_assistant` to query Recorder without sending a report request to Switcher. Local history follows the selected switch, light, cover or climate entity even after a rename. Each row contains the state, the change timestamp and available position or climate settings. A change recorded by Home Assistant may be later than the physical operation.

In **Configure → Tariff and report privacy** you can save an optional price for the account. It prefills local report forms and can be overridden for one report. Clear the field to remove the default. Service calls still require an explicit tariff.

For a local cost report or monthly comparison supply your tariff in **shekels per kWh**. This example uses a sample price. Replace it with your price and change the account and device IDs.

```yaml
action: switcher_cloud.get_cost_report
data:
  config_entry_id: YOUR_CONFIG_ENTRY_ID
  did: "123456"
  source: home_assistant
  tariff_ils_per_kwh: 0.65
  start_date: "2026-01-01"
  end_date: "2026-01-07"
response_variable: boiler_cost
```

A recorded power sensor is required. The estimate holds each valid power reading until the next reading or the report end, then sums watts × seconds and divides by 3,600,000 for `estimated_kwh`. Multiplication by the supplied flat rate yields `estimated_cost_ils`. A valid zero counts as observed time, including when a thermostat stops heating. `drawing_seconds` counts time above zero watts. When the matching switch or light is registered, a local cost report can also show `on_seconds` and `state_missing_seconds`. The relay may remain on while a thermostat pauses heating. Compare `observed_seconds` and `missing_seconds` to check coverage. Periods without a starting sample or marked unknown or unavailable contribute no energy. With no usable intervals, both estimates are null.

Recorder retention, missed state changes and delayed device readings affect accuracy. A stale reading can span an unmarked gap. The estimate excludes fixed charges and time-varying tariffs. For a monthly comparison, use the same fields with `switcher_cloud.get_monthly_costs`. Local months with no retained readings show null estimates. A single Recorder query is split at local midnight on the first of each month.

## Switcher reports

The default `source: switcher` uses the signed-in account and checks current device membership. Cloud reports depend on vendor availability and permissions. The app's report service may use unencrypted HTTP. The account's report setting controls access to that transport. Local estimates are never substituted silently.

* Boiler models and the Power Plug use the app's plug history. The On Wall and Heater use the separate switch history. Lighting and shutter panels request records for the chosen circuit. Standalone Runner products use curtain history. Breeze uses infrared control records.
* Timestamps are ISO 8601 strings with a local offset. Switch records may contain `opened_at`, `closed_at`, `opening_seconds` and operation type codes. Recognized system labels in vendor records can supply `open_source`, `close_source` or `operation_source`. A category such as a schedule or automatic shutdown does not identify a person. The original `power_raw` has no verified unit here. Shutter records may include direction and opening percentage. Breeze records can include switch state, operating mode, temperature, fan and direction codes. The response omits user accounts, names, IDs and photos.
* Switcher reports costs by physical device. Access to every circuit is required for a panel, and a lighting circuit must be selected. Breeze and shutter-only devices have no corresponding cost report in the examined app. Cloud cost reports have no tariff input.

### Implementation evidence

The iOS 2.59 history controllers use Unix seconds for operation queries. Plug history responses contain `ControlRecordList`, while curtain and Breeze records use `Rows`. The cost screen requests `PowerStatisByDate` with YYYY-MM-DD dates and displays `OpeningSecond` and `TotalCost` in seconds and shekels. The bundled monthly chart posts month boundaries to `PowerStatisByMonth`, including the first day after the final month as its upper bound, and plots `TodayPrice` for each `StatisMonth`.

Offline tests exercise routing for all recognized product codes, a 23-hour day in Israel, year transitions, partial panel access, malformed replies, account isolation and a real in-memory Home Assistant Recorder database. These tests do not establish cloud availability for a specific device or subscription.
