#!/usr/bin/env python3
"""
Synchronizes the LibreHaptics Standalone VR supported games list to a single
self-updating Discord Webhook message (no bot / no VPS required).

Behavior:
  - Reads standalone-games.json (Schema v3).
  - Computes a deterministic hash of the rendered content and skips Discord API
    calls when nothing changed (unless --force is passed, e.g. workflow_dispatch).
  - First run (or if the Discord message was deleted -> HTTP 404):
      POSTs a new message with ?wait=true and saves its ID in .discord_sync_state.json.
  - Subsequent runs:
      PATCHes the existing message in place (zero channel spam).
"""

from __future__ import annotations

import argparse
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
DEFAULT_CATALOG = ROOT_DIR / "standalone-games.json"
STATE_FILE = ROOT_DIR / ".discord_sync_state.json"
USER_AGENT = "LibreHaptics-Catalog-Sync/1.0 (+https://github.com/LibreHaptics)"
EMBED_COLOR = 0x38BDF8  # LibreHaptics cyan/blue
GITHUB_RELEASE_URL_RE = re.compile(r"^(https://github\.com/[^/]+/[^/]+)/releases/download/([^/]+)/")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def extract_repo_links(game: dict[str, Any]) -> tuple[str, str]:
    """Derives (repo_url, release_url) from downloadUrl or manifestUrl."""
    candidates: list[str] = []

    targets = game.get("targets")
    if isinstance(targets, dict):
        st = targets.get("standalone")
        if isinstance(st, dict):
            install = st.get("install")
            if isinstance(install, dict):
                for step in install.get("steps") or []:
                    if isinstance(step, dict) and step.get("downloadUrl"):
                        candidates.append(str(step["downloadUrl"]))
            for art in st.get("artifacts") or []:
                if isinstance(art, dict) and art.get("downloadUrl"):
                    candidates.append(str(art["downloadUrl"]))

    root_install = game.get("install")
    if isinstance(root_install, dict):
        for step in root_install.get("steps") or []:
            if isinstance(step, dict) and step.get("downloadUrl"):
                candidates.append(str(step["downloadUrl"]))

    if game.get("downloadUrl"):
        candidates.append(str(game["downloadUrl"]))

    for url in candidates:
        m = GITHUB_RELEASE_URL_RE.match(url.strip())
        if m:
            repo_url = m.group(1)
            tag = m.group(2)
            return repo_url, f"{repo_url}/releases/tag/{tag}"

    game_id = str(game.get("id") or "").strip()
    if game_id:
        repo_url = f"https://github.com/LibreHaptics/{game_id}"
        return repo_url, f"{repo_url}/releases/latest"

    return "https://github.com/orgs/LibreHaptics/repositories", ""


def truncate(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    cut = cleaned[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:- ")
    return (cut or cleaned[: limit - 1].rstrip()) + "…"


def build_embed_body(games: list[dict[str, Any]]) -> dict[str, Any]:
    """Builds the deterministic part of the Discord embed (without timestamp)."""
    count = len(games)
    header = (
        "All mods below can be browsed, verified (`SHA-256`), installed, and updated "
        "directly inside **LibreHaptics Player Lite** (Meta Quest).\n\n"
        f"**Supported games:** `{count}`  •  "
        "[Catalog](https://github.com/LibreHaptics/LibreHaptics-Catalog)  •  "
        "[All Repositories](https://github.com/orgs/LibreHaptics/repositories?q=topic%3Astandalone)"
    )

    embed: dict[str, Any] = {
        "title": "LibreHaptics — Supported Standalone VR Games",
        "color": EMBED_COLOR,
        "footer": {
            "text": "Auto-synced from LibreHaptics-Catalog",
        },
    }

    if count == 0:
        embed["description"] = header + "\n\n*No published releases indexed yet.*"
        return embed

    # Up to 20 games: rich per-game fields; >20 games: compact bullet list (respects Discord's 25-field / 6000-char limits)
    if count <= 20:
        embed["description"] = header
        fields: list[dict[str, Any]] = []
        for g in games:
            name = str(g.get("name") or g.get("id") or "Unknown").strip()
            version = str(g.get("version") or "1.0.0").strip().lstrip("vV")
            desc = truncate(str(g.get("description") or "Native LibreHaptics integration."), 260)
            protocols = ", ".join(g.get("protocols") or ["LH Native"])
            repo_url, release_url = extract_repo_links(g)

            links = [f"[GitHub]({repo_url})"]
            if release_url:
                links.append(f"[Release v{version}]({release_url})")

            value = f"{desc}\n`{protocols}`  •  " + "  •  ".join(links)
            fields.append(
                {
                    "name": f"▸ {name}  —  v{version}",
                    "value": value[:1024],
                    "inline": False,
                }
            )
        embed["fields"] = fields
    else:
        lines = [header, ""]
        for g in games:
            name = str(g.get("name") or g.get("id") or "Unknown").strip()
            version = str(g.get("version") or "1.0.0").strip().lstrip("vV")
            repo_url, release_url = extract_repo_links(g)
            link = release_url or repo_url
            lines.append(f"• **[{name}]({link})** — `v{version}`")
        text = "\n".join(lines)
        embed["description"] = text if len(text) <= 4096 else text[:4093] + "…"

    return embed


def compute_content_hash(embed_body: dict[str, Any]) -> str:
    canonical = json.dumps(embed_body, sort_keys=True, ensure_ascii=False).encode("utf-8")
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

    embed_body = build_embed_body(games)
    content_hash = compute_content_hash(embed_body)

    payload_embed = dict(embed_body)
    payload_embed["timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "username": "LibreHaptics Catalog",
        "embeds": [payload_embed],
    }

    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    webhook_url = (os.environ.get("DISCORD_GAMES_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        print("DISCORD_GAMES_WEBHOOK_URL is not set — skipping Discord sync.")
        return 0

    # Strip any trailing query string so we can cleanly append /messages/{id} or ?wait=true
    base_webhook = webhook_url.split("?", 1)[0].rstrip("/")

    state = load_json(STATE_FILE, {})
    message_id = (os.environ.get("DISCORD_GAMES_MESSAGE_ID") or state.get("message_id") or "").strip()
    prev_hash = str(state.get("content_hash") or "").strip()

    if message_id and prev_hash == content_hash and not args.force:
        print(f"Discord message ({message_id}) is already up to date ({len(games)} games). Skipping.")
        return 0

    if message_id:
        patch_url = f"{base_webhook}/messages/{message_id}"
        try:
            discord_request("PATCH", patch_url, payload)
            print(f"Updated existing Discord message {message_id} ({len(games)} games).")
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
            print(f"Discord message {message_id} was deleted (404) — creating a new one.")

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
    print(f"Created new Discord message {new_id} ({len(games)} games) and saved to {STATE_FILE.name}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
