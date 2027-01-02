# Install Switcher Cloud

This community fork extends [Shaul Bar-Lev’s Switcher Cloud](https://github.com/shaulbarlev/switcher-cloud). It keeps the same `switcher_cloud` domain. Back up Home Assistant before switching sources. Use one repository per integration domain.

1. [Open the integration in Home Assistant](https://my.home-assistant.io/redirect/hacs_repository/?owner=roeidalm&repository=ha-switcher-cloud&category=integration). Alternatively, choose **Marketplace → Add from link** or **HACS → Custom repositories**.
2. Enter `https://github.com/roeidalm/ha-switcher-cloud` and select **Integration**.
3. Open **Switcher Cloud**, show beta versions and select the [tagged release](https://github.com/roeidalm/ha-switcher-cloud/releases). Install and restart Home Assistant if prompted. Get future updates through the same manager.
4. Under **Settings → Devices & services → Add integration**, select **Switcher Cloud**. Sign in using the invited account. An empty account can receive invitations.
5. Under **Configure → Invitations**, verify the invitation, choose accept or decline, and confirm. Access depends on the role granted by the owner. Check the model and state before operating any device.

Under **Configure → My devices and permissions**, check the latest account snapshot for devices you own and those without admin access. The list groups circuits per device and shows online status and firmware. A shared device can appear even if there are no unread invitations.

For optional direct control, open **Configure → Local connection and cloud fallback**. Review the [LAN control matrix and pairing steps](lan.md). The default remains cloud only.

## Sidebar and controls

Open **Switcher** in the HA sidebar as an administrator. The panel uses existing HA state and Recorder data. Choose a device or circuit and select a daily or monthly range. Select a column for its daily estimate and coverage. Hatched columns indicate missing data. Set an optional tariff under **Tariff and report privacy** to estimate cost. Viewing the dashboard uses cached state and history. A separate confirmation is required to operate a device from this panel. [Panel controls and voice exposure](panel.md). [Desktop example](screenshots/overview-he.png) and [mobile example](screenshots/overview-mobile-he.png) use synthetic data.

## Watch for a new invitation

Open **Configure → Invitation watch and saved copies** to review the local status, view saved offers or explicitly start or stop a watch. The latest read summary, also returned as `last_read` by a live `list_invitations` call, counts messages before filtering and distinguishes expired, resolved and actionable shares. It resets on reload. A cache-only call returns `last_read: null`. Each invitation's `use_until` is a Unix timestamp limiting local use. A message already delivered to another client can be absent from the unread inbox.

If an offer disappears during the final check, the integration asks again before using the saved copy. It blocks saved-only decisions when the check is incomplete. Invitations with distinct message IDs stay separate even when they refer to the same share.

Use the administrator action `switcher_cloud.watch_invitations` with your config entry and `action: start`. Check `action: status` for an armed watch, a successful first check, no storage failure and a first capture before requesting a new invitation. The watcher checks on an unread signal and every minute. It survives restarts and stops when it saves a new invitation, after seven days, or on `action: stop`. Starting a new watch after stopping resets the raw captures. Status and `list_invitations` with `cached_only: true` read only local data.

The first inbox body, first nonempty body and first body with an actionable invitation may include other messages. While armed, the integration saves these bodies before filtering and keeps an in-progress copy during decoding. Private HA storage provides file permissions without additional encryption. Protect backups. Entries expire after seven days and are pruned while the integration is running or at the next load. Removing the config entry deletes its active store.

Even without a watch, opening the inbox saves up to 100 pending invitations per account for up to seven days. Under **Configure → Invitations**, saved copies are identified by message ID. They require a separate confirmation. A saved copy may be expired or withdrawn. The server decides whether it can still be answered. The admin response action requires explicit `allow_saved: true` for a saved-only invitation. Do not automate acceptance. Watching and listing send no decisions or device commands.

Related invitations keep their own IDs. A common nonzero reference is a reason to review access, not proof that two invitations are identical. The inbox lists pending sibling IDs in `related` and recent decisions or delivery attempts in `recent`. Review them before responding. To respond using the admin action, provide the exact reviewed list of recent message IDs as strings in `reviewed_related`. An empty list is the default. A change in the recent set blocks sending. This check is independent of saved-copy consent.

## Before connecting

The device must already have internet access and belong to a Switcher account. The integration uses outbound TCP port 9091 without TLS. Use a unique password and protect HA storage and backups. The report service uses unencrypted HTTP and is disabled by default. Enabling it allows a session token and account and device identifiers to travel without TLS. Choose Home Assistant as the data source to use Recorder instead.

## Coverage

The integration maps 19 product identifiers in offline tests. Hardware, firmware and access rights vary. This beta has no guarantee of complete app or premium feature coverage. Wi-Fi provisioning, direct IR capture and firmware installation require separate support. A shared account cannot assume ownership rights.

- [Breeze matching and supervised binding](breeze.md)
- [Account actions and sharing](account-actions.md)
- [App feature matrix in Hebrew](coverage.md)
- [History and electricity reports](history.md)
- [Firmware availability and limitations](firmware.md)
- [Settings by model](settings.md)
- [Protocol evidence and tests](verification.md)

## Releases

Marketplace and HACS install only `custom_components/switcher_cloud` from the selected GitHub ref. The MIT license is included in this directory. The release tag must match the manifest version exactly. For a beta, mark the GitHub release as a prerelease. Run the checks in [verification](verification.md) and wait for the validation workflow before publishing.
