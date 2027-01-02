# Switcher account actions

Open **Settings → Devices & services → Switcher Cloud → Configure**. Choose the account first if several accounts are installed. Device IDs refer to Switcher’s cloud records. A circuit number identifies one line on a panel.

## Invitations and access

- In **Manage access to my devices**, select a device you administer. **View members** shows the owner and other users privately. **Invite a user** accepts one email address and optional additional devices. Review every device and the recipient before confirming.
- The invitation is one request with up to 255 unique physical device IDs. Every selected device must still belong to the account. If Switcher reports an unregistered address, an email might already have gone out. Check with the recipient before submitting again.
- **Revoke access** removes one other listed guest. **Leave a shared device** gives up your own access to all circuits. Leaving requires entering the device ID a second time and explicit confirmation. You will need another invitation to return.
- Leaving requires an unambiguous guest role on every cloud row, a current member list identifying the same guest and a different owner, and a second role check. If the server hides the roster from guests, this operation is unavailable. The guest path never sends the owner’s factory reset or recovery command. It cannot guarantee that Switcher will preserve a role change occurring after the last check.
- **Change my display name** changes the account nickname visible in device history. Acknowledgment confirms that Switcher accepted the request. It does not guarantee that past history will be relabeled.

## Password recovery

In **Add integration → Switcher Cloud → Reset a forgotten password**, enter your own account email and explicitly request a code. Enter the six digits, repeat the new password, and confirm. The integration makes a single request at each step. The change can sign out existing sessions. Use the new password when signing in or reauthenticating an existing entry. The reset flow never saves the code or updates other HA entries. The legacy Switcher connection does not use TLS. Do not place credentials or codes in automations or support logs.

## Administrator actions

Use **Developer tools → Actions** with the selected `config_entry_id`. Every write requires `confirm: true`. Avoid retries after a timeout because a request may already have reached Switcher.

| Action in the switcher_cloud domain | Inputs and result |
| --- | --- |
| `list_device_members` | `did`. Owner only. The response includes names, email addresses, roles and user IDs. Treat it as private. |
| `share_devices` | `email` and `devices`, an array of distinct device IDs. |
| `leave_shared_device` | `did` and the same `confirm_did`. The response includes `removed`, which is unknown when the refresh fails. |
| `set_nickname` | `nickname`, up to 10 characters subject to Switcher’s encoding limits. |
| `sort_groups` | `groups`, the complete ordered array of nonzero group IDs. |
| `sort_devices` | `group_id` and `devices`, the ordered array of all `did` and `line_no` pairs in that group. Use group 0 for ungrouped devices. |
| `breeze_profile` | Optional `did` to inspect the latest cached Breeze profile. Supply `query` to filter by all or part of an ID. Omit the device to browse the offline catalog. `offset` starts at zero and `limit` defaults to 10, up to 50. |

For sorting, use `manage_groups` with `list` or `list_devices` first. Reordering requires at least two items and an exact permutation. It never moves a device between groups. Re-read the list to verify the displayed order.

The Breeze lookup returns local profile capabilities, including power-toggle behavior, separate swing, supported modes, fan levels and temperature limits when available. Missing and unknown IDs are distinct. Library support does not guarantee physical compatibility. This action never transmits IR codes, pairs hardware, scans a network or sends credentials. Wi-Fi provisioning and direct IR capture remain unavailable. [The separate Breeze wizard](breeze.md) handles matching and supervised profile changes.

## Evidence and limits

All new operations were tested with simulated responses. No live email was requested, no password was changed, no real sharing or device operation was exercised. The following static references are from the Switcher iOS build documented in [verification](verification.md).

| Feature | Evidence |
| --- | --- |
| Sharing | SharedUsersAddUserViewController calls the batch request at `0x1002e331c`. OGEAPIS201ShareDevicesRequest serializes the count and device list at `0x1000a8ebc`–`0x1000a8fbc`. |
| Roster and guest exit | DeviceUserListViewController `0x1003aaa50` and `0x1003ab1ec`. The guest branches at `0x10017b758` and `0x10017b9e8` call the same leave request at `0x10017b7fc` and `0x10017ba84`. The owner branches have separate reset operations. |
| Profile and recovery | NickNameViewController `0x100103dbc`, report serializer `0x1000aeee4`. Reset controllers `0x1003ba06c` and `0x10030c5e4`, request serializers `0x10005785c` and `0x100058514`. |
| Sorting | Controller calls `0x1001c5814` and `0x1001570ac`, serializers `0x100065c2c` and `0x10009f8c8`, model property accessors `0x100370bd4` and `0x1003706b4`. |
| Breeze | IR capture `0x100218a00`, signal matching `0x100218c6c`, binding `0x10004ad78`, Wi-Fi discovery `0x1001655c8`. The offline browser uses only metadata computed from aioswitcher's installed catalog. |

## Removing an owned device

This experimental option is available only in **Configure → Remove a device I own**. It has no service for automations. It can erase Wi-Fi configuration and schedules and affects every circuit. Only use it while physically present, after safely shutting down the equipment and arranging for loss of access. For a borrowed or shared device use **Leave a shared device** instead.

1. Remove the saved LAN route and resolve any guest access first. HA checks for a sole owner, the same account and hardware address, all expected circuits, no active loads or motion and a live vendor session. These checks cannot replace physical supervision.
2. Review the model, ID and circuit count. The factory reset requires entering the full hardware address from the label and checking both confirmations. Acknowledgment is not proof of a completed reset. A missing response could mean the reset already took effect.
3. Verify the physical factory reset and offline state in person. Only then reopen the menu and choose the already-reset option. Re-enter the hardware address and confirm the removal from the Switcher account separately. The integration checks the roster, offline status and identity again and verifies disappearance from the refreshed inventory. It cannot independently prove a physical reset. If the device already disappeared, skip this step.

Forms expire after three minutes. A second submission of the same operation is blocked in memory for ten minutes, including after an ambiguous result. A restart clears this protection. Do not repeat an uncertain request. If eligibility changes, resolve the account or device issue first.

The iOS 2.59 DeleteSwitcher controller at `0x1001e8cac` selects six S201 variants and a separate remaining-device path. The owner checks at `0x1001e8ddc` and `0x1001e90b0` lead to recovery before removal. These are distinct from the guest action. Both stages have synthetic tests for the 19 mapped model identifiers. No real reset or vendor removal was used to test them.
