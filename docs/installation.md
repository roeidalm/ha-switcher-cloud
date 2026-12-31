# Install Switcher Cloud

This community fork extends [Shaul Bar-Lev’s Switcher Cloud](https://github.com/shaulbarlev/switcher-cloud). It keeps the same `switcher_cloud` domain. Back up Home Assistant before switching sources. Use one repository per integration domain.

1. [Open the integration in Home Assistant](https://my.home-assistant.io/redirect/hacs_repository/?owner=roeidalm&repository=ha-switcher-cloud&category=integration). Alternatively, choose **Marketplace → Add from link** or **HACS → Custom repositories**.
2. Enter `https://github.com/roeidalm/ha-switcher-cloud` and select **Integration**.
3. Open **Switcher Cloud**, show beta versions and select the [tagged release](https://github.com/roeidalm/ha-switcher-cloud/releases). Install and restart Home Assistant if prompted. Get future updates through the same manager.
4. Under **Settings → Devices & services → Add integration**, select **Switcher Cloud**. Sign in using the invited account. An empty account can receive invitations.
5. Under **Configure → Invitations**, verify the invitation, choose accept or decline, and confirm. Access depends on the role granted by the owner. Check the model and state before operating any device.

## Before connecting

The device must already have internet access and belong to a Switcher account. The integration uses outbound TCP port 9091 without TLS. Use a unique password and protect HA storage and backups. The report service uses unencrypted HTTP and is disabled by default. Enabling it allows a session token and account and device identifiers to travel without TLS. Choose Home Assistant as the data source to use Recorder instead.

## Coverage

The integration maps 19 product identifiers in offline tests. Hardware, firmware and access rights vary. This beta has no guarantee of complete app or premium feature coverage. Wi-Fi provisioning, learning a new remote, calibration and firmware installation require separate support. A shared account cannot assume ownership rights.

- [History and electricity reports](history.md)
- [Firmware availability and limitations](firmware.md)
- [Settings by model](settings.md)
- [Protocol evidence and tests](verification.md)

## Releases

Marketplace and HACS install only `custom_components/switcher_cloud` from the selected GitHub ref. The MIT license is included in this directory. The release tag must match the manifest version exactly. For a beta, mark the GitHub release as a prerelease. Run the checks in [verification](verification.md) and wait for the validation workflow before publishing.
