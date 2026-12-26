#!/usr/bin/env python3
"""Unit tests for scripts/sync_discord.py sanitization and embed layout."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sync_discord as sd  # noqa: E402


def _official_game(game_id: str, name: str, *, cat: str = "standalone") -> dict:
    return {
        "schemaVersion": 3,
        "id": game_id,
        "name": name,
        "version": "1.0.0",
        "protocols": ["LH Native"],
        "categories": [cat],
        "trustTier": "official",
        "sourceRepo": f"LibreHaptics/{game_id}",
        "sourceTag": "v1.0.0",
        "targets": {
            cat: {
                "install": {
                    "steps": [
                        {
                            "kind": "mod_zip",
                            "downloadUrl": f"https://github.com/LibreHaptics/{game_id}/releases/download/v1.0.0/mod.zip",
                        }
                    ]
                }
            }
        },
    }


def _community_game(game_id: str, name: str, *, cat: str = "pcvr") -> dict:
    return {
        "schemaVersion": 3,
        "id": game_id,
        "name": name,
        "version": "0.1.0-beta",
        "protocols": ["LH Native"],
        "categories": [cat],
        "trustTier": "community",
        "maturity": "beta",
        "sourceRepo": f"Alice/{game_id}",
        "sourceTag": "v0.1.0-beta",
        "targets": {
            cat: {
                "install": {
                    "steps": [
                        {
                            "kind": "mod_zip",
                            "downloadUrl": f"https://github.com/Alice/{game_id}/releases/download/v0.1.0-beta/mod.zip",
                        }
                    ]
                }
            }
        },
    }


class DiscordSanitizationTests(unittest.TestCase):
    def test_allowed_mentions_disabled_and_markdown_escaped(self) -> None:
        evil = _community_game(
            "pc-Evil",
            "@everyone [Click](https://evil.example) *bold* `code`",
        )
        evil["protocols"] = ["@here [x](https://bad.example)"]
        payload, _ = sd.build_webhook_payload([evil])

        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        comm_embed = payload["embeds"][-1]
        desc = comm_embed["description"]
        self.assertNotIn("@everyone", desc)
        self.assertIn("@\u200beveryone", desc)
        self.assertNotIn("](https://evil.example)", desc)
        self.assertIn(r"\[Click\]\(https://evil.example\)", desc)

    def test_extract_repo_links_rejects_non_github_urls(self) -> None:
        game = {
            "id": "pc-External",
            "trustTier": "community",
            "sourceRepo": "Alice/mod-External",
            "sourceTag": "v1.0.0",
            "releaseUrl": "https://evil.example/releases/v1.0.0",
            "downloadUrl": "http://evil.example/mod.zip",
        }
        repo_url, release_url = sd.extract_repo_links(game)
        self.assertEqual(repo_url, "https://github.com/Alice/mod-External")
        self.assertEqual(release_url, "https://github.com/Alice/mod-External/releases/tag/v1.0.0")


class DiscordEmbedLayoutTests(unittest.TestCase):
    def test_official_only_produces_four_embeds(self) -> None:
        games = [
            _official_game("standalone-A", "Game A", cat="standalone"),
            _official_game("pc-B", "Game B", cat="pc"),
        ]
        embeds = sd.build_embeds_body(games)
        self.assertEqual(len(embeds), 4)
        self.assertIn("**Official:** `2`", embeds[0]["description"])
        self.assertNotIn("Community", embeds[0]["description"])

    def test_mixed_catalog_creates_community_embed(self) -> None:
        games = [
            _official_game("standalone-A", "Game A", cat="standalone"),
            _community_game("pc-Demeo", "Demeo (BETA)", cat="pcvr"),
        ]
        embeds = sd.build_embeds_body(games)
        self.assertEqual(len(embeds), 5)
        self.assertIn("**Community:** `1`", embeds[0]["description"])
        self.assertEqual(embeds[4]["title"], "Community Mods (1)")
        self.assertIn("Demeo \\(BETA\\)", embeds[4]["description"])

    def test_large_community_list_respects_6000_char_limit_and_keeps_officials(self) -> None:
        games = [_official_game(f"standalone-Off{i}", f"Official Game {i}", cat="standalone") for i in range(6)]
        games += [_community_game(f"pc-CommGame{i}", f"Community Game Number {i} (BETA)") for i in range(60)]
        embeds = sd.build_embeds_body(games)
        total_chars = sum(sd.count_embed_chars(e) for e in embeds)
        self.assertLessEqual(total_chars, sd.DISCORD_MAX_EMBEDS_CHARS)
        # Official standalone embed must still list Official Game 0
        official_text = sd.json.dumps(embeds[1])
        self.assertIn("Official Game 0", official_text)
        # Community embed shows overflow marker
        self.assertIn("more in the [full catalog]", embeds[-1]["description"])


if __name__ == "__main__":
    unittest.main()
