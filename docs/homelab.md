# Homelab (z840)

Personal homelab built around one strong server, replacing common SaaS dependencies with self-hosted equivalents and building infrastructure skills along the way. Goal arc: media (Jellyfin) -> files/backup -> an "enterprise" identity stack (Kerberos + LDAP + SSSD) built from upstream components, not appliances.

## Principles

- **Declarative everything.** All configuration lives in the flake. If something can't be expressed in Nix, wrap it in a NixOS module that does.
- **One strong node over a cluster.** Complexity comes from services, not orchestration. A single Z840 with proper ZFS replaces a 3-node Proxmox cluster for the foreseeable future.
- **Build from components, not appliances.** When learning a technology (Kerberos, LDAP, DNS, CA), use the upstream daemons (MIT KDC, OpenLDAP, BIND, step-ca). Avoid all-in-one bundles that hide the protocol layer.
- **FOSS-first, no Microsoft.** AD-free identity stack. Linux clients via SSSD.
- **Real consequences.** Services replace things actually used daily (media, files, VPN). Forces fixing issues rather than abandoning the lab.

## Hardware (host)

- **CPU/RAM**: 2x Xeon E5-2650 v3 (20c / 40t), 256 GB DDR4 ECC
- **GPU**: Quadro M5000 8 GB (for transcode / passthrough later)
- **PSU**: 1125 W
- **Boot disk**: 512 GB Kingston NVMe on motherboard M.2
- **Bulk storage**: 4x WD HC550 16 TB SATA (enterprise CMR) — active RAIDZ2 pool `tank`
- **Fast tier (planned)**: 2x Kingston Fury Renegade 2 TB NVMe on PCIe adapters -> mirror, pool `fast`
- **HBA**: built-in LSI SAS2308-IR in pass-through (drives appear as raw `sda`-`sdd`; boot NVMe is on the motherboard M.2, not on the HBA)
- **NIC**: 2x 1 GbE on-board; Mellanox ConnectX-3 dual SFP+ planned for 10G

## Other hardware (not yet deployed)

- MikroTik CRS326-24G-2S+RM — managed switch, VLAN trunking
- Protectli VP2430 (Intel N150, 8 GB, 500 GB NVMe, coreboot) — future OPNsense firewall
- CyberPower 1600VA UPS — clean shutdown via NUT

## Architecture

- **Virtualization**: libvirt + KVM as the default for full VMs (lab Rocky/Debian guests for the identity stack). NixOS containers (`containers.*`) for lightweight Nix-managed services. Docker via `virtualisation.oci-containers` reserved as an escape hatch for upstream containers without good Nix equivalents.
- **Storage**: one active pool and a planned fast tier. `tank` (raidz2 on 4x HC550, general-purpose; `recordsize=1M` only on the `tank/media` dataset, other datasets keep the 128 KiB pool default). `fast` (mirror on 2x NVMe, default recordsize for VM disks / databases). `tank` is the bulk pool — media is the first tenant, not the only one; see `docs/storage.md` for dataset-creation conventions.
- **Network (future)**: Telia ISP gateway -> Protectli (OPNsense) -> MikroTik trunk -> 5 VLANs (mgmt, servers, lab, IoT, guest). WireGuard for remote access.
- **Identity (future)**: standalone MIT Kerberos KDC + OpenLDAP/389-ds + BIND + step-ca, with SSSD on Linux clients. Lab VMs join the realm; bare-metal hosts stay independent.

## Current state

- Flake-managed via `hosts/z840` in `~/nixos-config`. Bootloader: systemd-boot (no Lanzaboote).
- OpenSSH: key auth only, password auth and root login disabled.
- The host imports `tank` at boot and runs the media stack, T3 Code, Rex and build services.
