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
| Touch, Mini, V4, V2 ESP and QCA | Power, timed runs, automatic shutoff, readings, schedule list/create/delete and rename | 9957 | Login key |
| Power Plug | Power, readings, finite automatic shutoff, schedule list/delete and rename | 9957 | Login key |
| Heater | Power, timed runs, readings | 10000 | Vendor token |
| Runner, Runner Mini | Position, stop, child lock, readings | 10000 | None |
| Runner S11, S12 | Shutters and light switches on accessible circuits | 10000 | Vendor token |
| Light SL01–SL04 and Mini variants in the device list | On/off for accessible circuits | 10000 | Vendor token |
| Breeze | Basic climate control using an already paired remote, readings | 10000 | None |
| On Wall S216 | Cloud only | — | — |

Support is experimental. The adapter covers 18 of the 19 known product identifiers. The On Wall S216 uses a different state layout from the Heater, and aioswitcher 6.8 and 6.9 do not identify it as a supported local model.

On aioswitcher 6.8 the SL04 compatibility client uses the library's token, framing and message helpers for all four circuits. Its optional six-second listener uses the library's datagram parser and the SL04 device identifier from version 6.9. It checks the hardware address against the selected device, accepts only a unique private endpoint and requires a separate vendor token. Hosts with native SL04 support use it directly. These checks have been tested with synthetic broadcasts and simulated devices.

A mixed panel uses the same address for all accessible lines and separate shutter and light indices. Timed lighting and Breeze timers use the cloud. The adapter never rounds a timer to a different duration.

To switch between the two local modes, select **Reuse the saved connection to change modes**. Review and confirm the private address and ID. The key and token stay hidden. A concurrent edit or a changed device identity cancels the operation.

## Routing and availability

**Prefer local** uses unicast state reads and commands first. When the endpoint is unreachable before transmission or the local adapter lacks that operation, the command can use the cloud if authorized and online. **Local only** disables that fallback for basic controls. The account, vendor reports and firmware lookups still use the cloud. Schedules and rename each have a separate transport selection.

A local command requires a fresh preflight read. Once a write may have reached the device, there is no automatic replay over either transport. A later read must confirm the result. An error can mean the device performed the action but verification failed. Check the state before retrying.

The account normally loads through Switcher. Shared devices require current account access. Once loaded, paired owner devices can continue using the in-memory inventory during a temporary connectivity failure. The integration never creates a device based solely on a local broadcast.

## Optional restart during a cloud outage

After pairing a supported owner device, select **Reuse the saved connection**, choose **Local only**, then enable the restart option and confirm. The option is off by default. It supports the five protocol-1 water heaters, Power Plug and Heater. Switching to cloud or prefer local removes the enrollment.

If HA restarts during a connection failure, a recent owner check can authorize local power and timed runs on models that support them. HA needs a fresh local reading before it can show the device as available. The temporary inventory contains no cloud control password. All device settings and schedules still require a full account refresh after restart.

Enrollment expires within one hour of the last saved authenticated owner check. HA refreshes that check at most once every five minutes while the account is online. The private store contains the check time, entry revision, device IDs and random pairing identifiers. A configuration change, observed loss of ownership or authentication rejection invalidates eligibility. A transfer or revocation that happens while disconnected cannot be observed until the next successful account check. Leave this option off when immediate revocation is required.

## Explicit local schedules

`manage_schedules` defaults to `transport: cloud`. Choose `transport: local` explicitly for a paired protocol-1 device. The response includes `transport: local`. Always list schedules using the same transport before editing. IDs are scoped to that list. Local requests cannot fall back to a cloud operation. For shared devices the integration rechecks access with Switcher before a local request and again before a change.

* **List** returns the original timestamps, days and enabled flags, including disabled entries.
* **Create** is available for Touch, Mini, V4 and both V2 variants. The local library creates an enabled interval on the HA host's current calendar date, using its operating system time zone. Choose future start and end times on that date and specify the UTC offsets. An interval that fails to round-trip exactly through the library is rejected. Recurring days are supported. Creation checks the current local shutoff limit, duplicate intervals and the eight-slot capacity including disabled entries.
* **Delete** requires an existing local ID representable as a single decimal digit. Configure checks that the reviewed entry still matches the fresh device list.
* **Update** and other dates require choosing the cloud and reloading the list there. The local library cannot edit an existing entry in place.

Creation and deletion require confirmation. A readback must show the expected change and preserve the other schedules. If verification fails, reload the list before deciding whether to retry.

## Local settings

For the six protocol-1 models above, owners can select `transport: local` on `rename_device`. The local library accepts 2 to 32 printable ASCII characters with correct byte padding. Use the default cloud transport for Hebrew and other UTF-8 names. A local rename checks the device locally before writing and requires an online account to verify the new name in a fresh inventory read.

The Power Plug supports finite `plug_auto_off` settings of 61 to 1439 whole minutes through a paired route. The unlimited setting is outside the library's range and requires an authorized cloud path. The adapter checks the resulting local timer before confirming a change.
