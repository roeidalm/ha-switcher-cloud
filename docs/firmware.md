# Firmware checks

Switcher Cloud displays the installed firmware in Home Assistant device information whenever the account supplies a recognizable version. An administrator can use **Developer tools → Actions → Switcher Cloud → Check firmware** to read the current account snapshot and request additional metadata. Get the numeric DID from `switcher_cloud.manage_groups` with `action: list_devices`. Use the physical device's DID even when only one panel line is shared.

```yaml
action: switcher_cloud.firmware_info
data:
  config_entry_id: YOUR_SWITCHER_ENTRY
  did: "123456"
  check_latest: true
  check_secondary: true
  read_publication_date: false
```

**Treat the catalog as advisory.** The version endpoint uses unauthenticated HTTP. A network intermediary could change the response, including its hash. The lookup sends only the model key, image type and fixed catalog filters. The action returns `catalog_authenticated: false` when a catalog version is available. Do not base installation decisions solely on this check.

All three flags default to false. The action requires an accessible online device. It performs no firmware writes. Automatic catalog traffic is disabled unless you separately enable availability alerts.

- `installed_version` comes from the device list. A missing or unrecognized version produces `null`.
- `read_publication_date` requests the date of the **installed** firmware. It is independent of the catalog. `publication_date_status` can be `reported`, `not_requested`, `unavailable` for an unrecognized or missing date, or `failed` for a communication failure. Device support varies.
- `check_latest` refreshes the read-only HA update entity for models below. `catalog_status` can be `checked`, `cached`, `not_requested`, `failed`, or `unsupported`. A successful check shares only the version string within this account for the same model for up to 24 hours. A failed catalog query clears the cached result. Reloading the integration also clears it.
- `update_available` is `null` and the HA update state is unknown unless both versions are available. In particular, a failed check cannot establish that firmware is current. The action reports the version comparison independently of any update the user has skipped in HA.

- `check_secondary` together with `check_latest` requests the second public image version for V2 ESP, Power Plug and Touch. The Configure comparison option sets both flags. Each slot is cached separately for up to 24 hours. `secondary_version` and `secondary_status` describe the second image. `catalog_consistent` compares the two numeric versions and is null when either is missing. Different versions warrant review. The HA update entity continues to use the primary version as in the app.
- The public catalog does not authenticate these values. A matching pair provides no guarantee that an image is genuine or suitable for installation.

These public metadata lookups returned HTTP 200 and JSON on 2026-12-31. These are the observed version strings at that time. HA removes leading zeroes from the major component when displaying the catalog version.

| Device | DeviceType | Catalog key | Version used | Observed HTTP response |
| --- | --- | --- | --- | --- |
| V2 Qualcomm | `01A1` | `S201_2.5` | Type 0 | `72.36` |
| V2 ESP | `01A7` | `S202_2.5` | Type 1 | `03.21` |
| Power Plug | `01A8` | `S203_2.5` | Type 1 | `05.03` |
| Touch | `030B` | `S204_2.5` | Type 1 | `01.51` |

**Installation requires a local connection in the observed iOS flow.** The integration does not advertise installation, serve images, download binaries, or send update commands. The phone in the app's update flow must be reachable from the device. A cloud connection by itself does not provide that path. No catalog mapping was identified in this flow for other models, including Mini, V4, On Wall, Heater, Breeze, Runner, or Light.

## Firmware availability alerts

Select **Configure → Firmware availability alerts**, enable automatic checks and confirm. This account option is off by default. HA checks after activation and after a reload, then every 12 hours. The check uses existing account inventory, including shared devices. It requests the public catalog only for supported models present, once per slot, without sending device IDs, addresses or account credentials. A failed or incomplete comparison retries after one hour.

A newer public version creates a notification in Home Assistant. The notification lists model, device count and installed and published versions. Touch, V2 ESP and Power Plug require both public versions to agree. A missing or inconsistent result cannot trigger an alert. A higher installed version is counted separately and never prompts a downgrade. These catalog listings do not establish the newest compatible build for every hardware revision.

The same notice does not repeat after dismissal while the integration stays loaded and the results stay unchanged. A restart checks again. Disabling the option withdraws the notification and cancels scheduled and in-flight checks. Access loss and installed version changes also withdraw affected notices. The integration never sends mobile or email messages on its own.

The availability check is separate from the installed-version history below. It does not read device parameters, download images, install firmware or change invitation monitoring.

## Static evidence and test scope

The [REA investigation](verification.md) describes the iOS 2.59 artifact and supplementary Apple disassembly. The following offsets refer to that same annotated local image. The public catalog responses above were checked separately. No firmware image was fetched. The date read has been tested with fixtures, and installation was not attempted.

| Observation | Evidence |
| --- | --- |
| Installed version | `OGEDeviceModel.paraDeiviceModelOfGroupDevieListV3` reads `FirmwareVersion` at `0x100237504`. The two hex bytes become decimal major and minor components with the minor padded to two places. For instance `0110` renders as `1.16`. |
| Publication date | `OGEAPIGetFirmwarePublicDateRequest.getSendData` at `0x1000799a4` reads one device parameter, `0x0113`, via `0x0E02` with DID relevance. The response handler at `0x100331044` reads a UTF-8 string with null padding. |
| Service selection | `OGESmartSDK.serializServiceConfigNode` at `0x10029e310` selects the `PAPIMDS` service's external URL for this operation. |
| Catalog | `FirmwareInfoCache.checkFirmwareVersionWitType` at `0x1003b7a84` selects the catalog key and type. The GET at `0x1003b7bc8` uses `getFirmwareVersion` with `version=0`, the key, the type and `Status=1`. The result must supply `version` and `hashValue`. HA exposes the version and an optional numeric size. |
| Catalog size | `FirmwareVersionModel.modelObjectWithDictionary` reads `size` at `0x10037dcb4`, converts it to a long at `0x10037dcdc` and calls `setSize` at `0x10037dce8`. The units remain unverified. |
| Version comparison | `AdditionalSettingsViewController` at `0x1002c7e18`–`0x1002c8580` selects the first image's version for dual-image products. `compareVersion:to:` at `0x1002c8864` compares numeric components. |
| Other products | The V4 branch at `0x1002c831c`–`0x1002c8388` reads direction. The NoDirection and BathHeater settings controllers repeat the same four comparisons. Panel and Breeze settings display the installed version. |
| Local transfer | `updateFirmwareTap` at `0x1002c5c1c` checks `isLocal` and displays `DeviceNotLocal` on failure. `startTransmitFirmware` at `0x1002c6444` opens a phone-side TFTP server and dispatches only the four products above. |

The additional static REA extract `ev_3e5ce6500d1c8ce365a020a05b55516327b68140a74880210436088c9a9c6f4d` identifies the type 2 branch at `0x1003b7af4` for S202, S203 and S204. S201 uses type 0. Only synthetic responses were used for the secondary checks.

The fixtures in `tests/test_firmware.py` cover all identified product codes, sharing, panel lines, HA entity lifecycle, catalog selection, invalid responses, cache expiry, access loss, and version changes during a request.

## Account-wide review

Use **Switcher Cloud → Firmware review for all devices** (`switcher_cloud.firmware_inventory`) with `config_entry_id`. This administrator action reads the existing inventory once per physical device, including shared devices and offline rows. It never sends a device command. If `check_latest` is explicitly enabled, the integration checks up to seven public catalog slots once each, regardless of device count. A changed account or inventory cancels the review.

Both firmware actions return `primary_size_raw` and `secondary_size_raw` for freshly checked catalog slots with a valid version and a positive 32-bit size. Missing, malformed or cached-only sizes appear as null. These values come from the advisory catalog. HA discards them after returning the response.

The review distinguishes absent catalogs, unrecognized installed versions, incomplete image pairs, conflicting versions and primary versions that appear newer. The public catalog uses HTTP. It cannot establish file authenticity or hardware compatibility. The app uses a local file server for the transfer, with a single image for S201 and a separate two-file path for S202, S203 and S204. The integration never downloads a file, opens a file server or authorizes a flash. The availability notification needs only public metadata.

## Installed version changes

Administrators can enable `switcher_cloud.firmware_history` per account. Tracking is off by default. It uses only the existing cloud account inventory. No firmware file, catalog check, additional polling or device connection is involved. All recognized models can participate, including shared devices and offline devices that still have a version in the inventory. HA tracks a panel once across all its lines.

```yaml
action: switcher_cloud.firmware_history
data:
  config_entry_id: YOUR_SWITCHER_ENTRY
  action: start
  confirm: true
```

The first observation establishes a baseline silently. To review it, run the same action with `action: list` and omit `confirm`. The response contains the tracked devices and the newest 20 changes by default. Use `limit` from 1 to 100. The `observed_at` field is the Unix timestamp in seconds when HA first observed that version. It cannot establish the actual installation time. Missing versions retain the last recognizable value. A changed device identity or change in ownership starts a fresh baseline. Loss of access removes that device's history on the next successful inventory update.

After recording a numeric version change, HA fires `switcher_cloud_firmware_changed` with `config_entry_id`, the HA registry `device_id`, `device_type`, `previous`, `current`, `direction` (`higher` or `lower`) and `observed_at`. Use that event to trigger notifications. Event listeners and the HA recorder can see these fields. Account credentials, product names, vendor device IDs and network addresses are omitted. Restoring saved versions at startup is silent, including changes detected while HA was offline.

Home Assistant keeps the current baseline and up to 100 changes in private integration storage for each opted-in account. Run `action: stop` with `confirm: true` to stop tracking and clear that storage. Deleting the configuration entry also removes it. This does not delete already recorded events, notifications or backups.
