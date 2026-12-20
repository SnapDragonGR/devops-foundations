# ops - backups and weekly updates for MCPC

Scripts live in `bin/` and are installed to `/usr/local/bin/`. Units live in `systemd/`
and are installed to `/etc/systemd/system/`. `pc/` holds what runs on the PC (gleb-arch).
Secrets are NOT in this repo. They are in `/etc/homelab/` on the server (mode 600) and in
`~/.config/mcpc-backup/` on the PC. The vault password is also in the password manager.

## What runs when

- Every night 04:30 (server): `homelab-backup --nightly`. Settings, databases and the
  Minecraft world go into the vault at `/srv/media/data/backups/restic`. Retention keeps
  at most 3 rolling snapshots each for `config` and `minecraft` (latest + ~1 week + ~1 month),
  plus 1 latest `pre-update` and 1 latest `pre-change` (pruned Sundays, or immediately via
  `sudo homelab-backup --tidy`).
- Every 4 hours while logged in (PC): `mcpc-pull` copies the vault to
  `/mnt/archive/mcpc-backups/restic` through a read-only login with the same compact retention.
- Monthly (PC): `mcpc-restore-test` proves that the copy can be restored.
- Thursday 02:00 (server): `homelab-update`. Snapshot, Debian updates, new container
  images, health check, rollback if something broke, reboot if needed.
- Every 30 minutes (server): `homelab-sub-clean`. Extracts missing clean EN/RU/ZH `.srt`
  text tracks, strips embedded MKV subtitle streams atomically (hardlink-safe), and
  removes `.idx`/`.sub`/`.sup` bitmap sidecars (defers while Jellyfin playback is active).

## Useful commands (server)

    sudo homelab-status                      # last backup, last update, snapshots, quarantine
    sudo homelab-backup --tidy               # prune old/legacy snapshots now (no new backup)
    sudo homelab-smoke-test                  # the health check
    sudo homelab-update --dry-run            # show what the update would do
    sudo homelab-sub-clean --dry-run         # preview subtitle extraction/strip/sidecar cleanup
    sudo homelab-rollback RUN APP            # put one app back (RUN = name of a folder
                                             # /var/lib/homelab-update/run-RUN)
    ls /var/log/homelab-update/              # one log per update run

A rollback keeps the broken settings as `/srv/media/config/APP.failed-RUN`. Remove such a
folder by hand once you no longer need it. `/var/lib/homelab-update/quarantine.json` lists
images that failed; they are skipped until a newer image appears. Debian's own automatic
upgrades are switched off in `/etc/apt/apt.conf.d/99-homelab-no-auto-upgrade`.

## The server died - rebuild from the PC copy

1.  Install Debian 13 on the new disk: host name MCPC, user gleb, address 192.168.31.218.
2.  Install Docker (docker-ce with the compose plugin), the NVIDIA driver and
    nvidia-container-toolkit, and: `apt install restic sqlite3 jq curl bind9-dnsutils git python3-yaml`.
3.  Mount the media disk at `/srv/media/data`. If that disk died too, create the folder
    on a new disk; the media itself is not in the backup.
4.  On the PC, copy the vault to the server:
    `rsync -a /mnt/archive/mcpc-backups/restic/ gleb@192.168.31.218:restic-copy/`
5.  On the server, as root, restore the newest settings snapshot into a work folder
    (it asks for the vault password from the password manager):
    `restic -r /home/gleb/restic-copy restore latest --tag config --target /root/restore`
6.  Put the pieces in place, keeping owners (`cp -a`): `/root/restore/srv/media/config`
    to `/srv/media/config`, `/root/restore/srv/media/compose` to `/srv/media/compose`,
    `/root/restore/etc/homelab` to `/etc/homelab`, `/root/restore/home/gleb/minecraft-fabric/.env`
    to its place. Compare `/root/restore/etc/fstab` and `/root/restore/etc/ssh` with the new
    system by hand; do not copy them blindly.
7.  Databases are stored apart as safe copies. Put them in, file by file:
    `cd /root/restore/srv/media/data/backups/staging/db/srv/media/config && find . -type f -exec cp -a --parents {} /srv/media/config/ \;`
8.  Minecraft world: `restic -r /home/gleb/restic-copy restore latest --tag minecraft --target /`
9.  `git clone` this repo to `~/devops-foundations`, recreate the two `.env` links
    (`servers/home-server/compose/.env` -> `/srv/media/compose/.env`,
    `servers/mc-server/.env` -> `/home/gleb/minecraft-fabric/.env`), then start the media
    stack from `servers/home-server/compose/`.
10. Reinstall these scripts and units from `ops/`, and move the vault copy to
    `/srv/media/data/backups/restic` (owner root, group backupro, see the build guide).
11. `/root/restore/srv/media/data/backups/staging/host-state/` lists the packages, mounts,
    timers and image versions the old server had.
12. Run `sudo homelab-smoke-test`. Then delete `/root/restore`: it holds secrets.

## Agent

An unprivileged `agent` user runs an AI homelab assistant in `~/work/devops-foundations`.
It has no access to secrets or live system changes and writes proposed edits as patches
to `/srv/agent-outbox/`.

- **Connect:** from the PC, run `ssh mcpc-agent`, then `work` to start the agent session.
- **Review and apply proposals:** read `NOTES.md` and the `*.patch` file(s) in
  `/srv/agent-outbox/<YYYYMMDD>-<topic>/`. To apply, run from `~/devops-foundations`:
  `git am /srv/agent-outbox/<YYYYMMDD>-<topic>/*.patch`, then follow the deploy and test
  steps in `NOTES.md`. Delete old outbox folders once you are done with them.
- **Kill switch:** run `sudo pkill -u agent` to stop all agent processes right away. To
  disable the agent completely, lock the account and move its sudoers rule away:
  `sudo usermod -L agent` and `sudo mv /etc/sudoers.d/homelab-agent /root/`.
- **Lost laptop:** remove the laptop in the Tailscale admin console, and delete its SSH key
  lines from both `authorized_keys` files (`/home/gleb/.ssh/authorized_keys` and
  `/home/agent/.ssh/authorized_keys`).
- **Change agent settings:** edit the files in `/etc/homelab-agent/`, then run
  `sudo homelab-agent-sync install`.

### Desktop Read-Only Telemetry Gate (`mcpc-agy`)

For desktop-driven development (`gleb-fedora`), a dedicated read-only SSH key lets `mcpc-ctl` query `homelab-agent` telemetry without opening an interactive shell on MCPC (`restart` and `reset-config` are blocked at the gate):

- **Canonical desktop wrapper:** `servers/home-server/ops/pc/mcpc-ctl` (installed to `~/.local/bin/mcpc-ctl` on `gleb-fedora`) acts as a thin transport wrapper with safe character/length checks and automatic `b64:` encoding for media paths; `homelab-agent-ssh-gate` on MCPC is the single authoritative command allowlist.
- **Fail-closed diagnostic views:** `homelab-agent-diag` (`/usr/local/bin/homelab-agent-diag`) provides allowlist-projected, strictly scrubbed JSON views across Recyclarr, Radarr/Sonarr, Bazarr, Seerr, Jellyfin (`encoding.xml` & transcode log summaries), `ffprobe` media probing (`/srv/media/data/media` -> `/data/media`), Prowlarr indexers, Gluetun/qBittorrent VPN state, and container runtime metadata, backed by a 3-layer secret tripwire (`DOMAIN`, `EMAIL`, Tailscale/public IPs, and exact credential substrings).
- **Human-run deploy helper (`sudo homelab-deploy`):** Routine live updates on MCPC run via `sudo homelab-deploy` (`ops`, `compose <service...>`, `restart <service>`) with `--dry-run`, `--allow-dirty`, `--allow-mc`, `--apply-ssh`, `--full-smoke`, `--no-backup`, and `--with-backup`. `ops`/`compose` take at most one shared `pre-change` snapshot (auto-skipped if a settings snapshot is <60m old), and simple `restart` skips backups unless `--with-backup` is passed. It also enforces script/visudo/compose validation, Gluetun + 3 VPN dependent recreate coupling (with 240s port-forward sync polling), `fail2ban` restart coupling on `swag`/`jellyfin`, and post-change `homelab-smoke-test`. (`/etc/homelab-agent/AGENTS.md` is never touched, and `/etc/ssh/sshd_config.d/` is only modified/reloaded with explicit `--apply-ssh` + `sshd -t` auto-revert.)
- **Install gate & helper scripts:**
  ```bash
  sudo ~/devops-foundations/servers/home-server/ops/bin/homelab-deploy ops
  ```
- **Authorize dedicated read-only key:** append to `/home/agent/.ssh/authorized_keys`:
  ```text
  from="192.168.31.0/24,100.64.0.0/10",restrict,command="/usr/local/bin/homelab-agent-ssh-gate" <pubkey>
  ```
- **Revoke:** remove that single key line from `/home/agent/.ssh/authorized_keys`. The interactive `ssh mcpc-agent` workflow stays intact alongside it as a fallback during Phase 1.

### Local Qwen Read-Only Inspector (`mcpc-qwen`, Phase 2A)

For unredacted secret/config/API diagnostics running 100% locally on `gleb-fedora`'s GPU (`Qwen4-35B-A3B` via Strata), a separate `qwenro` user is isolated from both `agent` and `gleb` with zero write or `docker` permissions:

- **Install inspector, gate, SSH hardening, and sudoers:**
  - `/usr/local/bin/homelab-qwen-inspect` (`0755`, `root:root`)
  - `/usr/local/bin/homelab-qwen-ssh-gate` (`0755`, `root:root`)
  - `/etc/ssh/sshd_config.d/qwenro.conf` (`0644`, `root:root`)
  - `/etc/sudoers.d/homelab-qwen-inspect` (`0440`, `root:root`)
- **Authorize dedicated read-only key:** `/home/qwenro/.ssh/authorized_keys` locked with:
  ```text
  from="192.168.31.202,100.64.0.0/10",restrict,command="/usr/local/bin/homelab-qwen-ssh-gate" <pubkey>
  ```
- **Kill switch / revoke:** `sudo pkill -u qwenro; sudo usermod -L qwenro && sudo rm -f /etc/sudoers.d/homelab-qwen-inspect` (or remove the key line from `/home/qwenro/.ssh/authorized_keys`).

