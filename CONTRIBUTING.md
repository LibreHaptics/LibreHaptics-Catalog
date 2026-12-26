# Contributing to LibreHaptics-Catalog

Thank you for helping grow the **LibreHaptics** game catalog!

All contributions to this repository are dual-licensed under **MIT OR Apache-2.0**. Please keep everything in **English**, and sign off every commit with the Developer Certificate of Origin (`git commit -s`).

## Official vs Community Repositories

- **`modRepositories`** in `sources.json`: reserved strictly for official repositories under `LibreHaptics/*` (auto-synced from their latest GitHub Release).
- **`communityRepositories`** in `sources.json`: third-party mod repositories maintained outside `LibreHaptics/*`. Every entry is **cryptographically pinned** to an exact release `tag`, a 40-character `commit` SHA (used to fetch an immutable `librehaptics-mod.json`), and a `sha256` map for every downloaded release asset.
- **`packRepositories`**: indexes of `.lhfxpack` effect packs (for example `LibreHaptics/LibreHaptics-Packs`).

Do **not** edit generated catalog files (`catalog.json`, `standalone-games.json`, `pcvr-games.json`, `pc-games.json`, or `.discord_sync_state.json`) manually in a Pull Request. The `Sync Catalog` workflow regenerates them automatically after merge.

## Requirements for Community Mods

1. **Public OSI-approved open-source license:** For one-click auto-install (`install.mode: "auto"`), the repository must be public on GitHub and carry an OSI-approved license recognized by GitHub (for example `MIT`, `Apache-2.0`, `BSD-2-Clause`, `BSD-3-Clause`, `ISC`, `MPL-2.0`, `LGPL-3.0`, `GPL-3.0`, or `AGPL-3.0`).
   - Closed-source or non-OSI mods may still be listed using `install.mode: "manual"` or `"in_game_mod_manager"` (with instructions and zero auto-downloaded binaries).
2. **GitHub Release assets + SHA-256 checksums:** Publish binaries exclusively as GitHub Release assets under the pinned `tag` (with GitHub's native digest or companion `<asset>.sha256` files). All download URLs are strictly restricted to `https://github.com/<owner>/<repo>/releases/download/<tag>/...`.
3. **Clean-room and safety rules:**
   - Never bundle original retail game files, retail DLLs, or copyrighted assets.
   - Never copy code from proprietary or source-available vendor SDKs or decompiled game binaries.
   - Do not include unexpected telemetry or network calls beyond local IPC (`127.0.0.1:19800` or Shared Memory) without clear disclosure and user consent.
   - Never impersonate `org.librehaptics.*`, `com.bhaptics.*`, `com.truegear.*`, or `com.owo.*` package IDs, and never reuse an existing catalog `id`.
   - Do not set `manifestUrl` on community entries.
   - Use relative paths on Desktop targets (`pc`, `pcvr`), never set `uninstallApk: true` without an `apk` install step, and protect user saves with `preservePaths`.
   - Include a disclaimer (not affiliated with hardware or game manufacturers) and an EMS safety note in your mod's `README.md`.

## Adding a Community Mod (Step-by-Step)

1. Generate a pinned `communityRepositories` entry with the built-in helper (read-only):

   ```bash
   python3 -B scripts/build_catalog.py --inspect-community Owner/mod-YourGame@v0.2.0
   ```

   Pass `--manifest-path path/to/file.librehaptics-mod.json` if your manifest is not at the repository root.

2. Add the printed JSON object to `"communityRepositories"` in `sources.json`:

   ```json
   {
     "repo": "Owner/mod-YourGame",
     "tag": "v0.2.0",
     "commit": "<40-character commit SHA>",
     "manifestPath": "librehaptics-mod.json",
     "maturity": "stable",
     "sha256": {
       "YourMod-0.2.0.zip": "<64-character hex SHA-256>"
     }
   }
   ```

3. Validate locally before opening your Pull Request:

   ```bash
   python3 -B -m unittest discover -s tests -p "test_*.py" -v
   python3 -B scripts/build_catalog.py --dry-run --strict
   ```

4. Commit with DCO sign-off and open a Pull Request:

   ```bash
   git add sources.json
   git commit -s -m "sources: add Owner/mod-YourGame v0.2.0"
   ```

## Beta Policy (`(BETA)` Suffix)

Community mods marked `"maturity": "beta"` (or referencing a pre-release GitHub Release or a version containing `-beta`, `-alpha`, or `-rc`) are included directly in the main game feeds with ` (BETA)` appended to their display `name` (for example `Example Game (BETA)`).

The manifest `id` is **never** modified, so upgrading later from `0.1.0-beta` to `1.0.0` updates cleanly in place without losing the user's configured game folder or local packs.

## Updating an Existing Community Mod

Because third-party repositories are pinned to prevent silent supply-chain changes, automated syncs do not follow moving branches or `/releases/latest` for `communityRepositories`.

To publish a new version, open a small Pull Request updating `tag`, `commit`, `maturity` (if moving from `beta` to `stable`), and `sha256` in `sources.json`.

If a pinned release asset's SHA-256 ever changes unexpectedly after merge, automated sync refuses to accept the modified hash, keeps the previous verified catalog entry, and alerts maintainers immediately.

## Developer Certificate of Origin (DCO)

Every commit must include a `Signed-off-by:` trailer (`git commit -s`), certifying under the [Developer Certificate of Origin v1.1](https://developercertificate.org/) that you have the right to submit the change under `MIT OR Apache-2.0`.
