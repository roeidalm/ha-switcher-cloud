# Implementation and verification

This branch extends [shaulbarlev/switcher-cloud at 966ee66](https://github.com/shaulbarlev/switcher-cloud/tree/966ee66bdb3265dd9d0379b5d1f0771257c72a2e) under its [MIT license](../LICENSE). The [built-in Switcher integration](https://www.home-assistant.io/integrations/switcher_kis/) uses local discovery. This fork uses a persistent connection to the Switcher cloud so the device and HA do not need a route to one another.

## Scope and provenance

Static target was the local Switcher Smart Home installation, bundle `com.ogemray.Switcher`, release 2.59, build 3.0. Executable SHA-256 was `7762f475730330a885a06d8b18bf831e32ebee703fc96337accfed15cb5e52df`.

| Evidence | What was observed |
|---|---|
| REA `ev_0feb66efc02cfb663c4bd740eb2fdfe9a0227467524f4a87a8d118d97b3f2e93` | Bundle Info.plist and version |
| REA `ev_e272bee00d86196e0cac0c88ae0216c922d2f41d7efa50be3e31963ae83c865b` | Mach-O inventory and executable identity |
| REA `ev_5899d68e0d0b0864ac320280a3ef8b23b051f9bfc3def9e1da705f205d1026e3` | ARM64 function-start table with 29,987 starts |
| REA `ev_a19a55a3932d7f5748df5805e1d97a8cd372ac845c4dacbe2fbbd513768a558b` | Extract of selected static call sites and constants from a local annotation of the Apple disassembly |

Additional REA process captures `ev_9c3ca5eac6f96f999af5b9dff55627ccc42455902eb8f644c8bc5ee00e8611b1` and `ev_5c4ddfdf5f56e69239f72516cebaa576b95428c166739824f632fecc9763ec19` record filtered static call sites for the login metadata, inbox push, report endpoints and local firmware path. These are extracts of the annotated disassembly, not live traffic.

A native REA decompiler was unavailable. The supplementary observations below use Apple otool class and selector tables, disassembly, and packaged strings. The REA process record captured a filter over those annotations. It did not run Switcher or observe a cloud transaction. The repository includes no app binaries, account records, traffic captures or user tokens.

## Findings and constraints

| Area | Static evidence and design | Verification boundary |
|---|---|---|
| Account setup | `OGEAPIUserRegisterRequest.getSendData` at `0x100057c68`, email type 3, ISO calling code 972 for Israel, UTF-8 login fields and GB18030 nickname. The registration form requires explicit consent. | Uses the upstream client descriptor, not an installation identifier from a phone. Signup, email activation and live server acceptance remain unverified. |
| Inbox | `AppDelegate` calls unread messages with cursor 0 and count 10 at `0x10022fdf0`. `OGEMsgModel.paramUnreadMsgReturnV2` at `0x10036b99c` parses a six-byte header and 100-byte fixed records followed by URL and message bytes. | The initial window can expand up to 100 messages. More messages or an unsupported larger page are reported as partial coverage. The client sends no implicit per-message decision. Server-side removal on retrieval remains unknown. |
| Decisions | `AppDelegate.showMsgInWindowWitModel` tests 108 at `0x1002301c0`. The No and OK handlers pass 5 and 4 at `0x10023082c` and `0x100230864`. `OGEAPIUpdateMessageRequest` sends a single message decision. | The UI rechecks the selected offer and requires a separate warning and confirmation to use a saved-only copy. Only the matching invitation is addressed. Server acknowledgment triggers device refresh. This has been tested with fixtures. |
| Sharing and roles | `SharedUsersViewController` classifies role 1 as an owned device at `0x10017aac4`. `OGEAPIS201ShareDevicesRequest`, `OGEDeviceUser.paraDeviceUserModelOfDeviceUserList` and `OGEAPIDeleteDeviceUserRequest` describe the owner actions. | Account must still own the device. Revocation requires a fresh guest list and excludes owner and self. Server permissions remain authoritative. |
| Groups | `OGEUserGroupModelV2`, `OGEUpdateGroupModelV2` and `OGEUpdateGroupDeviceModelV2` supply group fields, member devices, channel numbers and sort order. | Updates replace membership. Moving a grouped device, replacement and deletion require confirmation. Check the list again after changes. |
| Controls | The upstream project reports On Wall hardware tests. Other mappings use the iOS product menu, per-family status parsers and [aioswitcher](https://aioswitcher.figenblat.com/supported/). | 19 type codes exercised synthetically. Unrecognized codes and inconsistent panel lines get diagnostics only. No measured device latency claims. |
| Breeze | `OGEAPIUpdateIRMateControlRequest` at `0x10008bb64` and sync/auto-off requests at `0x10008f884`, `0x10008fe1c`. The IR data comes from the paired profile in aioswitcher. `AddBreezeTimerVC` reads power, mode, temperature and fan at `0x10038dc70`. | A supported paired remote is required. Timers cannot safely choose a future absolute power state for a toggle-only remote. A time-only edit preserves the original IR bytes. |
| Schedules | The native request and response families include S201, S215/S216, shutter, mix panel and IRMate. See `schedules.py` and the matching test fixtures. | Read before changes, issue one write, check the result with bounded readback. Timing, day masks, per-firmware layouts and live acceptance need hardware verification. |
| Notifications | `OGEAPIGetUserDeviceMessageSettingListRequest` and `OGEAPIUpdateUserDeviceMessageSettingListRequest` with `OGEDeviceMessageSettingModel` at `0x10037eafc`. | Preferences for existing vendor events are read back after a change. Optional vendor events share the unread inbox. Enabling this can affect the server read state. Device event delivery is disabled by default. |
| Message notifications | `NVRemoteAnalyzeManager.dataParser0x1402` at `0x1001bbd78` acknowledges a notification with the original serial, then reads the count at body offset 4. | The `switcher_cloud_inbox_changed` event carries the entry ID and count. An alert can refer to messages other than invitations. A transport receipt never sends a sharing decision. |
| Report transport | `WriteModel` at `0x10010047c` reads two arrays of 16-bit values after offset 80. The handler at `0x100100da4` uses field 0x0706 for the current web session. `HttpManager` selects JSON for V35 and form encoding for other POSTs. | Authenticated report requests require explicit opt-in to HTTP. Session tokens are transient and are discarded on disconnect. See [history](history.md) for local estimates and protocol tests. |
| Firmware and settings | The ILRegion directory returned the PAPI and PAPIMDS services. Only fixed endpoints are used. [Firmware](firmware.md) and [settings](settings.md) document model coverage and addresses. | The four public version checks succeeded with an isolated HA 2026.12.2 instance. Both HTTP hosts reset TLS connections from the target machine. No firmware image was fetched. |
| App parity | Cloud operations apply to devices already connected by their owner. The [app listing](https://apps.apple.com/il/app/switcher-smart-home/id1205879692) and local resources do not establish a complete premium feature list. | Initial Wi-Fi provisioning, direct IR capture, firmware installation, billing and subscriptions remain outside the implementation. Device-specific controls and vendor reports depend on the account's entitlements. No subscription is granted or modified. |

Additional static evidence for 1.5 includes REA captures `ev_926dbb1415c1944202ff6c56a188b96f1544ddeec1c0d7d0e54ea9e8eb09fcb1` (setting requests), `ev_7ccb267bf9c3a265dcb3fd8a3e76a9f0c3134a35c7b39de39b367bab743d315d` and `ev_a50927611a51ff566d0b68dad0ba2007cc00934b28a488fe38c0a5e710c9ef08` (mode selection), and `ev_8d344302d79f27f5988426fa8f995c99cd6a6c756c1435e686b9a7f9c8ea799f` (S216 routing). A local route in the app does not establish an interoperable driver. See the [coverage matrix](coverage.md).

## Reproduce the offline checks

Use separate environments because the Home Assistant pytest harness blocks localhost sockets. The suite uses generated fixtures and real IR profile lookup. No test sends a request to a real account.

```sh
python3.13 -m venv .venv-plain
.venv-plain/bin/python -m pip install pytest pycryptodome
.venv-plain/bin/python -m pytest tests/test_connection.py -q

python3.13 -m venv .venv
.venv/bin/python -m pip install pytest-homeassistant-custom-component==0.13.316 pycryptodome aioswitcher==6.9.0
.venv/bin/python -m pytest tests --ignore=tests/test_connection.py -q

python3.14 -m venv .venv-smoke
.venv-smoke/bin/python -m pip install homeassistant==2026.12.2 aioswitcher==6.8.0 pycryptodome
.venv-smoke/bin/python scripts/smoke_test.py
.venv/bin/python scripts/check_release.py
# Optional, with Playwright and Chrome already available
node tests/panel_ui.cjs
```

An earlier build passed 813 tests in the HA environment and 21 localhost transport tests. The isolated HA 2026.12.2 startup loaded an empty account, simulated one acceptance, discovered 30 device or circuit rows across 19 product identifiers, exposed 22 actions, displayed firmware metadata in Configure, created four read-only update entities and unloaded the entry. The command path coalesces concurrent account reads. A burst triggers a refresh after 2.25 seconds and an additional refresh if updates arrive during the first. Ambiguous writes are not replayed. Reconnect, timeout, authorization loss and malformed-response cases are covered by synthetic tests.

The inbox tests simulate a read invitation disappearing from subsequent pages, a restart during decoding, duplicate decisions, an account change and expiry during revalidation. The isolated HA test reads the original saved bytes back from private storage before simulating the saved invitation flow.

In an earlier deployment the target HA container reached the vendor TCP service. All integration modules imported with its installed dependencies. HA configuration validation succeeded, HA restarted healthy and the installed files matched the tagged Git tree. These checks do not verify real sign-in, receipt of an invitation or relay operation. The cloud connection lacks TLS. Treat the account credentials and HA backups as sensitive.

The HA startup check also verifies the admin panel registry and WebSocket schema. The same HA test pairs a simulated Touch through Configure, reads it locally, confirms a simulated write without cloud transmission and removes the LAN binding. [LAN controls](lan.md) use the installed aioswitcher library. Synthetic tests include dropped acknowledgements, changed identities, incomplete frames, revoked access, unavailable addresses and separate indexes for mixed panels. They do not establish real device or VPN reachability.

The switch state follows reported values. A transient `pending_target` attribute exposes the requested state while a command is in progress. A timed request also needs an observed countdown consistent with a new run. The integration reports ambiguous results without resending. Recorder tests cover power, energy and current sensors that appear after initial setup.

## Live acceptance checklist

1. Sign in from HA with the invited email. Use the Configure menu to list invitations. Verify the displayed device and sender before accepting.
2. Wait for a successful device refresh. Match the name, model, online state and existing state to the expected apartment device.
3. Read schedules without making changes. If authorized to operate the device and it is safe, use its ordinary controls and independently check the physical result. No live physical switching is part of the test suite.
4. If a write times out, check the current state before deciding whether to retry. A late acknowledgment or stale snapshot is possible.


## 1.6 static review

The supplemental REA observations use the same iOS 2.59 artifact. The app was not launched. No credentials, real device data or firmware images are required for these tests.

| Area | Evidence | Verification limit |
|---|---|---|
| Owner reset and release | `ev_489845415b2ce11e2d497a384b90ec06fca1a8f6640ee0fb057239b6bdad2426` and `ev_905fb7a479e5195564b71445c345d6d6580e743d8960d258ab6b8da2381e394f` | The two owner confirmations are independent, simulated cloud operations. Physical reset requires on-site verification. |
| Device label and UDP layout | `ev_90a41127a388c827b2de5b253ce8c75bc207cac0662ebb38e99e2b8a95d0f662` | Local diagnostic decoding accepts only the expected frame, model and MAC. Real S216 frames and routing remain unverified. |
| V4 orientation | `ev_660a9adff6c2778ea8aa8f93562d1fcf2b092d10364dfc428bab6c8daf3980b0` and S201 direction request at `0x1000ab3d0` | Paired, owner-only V4 with a valid local direction field. The existing S201 transport and directional readback were tested in simulation. |
| Firmware | `ev_98c07ec63cc801354b987612c5682c2cfe5710d418413744a6d7d4b7c14cf35a` | The app's local transfer is distinct from the public catalog. The integration only checks version metadata. |

## 1.7 static review and offline checks

The same 2.59 app was examined statically. No device or account requests are needed for this review.

| Area | REA evidence | Consequence |
|---|---|---|
| Assignment | `ev_d35176d7e5def758d64c0704a8c603f31e7a17e814c4eefd976c5a4946b860be` | The app reports a device relationship after provisioning. Reading a QR code cannot establish ownership. The HA panel matches only a selected account's existing inventory. |
| CarPlay and firmware | `ev_9710b1094a54da597ee7791ebfe6876e9604f955a65b9444837d5e6df1ab9ffb` | CarPlay checks online status and delegates by model. The HA buttons use the integration's existing entity services. Firmware size is optional catalog metadata. |
| Scheduling | `ev_61a7398a34141e393e92d898ba0d9495bb9c84bd33f783c520c37ad6795d2586` | S201 lists with subcommand 6. The app selects 36 for S215/S216 and 3 for Runner, Mix and Breeze. Mix and Breeze use 6 for deletion. Never use an S201 request as a discovery probe. |
| On Wall | `ev_d51f50b5930decd0fb5acce6212b86df05710828e9d3e061b5f1e2dd67f6e3da` | The SDK reads one byte and writes four for parameter 0x0C19. Availability in actual devices is unverified. |
| Lighting | `ev_c1e9497209e33a472caee37a76d27318021d6d05236283c411c8d6fd13e3e918` | Per-circuit timers have distinct local and cloud dispatch. Synthetic tests exercise 16 lighting circuits. |

The HA harness creates synthetic accounts, registry entries and device states. The startup test also creates, presses and removes one shortcut using a mocked command handler. Browser tests substitute a QR detector and verify that the panel sends only an account reference and normalized address. Physical QR recognition, CarPlay, voice-provider routing and live protocol acceptance remain untested.
