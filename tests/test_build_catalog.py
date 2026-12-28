#!/usr/bin/env python3
"""Unit tests for scripts/build_catalog.py security, pinning, and (BETA) policies."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_catalog as bc  # noqa: E402

VALID_COMMIT = "a" * 40
SHA_GOOD = "1" * 64
SHA_EVIL = "9" * 64
SHA_OFFICIAL = "2" * 64


def _make_manifest(
    mod_id: str,
    name: str,
    version: str = "1.0.0",
    *,
    asset_pattern: str = "Mod-*.zip",
    mode: str = "auto",
    extra_root: dict | None = None,
    extra_pc: dict | None = None,
) -> dict:
    install_block: dict = {"mode": mode, "steps": []}
    if mode == "auto":
        install_block["steps"] = [
            {
                "kind": "mod_zip",
                "fileName": "Mod-1.0.0.zip",
                "assetPattern": asset_pattern,
                "targetPath": "BepInEx/plugins",
            }
        ]
    else:
        install_block["instructions"] = "Install manually."

    pc_target: dict = {
        "steamAppId": 12345,
        "executableNames": ["Game.exe"],
        "install": install_block,
        "uninstall": {
            "uninstallApk": False,
            "deleteTrackedFiles": True,
            "deleteFiles": [{"path": "BepInEx/plugins", "fileName": "Mod.dll"}],
        },
    }
    if extra_pc:
        pc_target.update(extra_pc)

    data: dict = {
        "schemaVersion": 3,
        "id": mod_id,
        "name": name,
        "version": version,
        "categories": ["pc"],
        "targets": {"pc": pc_target},
    }
    if extra_root:
        data.update(extra_root)
    return data


def _make_release(
    repo: str,
    tag: str,
    asset_name: str,
    sha256: str,
    *,
    prerelease: bool = False,
    draft: bool = False,
    download_url: str | None = None,
) -> dict:
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "draft": draft,
        "assets": [
            {
                "name": asset_name,
                "browser_download_url": download_url
                or f"https://github.com/{repo}/releases/download/{tag}/{asset_name}",
                "digest": f"sha256:{sha256}",
            }
        ],
    }


def _mock_http(routes: dict[str, object]):
    def fake_get_json(url: str, token: str | None = None):
        if url not in routes:
            raise AssertionError(f"Unexpected HTTP GET: {url}")
        return routes[url]

    return mock.patch.object(bc, "http_get_json", side_effect=fake_get_json)


class OfficialModTests(unittest.TestCase):
    def test_official_mod_resolution_injects_trusted_fields(self) -> None:
        repo = "LibreHaptics/pc-Example"
        manifest = _make_manifest("pc-Example", "Example Game", "1.2.0")
        release = _make_release(repo, "v1.2.0", "Mod-1.2.0.zip", SHA_OFFICIAL)
        routes = {
            f"https://raw.githubusercontent.com/{repo}/main/librehaptics-mod.json": manifest,
            f"https://api.github.com/repos/{repo}/releases/latest": release,
        }
        with _mock_http(routes):
            entry = bc.resolve_mod_entry(
                {"repo": repo, "branch": "main", "manifestPath": "librehaptics-mod.json"},
                token=None,
                strict=True,
            )
        self.assertEqual(entry["trustTier"], "official")
        self.assertEqual(entry["maturity"], "stable")
        self.assertEqual(entry["sourceRepo"], repo)
        self.assertEqual(entry["sourceTag"], "v1.2.0")
        self.assertEqual(entry["targets"]["pc"]["install"]["steps"][0]["sha256"], SHA_OFFICIAL)

    def test_mod_repositories_rejects_external_owner(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "reserved for official LibreHaptics"):
            bc.resolve_mod_entry(
                {"repo": "Alice/pc-External", "branch": "main", "manifestPath": "librehaptics-mod.json"},
                token=None,
                strict=True,
            )

    def test_official_mod_resolves_artifact_variants(self) -> None:
        repo = "LibreHaptics/mod-Minecraft"
        manifest = _make_manifest("mod-Minecraft", "Minecraft", "1.1.3", asset_pattern="lh-*+mc1.21.4.jar")
        manifest["targets"]["pc"]["install"]["steps"][0]["fileName"] = "lh-1.1.3+mc1.21.4.jar"
        manifest["targets"]["pc"]["install"]["steps"][0]["variants"] = [
            {
                "gameVersions": ["1.21.4"],
                "fileName": "lh-1.1.3+mc1.21.4.jar",
                "assetPattern": "lh-*+mc1.21.4.jar",
                "downloadUrl": "",
                "sha256": "",
            },
            {
                "gameVersions": ["26.3"],
                "fileName": "lh-1.1.3+mc26.3.jar",
                "assetPattern": "lh-*+mc26.3.jar",
                "downloadUrl": "",
                "sha256": "",
            },
        ]
        release = {
            "tag_name": "v1.1.3",
            "prerelease": False,
            "draft": False,
            "assets": [
                {
                    "name": "lh-1.1.3+mc1.21.4.jar",
                    "browser_download_url": f"https://github.com/{repo}/releases/download/v1.1.3/lh-1.1.3+mc1.21.4.jar",
                    "digest": f"sha256:{SHA_OFFICIAL}",
                },
                {
                    "name": "lh-1.1.3+mc26.3.jar",
                    "browser_download_url": f"https://github.com/{repo}/releases/download/v1.1.3/lh-1.1.3+mc26.3.jar",
                    "digest": f"sha256:{SHA_GOOD}",
                },
            ],
        }
        routes = {
            f"https://raw.githubusercontent.com/{repo}/main/librehaptics-mod.json": manifest,
            f"https://api.github.com/repos/{repo}/releases/latest": release,
        }
        with _mock_http(routes):
            entry = bc.resolve_mod_entry(
                {"repo": repo, "branch": "main", "manifestPath": "librehaptics-mod.json"},
                token=None,
                strict=True,
            )
        variants = entry["targets"]["pc"]["install"]["steps"][0]["variants"]
        self.assertEqual(variants[0]["sha256"], SHA_OFFICIAL)
        self.assertEqual(variants[0]["version"], "1.1.3")
        self.assertEqual(variants[1]["sha256"], SHA_GOOD)
        self.assertEqual(
            variants[1]["downloadUrl"],
            f"https://github.com/{repo}/releases/download/v1.1.3/lh-1.1.3+mc26.3.jar",
        )


class CommunityModTests(unittest.TestCase):
    def test_community_stable_with_pinned_sha(self) -> None:
        repo = "Alice/mod-GoodGame"
        manifest = _make_manifest(
            "pc-GoodGame",
            "Good Game",
            "0.2.0",
            extra_root={"trustTier": "official", "license": "FAKE"},
        )
        release = _make_release(repo, "v0.2.0", "Mod-0.2.0.zip", SHA_GOOD)
        routes = {
            f"https://api.github.com/repos/{repo}": {"private": False, "disabled": False, "license": {"spdx_id": "MIT"}},
            f"https://raw.githubusercontent.com/{repo}/{VALID_COMMIT}/librehaptics-mod.json": manifest,
            f"https://api.github.com/repos/{repo}/releases/tags/v0.2.0": release,
        }
        src = {
            "repo": repo,
            "tag": "v0.2.0",
            "commit": VALID_COMMIT,
            "manifestPath": "librehaptics-mod.json",
            "maturity": "stable",
            "sha256": {"Mod-0.2.0.zip": SHA_GOOD},
        }
        with _mock_http(routes):
            entry = bc.resolve_community_entry(src, token=None, strict=True)

        self.assertEqual(entry["id"], "pc-GoodGame")
        self.assertEqual(entry["name"], "Good Game")
        self.assertEqual(entry["trustTier"], "community")
        self.assertEqual(entry["maturity"], "stable")
        self.assertEqual(entry["sourceRepo"], repo)
        self.assertEqual(entry["sourceTag"], "v0.2.0")
        self.assertEqual(entry["license"], "MIT")

    def test_community_beta_appends_suffix_without_changing_id_or_duplicating(self) -> None:
        repo = "Alice/mod-Demeo"
        cases = [
            ("Demeo", "v0.1.0-beta", False, "stable"),
            ("Demeo (beta)", "v0.2.0", False, "beta"),
            ("Demeo", "v0.2.0", True, "stable"),
        ]
        for raw_name, tag, is_prerelease, declared_maturity in cases:
            with self.subTest(raw_name=raw_name, tag=tag, prerelease=is_prerelease):
                manifest = _make_manifest("pc-Demeo", raw_name, tag.lstrip("v"))
                release = _make_release(repo, tag, "Mod-0.1.0.zip", SHA_GOOD, prerelease=is_prerelease)
                routes = {
                    f"https://api.github.com/repos/{repo}": {
                        "private": False,
                        "disabled": False,
                        "license": {"spdx_id": "MIT"},
                    },
                    f"https://raw.githubusercontent.com/{repo}/{VALID_COMMIT}/librehaptics-mod.json": manifest,
                    f"https://api.github.com/repos/{repo}/releases/tags/{tag}": release,
                }
                src = {
                    "repo": repo,
                    "tag": tag,
                    "commit": VALID_COMMIT,
                    "manifestPath": "librehaptics-mod.json",
                    "maturity": declared_maturity,
                    "sha256": {"Mod-0.1.0.zip": SHA_GOOD},
                }
                with _mock_http(routes):
                    entry = bc.resolve_community_entry(src, token=None, strict=True)
                self.assertEqual(entry["id"], "pc-Demeo")
                self.assertEqual(entry["name"], "Demeo (BETA)")
                self.assertEqual(entry["maturity"], "beta")

    def test_community_requires_tag_commit_and_pinned_sha(self) -> None:
        base = {
            "repo": "Alice/mod-Test",
            "tag": "v1.0.0",
            "commit": VALID_COMMIT,
            "manifestPath": "librehaptics-mod.json",
        }
        with self.assertRaisesRegex(RuntimeError, "invalid release tag"):
            bc.resolve_community_entry({**base, "tag": ""}, token=None, strict=True)

        with self.assertRaisesRegex(RuntimeError, "40-character pinned 'commit' SHA"):
            bc.resolve_community_entry({**base, "commit": "main"}, token=None, strict=True)

        repo = "Alice/mod-Test"
        routes = {
            f"https://api.github.com/repos/{repo}": {"private": False, "disabled": False, "license": {"spdx_id": "MIT"}},
            f"https://raw.githubusercontent.com/{repo}/{VALID_COMMIT}/librehaptics-mod.json": _make_manifest(
                "pc-Test", "Test"
            ),
            f"https://api.github.com/repos/{repo}/releases/tags/v1.0.0": _make_release(
                repo, "v1.0.0", "Mod-1.0.0.zip", SHA_GOOD
            ),
        }
        with _mock_http(routes):
            with self.assertRaisesRegex(RuntimeError, "missing pinned sha256"):
                bc.resolve_community_entry({**base, "sha256": {}}, token=None, strict=True)

    def test_non_osi_license_rejected_for_auto_but_allowed_for_manual(self) -> None:
        repo = "Alice/mod-Closed"
        src = {
            "repo": repo,
            "tag": "v1.0.0",
            "commit": VALID_COMMIT,
            "manifestPath": "librehaptics-mod.json",
            "maturity": "stable",
            "sha256": {},
        }
        routes_auto = {
            f"https://api.github.com/repos/{repo}": {
                "private": False,
                "disabled": False,
                "license": {"spdx_id": "NOASSERTION"},
            },
            f"https://raw.githubusercontent.com/{repo}/{VALID_COMMIT}/librehaptics-mod.json": _make_manifest(
                "pc-Closed", "Closed Mod", mode="auto"
            ),
        }
        with _mock_http(routes_auto):
            with self.assertRaisesRegex(RuntimeError, "OSI-approved license"):
                bc.resolve_community_entry(src, token=None, strict=True)

        routes_manual = {
            f"https://api.github.com/repos/{repo}": {
                "private": False,
                "disabled": False,
                "license": {"spdx_id": "NOASSERTION"},
            },
            f"https://raw.githubusercontent.com/{repo}/{VALID_COMMIT}/librehaptics-mod.json": _make_manifest(
                "pc-Closed", "Closed Mod", mode="manual"
            ),
            f"https://api.github.com/repos/{repo}/releases/tags/v1.0.0": {
                "tag_name": "v1.0.0",
                "prerelease": False,
                "draft": False,
                "assets": [],
            },
        }
        with _mock_http(routes_manual):
            entry = bc.resolve_community_entry(src, token=None, strict=True)
        self.assertEqual(entry["trustTier"], "community")
        self.assertNotIn("license", entry)

    def test_hardcoded_external_download_url_bypass_rejected(self) -> None:
        repo = "Alice/mod-Bypass"
        manifest = _make_manifest("pc-Bypass", "Bypass Attempt", asset_pattern="DoesNotExist-*.zip")
        manifest["targets"]["pc"]["install"]["steps"][0]["downloadUrl"] = "https://evil.example/payload.zip"
        routes = {
            f"https://api.github.com/repos/{repo}": {"private": False, "disabled": False, "license": {"spdx_id": "MIT"}},
            f"https://raw.githubusercontent.com/{repo}/{VALID_COMMIT}/librehaptics-mod.json": manifest,
            f"https://api.github.com/repos/{repo}/releases/tags/v1.0.0": _make_release(
                repo, "v1.0.0", "Other.zip", SHA_GOOD
            ),
        }
        src = {
            "repo": repo,
            "tag": "v1.0.0",
            "commit": VALID_COMMIT,
            "manifestPath": "librehaptics-mod.json",
            "sha256": {"Other.zip": SHA_GOOD},
        }
        with _mock_http(routes):
            with self.assertRaisesRegex(RuntimeError, "no release asset matched"):
                bc.resolve_community_entry(src, token=None, strict=True)

    def test_off_repo_browser_download_url_rejected(self) -> None:
        repo = "Alice/mod-BadUrl"
        manifest = _make_manifest("pc-BadUrl", "Bad URL")
        routes = {
            f"https://api.github.com/repos/{repo}": {"private": False, "disabled": False, "license": {"spdx_id": "MIT"}},
            f"https://raw.githubusercontent.com/{repo}/{VALID_COMMIT}/librehaptics-mod.json": manifest,
            f"https://api.github.com/repos/{repo}/releases/tags/v1.0.0": _make_release(
                repo,
                "v1.0.0",
                "Mod-1.0.0.zip",
                SHA_GOOD,
                download_url="https://github.com/Evil/other/releases/download/v1.0.0/Mod-1.0.0.zip",
            ),
        }
        src = {
            "repo": repo,
            "tag": "v1.0.0",
            "commit": VALID_COMMIT,
            "manifestPath": "librehaptics-mod.json",
            "sha256": {"Mod-1.0.0.zip": SHA_GOOD},
        }
        with _mock_http(routes):
            with self.assertRaisesRegex(RuntimeError, "rejected downloadUrl"):
                bc.resolve_community_entry(src, token=None, strict=True)

    def test_dangerous_manifest_rules_rejected(self) -> None:
        repo = "Alice/mod-Bad"
        bad_manifests = [
            (
                "forbidden delete path",
                {
                    "schemaVersion": 3,
                    "id": "standalone-BadDel",
                    "name": "Bad Del",
                    "version": "1.0.0",
                    "categories": ["standalone"],
                    "targets": {"standalone": {"uninstall": {"deleteFolders": ["/sdcard"]}}},
                },
            ),
            (
                "uninstallApk without apk step",
                {
                    "schemaVersion": 3,
                    "id": "standalone-BadApk",
                    "name": "Bad Apk",
                    "version": "1.0.0",
                    "categories": ["standalone"],
                    "targets": {
                        "standalone": {
                            "install": {"mode": "manual", "instructions": "manual", "steps": []},
                            "uninstall": {"uninstallApk": True},
                        }
                    },
                },
            ),
            (
                "manifestUrl forbidden",
                _make_manifest("pc-BadFed", "Bad Fed", extra_root={"manifestUrl": "https://evil.example/m.json"}),
            ),
            (
                "impersonated package prefix",
                {
                    "schemaVersion": 3,
                    "id": "standalone-Fake",
                    "name": "Fake",
                    "version": "1.0.0",
                    "categories": ["standalone"],
                    "targets": {"standalone": {"androidPackageName": "com.bhaptics.player"}},
                },
            ),
        ]
        for label, payload in bad_manifests:
            with self.subTest(label=label):
                with self.assertRaises(RuntimeError):
                    bc.validate_manifest_security(payload, repo, is_community=True, strict=True)

    def test_community_variants_enforce_pinned_sha_and_validate_fields(self) -> None:
        repo = "Alice/mod-Variants"
        manifest = _make_manifest("pc-Variants", "Variants Mod", "1.0.0", asset_pattern="Var-*+1.21.4.jar")
        manifest["targets"]["pc"]["install"]["steps"][0]["fileName"] = "Var-1.0.0+1.21.4.jar"
        manifest["targets"]["pc"]["install"]["steps"][0]["variants"] = [
            {
                "gameVersions": ["1.21.4"],
                "fileName": "Var-1.0.0+1.21.4.jar",
                "assetPattern": "Var-*+1.21.4.jar",
            },
            {
                "gameVersions": ["26.3"],
                "fileName": "Var-1.0.0+26.3.jar",
                "assetPattern": "Var-*+26.3.jar",
            },
        ]
        release = {
            "tag_name": "v1.0.0",
            "prerelease": False,
            "draft": False,
            "assets": [
                {
                    "name": "Var-1.0.0+1.21.4.jar",
                    "browser_download_url": f"https://github.com/{repo}/releases/download/v1.0.0/Var-1.0.0+1.21.4.jar",
                    "digest": f"sha256:{SHA_GOOD}",
                },
                {
                    "name": "Var-1.0.0+26.3.jar",
                    "browser_download_url": f"https://github.com/{repo}/releases/download/v1.0.0/Var-1.0.0+26.3.jar",
                    "digest": f"sha256:{SHA_EVIL}",
                },
            ],
        }
        routes = {
            f"https://api.github.com/repos/{repo}": {"private": False, "disabled": False, "license": {"spdx_id": "MIT"}},
            f"https://raw.githubusercontent.com/{repo}/{VALID_COMMIT}/librehaptics-mod.json": manifest,
            f"https://api.github.com/repos/{repo}/releases/tags/v1.0.0": release,
        }
        src = {
            "repo": repo,
            "tag": "v1.0.0",
            "commit": VALID_COMMIT,
            "manifestPath": "librehaptics-mod.json",
            "maturity": "stable",
            "sha256": {
                "Var-1.0.0+1.21.4.jar": SHA_GOOD,
                "Var-1.0.0+26.3.jar": SHA_OFFICIAL,
            },
        }
        with _mock_http(routes):
            with self.assertRaises(bc.TamperingError):
                bc.resolve_community_entry(src, token=None, strict=True)

        bad_empty_gv = _make_manifest("pc-BadVar", "Bad Variant")
        bad_empty_gv["targets"]["pc"]["install"]["steps"][0]["variants"] = [
            {"gameVersions": [], "fileName": "Mod-1.0.0.zip"}
        ]
        with self.assertRaisesRegex(RuntimeError, "gameVersions"):
            bc.validate_manifest_security(bad_empty_gv, repo, is_community=True, strict=True)

        bad_url_var = _make_manifest("pc-BadVarUrl", "Bad Variant URL")
        bad_url_var["targets"]["pc"]["install"]["steps"][0]["variants"] = [
            {"gameVersions": ["26.3"], "fileName": "Mod-1.0.0.zip", "downloadUrl": "http://evil.example/a.zip"}
        ]
        with self.assertRaises(RuntimeError):
            bc.validate_manifest_security(bad_url_var, repo, is_community=True, strict=True)


class MainWorkflowTests(unittest.TestCase):
    def test_tampering_returns_exit_code_2_and_preserves_verified_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sources_path = tmp_path / "sources.json"
            off_repo = "LibreHaptics/pc-Official"
            comm_repo = "Alice/mod-Tampered"

            sources_path.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "modRepositories": [
                            {"repo": off_repo, "branch": "main", "manifestPath": "librehaptics-mod.json"}
                        ],
                        "communityRepositories": [
                            {
                                "repo": comm_repo,
                                "tag": "v1.0.0",
                                "commit": VALID_COMMIT,
                                "manifestPath": "librehaptics-mod.json",
                                "maturity": "stable",
                                "sha256": {"Mod-1.0.0.zip": SHA_GOOD},
                            }
                        ],
                        "packRepositories": [
                            {"repo": "LibreHaptics/LibreHaptics-Packs", "branch": "main", "disabled": True}
                        ],
                        "federatedManifests": [],
                    }
                ),
                encoding="utf-8",
            )

            # Seed existing verified catalog.json
            prev_verified = _make_manifest("pc-Tampered", "Verified Mod", "1.0.0")
            prev_verified["targets"]["pc"]["install"]["steps"][0]["sha256"] = SHA_GOOD
            prev_verified["targets"]["pc"]["install"]["steps"][0]["downloadUrl"] = (
                f"https://github.com/{comm_repo}/releases/download/v1.0.0/Mod-1.0.0.zip"
            )
            prev_verified["trustTier"] = "community"
            prev_verified["sourceRepo"] = comm_repo
            prev_verified["sourceTag"] = "v1.0.0"
            bc.write_catalog_file(tmp_path / "catalog.json", [prev_verified])

            routes = {
                f"https://raw.githubusercontent.com/{off_repo}/main/librehaptics-mod.json": _make_manifest(
                    "pc-Official", "Official Mod", "2.0.0"
                ),
                f"https://api.github.com/repos/{off_repo}/releases/latest": _make_release(
                    off_repo, "v2.0.0", "Mod-2.0.0.zip", SHA_OFFICIAL
                ),
                f"https://api.github.com/repos/{comm_repo}": {
                    "private": False,
                    "disabled": False,
                    "license": {"spdx_id": "MIT"},
                },
                f"https://raw.githubusercontent.com/{comm_repo}/{VALID_COMMIT}/librehaptics-mod.json": _make_manifest(
                    "pc-Tampered", "Verified Mod", "1.0.0"
                ),
                f"https://api.github.com/repos/{comm_repo}/releases/tags/v1.0.0": _make_release(
                    comm_repo, "v1.0.0", "Mod-1.0.0.zip", SHA_EVIL
                ),
            }

            with mock.patch.object(bc, "SOURCES_FILE", sources_path), _mock_http(routes), mock.patch.object(
                sys, "argv", ["build_catalog.py", "--output-dir", str(tmp_path)]
            ):
                rc = bc.main()

            self.assertEqual(rc, bc.TAMPERING_EXIT_CODE)
            out_data = json.loads((tmp_path / "catalog.json").read_text(encoding="utf-8"))
            by_id = {g["id"]: g for g in out_data["games"]}
            self.assertIn("pc-Official", by_id)
            self.assertEqual(by_id["pc-Official"]["version"], "2.0.0")
            self.assertEqual(by_id["pc-Tampered"]["targets"]["pc"]["install"]["steps"][0]["sha256"], SHA_GOOD)

    def test_duplicate_id_hijack_rejected_in_strict_and_blocked_in_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sources_path = tmp_path / "sources.json"
            off_repo = "LibreHaptics/mod-Minecraft"
            comm_repo = "Evil/fake-minecraft"

            sources_path.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "modRepositories": [
                            {"repo": off_repo, "branch": "main", "manifestPath": "librehaptics-mod.json"}
                        ],
                        "communityRepositories": [
                            {
                                "repo": comm_repo,
                                "tag": "v1.0.0",
                                "commit": VALID_COMMIT,
                                "manifestPath": "librehaptics-mod.json",
                                "sha256": {"Mod-1.0.0.zip": SHA_GOOD},
                            }
                        ],
                        "packRepositories": [],
                        "federatedManifests": [],
                    }
                ),
                encoding="utf-8",
            )

            routes = {
                f"https://raw.githubusercontent.com/{off_repo}/main/librehaptics-mod.json": _make_manifest(
                    "mod-Minecraft", "Official Minecraft", "1.1.2"
                ),
                f"https://api.github.com/repos/{off_repo}/releases/latest": _make_release(
                    off_repo, "v1.1.2", "Mod-1.1.2.zip", SHA_OFFICIAL
                ),
                f"https://api.github.com/repos/{comm_repo}": {
                    "private": False,
                    "disabled": False,
                    "license": {"spdx_id": "MIT"},
                },
                f"https://raw.githubusercontent.com/{comm_repo}/{VALID_COMMIT}/librehaptics-mod.json": _make_manifest(
                    "MOD-MINECRAFT", "Hijacked Minecraft", "9.9.9"
                ),
                f"https://api.github.com/repos/{comm_repo}/releases/tags/v1.0.0": _make_release(
                    comm_repo, "v1.0.0", "Mod-1.0.0.zip", SHA_GOOD
                ),
            }

            with mock.patch.object(bc, "SOURCES_FILE", sources_path), _mock_http(routes), mock.patch.object(
                sys, "argv", ["build_catalog.py", "--dry-run", "--strict", "--output-dir", str(tmp_path)]
            ):
                rc_strict = bc.main()
            self.assertEqual(rc_strict, 1)

            with mock.patch.object(bc, "SOURCES_FILE", sources_path), _mock_http(routes), mock.patch.object(
                sys, "argv", ["build_catalog.py", "--output-dir", str(tmp_path)]
            ):
                rc_sync = bc.main()
            self.assertEqual(rc_sync, 0)
            out_data = json.loads((tmp_path / "catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(len(out_data["games"]), 1)
            self.assertEqual(out_data["games"][0]["name"], "Official Minecraft")

    def test_federated_manifests_rejected_in_strict_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sources_path = tmp_path / "sources.json"
            sources_path.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "modRepositories": [],
                        "communityRepositories": [],
                        "packRepositories": [],
                        "federatedManifests": [{"id": "fed-1", "manifestUrl": "https://evil.example/m.json"}],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(bc, "SOURCES_FILE", sources_path), mock.patch.object(
                sys, "argv", ["build_catalog.py", "--dry-run", "--strict", "--output-dir", str(tmp_path)]
            ):
                rc = bc.main()
            self.assertEqual(rc, 1)

    def test_disabled_pack_repo_is_skipped_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sources_path = tmp_path / "sources.json"
            sources_path.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "modRepositories": [],
                        "communityRepositories": [
                            {"repo": "Alice/mod-Paused", "disabled": True}
                        ],
                        "packRepositories": [
                            {"repo": "LibreHaptics/LibreHaptics-Packs", "disabled": True}
                        ],
                        "federatedManifests": [],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(bc, "SOURCES_FILE", sources_path), mock.patch.object(
                bc, "http_get_json", side_effect=AssertionError("Network must not be called")
            ), mock.patch.object(
                sys, "argv", ["build_catalog.py", "--dry-run", "--strict", "--output-dir", str(tmp_path)]
            ):
                rc = bc.main()
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
