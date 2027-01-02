# Local control with optional cloud fallback

Use **Configure → Local connection and cloud fallback** on an existing Switcher Cloud account. Each physical device can have its own route. Changing routes preserves existing entities, automations and Recorder history.

## Pairing

1. Make sure you have permission to connect to that device directly. Choose the device and the desired mode. The picker shows ● for local only, ◉ for prefer local, ○ for cloud only and ◆ for a saved connection that cannot be reused.
2. Optionally select **Listen for local broadcasts during setup**. The listener runs briefly and sends no probes. Only a unique match by model and hardware address is offered. Check the suggested address and LAN ID. A busy discovery port, an isolated VLAN, or a routed VPN can prevent discovery.
3. If needed, enter the private IPv4 address reachable from HA, the six-character hexadecimal LAN ID and the two-character hexadecimal login key or vendor token when prompted. Use values from an authorized LAN pairing or local discovery. Do not substitute an account password or cloud ID. Token-protected devices require a valid token issued by Switcher. Check the physical device identity carefully. A successful TCP response alone cannot establish identity.
4. Confirm to save and start polling. Credentials are held in HA configuration and can be copied into backups. Keep them private. Reserve a stable address on the router. Never expose the device ports to the public internet.
5. Check **My devices and permissions** and the `state_source` and `control_mode` attributes on supported controls. To remove local credentials, select **Cloud only**. A previously paired device can be removed even if the share was revoked.

## Network and model support

The LAN adapter uses [aioswitcher](https://github.com/TomerFi/aioswitcher). Direct control uses a TCP connection from HA to the device. For a VPN setup, both outbound and return routes must work. An upstream router, client isolation or overlapping address space may prevent this even if the VPN itself is connected. The optional listener uses the library's UDP discovery ports. Manual addressing does not require forwarding broadcasts.

| Device | Local operations | TCP | Credentials beyond the LAN ID |
| --- | --- | --- | --- |
| Touch, Mini, V4, V2 ESP and QCA | Power, timed runs, automatic shutoff, readings, schedule list/create/update/delete and UTF-8 rename | 9957 | Login key |
| Power Plug | Power, readings, finite automatic shutoff, schedule list/create/update/delete and UTF-8 rename | 9957 | Login key |
| Heater | Power, timed runs, readings | 10000 | Vendor token |
| Runner, Runner Mini | Position, stop, child lock, readings including calibration and shutter mode when reported | 10000 | None |
| Runner S11, S12 | Shutters, light switching, timed lighting and per-light auto-off | 10000 | Vendor token |
| Light SL01–SL04 and SL01/SL02 Mini | On/off, timed lighting and per-light auto-off | 10000 | Vendor token |
| Breeze | Basic climate control using an already paired remote, readings including supported countdown blocks | 10000 | None |
| On Wall S216 | Passive, one-time diagnostic only. Commands use cloud. | — | — |

Support is experimental. The command adapter covers 18 of the 19 known product identifiers. The On Wall S216 uses a different state layout from the Heater, and aioswitcher 6.8 and 6.9 do not identify it as a supported local model.

On aioswitcher 6.8 the SL04 compatibility client uses the library's token, framing and message helpers for all four circuits. Its optional six-second listener uses the library's datagram parser and the SL04 device identifier from version 6.9. It checks the hardware address against the selected device, accepts only a unique private endpoint and requires a separate vendor token. Hosts with native SL04 support use it directly. These checks have been tested with synthetic broadcasts and simulated devices.

A mixed panel uses the same address for all accessible lines and separate shutter and light indices. Breeze timer changes still require the cloud. The adapter never rounds a timer to a different duration.

To switch between the two local modes, select **Reuse the saved connection to change modes**. Review and confirm the private address and ID. The key and token stay hidden. A concurrent edit or a changed device identity cancels the operation.

## Routing and availability

**Prefer local** uses unicast state reads and commands first. When the endpoint is unreachable before transmission or the local adapter lacks that operation, the command can use the cloud if authorized and online. **Local only** disables that fallback for basic controls. The account, vendor reports and firmware lookups still use the cloud. Schedules and rename each have a separate transport selection.

A local command requires a fresh preflight read. Once a write may have reached the device, there is no automatic replay over either transport. A later read must confirm the result. An error can mean the device performed the action but verification failed. Check the state before retrying.

The account normally loads through Switcher. Shared devices require current account access. Once loaded, paired owner devices can continue using the in-memory inventory during a temporary connectivity failure. The integration never creates a device based solely on a local broadcast.

## Optional restart during a cloud outage

After pairing a supported owner device, select **Reuse the saved connection**, choose **Local only**, then enable the restart option and confirm. The option is off by default. It supports the 18 models in the table with local control. Each panel circuit needs its own verified ownership record. An inconsistent panel or a guest circuit prevents enrollment of that panel. Switching to cloud or prefer local removes the enrollment.

If HA restarts during a connection failure, a recent owner check can authorize power, supported timed runs, light switching, shutter position, stop and child lock, and basic Breeze climate commands. Breeze requires the previously verified remote profile to match the local report. HA needs a fresh local reading before it can show a device as available. The temporary inventory contains no cloud control password. Administrative settings, schedules and Breeze timers still require a full account refresh after restart.

Enrollment expires within one hour of the last saved authenticated owner check. HA refreshes that check at most once every five minutes while the account is online. The private store contains the check time, entry revision, device IDs, circuit numbers, the Breeze profile ID when applicable and random pairing identifiers. A configuration change, observed loss of ownership or authentication rejection invalidates eligibility. A transfer or revocation that happens while disconnected cannot be observed until the next successful account check. Leave this option off when immediate revocation is required.

## Explicit local schedules

`manage_schedules` defaults to `transport: cloud`. Choose `transport: local` explicitly for a paired protocol-1 device. The response includes `transport: local`. Always list schedules using the same transport before editing. IDs are scoped to that list. Local requests cannot fall back to a cloud operation. For shared devices the integration rechecks access with Switcher before a local request and again before a change.

* **List** returns the original timestamps, days and enabled flags, including disabled entries.
* **Create** is available on Touch, Mini, V4, both V2 variants and Power Plug. Choose a future start, optional recurring days and the enabled flag. For water heaters supply an end time. The interval must fit the current local shutoff limit. Power Plug schedules specify a single on or off action, with no end time. Creation rejects duplicates and counts disabled slots toward the eight-slot limit.
* **Update** edits a slot in place, including its enabled flag, days and start time. It preserves the existing slot ID. Changing a Power Plug entry with unexpected end-time data is blocked.
* **Delete** removes a single selected local slot. Update and delete require an existing local ID representable as a single decimal digit. Configure checks that the reviewed entry still matches the fresh device list.

Use explicit UTC offsets and minute precision in service calls. The editor uses HA local time. The standard library clock API is used only for enabled heater intervals that preserve both timestamps exactly. Other dates, disabled schedules, Power Plug actions and in-place changes use the same S201 packet format with absolute timestamps. Creation, update and deletion require confirmation. A readback must show the expected change and preserve the other schedules. If verification fails, reload the list before deciding whether to retry.

## Local settings

For the six protocol-1 models above, owners can select `transport: local` on `rename_device`. Names can use 1 to 32 printable UTF-8 bytes, including Hebrew. A local rename checks the device locally before writing and requires an online account to verify the new name in a fresh inventory read.

The Power Plug supports finite `plug_auto_off` settings of 61 to 1439 whole minutes through a paired route. The unlimited setting is outside the library's range and requires an authorized cloud path. The adapter checks the resulting local timer before confirming a change.

### Lighting timers

A paired light can run for 1–150 whole minutes. A shorter device limit takes precedence. The integration requires a fresh timer block on the selected circuit before sending a local command. A readback must show delay mode and the expected new countdown. A plain on/off reading cannot verify a timed run.

Owners can use `light_auto_off` on the same route. A change requires a current limit that matches the reviewed state, then a matching readback. Disabling still requires explicit confirmation. Neither operation is sent to a shutter line. Incomplete timer fields prevent a local write. Prefer local may fall back to cloud before transmission.

The Switcher 2.59 light control builders at `0x10009381c` and `0x100093cbc` use the absolute line number, a state byte for timed runs only and a four-byte duration in seconds. Local and cloud dispatch appear at `0x1002b3fd4` and `0x1002b419c`. The adapter validates the library's type-2 lighting template before changing the duration or selecting the limit operation. Tests cover every supported light line using simulated streams. Hardware and firmware acceptance remain unverified.

## Compatibility checks

The S201 extension uses the installed library's existing session and packet transport. It checks the packet template and fixed field lengths before sending a change. The compatibility tests exercise aioswitcher 6.8 and 6.9 with simulated devices. Changes to the library's internal transport may require adapting the extension.

In the Switcher 2.59 static review, the S201 add and update builders both use a 12-byte schedule record. Their respective operations appear at `0x1000aa7f8` and `0x1000abca8`. The Power Plug editor sets its switch state at `0x1002da354` and `0x1002da6a8`, then the start time at `0x1002db0dc`. Its create and update actions use the S201 requests. Observing the app's request layout cannot establish acceptance by every device firmware. The tests do not exercise real hardware.


## Device labels and passive On Wall readings

**Configure → Add by device label** accepts a MAC or the text of a Switcher QR link. It extracts only the dmac parameter, never loads the linked page and checks the selected account for an unambiguous match. Unmatched devices can be rechecked explicitly after association or sharing. No Wi-Fi password, account assignment or hardware initialization is sent by this flow.

**Configure → On Wall local reading** listens for six seconds only when explicitly requested. The experimental parser checks the model, MAC, length and state layout of the broadcast. It rejects conflicting sources. A matching broadcast may show the relay state and reported watts. This reading is unauthenticated. It is never used to choose a control endpoint or update a relay entity. Missing broadcasts on a routed network do not establish that a device is offline. [Upstream On Wall support discussion](https://github.com/TomerFi/aioswitcher/issues/832).

The local V4 mounting direction path requires a recognized direction in the live state and rechecks the result after writing. A changed direction cancels the request. A paired endpoint with no direction field can use the cloud only under the prefer-local policy and before a local write.

### Optional ongoing On Wall diagnostics

Under **Configure → On Wall local reading**, select **Listen once** and **Review this source for ongoing diagnostic sensors**. Verify the source address and local ID on site before confirming within three minutes. The one-time reading alone saves nothing. Confirmation stores that source, the device identity and the account role. No listener starts without a saved selection.

For each account with eligible On Wall devices, HA listens passively on UDP ports 20003 and 10003 for six seconds, waits six seconds, then repeats. A socket failure delays the next attempt by one minute. The monitor sends no device probe and issues no control command. Broadcasts outside the listening windows or across a routed VPN may be missed.

- **Local relay report** displays the last matching on or off state.
- **Locally reported power** displays watts, with zero while the relay reports off.

Both readings expire 60 seconds after receipt. An ambiguous source invalidates the reading. HA also clears it if the regular cloud inventory fails, the device is offline, the MAC or model changes, or the account role no longer matches. After recovery a fresh matching broadcast is required. Reconfirm the source if its address changes.

These unauthenticated reports are advisory. They cannot authorize control or change the integration's switch, water heater, or energy readings. Avoid using them for safety decisions. **Configure → Remove On Wall broadcast sensors** forgets the selected source and removes both diagnostic entities, including disabled ones. Previously recorded readings remain subject to HA retention settings. Development tests used simulated packets only.
