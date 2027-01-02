# Matching a Breeze air-conditioner remote

Open **Settings → Devices & services → Switcher Cloud → Configure → Match a Breeze remote**. This wizard works with Breeze (0E01). An existing controller must already be registered with Switcher. Testing and binding are experimental. Only the simulated workflow has been verified.

## Search and compare

1. Leave **Offline catalog only** selected to browse without a device or choose a cloud-enabled controller you own. A guest can browse the offline catalog. The wizard requires ownership for all actions associated with a controller.
2. Search by part of a profile ID or paste a decoded **HexCode** from a known IR key. An exact key can occur in several profiles. The catalog comes from the installed aioswitcher package. It excludes profiles whose IDs cannot fit the controller's eight-byte field.
3. For a vendor match, select an owned controller and supply a captured **IRValueV2** payload as hexadecimal. Leave **HexCode** empty and explicitly consent to sending the sample and controller ID to Switcher. This is the payload from the controller's IR recording, without any transport header. A decoded key, a TV remote number or a raw list of pulse timings will not substitute for that payload. The vendor connection has no TLS. Only submit your own AC remote sample. Results are restricted to IDs supported by the local catalog.
4. Select a candidate to inspect modes, available fan levels, swing, temperature limits and whether it uses a power toggle. Return to compare more candidates. No search or comparison transmits IR or alters a controller. The integration does not save the submitted recording in HA settings or entities.

The wizard cannot yet open a physical IR listening session. If a sample is unavailable, use the profile ID search. The app's local capture requires the controller to hear the original remote in the room. A routed VPN does not supply the physical signal.

## Test or bind

Choose just one action after selecting a candidate. Both actions use the cloud. A local-only connection cannot run them. With **Prefer local**, the cloud operation is explicitly named in the confirmation. Neither action runs at startup or on selecting a profile.

* **Review a single OFF test** sends one IR command. An incorrect remote profile can change the state of an appliance. Stay with the AC, ensure the change is safe and verify what happened. The acknowledgment describes the controller request only. The selected profile is left unchanged on the controller.
* **Review remote replacement** changes the real controller profile. Turn the AC off first and review existing timers. Existing schedules can contain IR codes from the old profile. After binding, inspect those schedules and the physical response before using them. Re-create affected schedules as needed. Binding never triggers a separate IR test.

Enter both the controller ID and the candidate ID exactly, confirm that you are present and authorize the individual operation. The confirmation expires after two minutes. A new action requires a new review. A lost response can leave the outcome uncertain. Check the controller before considering another action.

The wizard accepts only a discrete OFF code that agrees in the local and vendor catalogs. A toggle-only profile can be inspected but cannot be tested or assigned here. Missing or malformed vendor metadata, an active countdown, a changed controller or a changed owner block the write. The vendor supplies the controller's local analysis parameters. Their behavior on real firmware has not been validated. After binding, a fresh account inventory must report the requested ID before HA reports success. Existing Breeze climate controls can then use the configured cloud or supported LAN route.

## Verification scope

The reference was the iOS app identified in [verification](verification.md). Static inspection located these paths in the annotated executable.

| Evidence | Interpretation |
|---|---|
| `BreezeMatchIRSignalVC` at `0x100218b0c` and `0x100218c6c` | Listening is separate from matching. The cloud match uses appliance type 7 and brand selector 0. |
| `BreezeSelectMatchIRSetVC` at `0x1000eb118`, `0x1000eb4cc` and `0x1000ebda4` | Profile lookup, binding and a single IR transmission are separate operations. The SDK contains local and cloud routes. |
| `NVRemoteAnalyzeManager` at `0x1001b70b8` and `0x1001b7348` | 0x1A04 carries a compressed profile, 0x1A03 a candidate list. The app invokes inflate with window setting 47. The HA parser caps decompressed size and rejects trailing data. |
| `OGEAPIBindIRMateInfraredCodeV2Request` at `0x10008e1a4`, `0x10008e44c` and `0x10008e4b8` through `0x10008e5c8` | Binding uses sub-operation 8, appliance type, ID, two lengths, UTF-8 OFF command and local analysis bytes. |

The checks in `tests/test_breeze_match.py` use generated frames, a mocked controller, HA option flows and the installed local catalog. No app executable, private user data or vendor codes are bundled in this repository.
