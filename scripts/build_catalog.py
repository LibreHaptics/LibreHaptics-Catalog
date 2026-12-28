#!/usr/bin/env python3
"""
LibreHaptics-Catalog generator (Schema v3, hardened official + pinned community).

Reads sources.json:
  - modRepositories: official LibreHaptics/* repos (auto-synced from latest Release)
  - communityRepositories: third-party repos pinned by tag, 40-char commit SHA, and sha256 map
  - packRepositories: .lhfxpack index repositories

Validates Schema v3 manifests against security/path rules, blocks ID collisions and
off-repo download URLs, enforces OSI-approved licenses for community auto-install mods,
tags community beta entries with " (BETA)" in display name (preserving stable id),
and generates:
  - standalone-games.json
  - pcvr-games.json
  - pc-games.json
  - catalog.json

Exit codes:
  0 - Success
  1 - Validation or fatal error (strict mode / invalid CLI usage)
  2 - Community asset SHA-256 tampering detected during non-strict sync
      (previous verified entry preserved; safe updates still written)
"""

from __future__ import annotations

import argparse
import copy
import fnmatch
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT_DIR / "sources.json"
USER_AGENT = "LibreHaptics-Catalog-Builder/4.0"

SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
SHA256_FULL_RE = re.compile(r"^[0-9a-fA-F]{64}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SEMVER_RE = re.compile(
    r"^[vV]?\d+\.\d+(?:\.\d+)?(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
PRE_RELEASE_VER_RE = re.compile(r"-(?:alpha|beta|rc)(?:[0-9._-]|$)", re.IGNORECASE)
BETA_SUFFIX_RE = re.compile(r"\s*\(beta\)\s*$", re.IGNORECASE)
DLL_OVERRIDE_RE = re.compile(r"^[a-z0-9._-]+$")

OSI_APPROVED_LICENSES = {
    "MIT",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "BSD-3-Clause-Clear",
    "ISC",
    "MPL-2.0",
    "GPL-2.0",
    "GPL-2.0-only",
    "GPL-2.0-or-later",
    "GPL-3.0",
    "GPL-3.0-only",
    "GPL-3.0-or-later",
    "LGPL-2.1",
    "LGPL-2.1-only",
    "LGPL-2.1-or-later",
    "LGPL-3.0",
    "LGPL-3.0-only",
    "LGPL-3.0-or-later",
    "AGPL-3.0",
    "AGPL-3.0-only",
    "AGPL-3.0-or-later",
    "Unlicense",
    "0BSD",
    "Zlib",
    "BSL-1.0",
    "EPL-2.0",
    "CC0-1.0",
}

FORBIDDEN_DELETE_PATHS_LOWER = {
    "/", "/sdcard", "/storage", "/storage/emulated", "/storage/emulated/0",
    "/storage/emulated/0/android", "/storage/emulated/0/android/data", "/storage/emulated/0/android/obb",
    "/sdcard/android", "/sdcard/android/data", "/sdcard/android/obb",
    "c:", "c:/", "c:/windows", "c:/program files", "c:/program files (x86)",
    "c:/programdata", "c:/users",
    "/usr", "/etc", "/bin", "/home",
    "/boot", "/dev", "/lib", "/lib64", "/opt", "/proc", "/root", "/run",
    "/sbin", "/sys", "/var", "/var/home", "/mnt", "/media", "/tmp",
    "/applications", "/system", "/users",
    "steamapps", "steamapps/common", ".minecraft",
}

FORBIDDEN_COMMUNITY_PACKAGE_PREFIXES = (
    "org.librehaptics.",
    "com.bhaptics.",
    "com.truegear.",
    "com.owo.",
)

EXTERNAL_INSTALL_MODES = {
    "in_game_mod_manager",
    "in_game",
    "ingame",
    "mod_io",
    "manual",
    "external",
}

VALID_INSTALL_MODES = {"", "auto", *EXTERNAL_INSTALL_MODES}
VALID_STEP_KINDS = {"apk", "mod_file", "modfile", "mod_zip", "modzip", "lhfxpack"}
VALID_RULE_TYPES = {
    "apk", "directory", "dir", "folder", "file",
    "file_prefix", "fileprefix", "version_file", "versionfile", "lhfxpack", "pack",
}
VALID_MATURITIES = {"", "stable", "beta"}

GENERIC_RUNTIME_EXECUTABLES = {
    "java", "java.exe", "javaw", "javaw.exe",
    "wine", "wine64", "wine-preloader", "wine64-preloader", "wineserver",
    "proton", "pressure-vessel", "reaper",
    "sh", "bash", "zsh", "dash", "cmd", "cmd.exe", "powershell", "powershell.exe",
    "python", "python.exe", "python3", "dotnet", "dotnet.exe",
}

TAMPERING_EXIT_CODE = 2


class TamperingError(RuntimeError):
    """Raised when a pinned community release asset SHA-256 no longer matches sources.json."""


def http_get_text(url: str, token: str | None = None, accept: str | None = None) -> str:
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8")


def http_get_json(url: str, token: str | None = None) -> Any:
    return json.loads(http_get_text(url, token=token, accept="application/vnd.github+json"))


def normalize_version(tag: str) -> str:
    cleaned = tag.strip()
    if cleaned.startswith(("v", "V")) and len(cleaned) > 1 and cleaned[1].isdigit():
        return cleaned[1:]
    return cleaned


def format_beta_display_name(name: str) -> str:
    cleaned = " ".join(str(name).split())
    if not cleaned:
        return "(BETA)"
    if BETA_SUFFIX_RE.search(cleaned):
        return BETA_SUFFIX_RE.sub(" (BETA)", cleaned)
    return f"{cleaned} (BETA)"


def is_beta_version(version: str, tag_name: str = "") -> bool:
    return bool(PRE_RELEASE_VER_RE.search(version or "") or PRE_RELEASE_VER_RE.search(tag_name or ""))


def _validate_repo_slug(repo: str) -> None:
    if not repo or not REPO_SLUG_RE.fullmatch(repo):
        raise RuntimeError(f"Invalid GitHub repository slug: {repo!r}")
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise RuntimeError(f"Invalid GitHub repository slug: {repo!r}")


def _validate_safe_tag(tag: str, repo: str) -> None:
    if not tag or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in tag):
        raise RuntimeError(f"{repo}: invalid release tag {tag!r}")
    if ".." in tag or "/" in tag or "\\" in tag:
        raise RuntimeError(f"{repo}: release tag must not contain '..', '/' or '\\\\': {tag!r}")


def _is_safe_manifest_subpath(path: str) -> bool:
    cleaned = path.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or ":" in cleaned:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return False
    return ".." not in cleaned.split("/")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _emit_metadata_issue(msg: str, strict: bool) -> None:
    if strict:
        raise RuntimeError(msg)
    print(f"  [warn] {msg}", file=sys.stderr)


def _validate_safe_path(
    raw: Any,
    field: str,
    repo: str,
    strict: bool,
    *,
    check_forbidden_delete: bool = False,
) -> None:
    if not isinstance(raw, str):
        _emit_metadata_issue(f"{repo}: {field} must be a string", strict)
        return
    if not raw.strip():
        return
    if _has_control_chars(raw):
        _emit_metadata_issue(f"{repo}: {field} contains control characters: {raw!r}", strict)
        return
    norm_slash = raw.strip().replace("\\", "/")
    if ".." in norm_slash.split("/"):
        _emit_metadata_issue(f"{repo}: {field} must not contain '..': {raw!r}", strict)
    if check_forbidden_delete:
        norm_root = (norm_slash.rstrip("/") or "/").lower()
        if norm_root in FORBIDDEN_DELETE_PATHS_LOWER:
            _emit_metadata_issue(f"{repo}: {field} targets forbidden protected path: {raw!r}", strict)


def _validate_relative_path(raw: Any, field: str, repo: str, strict: bool) -> None:
    if not isinstance(raw, str) or not raw.strip():
        _emit_metadata_issue(f"{repo}: {field} must be a non-empty relative path", strict)
        return
    if _has_control_chars(raw):
        _emit_metadata_issue(f"{repo}: {field} contains control characters: {raw!r}", strict)
        return
    norm = raw.strip().replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        _emit_metadata_issue(f"{repo}: {field} must be relative, got {raw!r}", strict)
    if ".." in norm.split("/"):
        _emit_metadata_issue(f"{repo}: {field} must not contain '..': {raw!r}", strict)


def _validate_single_filename(raw: Any, field: str, repo: str, strict: bool) -> None:
    if not isinstance(raw, str) or not raw.strip():
        _emit_metadata_issue(f"{repo}: {field} must be a non-empty file name", strict)
        return
    trimmed = raw.strip()
    if _has_control_chars(trimmed):
        _emit_metadata_issue(f"{repo}: {field} contains control characters: {raw!r}", strict)
        return
    if "/" in trimmed or "\\" in trimmed or trimmed in (".", ".."):
        _emit_metadata_issue(f"{repo}: {field} must be a single file name without separators: {raw!r}", strict)


def _validate_url_field(
    value: Any,
    field: str,
    repo: str,
    strict: bool,
    *,
    require_https: bool = False,
) -> None:
    if value is None:
        return
    if not isinstance(value, str):
        _emit_metadata_issue(f"{repo}: {field} must be a string", strict)
        return
    trimmed = value.strip()
    if not trimmed:
        return
    lower = trimmed.lower()
    if require_https:
        if not lower.startswith("https://"):
            _emit_metadata_issue(f"{repo}: {field} must use https://, got {trimmed!r}", strict)
    elif not lower.startswith(("http://", "https://")):
        _emit_metadata_issue(f"{repo}: {field} must use http:// or https://, got {trimmed!r}", strict)


def _validate_community_package_name(pkg: Any, field: str, repo: str, strict: bool) -> None:
    if not isinstance(pkg, str) or not pkg.strip():
        return
    lower = pkg.strip().lower()
    for prefix in FORBIDDEN_COMMUNITY_PACKAGE_PREFIXES:
        if lower.startswith(prefix):
            _emit_metadata_issue(
                f"{repo}: {field} must not impersonate reserved package prefix '{prefix}': {pkg!r}",
                strict,
            )


def _validate_proton_spec(
    proton: Any,
    repo: str,
    tname: str,
    strict: bool,
    *,
    is_community: bool = False,
) -> None:
    if proton is None:
        return
    prefix = f"{repo}: targets.{tname}.proton"
    if not isinstance(proton, dict):
        _emit_metadata_issue(f"{prefix} must be an object", strict)
        return

    overrides = proton.get("dllOverrides")
    if overrides is not None:
        if not isinstance(overrides, list):
            _emit_metadata_issue(f"{prefix}.dllOverrides must be a list of DLL names", strict)
        else:
            for i, raw in enumerate(overrides):
                if not isinstance(raw, str) or any(
                    ord(ch) < 0x20 or ord(ch) == 0x7F or ch in ("/", "\\", '"', "'") for ch in raw
                ):
                    _emit_metadata_issue(f"{prefix}.dllOverrides[{i}] has invalid DLL name: {raw!r}", strict)
                    continue
                cleaned = raw.strip().lower()
                if ".." in cleaned:
                    _emit_metadata_issue(f"{prefix}.dllOverrides[{i}] must not contain '..': {raw!r}", strict)
                    continue
                if cleaned.endswith(".dll"):
                    cleaned = cleaned[:-4]
                if (
                    not cleaned
                    or len(cleaned) > 64
                    or cleaned.startswith(".")
                    or cleaned.endswith(".")
                    or not DLL_OVERRIDE_RE.fullmatch(cleaned)
                ):
                    _emit_metadata_issue(f"{prefix}.dllOverrides[{i}] has invalid DLL name: {raw!r}", strict)

    loader = proton.get("requiredLoader")
    if loader is not None:
        if not isinstance(loader, dict):
            _emit_metadata_issue(f"{prefix}.requiredLoader must be an object", strict)
            return
        name = loader.get("name")
        if not isinstance(name, str) or not name.strip():
            _emit_metadata_issue(f"{prefix}.requiredLoader.name must be a non-empty string", strict)
        _validate_relative_path(
            loader.get("detectPath"),
            f"targets.{tname}.proton.requiredLoader.detectPath",
            repo,
            strict,
        )
        for opt_rel in ("pluginsPath", "targetPath"):
            val = loader.get(opt_rel)
            if val is not None and (not isinstance(val, str) or val.strip()):
                _validate_relative_path(val, f"targets.{tname}.proton.requiredLoader.{opt_rel}", repo, strict)
        _validate_url_field(
            loader.get("downloadUrl"),
            f"targets.{tname}.proton.requiredLoader.downloadUrl",
            repo,
            strict,
            require_https=is_community,
        )
        sha = loader.get("sha256")
        if sha is not None:
            if not isinstance(sha, str) or (sha.strip() and not SHA256_FULL_RE.fullmatch(sha.strip())):
                _emit_metadata_issue(
                    f"{prefix}.requiredLoader.sha256 must be a 64-character hex digest",
                    strict,
                )
        if "stripTopDirectory" in loader and not isinstance(loader["stripTopDirectory"], bool):
            _emit_metadata_issue(f"{prefix}.requiredLoader.stripTopDirectory must be a boolean", strict)


def _validate_artifact_list(
    artifacts: Any,
    field_prefix: str,
    repo: str,
    is_desktop_target: bool,
    is_community: bool,
    strict: bool,
) -> bool:
    has_apk_step = False
    if artifacts is None:
        return False
    if not isinstance(artifacts, list):
        _emit_metadata_issue(f"{repo}: {field_prefix} must be a list", strict)
        return False

    for i, step in enumerate(artifacts):
        if not isinstance(step, dict):
            _emit_metadata_issue(f"{repo}: {field_prefix}[{i}] must be an object", strict)
            continue
        kind = str(step.get("kind", "lhfxpack")).strip().lower()
        if kind not in VALID_STEP_KINDS:
            _emit_metadata_issue(f"{repo}: {field_prefix}[{i}].kind unknown: {kind!r}", strict)
        if kind == "apk":
            has_apk_step = True

        _validate_single_filename(step.get("fileName"), f"{field_prefix}[{i}].fileName", repo, strict)
        _validate_url_field(
            step.get("downloadUrl"),
            f"{field_prefix}[{i}].downloadUrl",
            repo,
            strict,
            require_https=is_community,
        )
        sha = step.get("sha256")
        if sha is not None:
            if not isinstance(sha, str) or (sha.strip() and not SHA256_FULL_RE.fullmatch(sha.strip())):
                _emit_metadata_issue(
                    f"{repo}: {field_prefix}[{i}].sha256 must be a 64-character hex digest",
                    strict,
                )

        tp = step.get("targetPath")
        if tp is None or (isinstance(tp, str) and not tp.strip()):
            tp = step.get("targetPathTemplate")
        if tp is not None and (not isinstance(tp, str) or tp.strip()):
            if is_desktop_target:
                _validate_relative_path(tp, f"{field_prefix}[{i}].targetPath", repo, strict)
            else:
                _validate_safe_path(tp, f"{field_prefix}[{i}].targetPath", repo, strict)

        saf_sub = step.get("safRelativeSubPath")
        if saf_sub is not None and (not isinstance(saf_sub, str) or saf_sub.strip()):
            _validate_relative_path(saf_sub, f"{field_prefix}[{i}].safRelativeSubPath", repo, strict)

        if "stripTopDirectory" in step and not isinstance(step["stripTopDirectory"], bool):
            _emit_metadata_issue(f"{repo}: {field_prefix}[{i}].stripTopDirectory must be a boolean", strict)

        if "variants" in step and step["variants"] is not None:
            variants = step["variants"]
            if not isinstance(variants, list):
                _emit_metadata_issue(f"{repo}: {field_prefix}[{i}].variants must be a list", strict)
            else:
                for vi, variant in enumerate(variants):
                    vprefix = f"{field_prefix}[{i}].variants[{vi}]"
                    if not isinstance(variant, dict):
                        _emit_metadata_issue(f"{repo}: {vprefix} must be an object", strict)
                        continue
                    gvs = variant.get("gameVersions")
                    if (
                        not isinstance(gvs, list)
                        or not gvs
                        or not all(isinstance(v, str) and v.strip() and not _has_control_chars(v) for v in gvs)
                    ):
                        _emit_metadata_issue(
                            f"{repo}: {vprefix}.gameVersions must be a non-empty list of non-empty strings",
                            strict,
                        )
                    if "modLoader" in variant and variant["modLoader"] is not None:
                        ml = variant["modLoader"]
                        if not isinstance(ml, str) or not ml.strip() or _has_control_chars(ml):
                            _emit_metadata_issue(
                                f"{repo}: {vprefix}.modLoader must be a non-empty string",
                                strict,
                            )
                    _validate_single_filename(variant.get("fileName"), f"{vprefix}.fileName", repo, strict)
                    _validate_url_field(
                        variant.get("downloadUrl"),
                        f"{vprefix}.downloadUrl",
                        repo,
                        strict,
                        require_https=is_community,
                    )
                    vsha = variant.get("sha256")
                    if vsha is not None:
                        if not isinstance(vsha, str) or (vsha.strip() and not SHA256_FULL_RE.fullmatch(vsha.strip())):
                            _emit_metadata_issue(
                                f"{repo}: {vprefix}.sha256 must be a 64-character hex digest",
                                strict,
                            )
                    vpat = variant.get("assetPattern")
                    if vpat is not None and not isinstance(vpat, str):
                        _emit_metadata_issue(f"{repo}: {vprefix}.assetPattern must be a string", strict)

    return has_apk_step


def _validate_target_spec(
    spec: dict[str, Any],
    tname: str,
    repo: str,
    *,
    is_desktop_target: bool,
    is_community: bool,
    strict: bool,
) -> None:
    prefix = f"targets.{tname}" if tname != "root" else "root"

    if is_community and spec.get("androidPackageName") is not None:
        _validate_community_package_name(
            spec.get("androidPackageName"),
            f"{prefix}.androidPackageName",
            repo,
            strict,
        )

    for exe_field in ("executableNames", "executables"):
        exes = spec.get(exe_field)
        if exes is None:
            continue
        if not isinstance(exes, list) or not all(isinstance(x, str) and x.strip() for x in exes):
            _emit_metadata_issue(
                f"{repo}: {prefix}.{exe_field} must be a list of non-empty executable names",
                strict,
            )
            continue
        for raw_exe in exes:
            _validate_safe_path(raw_exe, f"{prefix}.{exe_field}", repo, strict)
            base = raw_exe.strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
            if base in GENERIC_RUNTIME_EXECUTABLES:
                _emit_metadata_issue(
                    f"{repo}: {prefix}.{exe_field} contains generic runtime process '{raw_exe}'",
                    strict,
                )

    if "proton" in spec:
        _validate_proton_spec(spec.get("proton"), repo, tname, strict, is_community=is_community)

    for url_field in ("releaseUrl", "modPageUrl", "externalUrl"):
        _validate_url_field(
            spec.get(url_field),
            f"{prefix}.{url_field}",
            repo,
            strict,
            require_https=is_community,
        )

    req_paths = spec.get("requiredGameDataPaths")
    if req_paths is not None:
        if not isinstance(req_paths, list) or not all(isinstance(p, str) and p.strip() for p in req_paths):
            _emit_metadata_issue(f"{repo}: {prefix}.requiredGameDataPaths must be a list of non-empty paths", strict)
        else:
            for p in req_paths:
                _validate_safe_path(p, f"{prefix}.requiredGameDataPaths", repo, strict)

    det = spec.get("detection")
    if isinstance(det, dict):
        mm = str(det.get("matchMode", "any")).strip().lower()
        if mm not in ("any", "all"):
            _emit_metadata_issue(f"{repo}: {prefix}.detection.matchMode must be 'any' or 'all'", strict)
        rules = det.get("rules")
        if rules is not None and not isinstance(rules, list):
            _emit_metadata_issue(f"{repo}: {prefix}.detection.rules must be a list", strict)
        else:
            for i, rule in enumerate(rules or []):
                if not isinstance(rule, dict):
                    _emit_metadata_issue(f"{repo}: {prefix}.detection.rules[{i}] must be an object", strict)
                    continue
                rt = str(rule.get("type", "")).strip().lower()
                if rt not in VALID_RULE_TYPES:
                    _emit_metadata_issue(
                        f"{repo}: {prefix}.detection.rules[{i}].type unknown: {rt!r}",
                        strict,
                    )
                if is_community and rule.get("packageName") is not None:
                    _validate_community_package_name(
                        rule.get("packageName"),
                        f"{prefix}.detection.rules[{i}].packageName",
                        repo,
                        strict,
                    )
                rpath = rule.get("path")
                if rpath is not None and (not isinstance(rpath, str) or rpath.strip()):
                    if is_desktop_target:
                        _validate_relative_path(rpath, f"{prefix}.detection.rules[{i}].path", repo, strict)
                    else:
                        _validate_safe_path(rpath, f"{prefix}.detection.rules[{i}].path", repo, strict)
                saf_sub = rule.get("safRelativeSubPath")
                if saf_sub is not None and (not isinstance(saf_sub, str) or saf_sub.strip()):
                    _validate_relative_path(
                        saf_sub,
                        f"{prefix}.detection.rules[{i}].safRelativeSubPath",
                        repo,
                        strict,
                    )
                rx = rule.get("versionRegex")
                if rx:
                    if not isinstance(rx, str):
                        _emit_metadata_issue(
                            f"{repo}: {prefix}.detection.rules[{i}].versionRegex must be a string",
                            strict,
                        )
                    else:
                        try:
                            re.compile(rx)
                        except re.error as exc:
                            _emit_metadata_issue(
                                f"{repo}: {prefix}.detection.rules[{i}].versionRegex regex error: {exc}",
                                strict,
                            )

    has_apk_step = False
    inst = spec.get("install")
    if isinstance(inst, dict):
        mode = str(inst.get("mode", "")).strip().lower()
        if mode not in VALID_INSTALL_MODES:
            _emit_metadata_issue(f"{repo}: {prefix}.install.mode unknown: {mode!r}", strict)
        if "steps" in inst:
            if _validate_artifact_list(
                inst.get("steps"),
                f"{prefix}.install.steps",
                repo,
                is_desktop_target,
                is_community,
                strict,
            ):
                has_apk_step = True

    if "artifacts" in spec:
        if _validate_artifact_list(
            spec.get("artifacts"),
            f"{prefix}.artifacts",
            repo,
            is_desktop_target,
            is_community,
            strict,
        ):
            has_apk_step = True

    uninst = spec.get("uninstall")
    if isinstance(uninst, dict):
        if uninst.get("uninstallApk") is True and not has_apk_step:
            _emit_metadata_issue(
                f"{repo}: {prefix}.uninstall.uninstallApk=true without a kind='apk' step",
                strict,
            )
        delete_folders = uninst.get("deleteFolders")
        if delete_folders is not None and not isinstance(delete_folders, list):
            _emit_metadata_issue(f"{repo}: {prefix}.uninstall.deleteFolders must be a list", strict)
        else:
            for i, folder in enumerate(delete_folders or []):
                if not isinstance(folder, str) or not folder.strip():
                    _emit_metadata_issue(
                        f"{repo}: {prefix}.uninstall.deleteFolders[{i}] must be a non-empty string",
                        strict,
                    )
                    continue
                _validate_safe_path(
                    folder,
                    f"{prefix}.uninstall.deleteFolders[{i}]",
                    repo,
                    strict,
                    check_forbidden_delete=True,
                )
                if is_desktop_target:
                    _validate_relative_path(folder, f"{prefix}.uninstall.deleteFolders[{i}]", repo, strict)

        delete_files = uninst.get("deleteFiles")
        if delete_files is not None and not isinstance(delete_files, list):
            _emit_metadata_issue(f"{repo}: {prefix}.uninstall.deleteFiles must be a list", strict)
        else:
            for i, item in enumerate(delete_files or []):
                if not isinstance(item, dict):
                    _emit_metadata_issue(
                        f"{repo}: {prefix}.uninstall.deleteFiles[{i}] must be an object with 'path' and 'fileName'",
                        strict,
                    )
                    continue
                p_val = item.get("path")
                if not isinstance(p_val, str) or not p_val.strip():
                    _emit_metadata_issue(
                        f"{repo}: {prefix}.uninstall.deleteFiles[{i}].path must be a non-empty string",
                        strict,
                    )
                else:
                    _validate_safe_path(
                        p_val,
                        f"{prefix}.uninstall.deleteFiles[{i}].path",
                        repo,
                        strict,
                        check_forbidden_delete=True,
                    )
                    if is_desktop_target:
                        _validate_relative_path(p_val, f"{prefix}.uninstall.deleteFiles[{i}].path", repo, strict)
                _validate_single_filename(
                    item.get("fileName"),
                    f"{prefix}.uninstall.deleteFiles[{i}].fileName",
                    repo,
                    strict,
                )
                saf_sub = item.get("safRelativeSubPath")
                if saf_sub is not None and (not isinstance(saf_sub, str) or saf_sub.strip()):
                    _validate_relative_path(
                        saf_sub,
                        f"{prefix}.uninstall.deleteFiles[{i}].safRelativeSubPath",
                        repo,
                        strict,
                    )

        delete_prefixes = uninst.get("deletePrefixes")
        if delete_prefixes is not None and not isinstance(delete_prefixes, list):
            _emit_metadata_issue(f"{repo}: {prefix}.uninstall.deletePrefixes must be a list", strict)
        else:
            for i, item in enumerate(delete_prefixes or []):
                if not isinstance(item, dict):
                    _emit_metadata_issue(
                        f"{repo}: {prefix}.uninstall.deletePrefixes[{i}] must be an object with 'path' and 'prefix'",
                        strict,
                    )
                    continue
                p_val = item.get("path")
                if not isinstance(p_val, str) or not p_val.strip():
                    _emit_metadata_issue(
                        f"{repo}: {prefix}.uninstall.deletePrefixes[{i}].path must be a non-empty string",
                        strict,
                    )
                else:
                    _validate_safe_path(
                        p_val,
                        f"{prefix}.uninstall.deletePrefixes[{i}].path",
                        repo,
                        strict,
                        check_forbidden_delete=True,
                    )
                    if is_desktop_target:
                        _validate_relative_path(p_val, f"{prefix}.uninstall.deletePrefixes[{i}].path", repo, strict)
                pfx_val = item.get("prefix")
                if not isinstance(pfx_val, str) or not pfx_val.strip():
                    _emit_metadata_issue(
                        f"{repo}: {prefix}.uninstall.deletePrefixes[{i}].prefix must be a non-empty string",
                        strict,
                    )
                saf_sub = item.get("safRelativeSubPath")
                if saf_sub is not None and (not isinstance(saf_sub, str) or saf_sub.strip()):
                    _validate_relative_path(
                        saf_sub,
                        f"{prefix}.uninstall.deletePrefixes[{i}].safRelativeSubPath",
                        repo,
                        strict,
                    )

        for i, pp in enumerate(uninst.get("preservePaths") or []):
            _validate_safe_path(pp, f"{prefix}.uninstall.preservePaths[{i}]", repo, strict)


def validate_manifest_security(
    entry: dict[str, Any],
    repo: str,
    *,
    is_community: bool,
    strict: bool,
) -> None:
    if not isinstance(entry, dict):
        raise RuntimeError(f"{repo}: manifest root must be a JSON object")

    mod_id = entry.get("id")
    if not isinstance(mod_id, str) or not mod_id.strip():
        raise RuntimeError(f"{repo}: invalid manifest (missing 'id')")
    if not ID_RE.fullmatch(mod_id.strip()):
        _emit_metadata_issue(
            f"{repo}: id {mod_id!r} contains invalid characters (allowed: A-Za-z0-9._-)",
            strict,
        )

    name = entry.get("name")
    if not isinstance(name, str) or not name.strip() or _has_control_chars(name):
        raise RuntimeError(f"{repo}: invalid manifest (missing or invalid 'name')")

    ver = entry.get("version")
    if ver is not None and str(ver).strip():
        if not isinstance(ver, str) or not SEMVER_RE.fullmatch(ver.strip()):
            _emit_metadata_issue(f"{repo}: invalid version format {ver!r}", strict)

    if is_community and str(entry.get("manifestUrl") or "").strip():
        _emit_metadata_issue(
            f"{repo}: community manifests must not set 'manifestUrl'",
            strict,
        )

    for url_field in ("releaseUrl", "modPageUrl", "externalUrl"):
        _validate_url_field(
            entry.get(url_field),
            url_field,
            repo,
            strict,
            require_https=is_community,
        )

    targets = entry.get("targets")
    if isinstance(targets, dict):
        for tname, spec in targets.items():
            if not isinstance(spec, dict):
                continue
            _validate_target_spec(
                spec,
                tname,
                repo,
                is_desktop_target=(tname in ("pc", "pcvr")),
                is_community=is_community,
                strict=strict,
            )
    else:
        _validate_target_spec(
            entry,
            "root",
            repo,
            is_desktop_target=False,
            is_community=is_community,
            strict=strict,
        )


def validate_desktop_metadata(entry: dict[str, Any], repo: str, strict: bool) -> None:
    """Backward-compatible wrapper invoking full manifest security validation."""
    validate_manifest_security(entry, repo, is_community=False, strict=strict)


def has_auto_install_steps(entry: dict[str, Any]) -> bool:
    def _spec_has_auto_steps(spec: dict[str, Any]) -> bool:
        install = spec.get("install")
        mode = ""
        if isinstance(install, dict):
            mode = str(install.get("mode") or "").strip().lower()
        if mode in EXTERNAL_INSTALL_MODES:
            return False
        if isinstance(install, dict) and isinstance(install.get("steps"), list) and len(install["steps"]) > 0:
            return True
        if isinstance(spec.get("artifacts"), list) and len(spec["artifacts"]) > 0:
            return True
        return False

    targets = entry.get("targets")
    if isinstance(targets, dict):
        for spec in targets.values():
            if isinstance(spec, dict) and _spec_has_auto_steps(spec):
                return True
    return _spec_has_auto_steps(entry)


def _is_allowed_release_url(url: str, repo: str, tag_name: str) -> bool:
    if not url or not url.startswith("https://github.com/"):
        return False
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        return False
    parts = parsed.path.split("/")
    # Expected: ["", owner, repo, "releases", "download", tag, filename]
    if len(parts) < 7:
        return False
    if parts[3] != "releases" or parts[4] != "download":
        return False
    url_repo = f"{parts[1]}/{parts[2]}"
    if url_repo.lower() != repo.lower():
        return False
    if tag_name:
        quoted_tag = urllib.parse.quote(tag_name, safe="")
        url_tag = parts[5]
        if url_tag != tag_name and url_tag != quoted_tag and urllib.parse.unquote(url_tag) != tag_name:
            return False
    return True


def extract_sha256(asset: dict[str, Any], assets_by_name: dict[str, dict[str, Any]]) -> str:
    # 1. Native GitHub Releases API digest ("sha256:<64 hex>")
    digest = str(asset.get("digest") or "").strip()
    if digest.lower().startswith("sha256:"):
        cand = digest.split(":", 1)[1].strip().lower()
        if SHA256_FULL_RE.fullmatch(cand):
            return cand

    # 2. Companion sidecar file "<asset>.sha256"
    sidecar = assets_by_name.get(f"{asset['name']}.sha256")
    if sidecar and sidecar.get("browser_download_url"):
        try:
            body = http_get_text(sidecar["browser_download_url"])
            match = SHA256_RE.search(body)
            if match:
                return match.group(1).lower()
        except Exception as exc:
            print(f"  [warn] Failed reading sidecar {sidecar['name']}: {exc}", file=sys.stderr)

    return ""


def match_release_asset(
    step: dict[str, Any], assets: list[dict[str, Any]]
) -> dict[str, Any] | None:
    pattern = (step.get("assetPattern") or "").strip()
    file_name = (step.get("fileName") or "").strip()

    non_checksum = [a for a in assets if not str(a.get("name", "")).endswith(".sha256")]

    if pattern:
        for asset in non_checksum:
            if fnmatch.fnmatch(asset["name"], pattern):
                return asset

    if file_name:
        for asset in non_checksum:
            if asset["name"].lower() == file_name.lower():
                return asset

    return None


def _resolve_single_artifact_target(
    target: dict[str, Any],
    assets: list[dict[str, Any]],
    assets_by_name: dict[str, dict[str, Any]],
    release_version: str,
    repo: str,
    tag_name: str,
    strict: bool,
    *,
    pinned_sha256: dict[str, str] | None = None,
    require_pinned_sha: bool = False,
) -> None:
    matched = match_release_asset(target, assets)
    if matched is None:
        msg = (
            f"{repo}: no release asset matched pattern='{target.get('assetPattern')}' "
            f"fileName='{target.get('fileName')}'"
        )
        if strict or require_pinned_sha:
            raise RuntimeError(msg)
        print(f"  [warn] {msg}", file=sys.stderr)
        return

    download_url = str(matched.get("browser_download_url") or "").strip()
    if not _is_allowed_release_url(download_url, repo, tag_name):
        msg = (
            f"{repo}: rejected downloadUrl outside https://github.com/{repo}/releases/download/"
            f"{tag_name}/: {download_url!r}"
        )
        raise RuntimeError(msg)

    asset_name = str(matched["name"])
    sha = extract_sha256(matched, assets_by_name)
    if not sha or not SHA256_FULL_RE.fullmatch(sha):
        msg = f"{repo}: missing SHA-256 for asset '{asset_name}'"
        if strict or require_pinned_sha:
            raise RuntimeError(msg)
        print(f"  [warn] {msg}", file=sys.stderr)
    elif pinned_sha256 is not None:
        expected_raw = pinned_sha256.get(asset_name)
        if expected_raw is None:
            raise RuntimeError(
                f"{repo}: missing pinned sha256 entry in sources.json for asset '{asset_name}'"
            )
        expected = str(expected_raw).strip().lower()
        if not SHA256_FULL_RE.fullmatch(expected):
            raise RuntimeError(
                f"{repo}: invalid pinned sha256 for asset '{asset_name}': {expected_raw!r}"
            )
        if sha.lower() != expected:
            raise TamperingError(
                f"{repo}@{tag_name}: SHA-256 mismatch for '{asset_name}': "
                f"pinned={expected}, actual={sha.lower()}"
            )

    target["fileName"] = asset_name
    target["downloadUrl"] = download_url
    if sha and SHA256_FULL_RE.fullmatch(sha):
        target["sha256"] = sha.lower()

    if release_version and not target.get("version"):
        target["version"] = release_version


def resolve_steps(
    steps: list[dict[str, Any]],
    assets: list[dict[str, Any]],
    assets_by_name: dict[str, dict[str, Any]],
    release_version: str,
    repo: str,
    tag_name: str,
    strict: bool,
    *,
    pinned_sha256: dict[str, str] | None = None,
    require_pinned_sha: bool = False,
) -> None:
    for step in steps:
        _resolve_single_artifact_target(
            step,
            assets,
            assets_by_name,
            release_version,
            repo,
            tag_name,
            strict,
            pinned_sha256=pinned_sha256,
            require_pinned_sha=require_pinned_sha,
        )
        variants = step.get("variants")
        if isinstance(variants, list):
            for variant in variants:
                if isinstance(variant, dict):
                    _resolve_single_artifact_target(
                        variant,
                        assets,
                        assets_by_name,
                        release_version,
                        repo,
                        tag_name,
                        strict,
                        pinned_sha256=pinned_sha256,
                        require_pinned_sha=require_pinned_sha,
                    )


def _apply_steps_resolution(
    entry: dict[str, Any],
    assets: list[dict[str, Any]],
    assets_by_name: dict[str, dict[str, Any]],
    release_version: str,
    repo: str,
    tag_name: str,
    strict: bool,
    *,
    pinned_sha256: dict[str, str] | None = None,
    require_pinned_sha: bool = False,
) -> None:
    targets = entry.get("targets")
    if isinstance(targets, dict):
        for target_spec in targets.values():
            if not isinstance(target_spec, dict):
                continue
            install = target_spec.get("install")
            if isinstance(install, dict) and isinstance(install.get("steps"), list):
                resolve_steps(
                    install["steps"],
                    assets,
                    assets_by_name,
                    release_version,
                    repo,
                    tag_name,
                    strict,
                    pinned_sha256=pinned_sha256,
                    require_pinned_sha=require_pinned_sha,
                )
            if isinstance(target_spec.get("artifacts"), list):
                resolve_steps(
                    target_spec["artifacts"],
                    assets,
                    assets_by_name,
                    release_version,
                    repo,
                    tag_name,
                    strict,
                    pinned_sha256=pinned_sha256,
                    require_pinned_sha=require_pinned_sha,
                )

    root_install = entry.get("install")
    if isinstance(root_install, dict) and isinstance(root_install.get("steps"), list):
        resolve_steps(
            root_install["steps"],
            assets,
            assets_by_name,
            release_version,
            repo,
            tag_name,
            strict,
            pinned_sha256=pinned_sha256,
            require_pinned_sha=require_pinned_sha,
        )
    if isinstance(entry.get("artifacts"), list):
        resolve_steps(
            entry["artifacts"],
            assets,
            assets_by_name,
            release_version,
            repo,
            tag_name,
            strict,
            pinned_sha256=pinned_sha256,
            require_pinned_sha=require_pinned_sha,
        )


def _find_previous_step(
    step: dict[str, Any], prev_steps: list[dict[str, Any]]
) -> dict[str, Any] | None:
    pattern = str(step.get("assetPattern") or "").strip()
    file_name = str(step.get("fileName") or "").strip().lower()
    kind = str(step.get("kind") or "").strip().lower()
    target_path = str(step.get("targetPath") or step.get("targetPathTemplate") or "").strip().lower()

    if pattern:
        for prev in prev_steps:
            if str(prev.get("assetPattern") or "").strip() == pattern and prev.get("downloadUrl"):
                return prev
    if file_name:
        for prev in prev_steps:
            if str(prev.get("fileName") or "").strip().lower() == file_name and prev.get("downloadUrl"):
                return prev
    for prev in prev_steps:
        p_kind = str(prev.get("kind") or "").strip().lower()
        p_target = str(prev.get("targetPath") or prev.get("targetPathTemplate") or "").strip().lower()
        if p_kind == kind and p_target == target_path and prev.get("downloadUrl"):
            return prev
    return None


def _collect_steps(obj: dict[str, Any]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    install = obj.get("install")
    if isinstance(install, dict) and isinstance(install.get("steps"), list):
        collected.extend(s for s in install["steps"] if isinstance(s, dict))
    if isinstance(obj.get("artifacts"), list):
        collected.extend(s for s in obj["artifacts"] if isinstance(s, dict))
    return collected


def _find_previous_variant(
    variant: dict[str, Any], prev_variants: list[dict[str, Any]]
) -> dict[str, Any] | None:
    pattern = str(variant.get("assetPattern") or "").strip()
    file_name = str(variant.get("fileName") or "").strip().lower()
    game_versions = tuple(
        str(v).strip().lower() for v in (variant.get("gameVersions") or []) if str(v).strip()
    )

    if pattern:
        for prev in prev_variants:
            if str(prev.get("assetPattern") or "").strip() == pattern and prev.get("downloadUrl"):
                return prev
    if file_name:
        for prev in prev_variants:
            if str(prev.get("fileName") or "").strip().lower() == file_name and prev.get("downloadUrl"):
                return prev
    if game_versions:
        for prev in prev_variants:
            prev_gvs = tuple(
                str(v).strip().lower() for v in (prev.get("gameVersions") or []) if str(v).strip()
            )
            if prev_gvs == game_versions and prev.get("downloadUrl"):
                return prev
    return None


def _collect_variants(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for step in steps:
        variants = step.get("variants")
        if isinstance(variants, list):
            collected.extend(v for v in variants if isinstance(v, dict))
    return collected


def hydrate_offline_entry(entry: dict[str, Any], prev_entry: dict[str, Any] | None) -> None:
    if not isinstance(prev_entry, dict):
        return

    prev_targets = prev_entry.get("targets") if isinstance(prev_entry.get("targets"), dict) else {}
    cur_targets = entry.get("targets") if isinstance(entry.get("targets"), dict) else {}

    all_prev_steps = _collect_steps(prev_entry)
    for t_spec in prev_targets.values():
        if isinstance(t_spec, dict):
            all_prev_steps.extend(_collect_steps(t_spec))
    all_prev_variants = _collect_variants(all_prev_steps)

    def hydrate_list(steps: list[dict[str, Any]], preferred_prev: list[dict[str, Any]]) -> None:
        preferred_variants = _collect_variants(preferred_prev)
        for step in steps:
            if not isinstance(step, dict):
                continue
            if not step.get("downloadUrl"):
                matched = _find_previous_step(step, preferred_prev) or _find_previous_step(step, all_prev_steps)
                if matched:
                    step["fileName"] = matched.get("fileName", step.get("fileName", ""))
                    step["downloadUrl"] = matched.get("downloadUrl", "")
                    if matched.get("sha256"):
                        step["sha256"] = matched["sha256"]
                    if matched.get("version") and not step.get("version"):
                        step["version"] = matched["version"]
            variants = step.get("variants")
            if isinstance(variants, list):
                for variant in variants:
                    if not isinstance(variant, dict) or variant.get("downloadUrl"):
                        continue
                    vmatched = _find_previous_variant(variant, preferred_variants) or _find_previous_variant(
                        variant, all_prev_variants
                    )
                    if not vmatched:
                        continue
                    variant["fileName"] = vmatched.get("fileName", variant.get("fileName", ""))
                    variant["downloadUrl"] = vmatched.get("downloadUrl", "")
                    if vmatched.get("sha256"):
                        variant["sha256"] = vmatched["sha256"]
                    if vmatched.get("version") and not variant.get("version"):
                        variant["version"] = vmatched["version"]

    for tname, spec in cur_targets.items():
        if not isinstance(spec, dict):
            continue
        prev_spec = prev_targets.get(tname) if isinstance(prev_targets.get(tname), dict) else {}
        preferred = _collect_steps(prev_spec)
        install = spec.get("install")
        if isinstance(install, dict) and isinstance(install.get("steps"), list):
            hydrate_list(install["steps"], preferred)
        if isinstance(spec.get("artifacts"), list):
            hydrate_list(spec["artifacts"], preferred)

    root_install = entry.get("install")
    if isinstance(root_install, dict) and isinstance(root_install.get("steps"), list):
        hydrate_list(root_install["steps"], _collect_steps(prev_entry))
    if isinstance(entry.get("artifacts"), list):
        hydrate_list(entry["artifacts"], _collect_steps(prev_entry))


def _source_cache_id(source: dict[str, Any]) -> str:
    explicit_id = str(source.get("id") or "").strip()
    if explicit_id:
        return explicit_id
    manifest_path = (source.get("manifestPath") or "librehaptics-mod.json").strip().lstrip("/")
    manifest_name = Path(manifest_path).name
    suffix = ".librehaptics-mod.json"
    if manifest_name.lower().endswith(suffix) and len(manifest_name) > len(suffix):
        return manifest_name[: -len(suffix)]
    repo = str(source.get("repo") or "").strip()
    return repo.split("/")[-1]


def resolve_mod_entry(
    source: dict[str, Any],
    token: str | None,
    strict: bool,
    local_repos_dir: Path | None = None,
    offline: bool = False,
    previous_by_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    repo = str(source.get("repo") or "").strip()
    _validate_repo_slug(repo)
    if not repo.lower().startswith("librehaptics/"):
        raise RuntimeError(
            f"{repo}: modRepositories is reserved for official LibreHaptics/* repositories; "
            "use communityRepositories for third-party mods"
        )

    branch = (source.get("branch") or "main").strip()
    manifest_path = (source.get("manifestPath") or "librehaptics-mod.json").strip().lstrip("/")
    if not _is_safe_manifest_subpath(manifest_path):
        raise RuntimeError(f"{repo}: invalid manifestPath {manifest_path!r}")

    repo_name = repo.split("/")[-1]
    cache_id = _source_cache_id(source)

    entry: dict[str, Any] | None = None
    if local_repos_dir is not None:
        local_manifest = local_repos_dir / repo_name / manifest_path
        if local_manifest.is_file():
            entry = json.loads(local_manifest.read_text(encoding="utf-8"))
            print(f"  [local] loaded {local_manifest}")

    if entry is None:
        if offline:
            prev_entry = (previous_by_id or {}).get(cache_id)
            if prev_entry is not None:
                entry = copy.deepcopy(prev_entry)
                print(f"  [offline] reusing cached entry for '{cache_id}'")
            else:
                raise RuntimeError(f"{repo}: not found locally or in existing catalog.json (--offline)")
        else:
            raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{manifest_path}"
            entry = http_get_json(raw_url)

    validate_manifest_security(entry, repo, is_community=False, strict=strict)
    entry["schemaVersion"] = 3

    if offline:
        prev_entry = (previous_by_id or {}).get(entry["id"]) or (previous_by_id or {}).get(cache_id)
        hydrate_offline_entry(entry, prev_entry)
        entry.setdefault("trustTier", "official")
        entry.setdefault(
            "maturity",
            "beta" if is_beta_version(str(entry.get("version") or "")) else "stable",
        )
        entry.setdefault("sourceRepo", repo)
        return entry

    release = http_get_json(f"https://api.github.com/repos/{repo}/releases/latest", token=token)
    tag_name = str(release.get("tag_name") or "").strip()
    release_version = normalize_version(tag_name) if tag_name else str(entry.get("version") or "1.0.0")
    assets = release.get("assets") or []
    assets_by_name = {str(a.get("name")): a for a in assets if a.get("name")}

    if release_version:
        entry["version"] = release_version

    _apply_steps_resolution(
        entry,
        assets,
        assets_by_name,
        release_version,
        repo,
        tag_name,
        strict,
    )

    maturity = "beta" if (bool(release.get("prerelease")) or is_beta_version(release_version, tag_name)) else "stable"
    entry["trustTier"] = "official"
    entry["maturity"] = maturity
    entry["sourceRepo"] = repo
    if tag_name:
        entry["sourceTag"] = tag_name

    return entry


def resolve_community_entry(
    source: dict[str, Any],
    token: str | None,
    strict: bool,
    offline: bool = False,
    previous_by_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    repo = str(source.get("repo") or "").strip()
    _validate_repo_slug(repo)
    if repo.lower().startswith("librehaptics/"):
        raise RuntimeError(f"{repo}: official LibreHaptics/* repositories belong in modRepositories")

    tag = str(source.get("tag") or "").strip()
    _validate_safe_tag(tag, repo)

    commit = str(source.get("commit") or "").strip().lower()
    if not COMMIT_SHA_RE.fullmatch(commit):
        raise RuntimeError(
            f"{repo}: communityRepositories requires a 40-character pinned 'commit' SHA, got {source.get('commit')!r}"
        )

    manifest_path = (source.get("manifestPath") or "librehaptics-mod.json").strip().lstrip("/")
    if not _is_safe_manifest_subpath(manifest_path):
        raise RuntimeError(f"{repo}: invalid manifestPath {manifest_path!r}")

    declared_maturity = str(source.get("maturity") or "stable").strip().lower()
    if declared_maturity not in VALID_MATURITIES:
        raise RuntimeError(
            f"{repo}: invalid maturity {source.get('maturity')!r} (expected 'stable' or 'beta')"
        )
    if not declared_maturity:
        declared_maturity = "stable"

    pinned_sha_raw = source.get("sha256")
    if pinned_sha_raw is None:
        pinned_sha256: dict[str, str] = {}
    elif isinstance(pinned_sha_raw, dict):
        pinned_sha256 = {str(k): str(v) for k, v in pinned_sha_raw.items()}
    else:
        raise RuntimeError(f"{repo}: 'sha256' must be an object mapping asset filenames to SHA-256 digests")

    cache_id = _source_cache_id(source)

    if offline:
        prev_entry = (previous_by_id or {}).get(cache_id)
        if prev_entry is None:
            raise RuntimeError(f"{repo}: not found in existing catalog.json (--offline)")
        entry = copy.deepcopy(prev_entry)
        validate_manifest_security(entry, repo, is_community=True, strict=True)
        entry["schemaVersion"] = 3
        entry["trustTier"] = "community"
        entry.setdefault("maturity", declared_maturity)
        entry["sourceRepo"] = repo
        entry["sourceTag"] = tag
        if entry["maturity"] == "beta":
            entry["name"] = format_beta_display_name(str(entry["name"]))
        return entry

    # 1. Verify repository visibility and OSI license
    repo_info = http_get_json(f"https://api.github.com/repos/{repo}", token=token)
    if repo_info.get("private") or repo_info.get("disabled"):
        raise RuntimeError(f"{repo}: community repository must be public and active")
    license_obj = repo_info.get("license") or {}
    license_spdx = str(license_obj.get("spdx_id") or "").strip()

    # 2. Fetch immutable manifest at pinned commit SHA
    raw_url = f"https://raw.githubusercontent.com/{repo}/{commit}/{manifest_path}"
    entry = http_get_json(raw_url)
    validate_manifest_security(entry, repo, is_community=True, strict=True)
    entry["schemaVersion"] = 3

    # 3. Require OSI-approved license for any community mod using auto-install steps
    if has_auto_install_steps(entry) and license_spdx not in OSI_APPROVED_LICENSES:
        raise RuntimeError(
            f"{repo}: auto-install community mods require an OSI-approved license "
            f"(got {license_spdx!r}); use install.mode='manual' or add a recognized open-source LICENSE"
        )

    # 4. Fetch exact pinned release tag (works for pre-releases too)
    quoted_tag = urllib.parse.quote(tag, safe="")
    release = http_get_json(f"https://api.github.com/repos/{repo}/releases/tags/{quoted_tag}", token=token)
    if release.get("draft"):
        raise RuntimeError(f"{repo}@{tag}: draft releases are not allowed in the catalog")

    tag_name = str(release.get("tag_name") or tag).strip()
    release_version = normalize_version(tag_name) if tag_name else str(entry.get("version") or "1.0.0")
    assets = release.get("assets") or []
    assets_by_name = {str(a.get("name")): a for a in assets if a.get("name")}

    if release_version:
        entry["version"] = release_version

    # 5. Strictly match assets, allowlist URL, and verify pinned SHA-256
    _apply_steps_resolution(
        entry,
        assets,
        assets_by_name,
        release_version,
        repo,
        tag_name,
        strict=True,
        pinned_sha256=pinned_sha256,
        require_pinned_sha=True,
    )

    # 6. Compute effective maturity and apply (BETA) suffix to display name only (never id)
    effective_maturity = (
        "beta"
        if (
            declared_maturity == "beta"
            or bool(release.get("prerelease"))
            or is_beta_version(release_version, tag_name)
        )
        else "stable"
    )
    if effective_maturity == "beta":
        entry["name"] = format_beta_display_name(str(entry["name"]))

    # 7. Inject trusted catalog metadata (cannot be spoofed by manifest)
    entry["trustTier"] = "community"
    entry["maturity"] = effective_maturity
    entry["sourceRepo"] = repo
    entry["sourceTag"] = tag_name
    if license_spdx and license_spdx.upper() != "NOASSERTION":
        entry["license"] = license_spdx
    else:
        entry.pop("license", None)

    return entry


def resolve_tag_commit_sha(repo: str, tag: str, token: str | None) -> str:
    quoted_tag = urllib.parse.quote(tag, safe="")
    ref_data = http_get_json(f"https://api.github.com/repos/{repo}/git/ref/tags/{quoted_tag}", token=token)
    obj = ref_data.get("object") or {}
    sha = str(obj.get("sha") or "").strip().lower()
    if obj.get("type") == "tag" and sha:
        tag_obj = http_get_json(f"https://api.github.com/repos/{repo}/git/tags/{sha}", token=token)
        sha = str((tag_obj.get("object") or {}).get("sha") or "").strip().lower()
    if not COMMIT_SHA_RE.fullmatch(sha):
        raise RuntimeError(f"{repo}@{tag}: failed to resolve 40-char commit SHA (got {sha!r})")
    return sha


def inspect_community_repo(spec: str, manifest_path: str, token: str | None) -> dict[str, Any]:
    if "@" not in spec:
        raise RuntimeError(f"Expected OWNER/REPO@TAG format, got {spec!r}")
    repo, tag = spec.rsplit("@", 1)
    repo = repo.strip()
    tag = tag.strip()
    _validate_repo_slug(repo)
    _validate_safe_tag(tag, repo)
    clean_manifest_path = manifest_path.strip().lstrip("/") or "librehaptics-mod.json"
    if not _is_safe_manifest_subpath(clean_manifest_path):
        raise RuntimeError(f"Invalid manifest path: {manifest_path!r}")

    repo_info = http_get_json(f"https://api.github.com/repos/{repo}", token=token)
    if repo_info.get("private") or repo_info.get("disabled"):
        raise RuntimeError(f"{repo}: repository must be public and active")
    license_spdx = str(((repo_info.get("license") or {}).get("spdx_id")) or "").strip()

    commit = resolve_tag_commit_sha(repo, tag, token=token)
    entry = http_get_json(f"https://raw.githubusercontent.com/{repo}/{commit}/{clean_manifest_path}")
    validate_manifest_security(entry, repo, is_community=True, strict=True)

    if has_auto_install_steps(entry) and license_spdx not in OSI_APPROVED_LICENSES:
        raise RuntimeError(
            f"{repo}: auto-install community mods require an OSI-approved license (got {license_spdx!r})"
        )

    quoted_tag = urllib.parse.quote(tag, safe="")
    release = http_get_json(f"https://api.github.com/repos/{repo}/releases/tags/{quoted_tag}", token=token)
    if release.get("draft"):
        raise RuntimeError(f"{repo}@{tag}: draft releases cannot be indexed")
    tag_name = str(release.get("tag_name") or tag).strip()
    release_version = normalize_version(tag_name) if tag_name else str(entry.get("version") or "1.0.0")
    assets = release.get("assets") or []
    assets_by_name = {str(a.get("name")): a for a in assets if a.get("name")}

    steps_to_inspect: list[dict[str, Any]] = []
    targets = entry.get("targets")
    if isinstance(targets, dict):
        for tspec in targets.values():
            if isinstance(tspec, dict):
                steps_to_inspect.extend(_collect_steps(tspec))
    steps_to_inspect.extend(_collect_steps(entry))

    sha_map: dict[str, str] = {}
    for step in steps_to_inspect:
        matched = match_release_asset(step, assets)
        if matched is None:
            raise RuntimeError(
                f"{repo}@{tag_name}: no release asset matched pattern='{step.get('assetPattern')}' "
                f"fileName='{step.get('fileName')}'"
            )
        dl_url = str(matched.get("browser_download_url") or "").strip()
        if not _is_allowed_release_url(dl_url, repo, tag_name):
            raise RuntimeError(f"{repo}@{tag_name}: disallowed asset URL {dl_url!r}")
        asset_name = str(matched["name"])
        sha = extract_sha256(matched, assets_by_name)
        if not sha or not SHA256_FULL_RE.fullmatch(sha):
            raise RuntimeError(f"{repo}@{tag_name}: missing SHA-256 for asset '{asset_name}'")
        sha_map[asset_name] = sha.lower()

    maturity = "beta" if (bool(release.get("prerelease")) or is_beta_version(release_version, tag_name)) else "stable"
    return {
        "repo": repo,
        "tag": tag_name,
        "commit": commit,
        "manifestPath": clean_manifest_path,
        "maturity": maturity,
        "sha256": sha_map,
    }


def resolve_pack_repo(
    source: dict[str, Any], token: str | None, strict: bool
) -> list[dict[str, Any]]:
    repo = str(source.get("repo") or "").strip()
    _validate_repo_slug(repo)
    branch = (source.get("branch") or "main").strip()
    index_path = (source.get("indexPath") or "librehaptics-packs.json").strip().lstrip("/")
    if not _is_safe_manifest_subpath(index_path):
        raise RuntimeError(f"{repo}: invalid indexPath {index_path!r}")

    raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{index_path}"
    index_data = http_get_json(raw_url)
    pack_entries = index_data.get("games") or index_data.get("packs") or []
    if not isinstance(pack_entries, list) or len(pack_entries) == 0:
        print(f"  [packs] {repo}: empty pack index, skipping release fetch")
        return []

    is_community = not repo.lower().startswith("librehaptics/")
    release = http_get_json(f"https://api.github.com/repos/{repo}/releases/latest", token=token)
    tag_name = str(release.get("tag_name") or "").strip()
    release_version = normalize_version(tag_name) if tag_name else "1.0.0"
    assets = release.get("assets") or []
    assets_by_name = {str(a.get("name")): a for a in assets if a.get("name")}

    resolved: list[dict[str, Any]] = []
    for raw_entry in pack_entries:
        if not isinstance(raw_entry, dict) or not raw_entry.get("id"):
            continue
        entry = copy.deepcopy(raw_entry)
        entry["schemaVersion"] = 3
        entry.setdefault("version", release_version)

        validate_manifest_security(entry, repo, is_community=is_community, strict=strict)
        _apply_steps_resolution(
            entry,
            assets,
            assets_by_name,
            release_version,
            repo,
            tag_name,
            strict,
        )
        entry["trustTier"] = "community" if is_community else "official"
        entry["maturity"] = (
            "beta" if (bool(release.get("prerelease")) or is_beta_version(release_version, tag_name)) else "stable"
        )
        entry["sourceRepo"] = repo
        if tag_name:
            entry["sourceTag"] = tag_name
        resolved.append(entry)

    return resolved


def load_previous_by_id(catalog_path: Path | None = None) -> dict[str, dict[str, Any]]:
    path = catalog_path or (ROOT_DIR / "catalog.json")
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            g["id"]: g
            for g in (data.get("games") or [])
            if isinstance(g, dict) and g.get("id")
        }
    except Exception:
        return {}


def _find_previous_case_insensitive(
    previous_by_id: dict[str, dict[str, Any]], key: str
) -> dict[str, Any] | None:
    if key in previous_by_id:
        return previous_by_id[key]
    key_lower = key.lower()
    for prev_id, prev_entry in previous_by_id.items():
        if prev_id.lower() == key_lower:
            return prev_entry
    return None


def _find_previous_by_source_repo(
    previous_by_id: dict[str, dict[str, Any]], repo: str
) -> dict[str, Any] | None:
    repo_lower = repo.lower()
    for prev_entry in previous_by_id.values():
        if str(prev_entry.get("sourceRepo") or "").strip().lower() == repo_lower:
            return prev_entry
    return None


def _register_entry(
    entries_by_id: dict[str, dict[str, Any]],
    seen_ids_lower: dict[str, str],
    entry: dict[str, Any],
    repo: str,
) -> None:
    entry_id = str(entry.get("id") or "").strip()
    entry_id_lower = entry_id.lower()
    existing_repo = seen_ids_lower.get(entry_id_lower)
    if existing_repo is not None:
        raise RuntimeError(
            f"{repo}: duplicate catalog id '{entry_id}' collides with existing entry from '{existing_repo}'"
        )
    seen_ids_lower[entry_id_lower] = repo
    entries_by_id[entry_id] = entry


def has_category(entry: dict[str, Any], *names: str) -> bool:
    cats = {str(c).strip().lower() for c in (entry.get("categories") or [])}
    return any(n in cats for n in names)


def has_target_scope(entry: dict[str, Any], *scopes: str) -> bool:
    targets = entry.get("targets")
    if not isinstance(targets, dict):
        return False
    wanted = {s.lower() for s in scopes}
    for spec in targets.values():
        if isinstance(spec, dict):
            scope = str(spec.get("targetScope") or "").strip().lower()
            if scope in wanted:
                return True
    return False


def is_standalone(entry: dict[str, Any]) -> bool:
    targets = entry.get("targets")
    if isinstance(targets, dict) and targets.get("standalone") is not None:
        return True
    if has_target_scope(entry, "standalone"):
        return True
    if has_category(entry, "standalone", "quest"):
        return True
    if not isinstance(targets, dict) and not has_category(entry, "pcvr", "pc", "pc-flat"):
        return True
    return False


def is_pcvr(entry: dict[str, Any]) -> bool:
    targets = entry.get("targets")
    if isinstance(targets, dict) and targets.get("pcvr") is not None:
        return True
    if has_target_scope(entry, "pcvr"):
        return True
    return has_category(entry, "pcvr")


def is_pc_any(entry: dict[str, Any]) -> bool:
    targets = entry.get("targets")
    if isinstance(targets, dict) and (targets.get("pcvr") is not None or targets.get("pc") is not None):
        return True
    if has_target_scope(entry, "pcvr", "pc", "pc-flat"):
        return True
    return has_category(entry, "pcvr", "pc", "pc-flat")


def write_catalog_file(path: Path, games: list[dict[str, Any]]) -> None:
    payload = {
        "schemaVersion": 3,
        "games": sorted(games, key=lambda g: str(g.get("id", "")).lower()),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build LibreHaptics Schema v3 catalogs from sources.json.")
    parser.add_argument("--dry-run", action="store_true", help="Validate without writing output JSON files.")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail on any unreachable repo, missing release, missing SHA-256, or validation issue.",
    )
    parser.add_argument(
        "--local-repos-dir",
        type=Path,
        default=None,
        help="Optional parent directory of local sibling repositories for local manifest testing.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Offline mode: preserve existing GitHub Release downloadUrl/sha256 from catalog.json without network calls.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT_DIR,
        help="Directory where generated catalog JSON files are written (defaults to repo root).",
    )
    parser.add_argument(
        "--inspect-community",
        metavar="OWNER/REPO@TAG",
        default=None,
        help="Read-only helper: inspect a community mod release tag and print a pinned sources.json entry.",
    )
    parser.add_argument(
        "--manifest-path",
        default="librehaptics-mod.json",
        help="Manifest path inside the repo when using --inspect-community (default: librehaptics-mod.json).",
    )
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or None

    if args.inspect_community:
        try:
            snippet = inspect_community_repo(args.inspect_community, args.manifest_path, token=token)
        except Exception as exc:
            print(f"[error] {exc}", file=sys.stderr)
            return 1
        print(json.dumps(snippet, indent=2, ensure_ascii=False))
        return 0

    sources = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    previous = load_previous_by_id(args.output_dir / "catalog.json" if args.output_dir != ROOT_DIR else None)

    entries_by_id: dict[str, dict[str, Any]] = {}
    seen_ids_lower: dict[str, str] = {}
    errors: list[str] = []
    tampered_errors: list[str] = []

    for mod_src in sources.get("modRepositories") or []:
        repo = str(mod_src.get("repo") or "<unknown>")
        if mod_src.get("disabled") is True:
            print(f"[skip] official mod {repo} (disabled)")
            continue
        print(f"[mod] {repo} ({mod_src.get('branch', 'main')})")
        try:
            entry = resolve_mod_entry(
                mod_src,
                token=token,
                strict=args.strict,
                local_repos_dir=args.local_repos_dir,
                offline=args.offline,
                previous_by_id=previous,
            )
            _register_entry(entries_by_id, seen_ids_lower, entry, repo)
        except Exception as exc:
            errors.append(f"{repo}: {exc}")
            print(f"  [error] {exc}", file=sys.stderr)
            fallback_id = _source_cache_id(mod_src)
            prev_entry = _find_previous_case_insensitive(previous, fallback_id)
            if not args.strict and prev_entry is not None:
                prev_id = str(prev_entry["id"])
                if prev_id.lower() not in seen_ids_lower:
                    print(f"  [fallback] keeping previous entry for '{prev_id}'", file=sys.stderr)
                    _register_entry(entries_by_id, seen_ids_lower, prev_entry, repo)

    for comm_src in sources.get("communityRepositories") or []:
        repo = str(comm_src.get("repo") or "<unknown>")
        if comm_src.get("disabled") is True:
            print(f"[skip] community mod {repo} (disabled)")
            continue
        print(f"[community] {repo} ({comm_src.get('tag', '<missing-tag>')})")
        try:
            entry = resolve_community_entry(
                comm_src,
                token=token,
                strict=args.strict,
                offline=args.offline,
                previous_by_id=previous,
            )
            _register_entry(entries_by_id, seen_ids_lower, entry, repo)
        except TamperingError as exc:
            tampered_errors.append(str(exc))
            errors.append(str(exc))
            print(f"::error::TAMPERING DETECTED: {exc}", file=sys.stderr)
            if not args.strict:
                fallback_id = _source_cache_id(comm_src)
                prev_entry = _find_previous_by_source_repo(previous, repo) or _find_previous_case_insensitive(
                    previous, fallback_id
                )
                if prev_entry is not None:
                    prev_id = str(prev_entry["id"])
                    if prev_id.lower() not in seen_ids_lower:
                        print(
                            f"  [fallback] preserving previous verified entry for '{prev_id}'",
                            file=sys.stderr,
                        )
                        _register_entry(entries_by_id, seen_ids_lower, prev_entry, repo)
        except Exception as exc:
            errors.append(f"{repo}: {exc}")
            print(f"  [error] {exc}", file=sys.stderr)
            if not args.strict:
                fallback_id = _source_cache_id(comm_src)
                prev_entry = _find_previous_by_source_repo(previous, repo) or _find_previous_case_insensitive(
                    previous, fallback_id
                )
                if prev_entry is not None:
                    prev_id = str(prev_entry["id"])
                    if prev_id.lower() not in seen_ids_lower:
                        print(
                            f"  [fallback] keeping previous verified entry for '{prev_id}'",
                            file=sys.stderr,
                        )
                        _register_entry(entries_by_id, seen_ids_lower, prev_entry, repo)

    for pack_src in sources.get("packRepositories") or []:
        repo = str(pack_src.get("repo") or "<unknown>")
        if pack_src.get("disabled") is True:
            print(f"[skip] pack repo {repo} (disabled)")
            continue
        print(f"[packs] {repo} ({pack_src.get('branch', 'main')})")
        if args.offline:
            print(f"  [offline] skipping remote pack repository '{repo}'")
            continue
        try:
            for entry in resolve_pack_repo(pack_src, token=token, strict=args.strict):
                _register_entry(entries_by_id, seen_ids_lower, entry, repo)
        except Exception as exc:
            errors.append(f"{repo}: {exc}")
            print(f"  [error] {exc}", file=sys.stderr)

    federated = sources.get("federatedManifests") or []
    if federated:
        if args.strict:
            errors.append("federatedManifests is disabled in strict catalog validation")
        else:
            for fed in federated:
                if isinstance(fed, dict) and fed.get("id") and fed.get("manifestUrl"):
                    fed_id = str(fed["id"]).strip()
                    try:
                        _register_entry(entries_by_id, seen_ids_lower, fed, "federatedManifests")
                    except Exception as exc:
                        errors.append(f"federatedManifests ({fed_id}): {exc}")
                        print(f"  [error] {exc}", file=sys.stderr)

    if args.strict and errors:
        print(f"\nStrict validation failed with {len(errors)} error(s).", file=sys.stderr)
        return 1

    all_games = list(entries_by_id.values())
    standalone_games = [g for g in all_games if is_standalone(g)]
    pcvr_games = [g for g in all_games if is_pcvr(g)]
    pc_games = [g for g in all_games if is_pc_any(g)]
    community_count = sum(1 for g in all_games if str(g.get("trustTier") or "").lower() == "community")

    print(
        f"\nResolved: total={len(all_games)}, official={len(all_games) - community_count}, "
        f"community={community_count}, standalone={len(standalone_games)}, "
        f"pcvr={len(pcvr_games)}, pc={len(pc_games)}"
    )

    if args.dry_run:
        print("Dry-run complete - no files modified.")
        return TAMPERING_EXIT_CODE if tampered_errors else 0

    out_dir: Path = args.output_dir
    write_catalog_file(out_dir / "catalog.json", all_games)
    write_catalog_file(out_dir / "standalone-games.json", standalone_games)
    write_catalog_file(out_dir / "pcvr-games.json", pcvr_games)
    write_catalog_file(out_dir / "pc-games.json", pc_games)
    print(f"Catalog files updated in {out_dir}.")

    if tampered_errors:
        print(
            f"::error::{len(tampered_errors)} community tampering error(s) detected; "
            "previous verified entries were preserved.",
            file=sys.stderr,
        )
        return TAMPERING_EXIT_CODE

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
