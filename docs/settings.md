# Switcher device settings

In Home Assistant, open **Developer tools → Actions**. Choose a Switcher Cloud action and the account containing the device. To find device IDs and line numbers, use `switcher_cloud.manage_groups` with `action: list_devices`. Use the exact line number from Switcher for a panel and 0 for a standalone device. Actions in this section require an HA administrator. Device settings and link changes also require current Switcher ownership and online devices. Listing existing links reads the account list.

| Action | How to use it |
|---|---|
| `switcher_cloud.rename_device` | Enter `did`, `line_no` and `name`. Switcher accepts up to 32 UTF-8 bytes. The action checks the new name in the account's device list. Custom names in HA are left alone. |
| `switcher_cloud.device_indicators` | Enter `did` and `line_no` to read the blue Wi-Fi indicator and night backlight on a Runner, Light or Heater. Supply `wifi_led`, `night_backlight` or both as booleans to change the corresponding lights. Panel settings affect the entire device. |
| `switcher_cloud.light_auto_off` | Enter `did` and `line_no` for a Light panel or a light channel on a Runner S11/S12 to read its auto-off limit. Set `minutes` to 61–1439 to enable automatic shutdown. Disabling requires `minutes: 0` and `confirm_disable: true`. This does not operate the light or any nearby shutter. |
| `switcher_cloud.breeze_display_unit` | Enter the Breeze `did` to read its display preference or add `unit: celsius` or `unit: fahrenheit` to change it. HA continues to use your own temperature preferences. The action does not send an infrared command. |
| `switcher_cloud.heater_default_timer` | Enter the `did` of a Switcher Heater (031F) to read the default duration for a home screen start. To change the default, provide `minutes` (10, 20, 30 or 60) and `confirm: true`. This does not start the heater or change a boiler's safety timer. |
| `switcher_cloud.linked_lights` | Use the process below to connect light switches through Switcher. |

The account action `switcher_cloud.monthly_report_email` reads the monthly electricity report preference using just the account. To change future delivery, supply `enabled: true` or `enabled: false` with `confirm: true`. Switcher must offer this setting on the account. The action leaves other notifications unchanged and does not request an immediate report.

## Model-specific settings

* **mounting_direction** supports V4 (0317) and experimental cloud access for On Wall S216 (0321). Omit `direction` to inspect the current value. Changes require `confirm: true` and an independent readback. V4 uses the app's choices numbered 1–4 and requires a valid local reading to write directly. S216 uses a separate parameter. The integration accepts only values in the existing 1–4 range and refuses to write if the current value is missing, unknown or malformed. The S216 screen labels and firmware support remain unverified.
* **plug_auto_off** applies only to Power Plug (01A8). Omit `minutes` to inspect the reported seconds. With `confirm: true`, use 61–1439 minutes for a finite limit. Zero requires a second `confirm_disable: true` and cloud access. This sends the app's special 108000-second value. The response labels this `app_unlimited`. Actual firmware behavior is unverified. This setting is unavailable for water heaters.
* **shutter_setup** supports standalone Runner shutters and shutter channels on S11/S12. Start with `action: status`. The cloud actions `manual`, `automatic` and `calibrate` require `confirm: true` and `present_and_clear: true`. Calibration can move the shutter. Only proceed while present, with a clear path and a stationary, unlocked shutter. Automatic mode requires a calibrated position. A calibration response means the request was acknowledged. Verify completion separately.

The iOS setting handlers at `0x100037a60` through `0x100037d48` select V4 directions. The plug picker converts minutes to seconds at `0x1002075dc` through `0x100207624`. Shutter handlers at `0x100301bfc`, `0x10030216c`, `0x10010ec3c` and `0x10010f1ac` distinguish manual and automatic modes and the panel channel. Offline tests simulate acknowledgments and readback. No hardware operation was performed to validate these settings.

## Linking two lights

1. Choose `action: list` to see existing connections and their `link_id` values.
2. Choose `action: available` to get eligible main light switches.
3. Choose `action: targets` with the main switch's `did` and `line_no`. The result lists compatible switches for that particular channel.
4. To make the connection, use `action: link` with the main pair, the second switch's `linked_did` and `linked_line_no`, and `confirm: true`. The action checks both Switcher eligibility lists again and looks for the new pair in the resulting links.
5. To remove a connection, use `action: unlink` with just the current `link_id` and `confirm: true` in addition to the account.

Each action writes at most once. If a response times out, check the current value or link list before trying again. The cloud can apply a change before the readback is available.

## Implementation evidence

The source for these observations is the [local iOS 2.59 build identified in the REA inventory](verification.md#scope-and-provenance). Addresses refer to the supplementary annotated ARM64 disassembly. The settings tests use simulated replies through the HA action registry. The following new paths still need confirmation against live cloud responses and hardware.

For S216, the SDK builds the `0x0C19` read at `0x100073fac` and writes four bytes at `0x100074384`–`0x1000743c0`. The two type 03/21 reply handlers at `0x1001b829c` and `0x100331200` consume one byte. The static review found the SDK methods but did not establish which versions of the app expose an S216 direction picker. There is no local S216 write path.

| Feature | Call sites and model-specific behavior |
|---|---|
| Rename | `ChangeNameViewController.clickSaveAction` at `0x10038676c` validates nonempty UTF-8 data up to 32 bytes. Main type 15 uses `updateMixPanBrunchName` at `0x100387010` and request `0x100065f2c` (0x1309, DID, lineNo and deviceName). Types 12, 14 and models 031F, 0321 use `OGEAPIRenameDeviceRequest` at `0x1000661bc`. Other recognized standalone products use `OGEAPIS201UpdateDeviceNameRequest` at `0x1000ac62c`. Both standalone paths use 0x0202 with different client envelopes. |
| Indicator lights | Mix panel, curtain and S215 settings screens call their respective BlinkerState requests. Read and update request pairs start at `0x100093e74` / `0x10009422c`, `0x10007f3b0` / `0x10007f768` and `0x1000713a4` / `0x10007175c`. The matching 0x0E02 parser starts at `0x1001b75bc`. Parameters 0x0C09, 0x0C15 and 0x0C17 contain a Wi-Fi flag, a backlight flag and two reserved bytes. Unrecognized layouts block writes. The generic SDK also contains IR Mate helpers, but a matching Breeze screen was not observed. |
| Heater | `BathHeaterAdditionalSettingsViewController.timeSegmentClick:` at `0x1003a7590` and the selected-segment checks at `0x1003a82e0`, `0x1003a8554`, `0x1003a87b8` and `0x1003a89e8` identify the four values in seconds. The S215 read and write builders at `0x100071c1c` and `0x100071fbc` use four-byte parameter 0x0C18. |
| Light links | The five Associated request builders at `0x1000af1e4`, `0x1000af338`, `0x1000af4b8`, `0x1000af718` and `0x1000af9e0` map to 0x1551 through 0x1555. Reply parsers at `0x1001be530`, `0x1001be794` and `0x1001bea0c` use a two-byte count. The models at `0x10037f21c` and `0x10037f600` decode 78-byte links and 73-byte candidate records. Only recognized light circuits matching the fresh device list and server eligibility responses can be linked. |
| Monthly email | `ApplicationSettingsViewController` connects the report toggle at `0x10002fab0` to event 403 at `0x1000301e8`. The English resource for `403MsgDescription` identifies the monthly electricity report email. The common SDK builders at `0x100063f64` and `0x1000640b8` implement 0x1407 and 0x1408. The app uses the S201 variants at `0x1000a8770` and `0x1000a8998` with the same fields. Both read parsers call `OGEMsgSwitchModel.paraGainMsgTypeSwitchReturn:` at `0x10036cc44`. This integration uses the common SDK envelope, sends only a single change to an existing 403 entry and checks the updated list. Server acceptance of this envelope and actual email delivery remain unverified. |
| Light channel auto-off | `MixPanLightHomeViewController` constructs hours 1–23 at `0x1003524cc` and `0x100352944`, and minutes 0–59 at `0x1003529a4`. The picker advances 1:00 to 1:01 at `0x10035b3a8`. Saving at `0x1003580dc` converts the selection to seconds or sends zero to disable. The builder at `0x100093a70` sends 0x0201 sub-operation 0x0B with a one-byte line number and a four-byte duration. The four per-line parsers read the limit at offset 9 in each status block (`0x10025b440`, `0x10025b740`, `0x10025ba40`, `0x10025bd34`). |
| Breeze display | The Celsius and Fahrenheit handlers at `0x100312514` and `0x10031258c` select 0 and 1. The SDK call at `0x100313120` reaches the 0x0E01 builder at `0x10008f408`, which writes the one-byte parameter 0x0B04. The IR Mate model reads back byte 7 of WorkStatus at `0x100256a3c` and `0x100257758`. Values are converted for display separately. |
