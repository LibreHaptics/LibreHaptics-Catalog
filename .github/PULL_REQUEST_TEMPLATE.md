## Submission Type

- [ ] New community mod
- [ ] Version bump for an existing community mod (link compare diff if applicable)
- [ ] Maturity transition (`beta` -> `stable`)
- [ ] Catalog tooling / documentation fix

## Mod Details

- **Mod ID:**
- **Source repository:** `https://github.com/Owner/Repo`
- **Pinned release tag:** `v...`
- **Compare URL (for updates):**
- **License (SPDX):** (e.g. `MIT`, `Apache-2.0`, `GPL-3.0`)
- **Platforms:** `standalone` / `pcvr` / `pc`
- **Maturity:** `stable` / `beta`

## Security and Quality Checklist

- [ ] I modified **only** `sources.json` (no manual edits to `catalog.json`, `*-games.json`, or `.discord_sync_state.json`).
- [ ] For `install.mode: "auto"`, the repository is public and uses an OSI-approved license, and `tag`, 40-char `commit`, and `sha256` were generated/verified (for example via `python3 -B scripts/build_catalog.py --inspect-community Owner/Repo@vX.Y.Z`).
- [ ] The repository and release assets contain **no** copyrighted retail game files/DLLs, **no** proprietary/source-available vendor SDK code, and **no** decompiled game source code.
- [ ] The mod does **not** perform unexpected network calls/telemetry outside local IPC (`127.0.0.1:19800` / Shared Memory), or any external traffic is explicitly disclosed here.
- [ ] The mod does **not** impersonate `org.librehaptics.*`, `com.bhaptics.*`, `com.truegear.*`, or `com.owo.*` package IDs or overwrite an existing catalog `id`.
- [ ] `README.md` in the mod repository includes an independence disclaimer and EMS safety warning.
- [ ] I verified the mod works (describe hardware or `lh_udp_sniffer.py` test below).
- [ ] `python3 -B scripts/build_catalog.py --dry-run --strict` passes locally (or explain if running offline).
- [ ] Every commit is signed off with DCO (`git commit -s` / `Signed-off-by:`).

## Test Notes

Describe how you tested installation, detection, haptics output, and uninstallation:
