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
import os
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HA_DIR = Path(os.environ.get("HA_TEST_DIR", str(REPO_ROOT / "HomeAssistant")))
HA_GIT_PATH = HA_DIR / "scripts" / "ha_git.py"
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
ha_git = _load_module("ha_git", HA_GIT_PATH) if HA_GIT_PATH.is_file() else None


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


if __name__ == "__main__":
    unittest.main()
