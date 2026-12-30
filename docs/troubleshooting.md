# Troubleshooting

Symptom-first. Find the error message you actually saw — the headings quote the
strings `plate` prints. If you don't see yours, run `plate preflight` and
`plate doctor` first; between them they cover config, OrcaSlicer, MQTT, and
FTPS.

Still stuck? [Open a bug report](https://github.com/DLANSAMA/platecli/issues/new?template=bug_report.yml)
or [ask in Discussions](https://github.com/DLANSAMA/platecli/discussions). Paste
the `plate doctor` output — but check first that no access code is visible.

**Contents**

- [First: the two diagnostic commands](#first-the-two-diagnostic-commands)
- [MQTT connection failed (doctor stage 2 of 4)](#mqtt-connection-failed-doctor-stage-2-of-4)
- ["Connection failed: rc=5" (or any other rc)](#connection-failed-rc5-or-any-other-rc)
- [LAN mode is off, or the access code rotated](#lan-mode-is-off-or-the-access-code-rotated)
- [Certificate fingerprint mismatch](#certificate-fingerprint-mismatch)
- [Upload or download succeeded but `size_verified` is false](#upload-or-download-succeeded-but-size_verified-is-false)
- [FTPS connection failed, or uploads hang at 0%](#ftps-connection-failed-or-uploads-hang-at-0)
- [The printer is on the network but nothing reaches it (VLAN / AP isolation / guest Wi-Fi)](#the-printer-is-on-the-network-but-nothing-reaches-it-vlan--ap-isolation--guest-wi-fi)
- [OrcaSlicer or its BBL profiles were not found](#orcaslicer-or-its-bbl-profiles-were-not-found)
- [Slicing fails on a headless Linux box (xvfb-run missing)](#slicing-fails-on-a-headless-linux-box-xvfb-run-missing)
- [gmsh not found, so STEP/STP files cannot be converted](#gmsh-not-found-so-stepstp-files-cannot-be-converted)
- [Setup finds no printers (mDNS discovery)](#setup-finds-no-printers-mdns-discovery)
- [zeroconf is not installed, so auto-discovery is disabled](#zeroconf-is-not-installed-so-auto-discovery-is-disabled)
- [Docker not found in PATH when taking a snapshot](#docker-not-found-in-path-when-taking-a-snapshot)
- [The camera TLS certificate does not match the pinned fingerprint](#the-camera-tls-certificate-does-not-match-the-pinned-fingerprint)
- [Snapshot fails and mentions `camera_allow_streamer`](#snapshot-fails-and-mentions-camera_allow_streamer)
- [H2-series snapshot gets no image (LAN Only Liveview)](#h2-series-snapshot-gets-no-image-lan-only-liveview)
- [Printer returned only partial status updates](#printer-returned-only-partial-status-updates)
- [A print is refused with "verify failed", or print starts time out (Developer Mode)](#a-print-is-refused-with-verify-failed-or-print-starts-time-out-developer-mode)
- [plate can't slice for or start prints on a dual-nozzle printer](#plate-cant-slice-for-or-start-prints-on-a-dual-nozzle-printer)
- [The file was not found on the printer](#the-file-was-not-found-on-the-printer)
- [Timed out waiting for the printer to acknowledge print start](#timed-out-waiting-for-the-printer-to-acknowledge-print-start)
- [Print failed with error code 83935248](#print-failed-with-error-code-83935248)
- [Downloads: DNS resolution failed, or no safe/reachable IP addresses found](#downloads-dns-resolution-failed-or-no-safereachable-ip-addresses-found)
- [Access code problems: missing file, or an inline code in config.json](#access-code-problems-missing-file-or-an-inline-code-in-configjson)
- ["Atomic replace is unavailable ... writing in place instead"](#atomic-replace-is-unavailable--writing-in-place-instead)
- [Config not found — and where the config file actually lives](#config-not-found--and-where-the-config-file-actually-lives)
- [Missing dependency: paho-mqtt](#missing-dependency-paho-mqtt)
- ["plate tui requires the TUI extra"](#plate-tui-requires-the-tui-extra)
- ["plate tui is interactive" — exit 5 in a script, pipe, or with --json](#plate-tui-is-interactive--exit-5-in-a-script-pipe-or-with---json)
- [My TUI override was accepted but changed nothing](#my-tui-override-was-accepted-but-changed-nothing)
- [Nothing happens when I run a print command](#nothing-happens-when-i-run-a-print-command)

## First: the two diagnostic commands

```bash
plate preflight   # local only: config, OrcaSlicer, profiles, gmsh, xvfb-run, docker, zeroconf
plate doctor      # talks to the printer: config -> MQTT -> FTPS; reports cert-pin status (add -v for LAN IP and full fingerprint)
plate config show # the effective config, with secrets redacted
plate config validate --strict
```

`preflight` never touches the network, so it works before the printer is set up.
`doctor` runs four numbered stages and tells you which one failed:
`[1/4] Checking config`, `[2/4] Verifying MQTT connectivity`,
`[3/4] Verifying FTPS connectivity`, `[4/4] Checking OrcaSlicer availability`
(the last one only warns).

Both accept `--json` if you are driving `plate` from a script or an agent.

## MQTT connection failed (doctor stage 2 of 4)

`plate doctor` stage `[2/4]` reports that it could not reach the printer's MQTT
broker and suggests checking that the printer is on and the access code is
correct. In rough order of likelihood:

1. **LAN mode is off.** See [LAN mode is off, or the access code rotated](#lan-mode-is-off-or-the-access-code-rotated).
2. **Wrong or stale access code.** The LAN access code is *not* your Bambu
   account password, and it changes when you toggle LAN mode or factory-reset
   the printer. Re-read it on the printer touchscreen and update it:
   ```bash
   export PLATE_CODE='12345678'
   plate setup --access-code-env PLATE_CODE --access-code-file ~/.config/bambu/access_code
   ```
   (Put the code in `PLATE_CODE` first so it never lands in shell history.)
3. **Wrong IP.** DHCP moved the printer. Give it a static lease, then re-run
   `plate setup --printer-ip <new-ip>`.
4. **Port 8883 blocked** between you and the printer — see
   [VLAN / AP isolation](#the-printer-is-on-the-network-but-nothing-reaches-it-vlan--ap-isolation--guest-wi-fi).

Quick manual check that the port is even open:

```bash
# Linux/macOS
nc -vz <printer-ip> 8883
# Windows PowerShell
Test-NetConnection <printer-ip> -Port 8883
```

## "Connection failed: rc=5" (or any other rc)

This is the raw MQTT CONNACK return code from the printer's broker, surfaced
verbatim. The one you will almost always see is:

| rc | Meaning | What to do |
|----|---------|-----------|
| 4 | Bad username or password | The access code is wrong. Re-read it from the touchscreen. |
| 5 | Not authorised | Access code rotated, or LAN mode was re-enabled (which regenerates it). |
| 3 | Server unavailable | Printer is booting, or mid-firmware-update. Wait and retry. |

The MQTT username is always `bblp`; the password is the LAN access code. If you
changed `username` in `config.json`, change it back.

## LAN mode is off, or the access code rotated

`plate` is LAN-only by design — it never talks to Bambu's cloud. The printer
must have LAN mode (sometimes "LAN Only Mode" / "LAN Mode") enabled in its
network settings, and that screen is where the IP, serial, and access code all
come from.

After *any* of the following, the access code changes and you must re-run setup:

- toggling LAN mode off and on
- a factory reset
- some firmware updates
- binding/unbinding the printer to a different account

```bash
plate setup            # interactive; re-reads everything
plate doctor           # confirm end to end
```

## Certificate fingerprint mismatch

The printer presents a self-signed TLS certificate. `plate` pins its SHA-256 in
the `cert_fingerprint` config key and refuses to connect if it changes, reporting
the expected and actual fingerprints. This is working as intended, and it is the
control that makes LAN traffic trustworthy.

**A firmware update regenerates the certificate**, so this error after an update
is expected and benign. Re-pin it:

```bash
plate doctor --json   # always includes certificate_fingerprint
```

Once a pin is already set, human `plate doctor` is hex-free on a match unless
you pass `-v` (which then prints the live SHA-256; the LAN IP is also
`-v`-only). On a mismatch it warns and shows the first eight hex characters of
the live cert. `plate doctor --json` always includes `certificate_fingerprint`
— use that value (or `plate setup --cert-fingerprint <hex>`) to re-pin after a
firmware update. Both the bare-hex and colon-separated forms are accepted —
the value is normalised (lowercased, colons and spaces stripped) before
comparison.

**If you did NOT just update firmware**, do not blindly re-pin — a mismatch is
also what an on-path attacker looks like. Confirm you are on the network you
think you are on first.

`insecure_tls: true` disables verification entirely. It is a last resort, the
CLI warns whenever it is set, and it should never be your permanent answer to
this error.

## Upload or download succeeded but `size_verified` is false

Some firmware omits the FTPS `SIZE` reply after `STOR`/`RETR`. For uploads,
`plate` then reads the size from a directory listing (`MLSD`, then `LIST`).
Only if neither works does it treat the transfer as done with a warning on
stderr and set `"size_verified": false` on `--json` `upload` / `job`. When the
size is present and disagrees with the local file, the transfer is a failure
and is retried. This is not a hang.

Uploads go to a temporary name (`plate-upload-<hex>.part`) next to the target
and are renamed onto it once the size matches, so a failed upload leaves an
existing file untouched. During the rename the old file is moved aside as
`plate-replaced-<hex>…`, and put back if the rename fails. If the printer refuses the
temporary name or the rename, `plate` uploads under the final name instead; only then
can a lost connection cost the old file. `plate files` does not list the temporary names.

## FTPS connection failed, or uploads hang at 0%

Reported by `plate doctor` stage `[3/4]`, or during `plate upload` /
`plate job`.

`plate` uses **implicit FTPS on port 990** (TLS from the first byte), logs in as
`bblp` with the access code, then switches to a protected data channel.
Python's FTP client uses **passive mode**, so the printer picks a high,
ephemeral port for the data connection and your side dials out to it.

This breaks in three common ways:

1. **Port 990 blocked.** `nc -vz <printer-ip> 990` — if the control connection
   itself fails, it's a firewall or VLAN problem, not FTPS.
2. **Passive data ports blocked.** The control connection succeeds (`doctor`
   stage 2 is green, the login works) but a transfer or directory listing hangs
   and eventually times out. A firewall that only allows 990 is not enough —
   the ephemeral passive range must be reachable too. Since the data channel is
   TLS-encrypted, an FTP connection-tracking helper in your router/firewall
   *cannot* see the `PASV` response and open the port for you. Allow outbound
   connections from your machine to the printer's high ports, or move both onto
   the same flat segment.
3. **A local security suite / corporate VPN** intercepting FTPS. Test with the
   VPN off.

A pinned-certificate mismatch also surfaces here, wrapped in the FTPS failure
message — see
[Certificate fingerprint mismatch](#certificate-fingerprint-mismatch).

## The printer is on the network but nothing reaches it (VLAN / AP isolation / guest Wi-Fi)

Symptoms: `plate setup` finds nothing, MQTT times out, and even ping fails —
while the printer's own screen happily says it's connected.

- **AP / client isolation** (also "guest mode", "wireless isolation", "AP
  isolation") on your access point blocks client-to-client traffic outright.
  Move the printer and your computer onto the same non-guest SSID, or disable
  isolation for that SSID.
- **Separate IoT VLAN.** Very common, and the correct security posture — but you
  then need firewall rules permitting your workstation to reach the printer on
  **TCP 8883 (MQTT), 990 (FTPS) + passive data ports, and 6000 (camera)**, plus
  mDNS reflection/repeating across the VLANs if you want `plate setup`
  auto-discovery to work.
- **Mesh networks / band steering** sometimes put the printer on a different
  backhaul segment. Test from a machine on the same band first.

Fastest way to bisect: temporarily put your computer on the same SSID/VLAN as
the printer. If it works there, it's a network policy issue and not `plate`.

## OrcaSlicer or its BBL profiles were not found

From `plate preflight` (and from slicing). `plate` shells out to OrcaSlicer and
needs two paths: the executable, and the bundled `resources/profiles/BBL`
directory. `preflight` emits separate `orca-slicer` and `profiles-dir` checks,
so it tells you which of the two is wrong.

When it can find a working install elsewhere, `preflight` appends a hint naming
the path it detected and telling you to set `orca_slicer` to it in
`config.json`. Take that path and run:

```bash
plate setup --orca-slicer /path/to/orca-slicer --profiles-dir /path/to/resources/profiles/BBL
```

On Linux/macOS the binary must also be executable; if it is not, `preflight`
says so and suggests `chmod +x`.

### "have no machine profile for ..." / "holds no OrcaSlicer printer profiles"

The `profiles-dir` check looks for the machine profile `plate slice` will load:
`machine/<printer> <nozzle> nozzle.json` for the `model` and `nozzle` in
`config.json`. If the folder exists but that file does not, check those two
values first (`plate config show`); a 0.6 mm nozzle needs a 0.6 profile. If the
folder has no `machine/` at all, `profiles_dir` points at something that is not
OrcaSlicer's `resources/profiles/BBL` folder.

### "needs OrcaSlicer 2.5.0 or newer"

The message reads "The P2S needs OrcaSlicer 2.5.0 or newer; older OrcaSlicer
releases have no profiles for it." (with your printer's name). It is added to
the missing-machine-profile error from `preflight` and `slice` for the 2025
printers: P2S, H2S, A2L, H2D, H2D Pro, H2C and X2D. OrcaSlicer releases before
2.5.0 do not ship profiles for them, so there is nothing for `plate` to load.
Install OrcaSlicer 2.5.0 or newer (see the
[manual](https://github.com/DLANSAMA/platecli/blob/main/docs/manual.md#supported-versions)
for the releases `plate` is tested with), then run `plate setup` so
`profiles_dir` points at it. If you are already on 2.5 or newer, check
`model` and `nozzle` in `plate config show` as above.

### "This OrcaSlicer version is not supported yet"

OrcaSlicer 2.5 ships its Bambu profiles packed in `resources/profiles/BBL.opc`
instead of loose JSON files. `plate` reads the format used by 2.5.0 to 2.5.3 and
unpacks it into your cache folder (see
[Supported versions](https://github.com/DLANSAMA/platecli/blob/main/docs/manual.md#supported-versions)).
This message means the file next to your `profiles_dir` is in a format `plate`
does not know, most likely from a newer OrcaSlicer, or is damaged. It names the
newest version that works; install that one and run `plate setup`. The `--json`
error from `slice` carries `newest_supported_orca` and `packed_profiles` (the
file that could not be read).

"Could not unpack OrcaSlicer's packed profiles" means the file was read but the
cache folder could not be written; set `PLATE_CACHE_DIR` to a folder you can
write to.

### If OrcaSlicer is not installed at all

When there is no OrcaSlicer anywhere on the machine there is nothing to point
the config at, so `preflight` and `slice` instead print the one-liner for your
platform. The fastest way to get it:

| Platform | Command |
|----------|---------|
| Windows | `winget install --id SoftFever.OrcaSlicer` |
| macOS | `brew install --cask orcaslicer` |
| Linux | Download the AppImage from [the releases page](https://github.com/OrcaSlicer/OrcaSlicer/releases), save it as `~/tools/OrcaSlicer.AppImage`, then `cd ~/tools && chmod +x OrcaSlicer.AppImage && ./OrcaSlicer.AppImage --appimage-extract` |

On Windows and macOS you can also download a build from
[the releases page](https://github.com/OrcaSlicer/OrcaSlicer/releases). On
Linux the extracted AppImage is the install slicing is tested with; the Flatpak
is not supported yet (the user guide says why).
Then run `plate setup` — it auto-detects the install and writes both paths for
you. Verify with `plate preflight`.

> On Windows the installer lays the binary down as `orca-slicer.exe` (older
> builds used `OrcaSlicer.exe`); auto-detection probes both names, so you
> should not need to set the path by hand.

Full per-OS install instructions, the auto-detected default locations, and the
Flatpak/AppImage caveats live in the user guide:
[OrcaSlicer](https://github.com/DLANSAMA/platecli/blob/main/docs/manual.md#orcaslicer).

## Slicing fails on a headless Linux box (xvfb-run missing)

`preflight` warns that `xvfb-run` was not found and that headless Linux slicing
may fail. OrcaSlicer is a GUI application and wants an X display even in CLI
mode.

```bash
sudo apt install xvfb                  # Debian/Ubuntu
sudo dnf install xorg-x11-server-Xvfb  # Fedora
sudo pacman -S xorg-server-xvfb        # Arch
```

This only applies to Linux; macOS and Windows are unaffected.

## gmsh not found, so STEP/STP files cannot be converted

A warning, not an error — `preflight` says so explicitly, and STL, 3MF, and
G-code all still work. Install `gmsh` only if you want to feed `.step`/`.stp`
CAD files directly to `plate slice`.

```bash
sudo apt install gmsh   # or: brew install gmsh / winget install gmsh
```

## Setup finds no printers (mDNS discovery)

`plate setup` scans the local network by browsing for the printer's mDNS
service. Nothing found usually means:

- **mDNS doesn't cross subnets/VLANs** — see the [VLAN section](#the-printer-is-on-the-network-but-nothing-reaches-it-vlan--ap-isolation--guest-wi-fi).
- **A firewall is blocking UDP 5353** on your machine.
- **On Linux, a second mDNS responder conflicts with `avahi-daemon`.** Either is
  fine on its own; both fighting is not.
- **You're on a VPN** that captures multicast or changes the default route.
- The scan window was too short — `plate setup --scan-timeout 15`.

Discovery is a convenience, never a requirement. When `plate setup` finds no
printers, it offers to fall back to manual configuration automatically. You can
also skip scanning up front with:

```bash
plate setup --manual
```

Or read the IP, serial, and access code off the printer's screen and run setup
non-interactively:

```bash
export PLATE_CODE='12345678'
plate setup \
  --printer-ip 192.168.1.50 \
  --serial 01P00A000000000 \
  --access-code-env PLATE_CODE \
  --access-code-file ~/.config/bambu/access_code \
  --model P1S --nozzle 0.4
```

## zeroconf is not installed, so auto-discovery is disabled

`zeroconf` is a declared dependency, so a warning that it is missing means the
install is incomplete — usually a partially-built venv or a `--no-deps` install.

```bash
pip install --force-reinstall platecli
# from a source checkout:
uv pip install -e .
```

Setup falls back to manual configuration, which works fine.

## Docker not found in PATH when taking a snapshot

The full message tells you to install Docker Desktop (Windows/macOS) or
`docker-ce` (Linux) and retry. But check whether you actually need Docker at
all — the streamer is **opt-in**, not an automatic fallback:

- **P1 and A1 series, and the A2L:** a direct TLS grab from the printer on **port 6000** —
  **no Docker involved**. The `--json` output reports `"method": "direct"`.
- **X1, P2S, H2 series and X2D:** the camera is an RTSP stream, which `plate`
  cannot decode itself. Set `camera_allow_streamer: true` or pass
  `--allow-camera-streamer` (the streamer does not honour `cert_fingerprint`).
  **Docker is then required on these printers only**. The H2 series also needs
  LAN Only Liveview on (see
  [below](#h2-series-snapshot-gets-no-image-lan-only-liveview)).

A failed direct grab **aborts by default**. A pin mismatch, and any
`ssl.SSLError` during the handshake when a pin is configured, hard-abort —
they never start the streamer, even if you opted in. `camera_direct_only`
forbids the streamer entirely.

You only see "Docker not found" after the streamer has been allowed. On a
P1/A1 that usually means the direct grab failed *and* you opted in. Check
that port 6000 is reachable (`nc -vz <printer-ip> 6000`), that LAN mode is
on, and re-run with `-v` / `--verbose` — the direct-path failure is logged
at debug level as "Direct camera grab unavailable ...".

The streamer container is published to `127.0.0.1` only by default
(`camera_port` defaults to `127.0.0.1:1985:1984`). Do not point
`camera_stream_url` at a non-local host — `plate` refuses it deliberately.

## The camera TLS certificate does not match the pinned fingerprint

You may also see a message about a camera TLS error *with a cert pin configured*,
explicitly refusing to fall back to the unverified Docker streamer.

The camera port is pinned with the same `cert_fingerprint` as everything else,
and a mismatch **fails closed** rather than silently falling back to the
unpinned Docker path. After a firmware update, re-pin with `plate doctor` as in
[Certificate fingerprint mismatch](#certificate-fingerprint-mismatch).

If you have no pin at all and `insecure_tls` is unset, the direct grab
**refuses** rather than sending the access code over an unverified TLS
connection. The error names the missing pin and points at `plate setup`. Pin
it — don't set `insecure_tls`.

## Snapshot fails and mentions `camera_allow_streamer`

The Docker streamer is opt-in because it does not honour `cert_fingerprint`.
If the direct port-6000 grab failed, `snapshot` aborts unless you set
`camera_allow_streamer: true` in `config.json` or pass `--allow-camera-streamer`.
Printers whose camera streams RTSP (X1, P2S, H2 and X2D) have no port-6000
camera and need that opt-in.

If the message names `camera_direct_only`, that key is also set and **forbids**
the streamer even when the opt-in is present. Remove `camera_direct_only` first.

To diagnose a failed direct grab on P1, A1 and A2L: check that port 6000 is reachable
with `nc -vz <printer-ip> 6000` and that a `cert_fingerprint` is pinned.

## Printer returned only partial status updates

```
Printer returned only partial status updates, never a full snapshot
(missing gcode_state, mc_percent). It may be busy mid-print; retry the command.
```

Exit code `6`. The printer publishes incremental updates on its MQTT report
topic and sends the complete state only in reply to a `pushall` request.
`plate status` merges what arrives and re-requests on each retry, but if a full
snapshot never lands before the timeout it fails here rather than printing a
half-empty state — an incomplete `printer` object in `--json` output is worse
than an error, because it silently breaks anything reading `gcode_state`.

Usually transient and worth a straight retry — it is most often seen mid-print,
while the printer is busy. To follow a running print, prefer
`plate status --monitor` (which streams merged updates) over polling one-shot
`status`.

## The file was not found on the printer

`plate print` only starts a file that already exists on the printer's storage;
when it isn't there, `plate` says so and tells you to upload it first. Check
what's there and upload if needed:

```bash
plate files
plate upload ./my-model.gcode.3mf
plate print my-model.gcode.3mf --confirm
```

Or let `plate job <url|file> --confirm` do download → slice → upload → print in
one step.

## H2-series snapshot gets no image (LAN Only Liveview)

The H2 series (H2S, H2D, H2D Pro, H2C) streams its camera over RTSP, and the
printer only serves that stream to LAN tools when **LAN Only Liveview** is on.
`plate doctor` adds this to its camera note for these printers. On the
printer's screen, turn on LAN Only Liveview in the LAN settings, then try
`plate snapshot` again. Like the other RTSP-camera printers (X1, P2S, X2D) it also needs the
opt-in streamer: see
[Snapshot fails and mentions `camera_allow_streamer`](#snapshot-fails-and-mentions-camera_allow_streamer).

## A print is refused with "verify failed", or print starts time out (Developer Mode)

**Symptoms.** `plate status` and `plate doctor` work, but starting a print
fails in one of two ways:

- The print is refused. The error says "The printer refused the print:
  Developer Mode is off" and the printer's own reply contained "verify failed".
  With `--json` it is exit `4`, `"failed_step": "print"` and
  `"detail": {"cause": "developer_mode_off"}`.
- The print start is never acknowledged ("Timed out waiting for the printer to
  acknowledge print start", exit `6`) while `status` keeps working. The message
  then ends with a Developer Mode hint, because a printer that requires signed
  commands can ignore an unsigned print start without answering.

**Cause.** Printers whose firmware has Bambu's authorization control require
every LAN command to be signed. `plate` sends unsigned commands, so until
Developer Mode is on, such a printer answers status queries and refuses or
drops print starts, G-code and motion.

**Check it.** `plate status` prints a warning when the printer reports
Developer Mode off, and `plate doctor` prints the same warning.
`plate status --json` and `plate doctor --json` carry a top-level
`developer_mode`: `false` means off (`doctor` still exits `0`), `true` means the
report shows no authorization requirement (Developer Mode is on, or the firmware
does not ask for it), and `null` means the report does not say. Firmware that
reports no usable `fun` or `flag3` shows `null`; that is not
a fault, and it does not tell you Developer Mode is off. (The maintainer's P1P
on firmware 01.09.01.00 reports `flag3`, so it shows `true`.) Before uploading a
print they will start, `plate go` and `plate tui` read the printer's status and
stop with "Not starting the print: Developer Mode is off..." when it is off,
keeping the sliced file. If that read fails or does not say, the print start
itself fails with `developer_mode_off`.

**Fix.** On the printer's screen, turn on **LAN Only Mode** in the network
(WLAN) settings, then **Developer Mode** below it. Run `plate status` again:
`developer_mode` should now be `true`.

**What it costs.** With LAN Only Mode on, the printer leaves Bambu's cloud: the
Bambu Handy app and cloud printing stop working until you turn it off. Developer
Mode also turns command signing off, so anyone on your network with the access
code can control the printer (see
[SECURITY.md](https://github.com/DLANSAMA/platecli/blob/main/SECURITY.md)).

## plate can't slice for or start prints on a dual-nozzle printer

The H2D, H2D Pro, H2C and X2D have two nozzles. Their jobs need a per-nozzle AMS
mapping that `plate` does not build yet, so these commands are refused before
any download, slice or upload, with exit `1` and, under `--json`,
`"failed_step": "config"`:

- `plate slice`
- `plate print`, which is refused even without `--confirm`
- `plate job` / `plate send` with `--confirm` (and without `--upload-only`)

A `plate job` / `plate send` without `--confirm` that has to slice is refused
with exit `1` and `"failed_step": "slice"`, also before any download, slice or
upload, and `--dry-run` predicts it. The exceptions are a `.3mf`, a ZIP holding
a `.3mf`, and a URL whose path names no model file (an `?id=` link): their contents are unknown until the download or extraction, so one that
needs slicing is refused after it.

`plate preflight` shows the same limit as a non-fatal warning. What still works:
`plate status`, `plate doctor`, `plate snapshot`, and `plate upload <file>`
(also `job` / `send` of a file that is already sliced, without `--confirm` or with
`--upload-only`). Slice the model in Bambu Studio or OrcaSlicer, upload it with
`plate upload <file>`, and start the print on the printer's screen.

Where uploaded files live depends on the printer's firmware generation, which
`plate` detects at connect time: the X1/P1 family keeps them in `/model/` and
the print command references `file:///sdcard/model/<name>`, while the A1
generation has no `/model/` directory at all — files live in the FTP root and
the print command references `ftp:///<name>`. `plate doctor` reports which
layout it detected (its stage `[3/4]` probes `/model/` with a read-only
listing).

## Timed out waiting for the printer to acknowledge print start

The file uploaded and the print command was published, but the printer never
sent back an acknowledgement within the timeout. Check the printer screen — the
print may in fact have started.

Causes: a busy or paused printer, a lid/door prompt waiting for input on the
screen, a slow network, or Developer Mode being off (the printer ignores unsigned
print starts without answering; see
[Developer Mode](#a-print-is-refused-with-verify-failed-or-print-starts-time-out-developer-mode)). Raise the window with the `command_timeout` config
key (seconds; the print acknowledgement waits `command_timeout + 5`).

## Print failed with error code 83935248

That specific code means the printer could not find the file on its SD card, and
`plate` follows it with a hint to check the filename with the `files` command.
Run `plate files`, confirm the exact name (they are case-sensitive), and
re-upload if it's missing. If the SD card was removed or is unformatted, the
printer's own screen will say so.

Other print error codes come straight from the printer's firmware — look them up
in Bambu Lab's own error-code documentation. `plate` prints the hex form
alongside the decimal one because Bambu documents them in hex.

## Downloads: DNS resolution failed, or no safe/reachable IP addresses found

`plate download` and `plate job` are SSRF-hardened: they resolve the URL and
refuse any address that is not globally routable (loopback, RFC1918, link-local).
So pointing `plate` at a model on your own NAS or a LAN web server is blocked by
default: the error says the host "resolves only to private or local addresses",
names them, and exits `5` with `failed_step: validate` (a refusal, not a network
failure, so retrying will not help). With `--json` the envelope carries
`blocked_addresses`.

That's intentional. Opt in per invocation:

```bash
plate download http://192.168.1.10/model.stl --allow-private-ips
```

There is deliberately **no** `allow_private_ips` config key — it cannot be made
sticky. A DNS-resolution failure for the host is a different problem: that's a
plain name-resolution error, so check the URL and your resolver.

Downloads and ZIP extraction are also capped at 2048 MB; raise it with
`--max-download-mb`.

## Access code problems: missing file, or an inline code in config.json

The access code should live in its own file, referenced by `access_code_file` —
not inline in `config.json`. `plate` reports separately when the referenced file
is missing and when neither `access_code` nor `access_code_file` is present at
all. If `preflight` warns that `config.json` contains an inline `access_code`
and tells you to move it to an `access_code_file`, migrate it in place:

```bash
plate setup --migrate-access-code
```

`preflight` also checks the file's permissions. On Linux/macOS keep it at `0600`
(`chmod 600 ~/.config/bambu/access_code`).

## "Atomic replace is unavailable ... writing in place instead"

A warning, not an error — the write still succeeds and no action is required.

`plate` normally saves `config.json` and the access-code file by writing a temp
file alongside the target and renaming it over the top, so an interrupted write
can never leave a half-written file. Some Windows environments virtualize
`%APPDATA%`: if you run `plate` from inside an MSIX-packaged app or a sandbox,
your config directory is a reparse point into the package's private storage, and
Windows refuses the rename with `ERROR_NOT_SAME_DEVICE` (`WinError 17`) even
though both paths look like the same folder.

When `plate` sees that specific error it writes the file directly instead and
prints this warning. The tradeoff is real but small: that single write is no
longer crash-safe, so if the machine loses power at exactly the wrong moment the
file could be left incomplete. `config.json.bak` still holds the previous config.

If you would rather keep atomic writes, run `plate` from an ordinary terminal
(PowerShell, Windows Terminal, cmd) rather than from inside the packaged app, or
point the config somewhere outside the redirected tree.

Earlier versions failed outright here with
`Could not migrate access code: [WinError 17] ...` and could not save config at all.

## Config not found — and where the config file actually lives

`plate` tells you the path it looked at and to run `setup` first. Resolution
order, in the order `plate` actually checks:

1. On Linux/BSD only: if `XDG_CONFIG_HOME` is set, `$XDG_CONFIG_HOME/bambu/config.json`
   wins outright.
2. Otherwise, if `~/.config/bambu/config.json` already exists it wins — on
   **every** platform, including macOS and Windows. This keeps older installs
   working.
3. Otherwise the platform-native default:

| Platform | Path |
|---|---|
| Linux | `~/.config/bambu/config.json` |
| macOS | `~/Library/Application Support/bambu/config.json` |
| Windows | `%APPDATA%\bambu\config.json` |

So if you're editing the "right" platform path on macOS or Windows and nothing
changes, check for a stray `~/.config/bambu/config.json`. `plate config show`
always prints the path actually in use.

There is no `plate config set`; `plate config` supports `show`, `validate`,
`list`, `use`, and `remove` (`remove` requires `--confirm`). Change settings by
re-running `plate setup` (it accepts every value as a flag for non-interactive
use, and `--printer <name>` adds or updates a named profile under `printers` in
`config.json`) or by editing `config.json` directly. Use `plate config use
<name>` to set `default_printer`, or target a profile per command with
`--printer <name>` or `PLATE_PRINTER=<name>`. With a config already present,
`plate setup` updates only the values you pass and keeps the rest; the access
code, certificate pin, address and model are kept only when `--serial` is
unchanged, so a second printer never inherits the first one's pin or code.

## Missing dependency: paho-mqtt

A broken or partial install. Reinstall:

```bash
pip install --force-reinstall platecli
# from a source checkout:
uv pip install -e .
```

If you installed with `pipx` / `uv tool`, use `pipx reinstall platecli` or
`uv tool install --force platecli`.

## "plate tui requires the TUI extra"

```
plate tui requires the TUI extra: pip install 'platecli[tui]'
```

Exit code `1`. The full-screen UI is built on [Textual](https://textual.textualize.io/),
which is an **optional** dependency — a plain `pip install platecli` deliberately
does not pull it in, so the CLI stays light for scripts, servers, and agents.
Install the extra:

```bash
pip install 'platecli[tui]'
# pipx / uv tool users:
pipx install 'platecli[tui]'      # or: pipx inject platecli textual
uv tool install 'platecli[tui]'
```

Nothing else about `plate` changes — `plate go` is the same guided flow without
the extra, and every non-interactive command works exactly as before.

## "plate tui is interactive" — exit 5 in a script, pipe, or with --json

```
plate tui is interactive and needs a terminal. Scripts and agents: use 'plate job <url> --json' (it downloads, slices, and uploads; add --confirm only to start the print), or 'plate --sim status' to try things with a fake printer.
```

Exit code `5` (`plate go` says the same thing about itself). Working as
designed, and it fires in three situations: you passed `--json`, stdin is not a
terminal (a pipe, a cron job, a CI step, some editor terminals), or both. The
TUI has no machine contract — there is no stable document to parse out of a
full-screen app — so instead of emitting half a contract it refuses and points
at the command that *does* have one.

For automation use the one-shot pipeline:

```bash
plate job <url-or-file> --json            # download + slice + upload, nothing printed
plate job <url-or-file> --json --confirm  # ...and start the print
```

If you meant to run it interactively and still got this, your stdin is not a TTY.
`plate tui < /dev/tty` in an odd terminal, or run it directly rather than through
a wrapper that redirects stdin.

## My TUI override was accepted but changed nothing

Almost always the **Applies to** bucket. OrcaSlicer keeps *process* settings and
*filament* settings in separate profiles, and an override aimed at the wrong one
is accepted and then ignored — no error, no warning, just a slice that comes out
identical. `filament_flow_ratio` is the usual victim: it is a filament setting,
so sending it as a process override does nothing at all.

The TUI does not guess the bucket, for the same reason the CLI does not: it is
`--set` versus `--set-filament`, and only you know which one you meant. Every new
key starts at *process* (the bucket a bare `--set` uses) and the picker resets for
each key rather than remembering your last choice, so a mistake in one direction
cannot silently follow you into the next override.

To see what your installed profiles actually accept, and which bucket each key
lives in:

```bash
plate slice --list-settings
```

If that prints nothing, OrcaSlicer is not set up yet — see
[OrcaSlicer or its BBL profiles were not found](#orcaslicer-or-its-bbl-profiles-were-not-found).
Overrides still work in the meantime; unknown keys are warn-but-pass. Three kinds
are always refused: G-code and script settings, printer (machine) settings such as
`printable_area` or `retraction_length` (use `--set-filament filament_retraction_length=…`
instead), and temperatures outside the safety bounds.

## Nothing happens when I run a print command

Working as designed. `print`, `stop`, `pause`, `resume`, `delete`, and
`gcode` require an explicit `--confirm`. Without it they refuse with exit
code `5` (`"status": "confirmation_required"`) and the printer is untouched.

`job` / `send` are different: omitting `--confirm` still runs download →
slice → upload and exits `0` with `"status": "uploaded_not_printed"`. Only
the print step is withheld — a file is on the printer. Add `--confirm` once
you're sure you want it to print.

If you want to rehearse the whole pipeline with no hardware at all, use
`--sim`:

```bash
plate --sim status
plate --sim job ./model.stl --json --confirm
```
