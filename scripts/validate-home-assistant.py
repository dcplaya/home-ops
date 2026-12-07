#!/usr/bin/env python3
"""Home Assistant static validator, security guard, and CI staging helper.

Performs defense-in-depth validation of HomeAssistant/ before merge to main:
  1. Public-repo allow-list, deny-list, and hardcoded secret scanning
  2. Strict YAML parsing with Home Assistant / ESPHome tag support & duplicate-key detection
  3. !include / !include_dir_* and blueprint referential integrity checks
  4. Automation and script structural checks (unique IDs, required keys, deprecation advisories)
  5. Jinja2 template syntax verification across YAML configs and Lovelace dashboards
  6. Lovelace dashboard JSON schema and structure checks

Also supports `--prepare-ha-dir <dest>` to build an isolated temporary copy of
HomeAssistant/ with placeholder secrets.yaml and local-only !include stubs so
official `python -m homeassistant --script check_config` can run in CI.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import yaml
from jinja2 import Environment, TemplateSyntaxError

# ---------------------------------------------------------------------------
# Security & Allow-List Policy (mirrors HomeAssistant/scripts/ha_git.py)
# ---------------------------------------------------------------------------
ALLOWED_ROOT_FILES: set[str] = {
    "configuration.yaml",
    "automations.yaml",
    "scripts.yaml",
    "scenes.yaml",
}

ALLOWED_DIRS: dict[str, set[str]] = {
    "packages": {".yaml", ".yml"},
    "blueprints": {".yaml", ".yml"},
    "themes": {".yaml", ".yml"},
    "scripts": {".py", ".sh"},
    "esphome": {".yaml", ".yml"},
    "dashboards": {".json"},
    "lovelace": {".yaml", ".yml"},
    "www": {".js", ".mjs", ".css"},
}

DENIED_NAME_SUBSTRINGS: tuple[str, ...] = (
    "secret",
    "credential",
    "private",
    "google_assistant.json",
    "known_hosts",
    "id_rsa",
    "id_ed25519",
    ".storage",
    ".ssh",
    ".cloud",
    ".esphome",
    ".git",
    "go2rtc_",
    "notify.yaml",
)

DENIED_EXTENSIONS: set[str] = {
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite3",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".crt",
    ".log",
    ".bak",
}

# Local-only files referenced via !include that are intentionally never committed
# to the public repository and should be stubbed during `check_config`.
LOCAL_ONLY_STUBS: dict[str, str] = {
    "notify.yaml": "[]\n",
    "secrets.yaml": "{}\n",
}

# Patterns split so this validator passes its own secret checks and gitleaks.
SECRET_CONTENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "private_key_block",
        re.compile(r"-----BEGIN [A-Z0-9 ]*" + r"PRIVATE KEY-----"),
    ),
    (
        "github_pat",
        re.compile(r"\b(ghp_" + r"[A-Za-z0-9]{20,}|github_pat_" + r"[A-Za-z0-9_]{20,})\b"),
    ),
    ("google_api_key", re.compile(r"\bAIza" + r"[0-9A-Za-z_-]{35}\b")),
    ("openai_api_key", re.compile(r"\bsk-" + r"[A-Za-z0-9]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-" + r"[0-9A-Za-z-]{10,}\b")),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "hardcoded_credential_yaml",
        re.compile(
            r"(?i)^\s*(?:[a-z0-9_]*_)?(password|passwd|api_key|access_token|refresh_token|"
            r"client_secret|private_key|webhook_id|tunnel_token)\s*:\s*(?!\s*$)(?!\s*!secret\b)"
            r"(?!\s*['\"]?\s*\{\{)(?!\s*['\"]?\s*\$\{)(?!\s*['\"]?['\"]?\s*(?:#.*)?$)"
            r"(?!\s*(?:null|none|~|true|false)\s*(?:#.*)?$)\S+"
        ),
    ),
    (
        "hardcoded_bearer",
        re.compile(r"(?i)\bAuthorization\s*:\s*['\"]?Bearer\s+(?!\{\{)[A-Za-z0-9._-]{16,}"),
    ),
    (
        "url_with_embedded_credentials",
        re.compile(r"https?://(?!\{\{)(?!\$\{)[^/\s:@]+:[^/\s@]+@[^/\s]+"),
    ),
]

HA_YAML_TAGS: tuple[str, ...] = (
    "!include",
    "!include_dir_list",
    "!include_dir_named",
    "!include_dir_merge_list",
    "!include_dir_merge_named",
    "!secret",
    "!env_var",
    "!input",
    "!lambda",
    "!extend",
    "!remove",
)

INCLUDE_TAG_RE = re.compile(
    r"^\s*[^#\n]*?(!include(?:_dir_(?:list|named|merge_list|merge_named))?)\s+([^\s#]+)",
    re.MULTILINE,
)
SECRET_TAG_RE = re.compile(r"!secret\s+([A-Za-z0-9_.-]+)")


# ---------------------------------------------------------------------------
# Strict Home Assistant YAML Loader (supports HA tags + duplicate key checks)
# ---------------------------------------------------------------------------
class TaggedValue:
    """Wrapper preserving custom Home Assistant / ESPHome YAML tags."""

    def __init__(self, tag: str, value: Any) -> None:
        self.tag = tag
        self.value = value

    def __repr__(self) -> str:
        return f"TaggedValue({self.tag!r}, {self.value!r})"


class StrictHALoader(yaml.SafeLoader):
    """YAML SafeLoader that tracks duplicate mapping keys and HA custom tags."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self.duplicate_keys: list[tuple[Any, int]] = []


def _construct_mapping_no_dups(
    loader: StrictHALoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            loader.duplicate_keys.append((key, key_node.start_mark.line + 1))
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


def _make_tag_constructor(tag: str):
    def _constructor(loader: StrictHALoader, node: yaml.Node) -> TaggedValue:
        if isinstance(node, yaml.ScalarNode):
            return TaggedValue(tag, loader.construct_scalar(node))
        if isinstance(node, yaml.SequenceNode):
            return TaggedValue(tag, loader.construct_sequence(node))
        if isinstance(node, yaml.MappingNode):
            return TaggedValue(tag, loader.construct_mapping(node))
        return TaggedValue(tag, None)

    return _constructor


StrictHALoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_no_dups,
)
for _tag in HA_YAML_TAGS:
    StrictHALoader.add_constructor(_tag, _make_tag_constructor(_tag))


def load_ha_yaml(path: Path) -> tuple[Any, list[tuple[Any, int]]]:
    text = path.read_text(encoding="utf-8")
    loader = StrictHALoader(text)
    try:
        data = loader.get_single_data()
        return data, loader.duplicate_keys
    finally:
        loader.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def is_path_denied(rel_path: Path) -> bool:
    if rel_path.suffix.lower() in DENIED_EXTENSIONS:
        return True
    lower_posix = rel_path.as_posix().lower()
    for part in rel_path.parts:
        lp = part.lower()
        if any(bad in lp for bad in DENIED_NAME_SUBSTRINGS):
            return True
    return any(bad in lower_posix for bad in DENIED_NAME_SUBSTRINGS)


def is_path_allowed(rel_path: Path) -> bool:
    if is_path_denied(rel_path):
        return False
    if rel_path.as_posix() in ALLOWED_ROOT_FILES:
        return True
    parts = rel_path.parts
    if len(parts) == 1:
        return False
    top_dir = parts[0]
    allowed_exts = ALLOWED_DIRS.get(top_dir)
    if allowed_exts is None:
        return False
    return rel_path.suffix.lower() in allowed_exts


def placeholder_secret_value(key: str) -> Any:
    lk = key.lower()
    if "latitude" in lk:
        return 37.7749
    if "longitude" in lk:
        return -122.4194
    if "elevation" in lk:
        return 10
    if "port" in lk:
        return 8123
    if "url" in lk or "uri" in lk:
        return "https://example.invalid"
    if "email" in lk:
        return "ci-placeholder@example.invalid"
    if "domain" in lk:
        return "example.invalid"
    return "ci-placeholder"


def prepare_ha_dir(ha_dir: Path, dest_dir: Path) -> None:
    """Create a clean temporary Home Assistant config dir for `check_config`."""
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Copy core HA files/directories (skip esphome & dashboards which HA Core ignores)
    skip_top = {"esphome", "dashboards", ".git", ".esphome", ".storage"}
    for entry in sorted(ha_dir.iterdir()):
        if entry.name in skip_top:
            continue
        target = dest_dir / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target)
        elif entry.is_file():
            shutil.copy2(entry, target)

    # Collect all !secret references across copied YAML files
    secret_keys: set[str] = set()
    for yml in sorted(list(dest_dir.rglob("*.yaml")) + list(dest_dir.rglob("*.yml"))):
        text = yml.read_text(encoding="utf-8", errors="ignore")
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            secret_keys.update(SECRET_TAG_RE.findall(line))

    secrets_data = {k: placeholder_secret_value(k) for k in sorted(secret_keys)}
    (dest_dir / "secrets.yaml").write_text(
        yaml.safe_dump(secrets_data, sort_keys=True) if secrets_data else "{}\n",
        encoding="utf-8",
    )

    # Stub missing local-only !include files referenced by configuration.yaml
    cfg_path = dest_dir / "configuration.yaml"
    stubbed: list[str] = []
    if cfg_path.exists():
        cfg_text = cfg_path.read_text(encoding="utf-8")
        for match in INCLUDE_TAG_RE.finditer(cfg_text):
            tag, rel_target = match.group(1), match.group(2).strip("'\"")
            target_path = dest_dir / rel_target
            if target_path.exists():
                continue
            if tag == "!include":
                target_path.parent.mkdir(parents=True, exist_ok=True)
                content = LOCAL_ONLY_STUBS.get(rel_target, "{}\n")
                target_path.write_text(content, encoding="utf-8")
                stubbed.append(rel_target)
            else:
                target_path.mkdir(parents=True, exist_ok=True)
                stubbed.append(f"{rel_target}/")

    # Ensure scenes.yaml is valid YAML list if empty
    scenes_path = dest_dir / "scenes.yaml"
    if scenes_path.exists() and not scenes_path.read_text(encoding="utf-8").strip():
        scenes_path.write_text("[]\n", encoding="utf-8")

    print(
        f"Prepared HA staging dir at {dest_dir} "
        f"(secrets stubbed: {len(secret_keys)}, includes stubbed: {stubbed or 'none'})"
    )


# ---------------------------------------------------------------------------
# Main Validation Suite
# ---------------------------------------------------------------------------
def validate(ha_dir: Path, summary_out: Path | None) -> int:
    errors: list[str] = []
    warnings: list[str] = []
    stats: dict[str, int] = {
        "total_files": 0,
        "yaml_files": 0,
        "json_files": 0,
        "www_files": 0,
        "automations": 0,
        "scripts": 0,
        "blueprints": 0,
        "templates_checked": 0,
        "esphome_devices": 0,
        "stubbed_local_includes": 0,
    }

    if not ha_dir.is_dir():
        print(f"ERROR: Directory not found: {ha_dir}", file=sys.stderr)
        return 1

    all_files = sorted(p for p in ha_dir.rglob("*") if p.is_file())
    stats["total_files"] = len(all_files)

    # 1. Public-Repo Allow-List, Deny-List & Secret Content Scan
    for fp in all_files:
        rel = fp.relative_to(ha_dir)
        if not is_path_allowed(rel):
            errors.append(
                f"[policy] Disallowed file in {ha_dir.name}/: `{rel.as_posix()}` "
                "(violates public-repo allow-list / deny-list)"
            )
            continue

        if rel.parts[0] == "www":
            stats["www_files"] += 1

        text = fp.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for rule_name, pattern in SECRET_CONTENT_PATTERNS:
                if pattern.search(line):
                    errors.append(
                        f"[secret] Potential secret ({rule_name}) in `{rel.as_posix()}:{lineno}`"
                    )
                    break

    # 2. YAML Syntax, Duplicate Keys & Jinja2 Template Validation
    jinja_env = Environment()
    parsed_yaml: dict[Path, Any] = {}

    def walk_jinja(obj: Any, rel_str: str, node_path: str = "", skip_js: bool = False) -> None:
        if isinstance(obj, str):
            if "{{" in obj or "{%" in obj:
                if skip_js and "${" in obj and ("return " in obj or "hass.states" in obj):
                    return
                stats["templates_checked"] += 1
                try:
                    jinja_env.parse(obj)
                except TemplateSyntaxError as exc:
                    errors.append(
                        f"[jinja2] Invalid template in `{rel_str}` at `{node_path or '<root>'}`: {exc}"
                    )
        elif isinstance(obj, dict):
            for k, v in obj.items():
                walk_jinja(v, rel_str, f"{node_path}.{k}" if node_path else str(k), skip_js=skip_js)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                walk_jinja(item, rel_str, f"{node_path}[{idx}]", skip_js=skip_js)

    yaml_files = sorted(list(ha_dir.rglob("*.yaml")) + list(ha_dir.rglob("*.yml")))
    stats["yaml_files"] = len(yaml_files)
    for yml in yaml_files:
        rel = yml.relative_to(ha_dir)
        rel_str = rel.as_posix()
        if rel.parts[0] == "esphome":
            stats["esphome_devices"] += 1

        try:
            data, dup_keys = load_ha_yaml(yml)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"[yaml] Parse error in `{rel_str}`: {exc}")
            continue

        parsed_yaml[rel] = data
        for key, lineno in dup_keys:
            errors.append(f"[yaml] Duplicate mapping key `{key}` in `{rel_str}:{lineno}`")

        if rel.parts[0] != "esphome":
            walk_jinja(data, rel_str)

    # 3. !include & !include_dir_* Integrity
    include_check_files = [ha_dir / "configuration.yaml"]
    packages_dir = ha_dir / "packages"
    if packages_dir.is_dir():
        include_check_files.extend(sorted(packages_dir.rglob("*.yaml")))
        include_check_files.extend(sorted(packages_dir.rglob("*.yml")))

    for cfg_file in include_check_files:
        if not cfg_file.is_file():
            continue
        rel_cfg = cfg_file.relative_to(ha_dir).as_posix()
        text = cfg_file.read_text(encoding="utf-8")
        for match in INCLUDE_TAG_RE.finditer(text):
            tag = match.group(1)
            raw_target = match.group(2).strip("'\"")
            resolved = (cfg_file.parent / raw_target).resolve()
            if tag == "!include":
                if not resolved.is_file():
                    if raw_target in LOCAL_ONLY_STUBS:
                        stats["stubbed_local_includes"] += 1
                    else:
                        errors.append(
                            f"[include] Missing file `{raw_target}` referenced by `{rel_cfg}`"
                        )
            else:
                if not resolved.is_dir():
                    errors.append(
                        f"[include] Missing directory `{raw_target}` referenced by `{rel_cfg}`"
                    )

    # 4. Blueprint Metadata & References
    bp_dir = ha_dir / "blueprints"
    if bp_dir.is_dir():
        for bp_file in sorted(list(bp_dir.rglob("*.yaml")) + list(bp_dir.rglob("*.yml"))):
            rel_bp = bp_file.relative_to(ha_dir)
            stats["blueprints"] += 1
            data = parsed_yaml.get(rel_bp)
            if not isinstance(data, dict) or not isinstance(data.get("blueprint"), dict):
                errors.append(
                    f"[blueprint] `{rel_bp.as_posix()}` is missing top-level `blueprint:` mapping"
                )
                continue
            bp_meta = data["blueprint"]
            if not bp_meta.get("name") or not bp_meta.get("domain"):
                errors.append(
                    f"[blueprint] `{rel_bp.as_posix()}` must define `blueprint.name` and `blueprint.domain`"
                )

    # 5. Automations & Scripts Structural Checks
    automation_ids: list[tuple[str, str]] = []
    auto_rel = Path("automations.yaml")
    auto_data = parsed_yaml.get(auto_rel)
    if auto_data is not None:
        if not isinstance(auto_data, list):
            errors.append("[automation] `automations.yaml` must contain a YAML list")
        else:
            stats["automations"] = len(auto_data)
            for idx, item in enumerate(auto_data):
                if not isinstance(item, dict):
                    errors.append(f"[automation] Entry #{idx} in `automations.yaml` is not a mapping")
                    continue
                aid = item.get("id")
                alias = item.get("alias")
                if not aid:
                    warnings.append(f"[automation] Entry #{idx} (`{alias or 'unnamed'}`) has no `id`")
                else:
                    automation_ids.append((str(aid), f"automations.yaml[{idx}]"))
                if not alias:
                    warnings.append(f"[automation] Entry #{idx} (`id={aid}`) has no `alias`")

                use_bp = item.get("use_blueprint")
                if isinstance(use_bp, dict):
                    bp_path = use_bp.get("path")
                    if not bp_path:
                        errors.append(
                            f"[blueprint] Automation `{alias or aid}` has `use_blueprint` without `path`"
                        )
                    else:
                        full_bp = ha_dir / "blueprints" / "automation" / str(bp_path)
                        if not full_bp.is_file():
                            errors.append(
                                f"[blueprint] Automation `{alias or aid}` references missing blueprint "
                                f"`blueprints/automation/{bp_path}`"
                            )
                else:
                    has_triggers = "trigger" in item or "triggers" in item
                    has_actions = "action" in item or "actions" in item
                    if not (has_triggers and has_actions):
                        errors.append(
                            f"[automation] Automation `{alias or aid}` must define triggers and actions "
                            "(or `use_blueprint`)"
                        )

    # Check automations defined inside packages too
    for rel, data in sorted(parsed_yaml.items()):
        if rel.parts[0] != "packages" or not isinstance(data, dict):
            continue
        pkg_autos = data.get("automation")
        if isinstance(pkg_autos, list):
            for idx, item in enumerate(pkg_autos):
                if isinstance(item, dict) and item.get("id"):
                    automation_ids.append((str(item["id"]), f"{rel.as_posix()}[{idx}]"))

    id_counts = Counter(aid for aid, _ in automation_ids)
    for dup_id, count in sorted(id_counts.items()):
        if count > 1:
            locs = [loc for aid, loc in automation_ids if aid == dup_id]
            errors.append(f"[automation] Duplicate automation id `{dup_id}` in: {', '.join(locs)}")

    scripts_rel = Path("scripts.yaml")
    scripts_data = parsed_yaml.get(scripts_rel)
    if scripts_data is not None:
        if not isinstance(scripts_data, dict):
            errors.append("[script] `scripts.yaml` must contain a YAML mapping")
        else:
            stats["scripts"] = len(scripts_data)
            for sname, sdef in scripts_data.items():
                if not isinstance(sdef, dict):
                    errors.append(f"[script] Script `{sname}` in `scripts.yaml` is not a mapping")
                    continue
                use_bp = sdef.get("use_blueprint")
                if isinstance(use_bp, dict):
                    bp_path = use_bp.get("path")
                    if not bp_path or not (ha_dir / "blueprints" / "script" / str(bp_path)).is_file():
                        errors.append(
                            f"[blueprint] Script `{sname}` references missing blueprint "
                            f"`blueprints/script/{bp_path}`"
                        )
                elif "sequence" not in sdef:
                    errors.append(
                        f"[script] Script `{sname}` in `scripts.yaml` must define `sequence` or `use_blueprint`"
                    )

    # Non-blocking deprecation advisories (legacy HA syntax)
    legacy_service_count = 0
    legacy_data_tpl_count = 0
    for check_rel in [Path("automations.yaml"), Path("scripts.yaml")]:
        fp = ha_dir / check_rel
        if fp.is_file():
            txt = fp.read_text(encoding="utf-8")
            legacy_service_count += len(re.findall(r"(?m)^\s*-?\s*service:", txt))
            legacy_data_tpl_count += len(re.findall(r"(?m)^\s*(?:data_template|service_template):", txt))
    if legacy_service_count:
        warnings.append(
            f"[advisory] Found {legacy_service_count} legacy `service:` call(s) in automations/scripts "
            "(prefer modern `action:` syntax)"
        )
    if legacy_data_tpl_count:
        warnings.append(
            f"[advisory] Found {legacy_data_tpl_count} legacy `data_template:`/`service_template:` usage(s) "
            "(prefer `data:`/`action:`)"
        )

    # 6. Lovelace Dashboard JSON Validation
    dash_rows: list[tuple[str, int, str]] = []
    dash_dir = ha_dir / "dashboards"
    if dash_dir.is_dir():
        for jfile in sorted(dash_dir.glob("*.json")):
            stats["json_files"] += 1
            rel_str = jfile.relative_to(ha_dir).as_posix()
            try:
                jdata = json.loads(jfile.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                errors.append(f"[dashboard] Invalid JSON in `{rel_str}`: {exc}")
                dash_rows.append((rel_str, 0, "❌ Invalid JSON"))
                continue

            if not isinstance(jdata, dict) or not isinstance(jdata.get("views"), list):
                errors.append(f"[dashboard] `{rel_str}` must be a JSON object with a `views` list")
                dash_rows.append((rel_str, 0, "❌ Missing `views`"))
                continue

            walk_jinja(jdata, rel_str, skip_js=True)
            dash_rows.append((rel_str, len(jdata["views"]), "✅ Valid"))

    # Build Markdown Summary
    status_badge = "✅ Passed" if not errors else f"❌ Failed ({len(errors)} error(s))"
    md_lines = [
        f"### Home Assistant Static & Security Validation — {status_badge}",
        "",
        "| Metric | Count |",
        "| --- | ---: |",
        f"| Total Tracked Files | {stats['total_files']} |",
        f"| YAML Files Validated | {stats['yaml_files']} |",
        f"| Lovelace Dashboard JSONs | {stats['json_files']} |",
        f"| Custom Frontend Assets (`www/`) | {stats['www_files']} |",
        f"| Automations (`automations.yaml`) | {stats['automations']} |",
        f"| Scripts (`scripts.yaml`) | {stats['scripts']} |",
        f"| Blueprints | {stats['blueprints']} |",
        f"| Jinja2 Templates Parsed | {stats['templates_checked']} |",
        f"| ESPHome Device Configs | {stats['esphome_devices']} |",
        f"| Local-Only Includes (Stubbed in CI) | {stats['stubbed_local_includes']} |",
        "",
    ]

    if dash_rows:
        md_lines.extend(
            [
                "#### Dashboards",
                "| File | Views | Status |",
                "| --- | ---: | --- |",
            ]
        )
        for fname, vcount, st in dash_rows:
            md_lines.append(f"| `{fname}` | {vcount} | {st} |")
        md_lines.append("")

    if errors:
        md_lines.append("#### ❌ Errors")
        for err in errors:
            md_lines.append(f"- {err}")
        md_lines.append("")

    if warnings:
        md_lines.append("#### ⚠️ Advisories (non-blocking)")
        for warn in warnings:
            md_lines.append(f"- {warn}")
        md_lines.append("")

    summary_md = "\n".join(md_lines)
    print(summary_md)

    if summary_out is not None:
        summary_out.parent.mkdir(parents=True, exist_ok=True)
        summary_out.write_text(summary_md, encoding="utf-8")

    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as fh:
            fh.write(summary_md + "\n")

    return 1 if errors else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Home Assistant configuration")
    parser.add_argument(
        "--ha-dir",
        type=Path,
        default=Path("HomeAssistant"),
        help="Path to HomeAssistant directory (default: HomeAssistant)",
    )
    parser.add_argument(
        "--prepare-ha-dir",
        type=Path,
        default=None,
        help="Prepare an isolated staging directory with stubbed secrets/includes for check_config",
    )
    parser.add_argument(
        "--summary-out",
        type=Path,
        default=None,
        help="Optional file path to write Markdown validation summary",
    )
    args = parser.parse_args()

    if args.prepare_ha_dir is not None:
        prepare_ha_dir(args.ha_dir, args.prepare_ha_dir)
        return 0

    return validate(args.ha_dir, args.summary_out)


if __name__ == "__main__":
    sys.exit(main())
