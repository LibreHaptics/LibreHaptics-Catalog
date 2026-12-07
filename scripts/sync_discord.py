#!/usr/bin/env python3
"""
Synchronizes the LibreHaptics supported games list to a single
self-updating Discord Webhook message (no bot / no VPS required).

Behavior:
  - Reads catalog.json (Schema v3) and splits entries into three sections:
      1) Standalone (Meta Quest only)
      2) PC (Desktop / PCVR only)
      3) PC / Standalone (cross-platform)
  - Computes a deterministic hash of the rendered embeds and skips Discord API
    calls when nothing changed (unless --force is passed, e.g. workflow_dispatch).
  - First run (or if the Discord message was deleted -> HTTP 404):
      POSTs a new message with ?wait=true and saves its ID in .discord_sync_state.json.
  - Subsequent runs:
      PATCHes the existing message in place (zero channel spam).
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG = ROOT_DIR / "catalog.json"
STATE_FILE = ROOT_DIR / ".discord_sync_state.json"
USER_AGENT = "LibreHaptics-Catalog-Sync/2.0 (+https://github.com/LibreHaptics)"

COLOR_HEADER = 0x38BDF8      # LibreHaptics cyan/blue
COLOR_STANDALONE = 0x38BDF8  # Cyan/blue
COLOR_PC = 0x22C55E          # Emerald green
COLOR_BOTH = 0xF97316        # LibreHaptics orange

DISCORD_MAX_EMBEDS_CHARS = 6000
DISCORD_MAX_DESC_CHARS = 4096
DISCORD_MAX_FIELDS = 25
DISCORD_MAX_FIELD_NAME = 256
DISCORD_MAX_FIELD_VALUE = 1024

GITHUB_RELEASE_URL_RE = re.compile(r"^(https://github\.com/[^/]+/[^/]+)/releases/download/([^/]+)/")
GITHUB_RELEASES_PAGE_RE = re.compile(r"^(https://github\.com/[^/]+/[^/]+)/releases(?:/.*)?$")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def has_category(game: dict[str, Any], *wanted: str) -> bool:
    cats = game.get("categories")
    if not isinstance(cats, list):
        return False
    lowered = {str(c).strip().lower() for c in cats if c is not None}
    return any(w.lower() in lowered for w in wanted)


def has_target_scope(game: dict[str, Any], *wanted: str) -> bool:
    targets = game.get("targets")
    if not isinstance(targets, dict):
        return False
    wanted_set = {w.lower() for w in wanted}
    for spec in targets.values():
        if isinstance(spec, dict):
            scope = str(spec.get("targetScope") or "").strip().lower()
            if scope in wanted_set:
                return True
    return False


def has_standalone_target(game: dict[str, Any]) -> bool:
    targets = game.get("targets")
    if isinstance(targets, dict) and targets.get("standalone") is not None:
        return True
    if has_target_scope(game, "standalone"):
        return True
    if has_category(game, "standalone", "quest"):
        return True
    if not isinstance(targets, dict) and not has_category(game, "pcvr", "pc", "pc-flat"):
        return True
    return False


def has_pcvr_target(game: dict[str, Any]) -> bool:
    targets = game.get("targets")
    if isinstance(targets, dict) and targets.get("pcvr") is not None:
        return True
    if has_target_scope(game, "pcvr"):
        return True
    return has_category(game, "pcvr")


def has_pc_flat_target(game: dict[str, Any]) -> bool:
    targets = game.get("targets")
    if isinstance(targets, dict) and targets.get("pc") is not None:
        return True
    if has_target_scope(game, "pc", "pc-flat"):
        return True
    return has_category(game, "pc", "pc-flat")


def classify_game(game: dict[str, Any]) -> str:
    st = has_standalone_target(game)
    pc = has_pcvr_target(game) or has_pc_flat_target(game)
    if st and pc:
        return "both"
    if pc:
        return "pc"
    return "standalone"


def format_platform_badge(game: dict[str, Any]) -> str:
    tags: list[str] = []
    if has_standalone_target(game):
        tags.append("Quest")
    if has_pcvr_target(game):
        tags.append("PCVR")
    if has_pc_flat_target(game):
        tags.append("PC")
    return " + ".join(tags) if tags else "Quest"


def _iter_ordered_targets(game: dict[str, Any]) -> list[dict[str, Any]]:
    targets = game.get("targets")
    if not isinstance(targets, dict):
        return []
    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key in ("standalone", "pcvr", "pc", *targets.keys()):
        if key in seen:
            continue
        seen.add(key)
        spec = targets.get(key)
        if isinstance(spec, dict):
            ordered.append(spec)
    return ordered


def extract_repo_links(game: dict[str, Any]) -> tuple[str, str]:
    """Derives (repo_url, release_url) from downloadUrl, releaseUrl, or manifest id."""
    download_candidates: list[str] = []
    release_page_candidates: list[str] = []

    for spec in _iter_ordered_targets(game):
        install = spec.get("install")
        if isinstance(install, dict):
            for step in install.get("steps") or []:
                if isinstance(step, dict) and step.get("downloadUrl"):
                    download_candidates.append(str(step["downloadUrl"]))
        for art in spec.get("artifacts") or []:
            if isinstance(art, dict) and art.get("downloadUrl"):
                download_candidates.append(str(art["downloadUrl"]))
        if spec.get("releaseUrl"):
            release_page_candidates.append(str(spec["releaseUrl"]))

    root_install = game.get("install")
    if isinstance(root_install, dict):
        for step in root_install.get("steps") or []:
            if isinstance(step, dict) and step.get("downloadUrl"):
                download_candidates.append(str(step["downloadUrl"]))

    if game.get("downloadUrl"):
        download_candidates.append(str(game["downloadUrl"]))
    if game.get("releaseUrl"):
        release_page_candidates.append(str(game["releaseUrl"]))

    for url in download_candidates:
        m = GITHUB_RELEASE_URL_RE.match(url.strip())
        if m:
            repo_url = m.group(1)
            tag = m.group(2)
            return repo_url, f"{repo_url}/releases/tag/{tag}"

    for url in release_page_candidates:
        cleaned = url.strip()
        m = GITHUB_RELEASES_PAGE_RE.match(cleaned)
        if m:
            return m.group(1), cleaned

    game_id = str(game.get("id") or "").strip()
    if game_id:
        repo_url = f"https://github.com/LibreHaptics/{game_id}"
        return repo_url, f"{repo_url}/releases/latest"

    return "https://github.com/orgs/LibreHaptics/repositories", ""


def clip_text(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def clip_lines_to_limit(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 2:
        return clip_text(text, limit)
    kept: list[str] = []
    used = 0
    for line in text.splitlines():
        extra = len(line) + (1 if kept else 0)
        if used + extra > limit - 2:
            break
        kept.append(line)
        used += extra
    if not kept:
        return clip_text(text, limit)
    return "\n".join(kept) + "\n…"


def count_embed_chars(embed: dict[str, Any]) -> int:
    total = len(str(embed.get("title") or ""))
    total += len(str(embed.get("description") or ""))
    footer = embed.get("footer")
    if isinstance(footer, dict):
        total += len(str(footer.get("text") or ""))
    author = embed.get("author")
    if isinstance(author, dict):
        total += len(str(author.get("name") or ""))
    for field in embed.get("fields") or []:
        if isinstance(field, dict):
            total += len(str(field.get("name") or ""))
            total += len(str(field.get("value") or ""))
    return total


def count_embeds_chars(embeds: list[dict[str, Any]]) -> int:
    return sum(count_embed_chars(e) for e in embeds)


def build_section_embed(
    title: str,
    subtitle: str,
    color: int,
    games: list[dict[str, Any]],
    *,
    compact: bool,
    include_badge: bool,
) -> dict[str, Any]:
    embed: dict[str, Any] = {
        "title": clip_text(title, 256),
        "color": color,
    }

    if not games:
        embed["description"] = f"{subtitle}\n\n*No published releases indexed yet.*"
        return embed

    if not compact and len(games) <= DISCORD_MAX_FIELDS:
        embed["description"] = subtitle
        fields: list[dict[str, Any]] = []
        for g in games:
            name = " ".join(str(g.get("name") or g.get("id") or "Unknown").split())
            version = str(g.get("version") or "1.0.0").strip().lstrip("vV")
            protocols = ", ".join(g.get("protocols") or ["LH Native"])
            repo_url, release_url = extract_repo_links(g)

            links = [f"[GitHub]({repo_url})"]
            if release_url:
                links.append(f"[Release v{version}]({release_url})")

            parts: list[str] = []
            if include_badge:
                parts.append(f"`{format_platform_badge(g)}`")
            parts.append(f"`{protocols}`")
            parts.extend(links)

            fields.append(
                {
                    "name": clip_text(f"▸ {name}  -  v{version}", DISCORD_MAX_FIELD_NAME),
                    "value": clip_text("  •  ".join(parts), DISCORD_MAX_FIELD_VALUE),
                    "inline": False,
                }
            )
        embed["fields"] = fields
        return embed

    lines = [subtitle, ""]
    for g in games:
        name = " ".join(str(g.get("name") or g.get("id") or "Unknown").split())
        version = str(g.get("version") or "1.0.0").strip().lstrip("vV")
        repo_url, release_url = extract_repo_links(g)
        link = release_url or repo_url
        badge_suffix = f" (`{format_platform_badge(g)}`)" if include_badge else ""
        lines.append(f"• **[{name}]({link})** - `v{version}`{badge_suffix}")

    embed["description"] = clip_lines_to_limit("\n".join(lines), DISCORD_MAX_DESC_CHARS)
    return embed


def partition_games(games: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    standalone_games: list[dict[str, Any]] = []
    pc_games: list[dict[str, Any]] = []
    both_games: list[dict[str, Any]] = []

    for g in games:
        bucket = classify_game(g)
        if bucket == "both":
            both_games.append(g)
        elif bucket == "pc":
            pc_games.append(g)
        else:
            standalone_games.append(g)

    return standalone_games, pc_games, both_games


def _enforce_total_char_limit(embeds: list[dict[str, Any]]) -> None:
    over = count_embeds_chars(embeds) - DISCORD_MAX_EMBEDS_CHARS
    while over > 0:
        # Trim the longest category description (embeds[1:])
        candidates = [
            (len(str(e.get("description") or "")), idx)
            for idx, e in enumerate(embeds)
            if idx > 0 and e.get("description")
        ]
        if not candidates:
            break
        desc_len, target_idx = max(candidates)
        if desc_len <= 1:
            break
        reduction = min(over, max(1, desc_len // 2))
        new_limit = max(1, desc_len - reduction)
        embeds[target_idx]["description"] = clip_lines_to_limit(
            str(embeds[target_idx]["description"]), new_limit
        )
        new_over = count_embeds_chars(embeds) - DISCORD_MAX_EMBEDS_CHARS
        if new_over >= over:
            # Force exact slice shrink if line clipping couldn't reduce further
            embeds[target_idx]["description"] = clip_text(
                str(embeds[target_idx]["description"]), max(1, new_limit - 1)
            )
            new_over = count_embeds_chars(embeds) - DISCORD_MAX_EMBEDS_CHARS
        over = new_over


def build_embeds_body(games: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Builds the deterministic list of Discord embeds (without timestamp)."""
    standalone_games, pc_games, both_games = partition_games(games)
    total = len(games)

    header_embed: dict[str, Any] = {
        "title": "LibreHaptics - Supported Games",
        "color": COLOR_HEADER,
        "description": (
            "All mods below can be browsed, verified (`SHA-256`), and managed in "
            "**LibreHaptics Player** (Meta Quest, Linux & Windows).\n\n"
            f"**Total:** `{total}`  •  "
            f"**Standalone:** `{len(standalone_games)}`  •  "
            f"**PC:** `{len(pc_games)}`  •  "
            f"**PC / Standalone:** `{len(both_games)}`\n"
            "[Catalog](https://github.com/LibreHaptics/LibreHaptics-Catalog)  •  "
            "[All Repositories](https://github.com/orgs/LibreHaptics/repositories)"
        ),
    }

    def assemble(compact: bool) -> list[dict[str, Any]]:
        embeds = [
            copy.deepcopy(header_embed),
            build_section_embed(
                f"Standalone ({len(standalone_games)})",
                "Meta Quest standalone VR mods.",
                COLOR_STANDALONE,
                standalone_games,
                compact=compact,
                include_badge=False,
            ),
            build_section_embed(
                f"PC ({len(pc_games)})",
                "Desktop & PCVR mods for Linux and Windows.",
                COLOR_PC,
                pc_games,
                compact=compact,
                include_badge=True,
            ),
            build_section_embed(
                f"PC / Standalone ({len(both_games)})",
                "Cross-platform mods supporting both Meta Quest and PC.",
                COLOR_BOTH,
                both_games,
                compact=compact,
                include_badge=True,
            ),
        ]
        embeds[-1]["footer"] = {"text": "Auto-synced from LibreHaptics-Catalog"}
        return embeds

    embeds = assemble(compact=False)
    if count_embeds_chars(embeds) > DISCORD_MAX_EMBEDS_CHARS:
        embeds = assemble(compact=True)
    if count_embeds_chars(embeds) > DISCORD_MAX_EMBEDS_CHARS:
        _enforce_total_char_limit(embeds)

    return embeds


def compute_content_hash(embeds_body: list[dict[str, Any]]) -> str:
    canonical = json.dumps(embeds_body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def discord_request(method: str, url: str, payload: dict[str, Any]) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = resp.read().decode("utf-8")
        return json.loads(body) if body.strip() else {}


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync LibreHaptics catalog to a Discord Webhook message.")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG, help="Path to catalog JSON file.")
    parser.add_argument("--force", action="store_true", help="Force update even if catalog content hash is unchanged.")
    parser.add_argument("--dry-run", action="store_true", help="Print Discord payload without sending HTTP requests.")
    args = parser.parse_args()

    catalog_data = load_json(args.catalog, {"games": []})
    games = sorted(
        [g for g in (catalog_data.get("games") or []) if isinstance(g, dict)],
        key=lambda g: str(g.get("name") or g.get("id") or "").lower(),
    )

    st_games, pc_games, both_games = partition_games(games)
    summary = f"{len(games)} games: {len(st_games)} standalone, {len(pc_games)} pc, {len(both_games)} pc/standalone"

    embeds_body = build_embeds_body(games)
    content_hash = compute_content_hash(embeds_body)

    payload_embeds = copy.deepcopy(embeds_body)
    payload_embeds[-1]["timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "username": "LibreHaptics Catalog",
        "embeds": payload_embeds,
    }

    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    webhook_url = (os.environ.get("DISCORD_GAMES_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        print("DISCORD_GAMES_WEBHOOK_URL is not set - skipping Discord sync.")
        return 0

    # Strip any trailing query string so we can cleanly append /messages/{id} or ?wait=true
    base_webhook = webhook_url.split("?", 1)[0].rstrip("/")

    state = load_json(STATE_FILE, {})
    message_id = (os.environ.get("DISCORD_GAMES_MESSAGE_ID") or state.get("message_id") or "").strip()
    prev_hash = str(state.get("content_hash") or "").strip()

    if message_id and prev_hash == content_hash and not args.force:
        print(f"Discord message ({message_id}) is already up to date ({summary}). Skipping.")
        return 0

    if message_id:
        patch_url = f"{base_webhook}/messages/{message_id}"
        try:
            discord_request("PATCH", patch_url, payload)
            print(f"Updated existing Discord message {message_id} ({summary}).")
            STATE_FILE.write_text(
                json.dumps({"message_id": message_id, "content_hash": content_hash}, indent=2) + "\n",
                encoding="utf-8",
            )
            return 0
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                err_body = exc.read().decode("utf-8", errors="replace")
                print(f"Discord PATCH failed ({exc.code}): {err_body}", file=sys.stderr)
                return 1
            print(f"Discord message {message_id} was deleted (404) - creating a new one.")

    post_url = f"{base_webhook}?wait=true"
    try:
        resp = discord_request("POST", post_url, payload)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        print(f"Discord POST failed ({exc.code}): {err_body}", file=sys.stderr)
        return 1

    new_id = str(resp.get("id") or "").strip()
    if not new_id:
        print("Discord POST succeeded but did not return message id.", file=sys.stderr)
        return 1

    STATE_FILE.write_text(
        json.dumps({"message_id": new_id, "content_hash": content_hash}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Created new Discord message {new_id} ({summary}) and saved to {STATE_FILE.name}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
