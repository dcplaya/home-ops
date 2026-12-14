#!/usr/bin/env python3
"""Validate HomeAssistant/esphome/*.yaml device configurations with ESPHome.

Key features:
  - Auto-generates placeholder secrets.yaml for all !secret references
  - Rewrites remote `https://github.com/dcplaya/home-ops` package blocks to
    local `!include ../../ESPHomeConfigs/...` so PR edits to shared packages
    in ESPHomeConfigs/ are verified against real device configs before merge
  - Supports PR-scoped validation (changed device files + devices impacted by
    changed ESPHomeConfigs/ packages) or full validation (`--all`)
  - Emits a clean Markdown table to stdout, `--summary-out`, and $GITHUB_STEP_SUMMARY
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import subprocess
import sys
from pathlib import Path

SECRET_RE = re.compile(r"!secret\s+([A-Za-z0-9_-]+)")
LOCAL_REPO_URL = "https://github.com/dcplaya/home-ops"


def placeholder_value(name: str, dummy_key: str) -> str:
    lower = name.lower()
    if "encryption" in lower or "key" in lower:
        return dummy_key
    if "domain" in lower:
        return ".local"
    if "delay" in lower or "time" in lower:
        return "0s"
    if "power" in lower:
        return "0.1"
    if "gamma" in lower:
        return "1.0"
    return "ci-placeholder"


def find_local_repo_packages(text: str) -> list[str]:
    """Return list of ESPHomeConfigs/*.yaml paths referenced via dcplaya/home-ops."""
    if LOCAL_REPO_URL not in text:
        return []
    return sorted(set(re.findall(r"ESPHomeConfigs/[A-Za-z0-9_.-]+\.ya?ml", text)))


def rewrite_local_repo_packages(text: str, rel_prefix: str = "../..") -> tuple[str, bool]:
    """Rewrite dcplaya/home-ops remote package blocks to local !include directives."""
    if LOCAL_REPO_URL not in text:
        return text, False

    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    rewritten = False

    while i < len(lines):
        line = lines[i]
        # Detect a package child key line like `  mj_st01:` whose indented body contains LOCAL_REPO_URL
        key_match = re.match(r"^(\s+)([A-Za-z0-9_.-]+):\s*(?:#.*)?\r?\n?$", line)
        if key_match:
            indent = key_match.group(1)
            pkg_key = key_match.group(2)
            j = i + 1
            block: list[str] = []
            while j < len(lines):
                nxt = lines[j]
                if nxt.strip() == "" or nxt.lstrip().startswith("#"):
                    block.append(nxt)
                    j += 1
                    continue
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent > len(indent):
                    block.append(nxt)
                    j += 1
                else:
                    break

            block_str = "".join(block)
            if LOCAL_REPO_URL in block_str:
                pkg_files = re.findall(r"ESPHomeConfigs/[A-Za-z0-9_.-]+\.ya?ml", block_str)
                if pkg_files:
                    rewritten = True
                    if len(pkg_files) == 1:
                        out.append(f"{indent}{pkg_key}: !include {rel_prefix}/{pkg_files[0]}\n")
                    else:
                        for idx, pf in enumerate(pkg_files):
                            out.append(f"{indent}{pkg_key}_{idx}: !include {rel_prefix}/{pf}\n")
                    # Preserve trailing blank line if the original block ended with one
                    if block and block[-1].strip() == "":
                        out.append("\n")
                    i = j
                    continue

        out.append(line)
        i += 1

    return "".join(out), rewritten


def select_targets(
    esphome_dir: Path,
    changed_files: list[str],
    validate_all: bool,
) -> list[Path]:
    all_configs = sorted(
        p
        for p in esphome_dir.glob("*.yaml")
        if p.name != "secrets.yaml" and not p.name.startswith("_ci_")
    )
    if validate_all or not changed_files:
        return all_configs

    changed_set = {c.strip() for c in changed_files if c.strip()}
    selected: set[Path] = set()

    # 1. Directly changed device configs in HomeAssistant/esphome/
    for cfg in all_configs:
        if cfg.as_posix() in changed_set:
            selected.add(cfg)

    # 2. Devices impacted by changed shared packages in ESPHomeConfigs/
    changed_shared = {
        c for c in changed_set if c.startswith("ESPHomeConfigs/") and c.endswith((".yaml", ".yml"))
    }
    if changed_shared:
        for cfg in all_configs:
            refs = set(find_local_repo_packages(cfg.read_text(encoding="utf-8")))
            if refs & changed_shared:
                selected.add(cfg)

    # 3. If workflow/script itself changed with no specific device edits, check all local-repo devices
    if not selected:
        selected = {
            cfg for cfg in all_configs if LOCAL_REPO_URL in cfg.read_text(encoding="utf-8")
        }

    return sorted(selected)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate HomeAssistant/esphome device configs")
    parser.add_argument(
        "--esphome-dir",
        type=Path,
        default=Path("HomeAssistant/esphome"),
        help="Path to HomeAssistant/esphome directory",
    )
    parser.add_argument(
        "--base-sha",
        default="",
        help="PR base commit SHA to scope validation to changed/impacted devices",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Validate all device configs regardless of git diff",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print selected targets and rewritten local-include preview without invoking esphome",
    )
    parser.add_argument(
        "--summary-out",
        type=Path,
        default=None,
        help="Optional path to write Markdown summary",
    )
    args = parser.parse_args()

    esphome_dir: Path = args.esphome_dir
    if not esphome_dir.is_dir():
        print(f"ERROR: Directory not found: {esphome_dir}", file=sys.stderr)
        return 1

    changed_files: list[str] = []
    if args.base_sha and not args.all:
        diff_out = subprocess.check_output(
            ["git", "diff", "--name-only", f"{args.base_sha}...HEAD"],
            text=True,
        )
        changed_files = [line.strip() for line in diff_out.splitlines() if line.strip()]

    targets = select_targets(esphome_dir, changed_files, validate_all=args.all)
    if not targets:
        print("No HomeAssistant/esphome device configs matched for validation.")
        return 0

    repo_root = Path(__file__).resolve().parent.parent
    shared_dir = repo_root / "ESPHomeConfigs"
    rel_prefix = os.path.relpath(repo_root, esphome_dir.resolve()).replace("\\", "/")

    if args.dry_run:
        print(f"Selected {len(targets)} device config(s):")
        for cfg in targets:
            text = cfg.read_text(encoding="utf-8")
            _, rewritten = rewrite_local_repo_packages(text, rel_prefix=rel_prefix)
            mode = "local-PR-package" if rewritten else "upstream-package"
            print(f"  - {cfg.as_posix()} ({mode})")
        return 0

    dummy_key = base64.b64encode(os.urandom(32)).decode()
    secrets_path = esphome_dir / "secrets.yaml"
    temp_files: list[Path] = []
    rows: list[tuple[str, str, str]] = []
    failed = False

    try:
        # Generate placeholder secrets.yaml only if not already present locally
        if not secrets_path.exists():
            secret_keys: set[str] = set()
            scan_files = [
                cfg for cfg in sorted(esphome_dir.glob("*.yaml")) if not cfg.name.startswith("_ci_")
            ]
            if shared_dir.is_dir():
                scan_files.extend(sorted(shared_dir.glob("*.yaml")))
            for cfg in scan_files:
                secret_keys.update(SECRET_RE.findall(cfg.read_text(encoding="utf-8")))
            lines = [f'{k}: "{placeholder_value(k, dummy_key)}"\n' for k in sorted(secret_keys)]
            secrets_path.write_text("".join(lines), encoding="utf-8")
            temp_files.append(secrets_path)

        for cfg in targets:
            text = cfg.read_text(encoding="utf-8")
            rewritten_text, was_rewritten = rewrite_local_repo_packages(text, rel_prefix=rel_prefix)
            source_label = "Local PR (`ESPHomeConfigs/`)" if was_rewritten else "Upstream GitHub"

            if was_rewritten:
                target_path = esphome_dir / f"_ci_{cfg.name}"
                target_path.write_text(rewritten_text, encoding="utf-8")
                temp_files.append(target_path)
            else:
                target_path = cfg

            print(f"Validating {cfg.as_posix()} ({source_label})...", flush=True)
            res = subprocess.run(
                ["esphome", "config", str(target_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                failed = True
                print(res.stdout, file=sys.stderr, flush=True)
                rows.append((cfg.as_posix(), source_label, "❌ Fail"))
            else:
                rows.append((cfg.as_posix(), source_label, "✅ Pass"))
    finally:
        for tmp in temp_files:
            if tmp.exists():
                tmp.unlink()

    passed_count = sum(1 for _, _, st in rows if st.startswith("✅"))
    status_badge = "✅ Passed" if not failed else "❌ Failed"
    md_lines = [
        f"### Home Assistant ESPHome Device Validation — {status_badge} ({passed_count}/{len(rows)})",
        "",
        "| Device Config | Package Source | `esphome config` |",
        "| --- | --- | --- |",
    ]
    for cfg_str, src_lbl, st in rows:
        md_lines.append(f"| `{cfg_str}` | {src_lbl} | {st} |")
    md = "\n".join(md_lines) + "\n"
    print(md)

    if args.summary_out is not None:
        args.summary_out.parent.mkdir(parents=True, exist_ok=True)
        args.summary_out.write_text(md, encoding="utf-8")

    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as fh:
            fh.write(md)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
