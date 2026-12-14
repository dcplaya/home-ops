#!/usr/bin/env python3
"""Unit tests for Home Assistant CI validators and HomeAssistant/scripts/ha_git.py.

Ensures:
  - The static validator & ESPHome validator enforce allow-lists, catch secrets,
    duplicate YAML keys, invalid Jinja2, and rewrite local ESPHomeConfigs packages.
  - When HomeAssistant/scripts/ha_git.py is present, the bidirectional Git sync
    script can never stage or push secrets, private keys, databases, or
    protected-branch commits.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
HA_DIR = Path(os.environ.get("HA_TEST_DIR", str(REPO_ROOT / "HomeAssistant")))
HA_GIT_PATH = HA_DIR / "scripts" / "ha_git.py"
PLEX_MEDIA_PATH = HA_DIR / "scripts" / "plex_media.py"
VALIDATOR_PATH = REPO_ROOT / "scripts" / "validate-home-assistant.py"
ESPHOME_VALIDATOR_PATH = REPO_ROOT / "scripts" / "validate-ha-esphome.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


validator = _load_module("validate_home_assistant", VALIDATOR_PATH)
esphome_validator = _load_module("validate_ha_esphome", ESPHOME_VALIDATOR_PATH)
ha_git = _load_module("ha_git", HA_GIT_PATH)
plex_media = _load_module("plex_media", PLEX_MEDIA_PATH) if HA_GIT_PATH.is_file() else None


class TestStaticValidator(unittest.TestCase):
    """Verify scripts/validate-home-assistant.py policy, YAML, Jinja2, and staging."""

    def test_allow_and_deny_policy(self) -> None:
        allowed = [
            Path("configuration.yaml"),
            Path("automations.yaml"),
            Path("scripts.yaml"),
            Path("scenes.yaml"),
            Path("packages/git_sync.yaml"),
            Path("blueprints/automation/homeassistant/motion_light.yaml"),
            Path("themes/bubble/bubble.yaml"),
            Path("esphome/canlight1.yaml"),
            Path("scripts/ha_git.py"),
            Path("dashboards/dashboard_admin.json"),
            Path("lovelace/plex_media.yaml"),
            Path("www/ha-git-files-card.js"),
            Path("www/plex-media-card.js"),
        ]
        for rel in allowed:
            with self.subTest(allowed=str(rel)):
                self.assertTrue(validator.is_path_allowed(rel))

        denied = [
            Path("secrets.yaml"),
            Path("notify.yaml"),
            Path("esphome/secrets.yaml"),
            Path(".storage/auth"),
            Path(".ssh/id_ed25519"),
            Path("home-assistant_v2.db"),
            Path("custom_components/foo.py"),
            Path("www/secret_token.js"),
        ]
        for rel in denied:
            with self.subTest(denied=str(rel)):
                self.assertFalse(validator.is_path_allowed(rel))

    def test_catches_duplicate_keys_and_bad_jinja(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ha_dir = Path(tmp)
            (ha_dir / "configuration.yaml").write_text(
                "default_config:\ndefault_config:\n",
                encoding="utf-8",
            )
            (ha_dir / "automations.yaml").write_text(
                "- id: a1\n"
                "  alias: Broken Template\n"
                "  triggers:\n"
                "    - trigger: state\n"
                "  actions:\n"
                "    - action: notify.test\n"
                "      data:\n"
                "        message: '{{ unclosed('\n",
                encoding="utf-8",
            )
            self.assertEqual(validator.validate(ha_dir, summary_out=None), 1)

    def test_prepare_ha_dir_stubs_secrets_and_local_includes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            dst = Path(tmp) / "dst"
            src.mkdir()
            (src / "configuration.yaml").write_text(
                "default_config:\n"
                "notify: !include notify.yaml\n"
                "http:\n"
                "  server_port: !secret ha_port\n",
                encoding="utf-8",
            )
            (src / "scenes.yaml").write_text("", encoding="utf-8")

            validator.prepare_ha_dir(src, dst)

            self.assertEqual((dst / "notify.yaml").read_text(encoding="utf-8"), "[]\n")
            self.assertEqual((dst / "scenes.yaml").read_text(encoding="utf-8"), "[]\n")
            secrets_txt = (dst / "secrets.yaml").read_text(encoding="utf-8")
            self.assertIn("ha_port: 8123", secrets_txt)


class TestEsphomeValidator(unittest.TestCase):
    """Verify scripts/validate-ha-esphome.py local package rewriting."""

    def test_rewrite_local_repo_packages(self) -> None:
        sample = (
            "substitutions:\n"
            "  device_name: testswitch\n\n"
            "packages:\n"
            "  mj_st01:\n"
            "    url: https://github.com/dcplaya/home-ops\n"
            "    ref: main\n"
            "    files: [ESPHomeConfigs/martin_jerry_st01.yaml]\n"
            "    refresh: 0d\n"
        )
        rewritten, changed = esphome_validator.rewrite_local_repo_packages(sample)
        self.assertTrue(changed)
        self.assertIn(
            "  mj_st01: !include ../../ESPHomeConfigs/martin_jerry_st01.yaml",
            rewritten,
        )


@unittest.skipUnless(
    ha_git is not None,
    f"{HA_GIT_PATH} not present in repository yet",
)
class TestHaGitSafety(unittest.TestCase):
    """Verify allow-list, deny-list, secret scanning, and branch guards."""

    def test_protected_branches(self) -> None:
        self.assertIn("main", ha_git.PROTECTED_BRANCHES)
        self.assertIn("master", ha_git.PROTECTED_BRANCHES)

    def test_denied_paths(self) -> None:
        denied = [
            Path("secrets.yaml"),
            Path("esphome/secrets.yaml"),
            Path("packages/my_secret_pkg.yaml"),
            Path("packages/credentials.yaml"),
            Path("private_notes.yaml"),
            Path(".storage/auth"),
            Path(".ssh/id_ed25519"),
            Path(".ssh/known_hosts"),
            Path(".cloud/production_auth.json"),
            Path(".esphome/build/foo.bin"),
            Path("home-assistant_v2.db"),
            Path("home-assistant_v2.db-wal"),
            Path("ssl/fullchain.pem"),
            Path("ssl/privkey.key"),
            Path("go2rtc_config.yaml"),
            Path("google_assistant.json"),
            Path("home-assistant.log"),
        ]
        for rel in denied:
            with self.subTest(path=str(rel)):
                self.assertTrue(ha_git.is_path_denied(rel))

    def test_allowed_paths_not_denied(self) -> None:
        allowed = [
            Path("configuration.yaml"),
            Path("automations.yaml"),
            Path("scripts.yaml"),
            Path("scenes.yaml"),
            Path("www/ha-git-files-card.js"),
            Path("www/plex-media-card.js"),
            Path("lovelace/plex_media.yaml"),
            Path("packages/git_sync.yaml"),
            Path("blueprints/automation/homeassistant/motion_light.yaml"),
            Path("themes/bubble/bubble.yaml"),
            Path("esphome/canlight1.yaml"),
            Path("scripts/ha_git.py"),
        ]
        for rel in allowed:
            with self.subTest(path=str(rel)):
                self.assertFalse(ha_git.is_path_denied(rel))

    def test_collect_allowed_files_strict_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Allowed files
            (base / "configuration.yaml").write_text("default_config:\n", encoding="utf-8")
            (base / "www").mkdir()
            (base / "www" / "ha-git-files-card.js").write_text(
                "console.log('ok');\n",
                encoding="utf-8",
            )
            (base / "www" / "plex-media-card.js").write_text(
                "console.log('plex');\n",
                encoding="utf-8",
            )
            # HACS frontend cards under www/community/ and cached Plex posters under
            # www/plex_posters/ must NEVER be synced or deleted
            (base / "www" / "community" / "bubble-card").mkdir(parents=True)
            (base / "www" / "community" / "bubble-card" / "bubble-card.js").write_text(
                "console.log('hacs');\n",
                encoding="utf-8",
            )
            (base / "www" / "plex_posters").mkdir(parents=True)
            (base / "www" / "plex_posters" / "abc123.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 300)
            (base / "lovelace").mkdir()
            (base / "lovelace" / "plex_media.yaml").write_text(
                "title: Media\nviews: []\n",
                encoding="utf-8",
            )
            (base / "packages").mkdir()
            (base / "packages" / "ok.yaml").write_text("input_boolean: {}\n", encoding="utf-8")
            (base / "esphome").mkdir()
            (base / "esphome" / "light.yaml").write_text("esphome:\n  name: test\n", encoding="utf-8")

            # Forbidden / non-allow-listed files that must NEVER be collected
            (base / "secrets.yaml").write_text("wifipass: hunter2\n", encoding="utf-8")
            (base / "notify.yaml").write_text("- name: private\n", encoding="utf-8")
            (base / "esphome" / "secrets.yaml").write_text("wifipass: hunter2\n", encoding="utf-8")
            (base / "packages" / "secret_stuff.yaml").write_text("a: b\n", encoding="utf-8")
            (base / "packages" / "dump.db").write_text("sqlite", encoding="utf-8")
            (base / ".storage").mkdir()
            (base / ".storage" / "auth").write_text("{}", encoding="utf-8")
            (base / "custom_components").mkdir()
            (base / "custom_components" / "foo.py").write_text("", encoding="utf-8")

            collected = ha_git.collect_allowed_files(base)
            rel_paths = {p.as_posix() for p in collected}
            self.assertEqual(
                rel_paths,
                {
                    "configuration.yaml",
                    "www/ha-git-files-card.js",
                    "www/plex-media-card.js",
                    "lovelace/plex_media.yaml",
                    "packages/ok.yaml",
                    "esphome/light.yaml",
                },
            )

    def test_secret_content_scanner_catches_leaks(self) -> None:
        a24 = "a" * 24
        a35 = "a" * 35
        b18 = "b" * 18
        synthetic_cases = {
            "private_key.yaml": f"-----BEGIN RSA {'PRIVATE'} {'KEY'}-----\n{a24}\n",
            "gh_pat.yaml": f"token: {'ghp'}_{a24}\n",
            "google_key.yaml": f"key: {'AIza'}{a35}\n",
            "openai_key.yaml": f"key: {'sk'}-{a24}\n",
            "slack_tok.yaml": f"tok: {'xoxb'}-1234567890-{b18}\n",
            "jwt.yaml": f"jwt: {'eyJ'}{a24}.{'eyJ'}{b18}.{a24}\n",
            "hardcoded_pass.yaml": f"wifi_password: {a24}\n",
            "hardcoded_api_key.yaml": f"my_api_key: {a24}\n",
            "bearer.yaml": f"Authorization: Bearer {a24}\n",
        }
        for filename, content in synthetic_cases.items():
            with self.subTest(case=filename), tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / filename
                p.write_text(content, encoding="utf-8")
                findings = ha_git.scan_for_secrets(Path(tmp))
                self.assertTrue(findings, f"Expected secret scanner to flag {filename}")

    def test_secret_content_scanner_allows_safe_ha_patterns(self) -> None:
        safe_yaml = (
            "# password: comment_ignored\n"
            "wifi_password: !secret wifipass\n"
            "api_key: '{{ states(\"input_text.key\") }}'\n"
            "ota_password: ${ota_pass}\n"
            "client_secret: ''\n"
            "access_token: null\n"
            "refresh_token: false\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "safe.yaml").write_text(safe_yaml, encoding="utf-8")
            findings = ha_git.scan_for_secrets(Path(tmp))
            self.assertEqual(findings, [])

    def test_repo_home_assistant_dir_passes_ha_git_scan(self) -> None:
        findings = ha_git.scan_for_secrets(HA_DIR)
        self.assertEqual(findings, [], f"ha_git secret scan failed on HomeAssistant/: {findings}")

    def test_validate_branch_name(self) -> None:
        for valid in ("feat/ha-updates", "fix/heating-1", "initial_home_assistant_commit"):
            with self.subTest(valid=valid):
                self.assertIsNone(ha_git.validate_branch_name(valid))

        for invalid in ("", "../escape", "bad..branch", "has space", "trailing/", "foo.lock", "-flag", "a@{b}"):
            with self.subTest(invalid=invalid):
                self.assertIsNotNone(ha_git.validate_branch_name(invalid))

    def test_normalize_branch_name(self) -> None:
        cases = {
            "  feat/ha-updates  ": "feat/ha-updates",
            "origin/feat/ha-updates": "feat/ha-updates",
            "refs/heads/main": "main",
            "refs/remotes/origin/fix/foo-1": "fix/foo-1",
            "main": "main",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(ha_git.normalize_branch_name(raw), expected)

    def test_import_ui_dashboards_reads_head_preserves_envelope_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            repo_dir = cfg_dir / ".git_repo"
            pre_pull_dir = cfg_dir / ".git_pre_pull_backup"
            storage_dir = cfg_dir / ".storage"
            dash_repo_dir = repo_dir / "HomeAssistant" / "dashboards"

            storage_dir.mkdir(parents=True)
            dash_repo_dir.mkdir(parents=True)

            # Seed live .storage dashboard (old version) + an auth file that must never be touched
            old_home_cfg = {"views": [{"title": "Old Home", "cards": []}]}
            storage_envelope = {
                "version": 1,
                "minor_version": 2,
                "key": "lovelace.dashboard_home",
                "data": {"config": old_home_cfg, "extra_meta": "keep-me"},
            }
            home_storage = storage_dir / "lovelace.dashboard_home"
            home_storage.write_text(json.dumps(storage_envelope, indent=2), encoding="utf-8")
            auth_storage = storage_dir / "auth"
            auth_storage.write_text('{"users": []}', encoding="utf-8")

            # Commit NEW dashboard_home.json + an unregistered dashboard_other.json into Git HEAD
            new_home_cfg = {"views": [{"title": "New Home (Washer Alerts)", "cards": []}]}
            (dash_repo_dir / "dashboard_home.json").write_text(
                json.dumps(new_home_cfg, indent=2) + "\n", encoding="utf-8"
            )
            (dash_repo_dir / "dashboard_other.json").write_text(
                json.dumps({"views": [{"title": "Unregistered"}]}, indent=2) + "\n",
                encoding="utf-8",
            )

            subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo_dir, check=True)
            subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

            # Simulate handle_pull()'s export_ui_dashboards overwriting the working tree with old .storage
            (dash_repo_dir / "dashboard_home.json").write_text(
                json.dumps(old_home_cfg, indent=2) + "\n", encoding="utf-8"
            )

            with (
                mock.patch.object(ha_git, "CONFIG_DIR", cfg_dir),
                mock.patch.object(ha_git, "REPO_DIR", repo_dir),
                mock.patch.object(ha_git, "PRE_PULL_DIR", pre_pull_dir),
            ):
                # Reject traversal / non-dashboard target names
                ok_bad, msg_bad = ha_git.import_ui_dashboards(cfg_dir, repo_dir / "HomeAssistant", "../auth")
                self.assertFalse(ok_bad)
                self.assertIn("Invalid dashboard target", msg_bad)

                # Import from Git HEAD (must ignore stale working-tree export)
                ok, msg = ha_git.import_ui_dashboards(cfg_dir, repo_dir / "HomeAssistant")
                self.assertTrue(ok, msg)
                self.assertIn("dashboard_home", msg)
                self.assertIn("Skipped (not registered in .storage/): dashboard_other", msg)

                # Live .storage envelope & extra_meta preserved, config updated to Git HEAD
                updated_env = json.loads(home_storage.read_text(encoding="utf-8"))
                self.assertEqual(updated_env["version"], 1)
                self.assertEqual(updated_env["minor_version"], 2)
                self.assertEqual(updated_env["key"], "lovelace.dashboard_home")
                self.assertEqual(updated_env["data"]["extra_meta"], "keep-me")
                self.assertEqual(updated_env["data"]["config"], new_home_cfg)
                self.assertFalse((storage_dir / "lovelace.dashboard_other").exists())
                self.assertEqual(auth_storage.read_text(encoding="utf-8"), '{"users": []}')

                # Second import is a no-op (already up to date)
                ok2, msg2 = ha_git.import_ui_dashboards(cfg_dir, repo_dir / "HomeAssistant")
                self.assertTrue(ok2)
                self.assertIn("Already up to date: dashboard_home", msg2)

                # Rollback restores previous .storage dashboard backup
                restored = ha_git.restore_dashboard_backups(cfg_dir)
                self.assertEqual(restored, ["dashboard_home"])
                rolled_env = json.loads(home_storage.read_text(encoding="utf-8"))
                self.assertEqual(rolled_env["data"]["config"], old_home_cfg)

    def test_refresh_lovelace_resource_versions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            storage_dir = cfg_dir / ".storage"
            www_dir = cfg_dir / "www"
            storage_dir.mkdir(parents=True)
            www_dir.mkdir(parents=True)

            # Missing lovelace_resources is a safe no-op
            self.assertEqual(ha_git.refresh_lovelace_resource_versions(cfg_dir), [])

            git_js = www_dir / "ha-git-files-card.js"
            plex_js = www_dir / "plex-media-card.js"
            other_js = www_dir / "unmanaged.js"
            git_js.write_text("console.log('v1');\n", encoding="utf-8")
            plex_js.write_text("console.log('plex-v1');\n", encoding="utf-8")
            other_js.write_text("console.log('other');\n", encoding="utf-8")

            res_file = storage_dir / "lovelace_resources"
            initial_env = {
                "version": 1,
                "minor_version": 1,
                "key": "lovelace_resources",
                "data": {
                    "items": [
                        {"id": "1", "type": "module", "url": "/local/ha-git-files-card.js?v=2&foo=bar"},
                        {"id": "2", "type": "module", "url": "/local/plex-media-card.js"},
                        {"id": "3", "type": "module", "url": "/local/unmanaged.js?v=1"},
                        {"id": "4", "type": "module", "url": "/hacsfiles/bubble-card/bubble-card.js"},
                    ]
                },
            }
            res_file.write_text(json.dumps(initial_env, indent=2) + "\n", encoding="utf-8")

            updated = ha_git.refresh_lovelace_resource_versions(cfg_dir)
            self.assertEqual(updated, ["ha-git-files-card.js", "plex-media-card.js"])

            after = json.loads(res_file.read_text(encoding="utf-8"))
            self.assertEqual(after["version"], 1)
            self.assertEqual(after["key"], "lovelace_resources")
            items_by_id = {it["id"]: it["url"] for it in after["data"]["items"]}
            self.assertRegex(items_by_id["1"], r"^/local/ha-git-files-card\.js\?v=[0-9a-f]{8}&foo=bar$")
            self.assertRegex(items_by_id["2"], r"^/local/plex-media-card\.js\?v=[0-9a-f]{8}$")
            # Unmanaged /local/ files and HACS files remain untouched
            self.assertEqual(items_by_id["3"], "/local/unmanaged.js?v=1")
            self.assertEqual(items_by_id["4"], "/hacsfiles/bubble-card/bubble-card.js")

            # Idempotent when file contents haven't changed
            self.assertEqual(ha_git.refresh_lovelace_resource_versions(cfg_dir), [])

            # Bumps only the changed card when its contents change
            prev_git_url = items_by_id["1"]
            git_js.write_text("console.log('v2-branch-card');\n", encoding="utf-8")
            updated2 = ha_git.refresh_lovelace_resource_versions(cfg_dir)
            self.assertEqual(updated2, ["ha-git-files-card.js"])
            after2 = json.loads(res_file.read_text(encoding="utf-8"))
            items_by_id2 = {it["id"]: it["url"] for it in after2["data"]["items"]}
            self.assertNotEqual(items_by_id2["1"], prev_git_url)
            self.assertEqual(items_by_id2["2"], items_by_id["2"])


class TestPlexMediaUpNext(unittest.TestCase):
    def test_shuffie_favies_exclusion(self) -> None:
        excluded = {plex_media.normalize_show_title(s) for s in plex_media.DEFAULT_SHUFFIE_FAVIES_SHOWS}
        should_exclude = [
            "The Office (US)",
            "The Office",
            "Bob's Burgers",
            "Brooklyn Nine-Nine",
            "Ghosts (US)",
            "Ghosts",
            "It's Always Sunny in Philadelphia",
            "What We Do in the Shadows",
            "Reno 911!",
        ]
        for title in should_exclude:
            with self.subTest(excluded=title):
                self.assertTrue(plex_media.is_show_excluded(title, excluded))

        should_keep = [
            "Severance",
            "Silo",
            "Slow Horses",
            "The Bear",
            "Shogun",
            "The White Lotus",
        ]
        for title in should_keep:
            with self.subTest(kept=title):
                self.assertFalse(plex_media.is_show_excluded(title, excluded))

        # Rating key exclusion from live Plex playlist lookup
        self.assertTrue(
            plex_media.is_show_excluded("Custom Playlist Show", excluded, {"9999"}, "9999")
        )

    def test_build_up_next_excludes_shuffie_favies_and_resolves_next_episode(self) -> None:
        excluded = {plex_media.normalize_show_title(s) for s in plex_media.DEFAULT_SHUFFIE_FAVIES_SHOWS}
        history = [
            # Excluded Shuffie Favies sitcom — must be ignored
            {
                "media_type": "episode",
                "grandparent_title": "The Office (US)",
                "grandparent_rating_key": "10",
                "parent_rating_key": "11",
                "parent_media_index": 3,
                "media_index": 5,
                "title": "Initiation",
                "percent_complete": 45,
                "duration": 1320,
                "date": 1796600000,
            },
            # In-progress show
            {
                "media_type": "episode",
                "rating_key": "207",
                "library_name": "TV - Shows",
                "grandparent_title": "Silo",
                "grandparent_rating_key": "20",
                "parent_rating_key": "21",
                "parent_media_index": 2,
                "media_index": 7,
                "title": "The Dive",
                "percent_complete": 54,
                "duration": 3120,
                "date": 1796590000,
            },
            # Completed episode -> should resolve S02E06 from season metadata
            {
                "media_type": "episode",
                "rating_key": "305",
                "library_name": "TV - Shows",
                "grandparent_title": "Severance",
                "grandparent_rating_key": "30",
                "parent_rating_key": "31",
                "parent_media_index": 2,
                "media_index": 5,
                "title": "Trojan's Horse",
                "percent_complete": 100,
                "duration": 2880,
                "date": 1796580000,
            },
            # Completed season finale -> should roll over to S02E01
            {
                "media_type": "episode",
                "rating_key": "410",
                "library_name": "TV - Shows",
                "grandparent_title": "Shogun",
                "grandparent_rating_key": "40",
                "parent_rating_key": "41",
                "parent_media_index": 1,
                "media_index": 10,
                "title": "A Dream of a Dream",
                "percent_complete": 98,
                "duration": 3600,
                "date": 1796570000,
            },
        ]
        cache = {
            "31": [
                {"rating_key": "305", "media_index": 5, "parent_media_index": 2, "title": "Trojan's Horse", "duration": 2880000},
                {"rating_key": "306", "media_index": 6, "parent_media_index": 2, "title": "Attila", "duration": 2940000},
            ],
            "41": [
                {"rating_key": "410", "media_index": 10, "parent_media_index": 1, "title": "A Dream of a Dream", "duration": 3600000},
            ],
            "40": [
                {"media_index": 1, "rating_key": "41"},
                {"media_index": 2, "rating_key": "42"},
            ],
            "42": [
                {"rating_key": "421", "media_index": 1, "parent_media_index": 2, "title": "Season 2 Premiere", "duration": 3300000},
            ],
        }
        items = plex_media.build_up_next_for_user(
            base_url="https://example.invalid",
            tautulli_key="dummy",
            history_rows=history,
            profile_key="drew",
            display_name="Drew",
            excluded_titles=excluded,
            excluded_rating_keys=set(),
            children_cache=cache,
        )
        shows = [i["show_title"] for i in items]
        self.assertEqual(shows, ["Silo", "Severance", "Shogun"])
        self.assertEqual(items[0]["kind"], "in_progress")
        self.assertEqual(items[0]["rating_key"], "207")
        self.assertEqual(items[0]["library_name"], "TV - Shows")
        self.assertEqual(items[0]["progress_percent"], 54)
        self.assertEqual(items[1]["kind"], "next_up")
        self.assertEqual(items[1]["rating_key"], "306")
        self.assertEqual(items[1]["episode_code"], "S02E06")
        self.assertEqual(items[1]["episode_title"], "Attila")
        self.assertEqual(items[2]["kind"], "next_up")
        self.assertEqual(items[2]["rating_key"], "421")
        self.assertEqual(items[2]["episode_code"], "S02E01")
        self.assertEqual(items[2]["episode_title"], "Season 2 Premiere")

    def test_poster_thumb_selection_caching_and_pruning(self) -> None:
        ep_row = {
            "thumb": "/library/metadata/306/thumb/1",
            "parent_thumb": "/library/metadata/300/thumb/1",
            "grandparent_thumb": "/library/metadata/30/thumb/1",
        }
        self.assertEqual(
            plex_media.select_thumb_path(ep_row, is_episode=True),
            "/library/metadata/30/thumb/1",
        )
        movie_row = {"thumb": "/library/metadata/500/thumb/9"}
        self.assertEqual(
            plex_media.select_thumb_path(movie_row, is_episode=False),
            "/library/metadata/500/thumb/9",
        )

        fake_jpeg = b"\xff\xd8\xff\xe0" + (b"\x00" * 400)
        with tempfile.TemporaryDirectory() as tmp:
            poster_dir = Path(tmp) / "plex_posters"
            budget = {"remaining": 2}
            with mock.patch.object(plex_media, "_download_image_bytes", return_value=fake_jpeg) as dl:
                url1 = plex_media.cache_poster_image(
                    thumb_path="/library/metadata/30/thumb/1",
                    base_url="https://tautulli.example.invalid",
                    tautulli_key="dummy",
                    poster_dir=poster_dir,
                    budget=budget,
                )
                self.assertTrue(url1.startswith("/local/plex_posters/"))
                self.assertTrue(url1.endswith(".jpg"))
                self.assertEqual(dl.call_count, 1)
                self.assertEqual(budget["remaining"], 1)

                # Cache hit must not re-download or decrement budget
                url1_cached = plex_media.cache_poster_image(
                    thumb_path="/library/metadata/30/thumb/1",
                    base_url="https://tautulli.example.invalid",
                    tautulli_key="dummy",
                    poster_dir=poster_dir,
                    budget=budget,
                )
                self.assertEqual(url1_cached, url1)
                self.assertEqual(dl.call_count, 1)
                self.assertEqual(budget["remaining"], 1)

                # Create extra old files and verify pruning keeps referenced URL
                old_file = poster_dir / "old_unused.jpg"
                old_file.write_bytes(fake_jpeg)
                os.utime(old_file, (1000, 1000))
                other_file = poster_dir / "newer_unused.jpg"
                other_file.write_bytes(fake_jpeg)
                plex_media.prune_poster_cache(poster_dir, keep_urls={url1}, max_files=2)
                self.assertFalse(old_file.exists())
                self.assertTrue((poster_dir / url1.rsplit("/", 1)[-1]).exists())


if __name__ == "__main__":
    unittest.main()
