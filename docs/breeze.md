# Matching a Breeze air-conditioner remote

Open **Settings → Devices & services → Switcher Cloud → Configure → Match a Breeze remote**. This wizard works with Breeze (0E01). An existing controller must already be registered with Switcher. Testing and binding are experimental. Only the simulated workflow has been verified.

## Search and compare

1. Leave **Offline catalog only** selected to browse without a device or choose a cloud-enabled controller you own. A guest can browse the offline catalog. The wizard requires ownership for all actions associated with a controller.
2. Search by part of a profile ID or paste a decoded **HexCode** from a known IR key. An exact key can occur in several profiles. Select an optional mode and swing requirement to narrow the candidates. Selecting both requires swing support in the selected mode. The catalog comes from the installed aioswitcher package. It excludes profiles whose IDs cannot fit the controller's eight-byte field.
3. For a vendor match, select an owned controller and supply a captured **IRValueV2** payload as hexadecimal. Leave **HexCode** empty and explicitly consent to sending the sample and controller ID to Switcher. This is the payload from the controller's IR recording, without any transport header. A decoded key, a TV remote number or a raw list of pulse timings will not substitute for that payload. The vendor connection has no TLS. Only submit your own AC remote sample. Results are restricted to IDs supported by the local catalog. An optional manufacturer filter searches only names supplied in the vendor match reply. A profile without a reported manufacturer is omitted when the filter is set. Clear the filter if no matches are shown.
4. Select a candidate to inspect modes, available fan levels, swing, temperature limits and whether it uses a power toggle. Return to compare more candidates. No search or comparison transmits IR or alters a controller. The integration does not save the submitted recording in HA settings or entities.
5. With an owned device, select **Check this profile against the Switcher catalog** to request metadata for that candidate only. A check mark indicates agreement on the identifier, appliance type, power behavior and OFF key. The manufacturer appears if the response includes it. The check enables additional actions for eligible candidates. The integration retrieves the profile again before a write and stops on a change to the reviewed signals or binding data.

The wizard cannot yet open a physical IR listening session. The app delivers the V2 sample through its local Breeze handler. Its cloud listener uses a different format. Without a sample, use the profile ID or capability search. The app's local capture requires the controller to hear the original remote in the room. A routed VPN does not supply the physical signal.

## Test or bind

Choose just one action after selecting a candidate. The following operations use the cloud. A local-only connection cannot run them. With **Prefer local**, the cloud operation is explicitly named in the confirmation. No action runs at startup or on selecting a profile.

* **Review a single OFF test** sends one IR command. An incorrect remote profile can change the state of an appliance. Stay with the AC, ensure the change is safe and verify what happened. The acknowledgment describes the controller request only. The selected profile is left unchanged on the controller.
* **Review one shared power button test** is available on a verified toggle profile with a matching OFF entry. Verify the AC is already running. A shared power command can turn it on or off. A separate acknowledgment of that risk is required.
* **Cooling or heating test** sends one command at 24 °C with low fan. Only modes with an exact matching low-fan key in both catalogs are offered. The AC must already be running. Check the physical state and confirm that changing the mode is safe. No previous settings are restored automatically.
* **Review remote replacement** changes the real controller profile. Turn the AC off first and review existing timers. Existing schedules can contain IR codes from the old profile. After binding, inspect those schedules and the physical response before using them. Re-create affected schedules as needed. Binding never triggers a separate IR test.

Enter both the controller ID and the candidate ID exactly, confirm that you are present and authorize the individual operation. The confirmation expires after two minutes. A new action requires a new review. A lost response can leave the outcome uncertain. Check the controller before considering another action. After any IR test or an unverified replacement, controls for that device are unavailable until a fresh account inventory arrives.

Both catalogs must contain the same OFF key, including for shared power profiles. A profile without this key is browse-only. Toggle profiles require an explicit catalog check and an additional acknowledgment. Turning the AC off before binding also applies to toggle remotes. Missing or malformed vendor metadata, an active countdown, a changed controller or a changed owner block the write. The vendor supplies the controller's local analysis parameters. Their behavior on real firmware has not been validated. After binding, a fresh account inventory must report the requested ID before HA reports success. Existing Breeze climate controls can then use the configured cloud or supported LAN route.

## Verification scope

The reference was the iOS app identified in [verification](verification.md). Static inspection located these paths in the annotated executable.

| Evidence | Interpretation |
|---|---|
| `BreezeMatchIRSignalVC` at `0x100218b0c` and `0x100218c6c` | Listening is separate from matching. The cloud match uses appliance type 7 and brand selector 0. |
| `BreezeSelectMatchIRSetVC` at `0x1000eb118`, `0x1000eb4cc` and `0x1000ebda4` | Profile lookup, binding and a single IR transmission are separate operations. The SDK contains local and cloud routes. |
| `NVRemoteAnalyzeManager` at `0x1001b70b8` and `0x1001b7348` | 0x1A04 carries a compressed profile, 0x1A03 a candidate list. The app invokes inflate with window setting 47. The HA parser caps decompressed size and rejects trailing data. |
| `OGEAPIBindIRMateInfraredCodeV2Request` at `0x10008e1a4`, `0x10008e44c` and `0x10008e4b8` through `0x10008e5c8` | Binding uses sub-operation 8, appliance type, ID, two lengths, UTF-8 OFF command and local analysis bytes. |

### Additional REA checks for the 1.7 beta

* `RemoteConnect.dataParser0x0402` dispatches curtain and mixed panels at `0x1001a9924` through `0x1001a9950`. Its 0x0406 handler builds a waveform dictionary and calls `receiveInfraredSignal` at `0x1001a9728`. The Breeze matching screen instead consumes `didReceiveIRMateInfraredSignal` at `0x100218a30`, supplied by the local device handler at `0x10020e950`. A cloud path for that V2 sample could not be verified. The wizard never opens the receiver.
* `BreezeHomeViewController.getIRONValueString` distinguishes power types at `0x1000f6114`. The binding screen selects the OFF key at `0x1000eb804` for either type. The matching UI transmits a single selected IR value at `0x1000ebda4`. The two optional mode trials use exact keys from the installed library, subject to vendor agreement.
* The capture identifiers are `ev_7775eb01ace7bb4917d0a2e75298aebcb196b18ab656f16c1bfee2db58e08daf`, `ev_f10f15dbc660df278ee46a02c44fb4565111b680364b59e3cfcd76c2db943740` and `ev_db72ccf96ec5752c54859cd0fc32711ff4a2b07dba6d3d4f1f0a9814cce230af`.

The checks in `tests/test_breeze_match.py` use generated frames, a mocked controller, HA option flows and the installed local catalog. No app executable, private user data or vendor codes are bundled in this repository.
