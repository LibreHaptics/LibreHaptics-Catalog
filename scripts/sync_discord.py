#!/usr/bin/env python3
"""
Synchronizes the LibreHaptics supported games list to a single
self-updating Discord Webhook message (no bot / no VPS required).

Behavior:
  - Reads catalog.json (Schema v3) and separates official vs community entries.
  - Official entries render in three sections:
      1) Standalone (Meta Quest only)
      2) PC (Desktop / PCVR only)
      3) PC / Standalone (cross-platform)
  - Verified community entries (including (BETA) entries) render in a dedicated
    compact "Community Mods" embed, which is trimmed first if Discord's 6000-char
    total limit is approached so official games are never truncated.
  - Sets allowed_mentions={"parse": []} and escapes Markdown characters in
    manifest-derived text fields.
  - Computes a deterministic hash of the rendered embeds and skips Discord API
    calls when nothing changed (unless --force is passed, e.g. workflow_dispatch).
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
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG = ROOT_DIR / "catalog.json"
STATE_FILE = ROOT_DIR / ".discord_sync_state.json"
USER_AGENT = "LibreHaptics-Catalog-Sync/2.1 (+https://github.com/LibreHaptics)"
CATALOG_URL = "https://github.com/LibreHaptics/LibreHaptics-Catalog"

COLOR_HEADER = 0x38BDF8      # LibreHaptics cyan/blue
COLOR_STANDALONE = 0x38BDF8  # Cyan/blue
COLOR_PC = 0x22C55E          # Emerald green
COLOR_BOTH = 0xF97316        # LibreHaptics orange
COLOR_COMMUNITY = 0xA855F7   # Purple

DISCORD_MAX_EMBEDS_CHARS = 6000
DISCORD_MAX_DESC_CHARS = 4096
DISCORD_MAX_FIELDS = 25
DISCORD_MAX_FIELD_NAME = 256
DISCORD_MAX_FIELD_VALUE = 1024

GITHUB_RELEASE_URL_RE = re.compile(r"^(https://github\.com/[^/]+/[^/]+)/releases/download/([^/]+)/")
GITHUB_RELEASES_PAGE_RE = re.compile(r"^(https://github\.com/[^/]+/[^/]+)/releases(?:/.*)?$")
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
MARKDOWN_SPECIAL_RE = re.compile(r"([\\\[\]()*_~|`>])")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def escape_discord_markdown(text: str) -> str:
    """Strip control chars, escape Discord Markdown syntax, and neutralize @ mentions."""
    cleaned = CONTROL_CHARS_RE.sub(" ", str(text or ""))
    cleaned = " ".join(cleaned.split())
    cleaned = MARKDOWN_SPECIAL_RE.sub(r"\\\1", cleaned)
    cleaned = cleaned.replace("@", "@\u200b")
    return cleaned


def sanitize_github_url(url: str) -> str:
    """Allow only safe https://github.com/... URLs without Markdown link breakers."""
    raw = str(url or "").strip()
    if not raw or not raw.startswith("https://github.com/"):
        return ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() or ch in ("(", ")", "<", ">") for ch in raw):
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        return ""
    return raw


def is_community_game(game: dict[str, Any]) -> bool:
    tier = str(game.get("trustTier") or "").strip().lower()
    if tier == "community":
        return True
    if tier == "official":
        return False
    source_repo = str(game.get("sourceRepo") or "").strip()
    if source_repo and not source_repo.lower().startswith("librehaptics/"):
        return True
    return False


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
    """Derives validated (repo_url, release_url) strictly restricted to https://github.com/."""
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
        safe = sanitize_github_url(url)
        m = GITHUB_RELEASE_URL_RE.match(safe)
        if m:
            repo_url = sanitize_github_url(m.group(1))
            tag = m.group(2)
            rel_url = sanitize_github_url(f"{repo_url}/releases/tag/{tag}")
            if repo_url:
                return repo_url, rel_url

    for url in release_page_candidates:
        safe = sanitize_github_url(url)
        m = GITHUB_RELEASES_PAGE_RE.match(safe)
        if m:
            repo_url = sanitize_github_url(m.group(1))
            if repo_url:
                return repo_url, safe

    source_repo = str(game.get("sourceRepo") or "").strip()
    if REPO_SLUG_RE.fullmatch(source_repo):
        repo_url = sanitize_github_url(f"https://github.com/{source_repo}")
        source_tag = str(game.get("sourceTag") or "").strip()
        if source_tag:
            quoted = urllib.parse.quote(source_tag, safe="")
            rel_url = sanitize_github_url(f"{repo_url}/releases/tag/{quoted}")
        else:
            rel_url = sanitize_github_url(f"{repo_url}/releases/latest")
        if repo_url:
            return repo_url, rel_url

    game_id = str(game.get("id") or "").strip()
    if game_id and not is_community_game(game):
        repo_url = sanitize_github_url(f"https://github.com/LibreHaptics/{urllib.parse.quote(game_id, safe='')}")
        if repo_url:
            return repo_url, sanitize_github_url(f"{repo_url}/releases/latest")

    return CATALOG_URL, ""


def clip_text(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "..."
    return text[: limit - 3].rstrip() + "..."


def clip_lines_to_limit(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 4:
        return clip_text(text, limit)
    kept: list[str] = []
    used = 0
    for line in text.splitlines():
        extra = len(line) + (1 if kept else 0)
        if used + extra > limit - 4:
            break
        kept.append(line)
        used += extra
    if not kept:
        return clip_text(text, limit)
    return "\n".join(kept) + "\n..."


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


def _format_version_safe(game: dict[str, Any]) -> str:
    raw = str(game.get("version") or "1.0.0").strip().lstrip("vV")
    return escape_discord_markdown(raw) or "1.0.0"


def _format_name_safe(game: dict[str, Any]) -> str:
    raw = str(game.get("name") or game.get("id") or "Unknown")
    return escape_discord_markdown(raw) or "Unknown"


def _format_protocols_safe(game: dict[str, Any]) -> str:
    raw_list = game.get("protocols") or ["LH Native"]
    if not isinstance(raw_list, list):
        raw_list = ["LH Native"]
    cleaned = [escape_discord_markdown(str(p)) for p in raw_list if str(p).strip()]
    return ", ".join(cleaned) if cleaned else "LH Native"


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
            name = _format_name_safe(g)
            version = _format_version_safe(g)
            protocols = _format_protocols_safe(g)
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
        name = _format_name_safe(g)
        version = _format_version_safe(g)
        repo_url, release_url = extract_repo_links(g)
        link = release_url or repo_url
        badge_suffix = f" (`{format_platform_badge(g)}`)" if include_badge else ""
        lines.append(f"• **[{name}]({link})** - `v{version}`{badge_suffix}")

    embed["description"] = clip_lines_to_limit("\n".join(lines), DISCORD_MAX_DESC_CHARS)
    return embed


def _build_community_lines(games: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for g in games:
        name = _format_name_safe(g)
        version = _format_version_safe(g)
        repo_url, release_url = extract_repo_links(g)
        link = release_url or repo_url
        badge = format_platform_badge(g)
        lines.append(f"• **[{name}]({link})** - `v{version}` (`{badge}`)")
    return lines


def build_community_embed(games: list[dict[str, Any]], max_desc_chars: int = DISCORD_MAX_DESC_CHARS) -> dict[str, Any]:
    subtitle = "Verified community mods (pinned tag & SHA-256)."
    all_lines = _build_community_lines(games)

    kept: list[str] = [subtitle, ""]
    used = sum(len(x) + 1 for x in kept)
    shown = 0

    for idx, line in enumerate(all_lines):
        remaining_after = len(all_lines) - (idx + 1)
        overflow_reserve = len(f"\n... and {remaining_after} more in the [full catalog]({CATALOG_URL})") if remaining_after > 0 else 0
        extra = len(line) + 1
        if used + extra + overflow_reserve > max_desc_chars:
            break
        kept.append(line)
        used += extra
        shown += 1

    overflow = len(all_lines) - shown
    if overflow > 0:
        kept.append(f"... and {overflow} more in the [full catalog]({CATALOG_URL})")

    desc = "\n".join(kept)
    if len(desc) > max_desc_chars:
        desc = clip_text(f"{subtitle}\n\n[Browse {len(games)} community mods]({CATALOG_URL})", max_desc_chars)

    return {
        "title": clip_text(f"Community Mods ({len(games)})", 256),
        "color": COLOR_COMMUNITY,
        "description": desc,
    }


def partition_games(
    games: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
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


def _enforce_total_char_limit(embeds: list[dict[str, Any]], community_games: list[dict[str, Any]]) -> None:
    over = count_embeds_chars(embeds) - DISCORD_MAX_EMBEDS_CHARS
    if over <= 0:
        return

    # 1. Trim Community Mods embed FIRST so official games are preserved intact
    if community_games and len(embeds) >= 5:
        comm_embed = embeds[-1]
        cur_desc_len = len(str(comm_embed.get("description") or ""))
        target_desc_len = max(48, cur_desc_len - over)
        footer = comm_embed.get("footer")
        new_comm = build_community_embed(community_games, max_desc_chars=target_desc_len)
        if footer is not None:
            new_comm["footer"] = footer
        embeds[-1] = new_comm
        over = count_embeds_chars(embeds) - DISCORD_MAX_EMBEDS_CHARS

    # 2. If still over limit, trim remaining category descriptions
    while over > 0:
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
            embeds[target_idx]["description"] = clip_text(
                str(embeds[target_idx]["description"]), max(1, new_limit - 1)
            )
            new_over = count_embeds_chars(embeds) - DISCORD_MAX_EMBEDS_CHARS
        over = new_over


def build_embeds_body(games: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Builds the deterministic list of Discord embeds (without timestamp)."""
    official_games = [g for g in games if not is_community_game(g)]
    community_games = [g for g in games if is_community_game(g)]

    st_games, pc_games, both_games = partition_games(official_games)
    total = len(games)

    summary_line = f"**Total:** `{total}`  •  **Official:** `{len(official_games)}`"
    if community_games:
        summary_line += f"  •  **Community:** `{len(community_games)}`"

    platform_line = (
        f"**Standalone:** `{len(st_games)}`  •  "
        f"**PC:** `{len(pc_games)}`  •  "
        f"**PC / Standalone:** `{len(both_games)}`"
    )

    header_embed: dict[str, Any] = {
        "title": "LibreHaptics - Supported Games",
        "color": COLOR_HEADER,
        "description": (
            "All mods below can be browsed, verified (`SHA-256`), and managed in "
            "**LibreHaptics Player** (Meta Quest, Linux & Windows).\n\n"
            f"{summary_line}\n"
            f"{platform_line}\n"
            f"[Catalog]({CATALOG_URL})  •  "
            "[All Repositories](https://github.com/orgs/LibreHaptics/repositories)"
        ),
    }

    def assemble(official_compact: bool) -> list[dict[str, Any]]:
        embeds = [
            copy.deepcopy(header_embed),
            build_section_embed(
                f"Standalone ({len(st_games)})",
                "Official Meta Quest standalone VR mods.",
                COLOR_STANDALONE,
                st_games,
                compact=official_compact,
                include_badge=False,
            ),
            build_section_embed(
                f"PC ({len(pc_games)})",
                "Official desktop & PCVR mods for Linux and Windows.",
                COLOR_PC,
                pc_games,
                compact=official_compact,
                include_badge=True,
            ),
            build_section_embed(
                f"PC / Standalone ({len(both_games)})",
                "Official cross-platform mods supporting both Meta Quest and PC.",
                COLOR_BOTH,
                both_games,
                compact=official_compact,
                include_badge=True,
            ),
        ]
        if community_games:
            embeds.append(build_community_embed(community_games))
        embeds[-1]["footer"] = {"text": "Auto-synced from LibreHaptics-Catalog"}
        return embeds

    embeds = assemble(official_compact=False)
    if count_embeds_chars(embeds) > DISCORD_MAX_EMBEDS_CHARS:
        if community_games:
            # First try keeping Official embeds detailed and shrinking Community embed
            _enforce_total_char_limit(embeds, community_games)
        if count_embeds_chars(embeds) > DISCORD_MAX_EMBEDS_CHARS:
            embeds = assemble(official_compact=True)
            _enforce_total_char_limit(embeds, community_games)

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


def build_webhook_payload(games: list[dict[str, Any]], now: datetime | None = None) -> tuple[dict[str, Any], str]:
    embeds_body = build_embeds_body(games)
    content_hash = compute_content_hash(embeds_body)

    ts = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload_embeds = copy.deepcopy(embeds_body)
    payload_embeds[-1]["timestamp"] = ts
    payload = {
        "username": "LibreHaptics Catalog",
        "allowed_mentions": {"parse": []},
        "embeds": payload_embeds,
    }
    return payload, content_hash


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

    official_count = sum(1 for g in games if not is_community_game(g))
    community_count = len(games) - official_count
    summary = f"{len(games)} games: {official_count} official, {community_count} community"

    payload, content_hash = build_webhook_payload(games)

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
