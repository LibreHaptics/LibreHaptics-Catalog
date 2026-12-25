#!/usr/bin/env python3
"""
LibreHaptics-Catalog generator (Schema v3, Option A - Zero-Token).

Reads sources.json, fetches each repository's librehaptics-mod.json template
and latest GitHub Release assets, resolves assetPattern -> downloadUrl + sha256
while preserving all Schema v3 desktop/PCVR/standalone fields verbatim, and generates:
  - standalone-games.json
  - pcvr-games.json
  - pc-games.json
  - catalog.json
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
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT_DIR / "sources.json"
USER_AGENT = "LibreHaptics-Catalog-Builder/3.1"
SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
SHA256_FULL_RE = re.compile(r"^[0-9a-fA-F]{64}$")
DLL_OVERRIDE_RE = re.compile(r"^[a-z0-9._-]+$")
GENERIC_RUNTIME_EXECUTABLES = {
    "java", "java.exe", "javaw", "javaw.exe",
    "wine", "wine64", "wine-preloader", "wine64-preloader", "wineserver",
    "proton", "pressure-vessel", "reaper",
    "sh", "bash", "zsh", "dash", "cmd", "cmd.exe", "powershell", "powershell.exe",
    "python", "python.exe", "python3", "dotnet", "dotnet.exe",
}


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


def extract_sha256(asset: dict[str, Any], assets_by_name: dict[str, dict[str, Any]]) -> str:
    # 1. Native GitHub Releases API digest ("sha256:<64 hex>")
    digest = str(asset.get("digest") or "").strip()
    if digest.lower().startswith("sha256:"):
        cand = digest.split(":", 1)[1].strip().lower()
        if SHA256_RE.fullmatch(cand):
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


def resolve_steps(
    steps: list[dict[str, Any]],
    assets: list[dict[str, Any]],
    assets_by_name: dict[str, dict[str, Any]],
    release_version: str,
    repo: str,
    strict: bool,
) -> None:
    for step in steps:
        matched = match_release_asset(step, assets)
        if matched is None:
            if step.get("downloadUrl"):
                continue
            msg = f"{repo}: no release asset matched pattern='{step.get('assetPattern')}' fileName='{step.get('fileName')}'"
            if strict:
                raise RuntimeError(msg)
            print(f"  [warn] {msg}", file=sys.stderr)
            continue

        step["fileName"] = matched["name"]
        step["downloadUrl"] = matched["browser_download_url"]
        sha = extract_sha256(matched, assets_by_name)
        if sha:
            step["sha256"] = sha
        elif strict:
            raise RuntimeError(f"{repo}: missing SHA-256 for asset '{matched['name']}'")

        if release_version and not step.get("version"):
            step["version"] = release_version


def _emit_metadata_issue(msg: str, strict: bool) -> None:
    if strict:
        raise RuntimeError(msg)
    print(f"  [warn] {msg}", file=sys.stderr)


def _validate_relative_path(raw: Any, field: str, repo: str, strict: bool) -> None:
    if not isinstance(raw, str) or not raw.strip():
        _emit_metadata_issue(f"{repo}: {field} must be a non-empty relative path", strict)
        return
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        _emit_metadata_issue(f"{repo}: {field} contains control characters: {raw!r}", strict)
        return
    norm = raw.strip().replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        _emit_metadata_issue(f"{repo}: {field} must be relative, got {raw!r}", strict)
    if ".." in norm.split("/"):
        _emit_metadata_issue(f"{repo}: {field} must not contain '..': {raw!r}", strict)


def _validate_proton_spec(proton: Any, repo: str, tname: str, strict: bool) -> None:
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
                if not isinstance(raw, str) or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch in ('/', '\\', '"', "'") for ch in raw):
                    _emit_metadata_issue(f"{prefix}.dllOverrides[{i}] has invalid DLL name: {raw!r}", strict)
                    continue
                cleaned = raw.strip().lower()
                if ".." in cleaned:
                    _emit_metadata_issue(f"{prefix}.dllOverrides[{i}] must not contain '..': {raw!r}", strict)
                    continue
                if cleaned.endswith(".dll"):
                    cleaned = cleaned[:-4]
                if not cleaned or len(cleaned) > 64 or cleaned.startswith(".") or cleaned.endswith(".") or not DLL_OVERRIDE_RE.fullmatch(cleaned):
                    _emit_metadata_issue(f"{prefix}.dllOverrides[{i}] has invalid DLL name: {raw!r}", strict)

    loader = proton.get("requiredLoader")
    if loader is not None:
        if not isinstance(loader, dict):
            _emit_metadata_issue(f"{prefix}.requiredLoader must be an object", strict)
            return
        name = loader.get("name")
        if not isinstance(name, str) or not name.strip():
            _emit_metadata_issue(f"{prefix}.requiredLoader.name must be a non-empty string", strict)
        _validate_relative_path(loader.get("detectPath"), f"targets.{tname}.proton.requiredLoader.detectPath", repo, strict)
        for opt_rel in ("pluginsPath", "targetPath"):
            val = loader.get(opt_rel)
            if val is not None and (not isinstance(val, str) or val.strip()):
                _validate_relative_path(val, f"targets.{tname}.proton.requiredLoader.{opt_rel}", repo, strict)
        dl_url = loader.get("downloadUrl")
        if dl_url is not None:
            if not isinstance(dl_url, str):
                _emit_metadata_issue(f"{prefix}.requiredLoader.downloadUrl must be a string", strict)
            elif dl_url.strip() and not dl_url.strip().lower().startswith(("http://", "https://")):
                _emit_metadata_issue(f"{prefix}.requiredLoader.downloadUrl must use http:// or https://", strict)
        sha = loader.get("sha256")
        if sha is not None:
            if not isinstance(sha, str) or (sha.strip() and not SHA256_FULL_RE.fullmatch(sha.strip())):
                _emit_metadata_issue(f"{prefix}.requiredLoader.sha256 must be a 64-character hex digest", strict)
        if "stripTopDirectory" in loader and not isinstance(loader["stripTopDirectory"], bool):
            _emit_metadata_issue(f"{prefix}.requiredLoader.stripTopDirectory must be a boolean", strict)


def validate_desktop_metadata(entry: dict[str, Any], repo: str, strict: bool) -> None:
    targets = entry.get("targets")
    if not isinstance(targets, dict):
        return
    for tname, spec in targets.items():
        if not isinstance(spec, dict):
            continue
        for exe_field in ("executableNames", "executables"):
            exes = spec.get(exe_field)
            if not isinstance(exes, list):
                continue
            for raw_exe in exes:
                if not isinstance(raw_exe, str):
                    continue
                base = raw_exe.strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
                if base in GENERIC_RUNTIME_EXECUTABLES:
                    msg = (
                        f"{repo}: targets.{tname}.{exe_field} contains generic runtime process "
                        f"'{raw_exe}'"
                    )
                    _emit_metadata_issue(msg, strict)
        if "proton" in spec:
            _validate_proton_spec(spec.get("proton"), repo, tname, strict)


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


def hydrate_offline_entry(entry: dict[str, Any], prev_entry: dict[str, Any] | None) -> None:
    if not isinstance(prev_entry, dict):
        return

    prev_targets = prev_entry.get("targets") if isinstance(prev_entry.get("targets"), dict) else {}
    cur_targets = entry.get("targets") if isinstance(entry.get("targets"), dict) else {}

    all_prev_steps = _collect_steps(prev_entry)
    for t_spec in prev_targets.values():
        if isinstance(t_spec, dict):
            all_prev_steps.extend(_collect_steps(t_spec))

    def hydrate_list(steps: list[dict[str, Any]], preferred_prev: list[dict[str, Any]]) -> None:
        for step in steps:
            if not isinstance(step, dict) or step.get("downloadUrl"):
                continue
            matched = _find_previous_step(step, preferred_prev) or _find_previous_step(step, all_prev_steps)
            if not matched:
                continue
            step["fileName"] = matched.get("fileName", step.get("fileName", ""))
            step["downloadUrl"] = matched.get("downloadUrl", "")
            if matched.get("sha256"):
                step["sha256"] = matched["sha256"]
            if matched.get("version") and not step.get("version"):
                step["version"] = matched["version"]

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
    repo = source["repo"].strip()
    branch = (source.get("branch") or "main").strip()
    manifest_path = (source.get("manifestPath") or "librehaptics-mod.json").strip().lstrip("/")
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

    if not isinstance(entry, dict) or not entry.get("id") or not entry.get("name"):
        raise RuntimeError(f"{repo}: invalid manifest (missing 'id' or 'name')")

    validate_desktop_metadata(entry, repo, strict=strict)
    entry["schemaVersion"] = 3

    if offline:
        prev_entry = (previous_by_id or {}).get(entry["id"]) or (previous_by_id or {}).get(cache_id)
        hydrate_offline_entry(entry, prev_entry)
        return entry

    release = http_get_json(f"https://api.github.com/repos/{repo}/releases/latest", token=token)
    tag_name = str(release.get("tag_name") or "").strip()
    release_version = normalize_version(tag_name) if tag_name else str(entry.get("version") or "1.0.0")
    assets = release.get("assets") or []
    assets_by_name = {str(a.get("name")): a for a in assets if a.get("name")}

    if release_version:
        entry["version"] = release_version

    targets = entry.get("targets")
    if isinstance(targets, dict):
        for target_spec in targets.values():
            if not isinstance(target_spec, dict):
                continue
            install = target_spec.get("install")
            if isinstance(install, dict) and isinstance(install.get("steps"), list):
                resolve_steps(install["steps"], assets, assets_by_name, release_version, repo, strict)
            if isinstance(target_spec.get("artifacts"), list):
                resolve_steps(target_spec["artifacts"], assets, assets_by_name, release_version, repo, strict)

    root_install = entry.get("install")
    if isinstance(root_install, dict) and isinstance(root_install.get("steps"), list):
        resolve_steps(root_install["steps"], assets, assets_by_name, release_version, repo, strict)
    if isinstance(entry.get("artifacts"), list):
        resolve_steps(entry["artifacts"], assets, assets_by_name, release_version, repo, strict)

    return entry


def resolve_pack_repo(
    source: dict[str, Any], token: str | None, strict: bool
) -> list[dict[str, Any]]:
    repo = source["repo"].strip()
    branch = (source.get("branch") or "main").strip()
    index_path = (source.get("indexPath") or "librehaptics-packs.json").strip().lstrip("/")

    raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{index_path}"
    index_data = http_get_json(raw_url)
    pack_entries = index_data.get("games") or index_data.get("packs") or []
    if not isinstance(pack_entries, list):
        return []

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

        targets = entry.get("targets")
        if isinstance(targets, dict):
            for target_spec in targets.values():
                if isinstance(target_spec, dict):
                    install = target_spec.get("install")
                    if isinstance(install, dict) and isinstance(install.get("steps"), list):
                        resolve_steps(install["steps"], assets, assets_by_name, release_version, repo, strict)
                    if isinstance(target_spec.get("artifacts"), list):
                        resolve_steps(target_spec["artifacts"], assets, assets_by_name, release_version, repo, strict)
        root_install = entry.get("install")
        if isinstance(root_install, dict) and isinstance(root_install.get("steps"), list):
            resolve_steps(root_install["steps"], assets, assets_by_name, release_version, repo, strict)
        if isinstance(entry.get("artifacts"), list):
            resolve_steps(entry["artifacts"], assets, assets_by_name, release_version, repo, strict)

        validate_desktop_metadata(entry, repo, strict=strict)
        resolved.append(entry)

    return resolved


def load_previous_by_id() -> dict[str, dict[str, Any]]:
    catalog_path = ROOT_DIR / "catalog.json"
    if not catalog_path.exists():
        return {}
    try:
        data = json.loads(catalog_path.read_text(encoding="utf-8"))
        return {
            g["id"]: g
            for g in (data.get("games") or [])
            if isinstance(g, dict) and g.get("id")
        }
    except Exception:
        return {}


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
    parser.add_argument("--strict", action="store_true", help="Fail on any unreachable repo, missing release, or missing SHA-256.")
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
    args = parser.parse_args()

    sources = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    token = os.environ.get("GITHUB_TOKEN") or None
    previous = load_previous_by_id()

    entries_by_id: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    for mod_src in sources.get("modRepositories") or []:
        repo = mod_src.get("repo", "<unknown>")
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
            entries_by_id[entry["id"]] = entry
        except Exception as exc:
            errors.append(f"{repo}: {exc}")
            print(f"  [error] {exc}", file=sys.stderr)
            fallback_id = _source_cache_id(mod_src)
            if not args.strict and fallback_id in previous:
                print(f"  [fallback] keeping previous entry for '{fallback_id}'", file=sys.stderr)
                entries_by_id[fallback_id] = previous[fallback_id]

    for pack_src in sources.get("packRepositories") or []:
        repo = pack_src.get("repo", "<unknown>")
        print(f"[packs] {repo} ({pack_src.get('branch', 'main')})")
        if args.offline:
            print(f"  [offline] skipping remote pack repository '{repo}'")
            continue
        try:
            for entry in resolve_pack_repo(pack_src, token=token, strict=args.strict):
                entries_by_id[entry["id"]] = entry
        except Exception as exc:
            errors.append(f"{repo}: {exc}")
            print(f"  [error] {exc}", file=sys.stderr)

    for fed in sources.get("federatedManifests") or []:
        if isinstance(fed, dict) and fed.get("id") and fed.get("manifestUrl"):
            entries_by_id[fed["id"]] = fed

    if args.strict and errors:
        print(f"\nStrict validation failed with {len(errors)} error(s).", file=sys.stderr)
        return 1

    all_games = list(entries_by_id.values())
    standalone_games = [g for g in all_games if is_standalone(g)]
    pcvr_games = [g for g in all_games if is_pcvr(g)]
    pc_games = [g for g in all_games if is_pc_any(g)]

    print(
        f"\nResolved: total={len(all_games)}, standalone={len(standalone_games)}, "
        f"pcvr={len(pcvr_games)}, pc={len(pc_games)}"
    )

    if args.dry_run:
        print("Dry-run complete - no files modified.")
        return 0

    out_dir: Path = args.output_dir
    write_catalog_file(out_dir / "catalog.json", all_games)
    write_catalog_file(out_dir / "standalone-games.json", standalone_games)
    write_catalog_file(out_dir / "pcvr-games.json", pcvr_games)
    write_catalog_file(out_dir / "pc-games.json", pc_games)
    print(f"Catalog files updated in {out_dir}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
