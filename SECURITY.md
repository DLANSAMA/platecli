# Security Policy

`platecli` controls 3D printers over your local network and downloads
untrusted model files from the internet. Both are security-sensitive, so this
document explains the threat model, the mitigations already in place, known
limitations, and how to report a vulnerability.

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Report privately through GitHub's [private vulnerability reporting][gh-report]
on this repository (Security → *Report a vulnerability*). If that is unavailable,
open a normal issue that says only "security report — please open a private
channel" **without any details**, and a maintainer will follow up.

Please include, where possible:

- affected version (`plate --version`) and platform,
- a description of the issue and its impact,
- reproduction steps or a proof of concept,
- any known workaround.

You can expect an initial acknowledgement within a few days. Because this is a
small volunteer project there is no formal SLA, but confirmed issues will be
fixed as a priority and disclosed once a fix is available. Coordinated
disclosure is appreciated.

[gh-report]: https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability

## Supported versions

The project is pre-1.0 and under active development. Security fixes are made
against `main` and land in the next tagged release; there is no long-term
support branch for older versions. Always run the latest release.

| Version | Supported |
| ------- | --------- |
| latest release / `main` | ✅ |
| older tags | ❌ |

## Security model

The tool is designed to run **fully locally** — there is no cloud account, and
no telemetry or data leaves your machine except (a) LAN traffic to your printer
and (b) explicit model downloads you request. Key properties:

- **Printer TLS.** Bambu printers present a self-signed certificate over MQTTS
  and FTPS. Pin it with `cert_fingerprint` (SHA-256), which `plate setup`
  / `doctor` can capture for you. When a fingerprint is set and does not match,
  the connection is refused on MQTT, FTPS (control + data channel), and the
  direct camera path. All three transports verify through one shared checker
  (`bambu_cli.tlspin.verify_cert_fingerprint`, constant-time compare on normalized
  hex) so there is a single, audited fail-closed code path rather than three
  hand-written copies. `insecure_tls: true` disables verification entirely and
  exists only as a last resort — it is never the default and the CLI warns when
  it is used.
  - **Camera (port 6000):** the *direct* grab refuses to proceed if neither pin nor
    `insecure_tls` is set. The Docker streamer is **opt-in** (`camera_allow_streamer`
    or `--allow-camera-streamer`) because it does not honour the pin. The default
    is fail-closed: a failed direct grab aborts. `camera_direct_only: true` still
    forbids the streamer even if the opt-in is also set.
  - **MQTT / FTPS without a pin:** use system CA verification (`CERT_REQUIRED`),
    which fails for typical Bambu self-signed certs (effective fail-closed). Prefer
    an explicit pin for clear errors and uniform policy.
- **Access codes are secrets.** Store the printer access code in a separate file
  via `access_code_file` (the recommended path) rather than inline in
  `config.json`. Inline `access_code` still works for legacy configs but is
  deprecated; migrate with `plate setup --migrate-access-code`. `config show`
  redacts the access code, and strips `user:password@` and every query-string and
  fragment value from URL settings such as `camera_stream_url`. On POSIX, config and access-code files are tightened
  toward `0600` on load.
- **Downloads are SSRF-hardened.** URL fetches (including Printables) resolve
  and validate targets before connecting to block requests to private/loopback
  address ranges (unless `--allow-private-ips`, which is CLI-only and never
  sticky config), disable environment proxies, cap redirect hops, and enforce a
  size cap (2048 MB by default, `--max-download-mb`).
- **Archive extraction is path-traversal safe.** ZIPs are extracted without
  allowing entries to escape the destination directory; symlinks are skipped;
  existing files are never overwritten (a numbered sibling such as `model-1.stl`
  is created instead).
- **Printing and other physical/destructive actions require explicit intent.** Physical
  print start, stop, pause, resume, delete, and raw gcode will not proceed without
  `--confirm` (they refuse with exit code `5`). `job` / `send` without `--confirm`
  still runs download → slice → upload and exits `0` with `"status": "uploaded_not_printed"`;
  only the print step is withheld. `--confirm` is a deliberate-action gate against
  accidents, not an authorization boundary: the CLI cannot distinguish a human's flag
  from an agent's. Agents must not invent confirm flags without user approval.
  `job` / `send --expect-plan <plan_fingerprint>` narrows the gap: it refuses (exit `5`)
  unless the run matches the `--dry-run` that was reviewed. It does not make the gate
  an authorization boundary, because anything that can run `plate` can run the dry run
  and read its fingerprint.
- **In the interactive front-ends the gate is a dialog, not the flag.** `plate go`
  (wizard) and `plate tui` (full-screen UI) never require the user to type
  `--confirm`; the equivalent deliberate action is an explicit confirmation step —
  the wizard's final question and the TUI's confirm dialog — which is the single
  place in each front-end that requests a print. Neither is scriptable: both refuse
  `--json` and a non-TTY stdin with exit `5`, so an agent cannot drive them, and
  choosing *Upload only* leaves the file on the printer unstarted. The property the
  flag protects is preserved (no print without a distinct, deliberate second action);
  only its form differs.

## Known limitations

Residual risks from the threat model, and how each is handled. Not all of them
are bugs; some are accepted trade-offs for a local-network tool.

| Topic | Detail | Status |
|-------|--------|--------|
| **Camera Docker port bind** | Default `camera_port` is now `127.0.0.1:1985:1984`, so the streamer publishes the (unauthenticated) camera feed on **loopback only**. Set `camera_port` to `0.0.0.0:1985:1984` to deliberately expose it on the LAN. Host-qualified specs now parse correctly, `camera_port` is validated, and the CLI warns if a *pre-existing* container is still bound to a non-loopback interface (recreate with `docker rm -f bambu_camera`). | Fixed |
| **Camera pin fallback** | Default is fail-closed: a failed direct grab does **not** start or use the Docker streamer. Users of the RTSP-camera printers (X1, P2S, H2 series, X2D) must set `camera_allow_streamer: true` or pass `--allow-camera-streamer`. A pinned-fingerprint **mismatch**, and any `ssl.SSLError` from the direct grab when a pin is configured, still hard-abort (no streamer even if opted in). `camera_direct_only` remains a forbid switch that wins over the opt-in. **Accepted 1.0 residuals:** (a) `insecure_tls=true` is unverified whether or not the streamer is used. (b) An already-running `bambu_camera` container keeps serving the unauthenticated feed — run `docker rm -f bambu_camera` to stop it. Setup still preserves unmanaged keys. (c) The opt-in streamer does not honour `cert_fingerprint` — that is why it is opt-in. | Accepted for 1.0 |
| **HTTP downloads** | `http://` and `https://` are both accepted. SSRF controls apply; **content integrity** over cleartext HTTP does not (a network attacker can substitute a model). Prefer HTTPS sources. | Accepted for 1.0 |
| **pause / resume** | Required `--confirm` as of 0.3.0, matching stop/print/delete/gcode. | Fixed |
| **Windows secret ACLs** | POSIX `0600` enforcement does not apply on Windows; protect the config directory with NTFS ACLs on shared machines. | Accepted for 1.0 (platform) |
| **Reverse-engineered protocols** | MQTT/FTPS behavior is best-effort; firmware updates can break compatibility. | Out of scope |
| **Access code = full LAN control** | Protect the config directory, especially on agent-operated hosts. | Residual |
| **Developer Mode turns off command signing** | On printers whose firmware has Bambu's authorization control, `plate` needs Developer Mode (with LAN Only Mode) on, because it does not sign its commands. While it is on, anyone on the LAN who has the access code can control the printer, as with older firmware. Keep the access code private and the printer on a trusted network. | Residual |
| **Model content** | The tool validates packaging/paths/sizes, not whether a model is safe to print. | Residual |
| **TOFU pin capture** | First-time fingerprint probe intentionally disables cert verification to *read* the pin. A MITM during setup can poison the pin if the LAN is already hostile. | Accepted for 1.0 |
| **Agent auto-`--confirm`** | Process/policy issue; code cannot stop intentional confirmation. | Out of process scope |
| **Third-party tools** | OrcaSlicer, gmsh, and the optional camera Docker image are outside this package’s SBOM boundary. | Out of scope |

## Scope

**In scope:** the `bambu_cli` package and its published wheels/sdist, the CLI
surface, download/extraction handling, and the printer transport layer.

**Out of scope:** vulnerabilities in third-party dependencies (report those
upstream), OrcaSlicer itself, the printer firmware, and issues that require an
already-compromised local machine or a malicious printer on your own LAN
(beyond what pin/`insecure_tls` policy can mitigate).

## Related docs

- [AGENTS.md](AGENTS.md) — agent safety checklist  
- [docs/quality-roadmap.md](https://github.com/DLANSAMA/platecli/blob/main/docs/quality-roadmap.md) — quality scoreboard (on GitHub; not in the sdist)
- [docs/api.md](docs/api.md) — agent JSON contracts  
