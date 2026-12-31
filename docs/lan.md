# Local control with optional cloud fallback

Use **Configure → Local connection and cloud fallback** on an existing Switcher Cloud account. Each physical device can have its own route. Changing routes preserves existing entities, automations and Recorder history.

## Pairing

1. Make sure you have permission to connect to that device directly. Choose the device and the desired mode. A filled circle indicates an existing local configuration.
2. Optionally select **Listen for local broadcasts during setup**. The listener runs briefly and sends no probes. Only a unique match by model and hardware address is offered. Check the suggested address and LAN ID. A busy discovery port, an isolated VLAN, or a routed VPN can prevent discovery.
3. If needed, enter the private IPv4 address reachable from HA, the six-character hexadecimal LAN ID and the two-character hexadecimal login key or vendor token when prompted. Use values from an authorized LAN pairing or local discovery. Do not substitute an account password or cloud ID. Token-protected devices require a valid token issued by Switcher. Check the physical device identity carefully. A successful TCP response alone cannot establish identity.
4. Confirm to save and start polling. Credentials are held in HA configuration and can be copied into backups. Keep them private. Reserve a stable address on the router. Never expose the device ports to the public internet.
5. Check **My devices and permissions** and the `state_source` and `control_mode` attributes on supported controls. To remove local credentials, select **Cloud only**. A previously paired device can be removed even if the share was revoked.

## Network and model support

The LAN adapter uses [aioswitcher](https://github.com/TomerFi/aioswitcher). Direct control uses a TCP connection from HA to the device. For a VPN setup, both outbound and return routes must work. An upstream router, client isolation or overlapping address space may prevent this even if the VPN itself is connected. The optional listener uses the library's UDP discovery ports. Manual addressing does not require forwarding broadcasts.

| Device | Local operations | TCP | Credentials beyond the LAN ID |
| --- | --- | --- | --- |
| Touch, Mini, V4, V2 ESP and QCA | Power, timed runs, automatic shutoff, readings | 9957 | Login key |
| Power Plug | Power and readings | 9957 | Login key |
| Heater | Power, timed runs, readings | 10000 | Vendor token |
| Runner, Runner Mini | Position, stop, child lock, readings | 10000 | None |
| Runner S11, S12 | Shutters and light switches on accessible circuits | 10000 | Vendor token |
| Light SL01–SL04 and Mini variants in the device list | On/off for accessible circuits | 10000 | Vendor token |
| Breeze | Basic climate control using an already paired remote, readings | 10000 | None |
| On Wall S216 | Cloud only | — | — |

Support is experimental. The adapter covers 18 of the 19 known product identifiers. On hosts using aioswitcher 6.8 the SL04 requires manual pairing. Its compatibility client uses the library's public token, framing and message helpers for all four circuits. Synthetic tests compare all four reads and both switch commands per line against version 6.9. Hosts with native SL04 support use it directly. Discovery in 6.8 is more limited than in 6.9. A mixed panel uses the same address for all accessible lines and separate shutter and light indices. Timed lighting and Breeze timers use the cloud. The adapter never rounds a timer to a different duration.

To switch between the two local modes, select **Reuse the saved connection to change modes**. Review and confirm the private address and ID. The key and token stay hidden. A concurrent edit or a changed device identity cancels the operation.

## Routing and availability

**Prefer local** uses unicast state reads and commands first. When the endpoint is unreachable before transmission or the local adapter lacks that operation, the command can use the cloud if authorized and online. **Local only** disables that fallback for basic controls. Changing this setting does not move cloud account management, reports, firmware lookups, schedules or other vendor settings to the LAN.

A local command requires a fresh preflight read. Once a write may have reached the device, there is no automatic replay over either transport. A later read must confirm the result. An error can mean the device performed the action but verification failed. Check the state before retrying.

The account still loads through Switcher. Shared devices require current account access. Once loaded, paired owner devices can continue using the in-memory inventory during a temporary connectivity failure. This does not apply after authentication rejection, loss of access or a cold restart. The integration never creates a device based solely on a local broadcast.
