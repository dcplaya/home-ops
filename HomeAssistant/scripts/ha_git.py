#!/usr/bin/env python3
"""
Home Assistant Bidirectional GitHub Sync Engine (Public Monorepo Safe)
======================================================================
Bridges /config <-> /config/.git_repo/<SUBDIR> (sparse-checkout of dcplaya/home-ops)
using a STRICT ALLOW-LIST + Pre-Flight Content Secret Scanner so secrets can NEVER
be committed to a public GitHub repository.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

# ---------------------------------------------------------------------------
# Configuration (overrideable via env vars for testing)
# ---------------------------------------------------------------------------
CONFIG_DIR = Path(os.environ.get("HA_CONFIG_DIR", "/config"))
REPO_DIR = Path(os.environ.get("HA_GIT_REPO_DIR", str(CONFIG_DIR / ".git_repo")))
SUBDIR = os.environ.get("HA_GIT_SUBDIR", "HomeAssistant").strip("/")
PRE_PULL_DIR = Path(
    os.environ.get("HA_GIT_PRE_PULL_DIR", str(CONFIG_DIR / ".git_pre_pull_backup"))
)
SSH_KEY = Path(
    os.environ.get("HA_GIT_SSH_KEY", str(CONFIG_DIR / ".ssh" / "ha_git_ed25519"))
)
KNOWN_HOSTS = Path(
    os.environ.get("HA_GIT_KNOWN_HOSTS", str(CONFIG_DIR / ".ssh" / "known_hosts"))
)
GIT_AUTHOR_NAME = os.environ.get("HA_GIT_AUTHOR_NAME", "Home Assistant")
GIT_AUTHOR_EMAIL = os.environ.get("HA_GIT_AUTHOR_EMAIL", "homeassistant@local")

# ESPHome YAMLs synced by default (esphome/secrets.yaml & .esphome/ are always blocked)
INCLUDE_ESPHOME = os.environ.get("HA_GIT_INCLUDE_ESPHOME", "true").lower() == "true"

# Export UI dashboards (.storage/lovelace.dashboard_*) as pretty JSON snapshots
# into HomeAssistant/dashboards/. Pulls never touch live .storage/ automatically;
# use the explicit `import_dashboards` action to apply Git HEAD dashboards into .storage/.
INCLUDE_DASHBOARDS = os.environ.get("HA_GIT_INCLUDE_DASHBOARDS", "true").lower() == "true"
DASHBOARD_FILE_RE = re.compile(r"^lovelace\.(dashboard_[A-Za-z0-9_-]+)$")
DASHBOARD_JSON_RE = re.compile(r"^(dashboard_[A-Za-z0-9_-]+)\.json$")

PROTECTED_BRANCHES = {"main", "master"}

# Strict ALLOW-LIST of files & folders that may EVER sync to the public repo
ALLOWED_ROOT_FILES: Set[str] = {
    "configuration.yaml",
    "automations.yaml",
    "scripts.yaml",
    "scenes.yaml",
    "www/ha-git-files-card.js",
    "www/plex-media-card.js",
}

ALLOWED_DIRS: Dict[str, Set[str]] = {
    "packages": {".yaml", ".yml"},
    "blueprints": {".yaml", ".yml"},
    "themes": {".yaml", ".yml"},
    "scripts": {".py", ".sh"},
    "lovelace": {".yaml", ".yml"},
}
if INCLUDE_ESPHOME:
    ALLOWED_DIRS["esphome"] = {".yaml", ".yml"}

# Defense-in-depth DENY-LIST (blocks matching filenames even inside allowed dirs)
DENIED_NAME_SUBSTRINGS = (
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
)
DENIED_EXTENSIONS = {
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

# Pre-flight content secret scanner patterns (literals split so this script passes its own scan)
SECRET_CONTENT_PATTERNS: List[Tuple[str, re.Pattern]] = [
    (
        "private_key_block",
        re.compile(r"-----BEGIN [A-Z0-9 ]*" + r"PRIVATE KEY-----"),
    ),
    ("github_pat", re.compile(r"\b(ghp_" + r"[A-Za-z0-9]{20,}|github_pat_" + r"[A-Za-z0-9_]{20,})\b")),
    ("google_api_key", re.compile(r"\bAIza" + r"[0-9A-Za-z_-]{35}\b")),
    ("openai_api_key", re.compile(r"\bsk-" + r"[A-Za-z0-9]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-" + r"[0-9A-Za-z-]{10,}\b")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}\b")),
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
]

BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,79}$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def build_git_env() -> Dict[str, str]:
    env = os.environ.copy()
    if SSH_KEY.exists():
        ssh_cmd = (
            f"ssh -i {SSH_KEY} -o UserKnownHostsFile={KNOWN_HOSTS} "
            f"-o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -o BatchMode=yes"
        )
        env["GIT_SSH_COMMAND"] = ssh_cmd
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_git(
    args: List[str], check: bool = False, cwd: Optional[Path] = None
) -> subprocess.CompletedProcess:
    cmd = [
        "git",
        "-c",
        f"safe.directory={REPO_DIR}",
        "-c",
        f"user.name={GIT_AUTHOR_NAME}",
        "-c",
        f"user.email={GIT_AUTHOR_EMAIL}",
    ] + args
    return subprocess.run(
        cmd,
        cwd=str(cwd or REPO_DIR),
        env=build_git_env(),
        capture_output=True,
        text=True,
        check=check,
        timeout=90,
    )


def is_path_denied(rel_path: Path) -> bool:
    if rel_path.suffix.lower() in DENIED_EXTENSIONS:
        return True
    lower_str = rel_path.as_posix().lower()
    for part in rel_path.parts:
        lp = part.lower()
        for bad in DENIED_NAME_SUBSTRINGS:
            if bad in lp:
                return True
    for bad in DENIED_NAME_SUBSTRINGS:
        if bad in lower_str:
            return True
    return False


def collect_allowed_files(base_dir: Path) -> Dict[Path, Path]:
    """Return mapping of {relative_path: absolute_path} for strictly allow-listed files."""
    found: Dict[Path, Path] = {}
    if not base_dir.exists():
        return found

    for fname in sorted(ALLOWED_ROOT_FILES):
        p = base_dir / fname
        rel = Path(fname)
        if p.is_file() and not p.is_symlink() and not is_path_denied(rel):
            found[rel] = p

    for dname, exts in sorted(ALLOWED_DIRS.items()):
        dpath = base_dir / dname
        if not dpath.is_dir():
            continue
        for root, dirs, files in os.walk(dpath):
            # Prune denied subdirectories early
            dirs[:] = [
                d
                for d in sorted(dirs)
                if not d.startswith(".")
                and not is_path_denied(Path(root, d).relative_to(base_dir))
            ]
            for fn in sorted(files):
                fp = Path(root) / fn
                if fp.is_symlink() or not fp.is_file():
                    continue
                if fp.suffix.lower() not in exts:
                    continue
                rel = fp.relative_to(base_dir)
                if is_path_denied(rel):
                    continue
                found[rel] = fp
    return found


def sync_dir(src_root: Path, dst_root: Path) -> None:
    """Mirror strictly allow-listed files from src_root -> dst_root (deleting removed allow-listed files)."""
    dst_root.mkdir(parents=True, exist_ok=True)
    src_files = collect_allowed_files(src_root)
    dst_files = collect_allowed_files(dst_root)

    # Copy added/modified files
    for rel, src_path in src_files.items():
        dst_path = dst_root / rel
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if dst_path.exists():
            try:
                if src_path.read_bytes() == dst_path.read_bytes():
                    continue
            except OSError:
                pass
        shutil.copy2(src_path, dst_path)

    # Remove allow-listed files that no longer exist in src_root
    for rel, dst_path in dst_files.items():
        if rel not in src_files and dst_path.exists():
            dst_path.unlink()


def scan_for_secrets(subdir_root: Path) -> List[str]:
    """Scan all files inside subdir_root for denied filenames or secret-like content."""
    findings: List[str] = []
    if not subdir_root.exists():
        return findings

    for root, dirs, files in os.walk(subdir_root):
        dirs[:] = [d for d in sorted(dirs) if d != ".git"]
        for fn in sorted(files):
            fp = Path(root) / fn
            rel = fp.relative_to(subdir_root)
            if is_path_denied(rel):
                findings.append(f"{rel.as_posix()} [denied_filename]")
                continue
            try:
                text = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                for rule_name, pat in SECRET_CONTENT_PATTERNS:
                    if pat.search(line):
                        findings.append(f"{rel.as_posix()}:{lineno} [{rule_name}]")
                        break
    return findings


def scan_staged_blobs(staged_paths: List[str]) -> List[str]:
    """Scan the exact staged Git blobs (and filenames) before committing to a public repo."""
    findings: List[str] = []
    for git_path in staged_paths:
        if not git_path.startswith(f"{SUBDIR}/"):
            findings.append(f"{git_path} [outside_allow_list]")
            continue
        rel = Path(git_path[len(SUBDIR) + 1 :])
        if is_path_denied(rel):
            findings.append(f"{rel.as_posix()} [denied_filename]")
            continue
        # Skip deleted files (no blob in index)
        blob_res = run_git(["show", f":{git_path}"])
        if blob_res.returncode != 0:
            continue
        for lineno, line in enumerate(blob_res.stdout.splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for rule_name, pat in SECRET_CONTENT_PATTERNS:
                if pat.search(line):
                    findings.append(f"{rel.as_posix()}:{lineno} [{rule_name}]")
                    break
    return findings


def parse_porcelain_changes() -> Tuple[List[str], List[str], List[str], List[str]]:
    """
    Returns (all_lines, staged_rel_paths, unstaged_rel_paths, picker_options).
    Paths in staged/unstaged/picker omit the leading '<SUBDIR>/' prefix for readability.
    """
    res = run_git(["status", "--porcelain", "-uall", "--", SUBDIR])
    all_lines: List[str] = []
    staged: List[str] = []
    unstaged: List[str] = []
    prefix = f"{SUBDIR}/"

    if res.returncode == 0:
        for raw in res.stdout.splitlines():
            if len(raw) < 4:
                continue
            x, y = raw[0], raw[1]
            path_part = raw[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            path_part = path_part.strip('"')
            all_lines.append(raw.rstrip())
            rel = path_part[len(prefix) :] if path_part.startswith(prefix) else path_part
            if x not in (" ", "?"):
                staged.append(rel)
            if y != " " or x == "?":
                unstaged.append(rel)

    staged_set = set(staged)
    all_rel = sorted(set(staged) | set(unstaged))

    # Build folder shortcuts when a folder has 2+ changed files
    folder_counts: Dict[str, int] = {}
    for p in all_rel:
        if "/" in p:
            top = p.split("/", 1)[0]
            folder_counts[top] = folder_counts.get(top, 0) + 1

    picker_options: List[str] = []
    for folder, cnt in sorted(folder_counts.items()):
        if cnt >= 2:
            folder_files = [p for p in all_rel if p.startswith(f"{folder}/")]
            all_staged = all(p in staged_set for p in folder_files)
            mark = "[x]" if all_staged else "[ ]"
            picker_options.append(f"{mark} DIR: {folder}/ ({cnt})")

    for p in all_rel[:120]:
        mark = "[x]" if p in staged_set else "[ ]"
        picker_options.append(f"{mark} {p}")

    if not picker_options:
        picker_options = ["(no changed files)"]

    return all_lines, sorted(set(staged)), sorted(set(unstaged)), picker_options


def normalize_branch_name(name: str) -> str:
    cleaned = name.strip()
    for prefix in ("refs/remotes/origin/", "refs/heads/", "origin/"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    return cleaned.strip()


def validate_branch_name(name: str) -> Optional[str]:
    if not name:
        return "Branch name cannot be empty."
    if not BRANCH_NAME_RE.match(name):
        return "Invalid branch name. Use only letters, numbers, '.', '_', '/', '-'."
    if (
        ".." in name
        or name.endswith("/")
        or name.endswith(".")
        or name.endswith(".lock")
        or "//" in name
        or "@{" in name
    ):
        return f"Unsafe or invalid Git branch name: '{name}'."
    return None


def get_git_identity() -> Tuple[str, str, str, str]:
    """Return (user_name, user_email, remote_url, ssh_public_key) safely."""
    pub_path = Path(str(SSH_KEY) + ".pub")
    if pub_path.is_file():
        ssh_pub = pub_path.read_text(encoding="utf-8", errors="ignore").strip()
    else:
        ssh_pub = f"Not found at {pub_path} (run Step 1 in SETUP.md)"

    name = GIT_AUTHOR_NAME
    email = GIT_AUTHOR_EMAIL
    remote_url = "not configured"
    if (REPO_DIR / ".git").exists():
        n_res = run_git(["config", "--get", "user.name"])
        if n_res.returncode == 0 and n_res.stdout.strip():
            name = n_res.stdout.strip()
        e_res = run_git(["config", "--get", "user.email"])
        if e_res.returncode == 0 and e_res.stdout.strip():
            email = e_res.stdout.strip()
        r_res = run_git(["remote", "get-url", "origin"])
        if r_res.returncode == 0 and r_res.stdout.strip():
            remote_url = r_res.stdout.strip()
    return name, email, remote_url, ssh_pub


def get_status_snapshot(action: str, ok: bool, last_output: str) -> Dict:
    repo_subdir = REPO_DIR / SUBDIR
    git_user_name, git_user_email, remote_url, ssh_public_key = get_git_identity()
    if not (REPO_DIR / ".git").exists():
        return {
            "ok": False,
            "status": "not_initialized",
            "branch": "none",
            "branches": ["main"],
            "ahead": 0,
            "behind": 0,
            "changed_count": 0,
            "changed_files": [],
            "staged_count": 0,
            "staged_files": [],
            "unstaged_count": 0,
            "unstaged_files": [],
            "file_picker_options": ["(no changed files)"],
            "diff_stat": "",
            "recent_commits": [],
            "stash_count": 0,
            "git_user_name": git_user_name,
            "git_user_email": git_user_email,
            "remote_url": remote_url,
            "ssh_public_key": ssh_public_key,
            "last_action": action,
            "last_output": last_output or f"Git repo not initialized at {REPO_DIR}. Follow SETUP.md.",
        }

    # Current branch
    br_res = run_git(["rev-parse", "--abbrev-ref", "HEAD"])
    branch = br_res.stdout.strip() if br_res.returncode == 0 else "unknown"

    # Branches: main/master first, then local branches, then most-recently-updated remote branches
    branches_ordered: List[str] = []
    seen_b: Set[str] = set()

    def _add_branch(bname: str) -> None:
        if bname and bname not in ("HEAD", "unknown") and bname not in seen_b:
            seen_b.add(bname)
            branches_ordered.append(bname)

    for primary in ("main", "master"):
        if run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{primary}"]).returncode == 0 or (
            run_git(["show-ref", "--verify", "--quiet", f"refs/remotes/origin/{primary}"]).returncode == 0
        ):
            _add_branch(primary)
    _add_branch(branch)

    loc_res = run_git(["for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/heads"])
    if loc_res.returncode == 0:
        for line in loc_res.stdout.splitlines():
            _add_branch(line.strip())

    rem_res = run_git(["for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/remotes/origin"])
    if rem_res.returncode == 0:
        for line in rem_res.stdout.splitlines():
            b = line.strip()
            if b.startswith("origin/"):
                b = b[len("origin/") :]
            _add_branch(b)

    branches = branches_ordered or ["main"]

    # Ahead / behind vs upstream (if upstream exists)
    ahead, behind = 0, 0
    ab_res = run_git(["rev-list", "--left-right", "--count", f"origin/{branch}...HEAD"])
    if ab_res.returncode == 0:
        parts = ab_res.stdout.strip().split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            behind, ahead = int(parts[0]), int(parts[1])

    # Changed / staged / unstaged files scoped to SUBDIR
    changed_files, staged_files, unstaged_files, file_picker_options = parse_porcelain_changes()

    # Diff stat scoped to SUBDIR (combine staged + unstaged summary)
    ds_res = run_git(["diff", "--stat", "HEAD", "--", SUBDIR])
    if ds_res.returncode != 0:
        ds_res = run_git(["diff", "--stat", "--", SUBDIR])
    diff_stat = ds_res.stdout.strip()[:1800] if ds_res.returncode == 0 else ""

    # Recent commits touching SUBDIR (fallback to branch commits if SUBDIR has none yet)
    log_res = run_git(
        ["log", "-n", "8", "--pretty=format:%h|%cr|%s", "--", SUBDIR]
    )
    if log_res.returncode != 0 or not log_res.stdout.strip():
        log_res = run_git(["log", "-n", "8", "--pretty=format:%h|%cr|%s"])
    recent_commits: List[str] = []
    if log_res.returncode == 0:
        for line in log_res.stdout.splitlines():
            if line.strip():
                recent_commits.append(line.strip())

    # Stash count
    stash_res = run_git(["stash", "list"])
    stash_count = (
        len([l for l in stash_res.stdout.splitlines() if l.strip()])
        if stash_res.returncode == 0
        else 0
    )

    # Overall status label
    if not ok:
        status = "error"
    elif changed_files:
        status = "dirty"
    elif ahead > 0 and behind > 0:
        status = "diverged"
    elif behind > 0:
        status = "behind"
    elif ahead > 0:
        status = "ahead"
    else:
        status = "clean"

    return {
        "ok": ok,
        "status": status,
        "branch": branch,
        "branches": branches[:150],
        "ahead": ahead,
        "behind": behind,
        "changed_count": len(changed_files),
        "changed_files": changed_files[:120],
        "staged_count": len(staged_files),
        "staged_files": staged_files[:120],
        "unstaged_count": len(unstaged_files),
        "unstaged_files": unstaged_files[:120],
        "file_picker_options": file_picker_options[:140],
        "diff_stat": diff_stat,
        "recent_commits": recent_commits,
        "stash_count": stash_count,
        "git_user_name": git_user_name,
        "git_user_email": git_user_email,
        "remote_url": remote_url,
        "ssh_public_key": ssh_public_key,
        "last_action": action,
        "last_output": last_output.strip()[:2500],
    }


def export_ui_dashboards(config_root: Path, repo_subdir: Path) -> None:
    """One-way export of .storage/lovelace.dashboard_* -> <repo_subdir>/dashboards/<name>.json."""
    if not INCLUDE_DASHBOARDS:
        return
    storage_dir = config_root / ".storage"
    out_dir = repo_subdir / "dashboards"
    if not storage_dir.is_dir():
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    exported: Set[str] = set()
    for entry in sorted(storage_dir.iterdir()):
        if not entry.is_file() or entry.is_symlink():
            continue
        m = DASHBOARD_FILE_RE.match(entry.name)
        if not m:
            continue
        dash_name = m.group(1)
        out_name = f"{dash_name}.json"
        if is_path_denied(Path("dashboards") / out_name):
            continue
        try:
            raw = json.loads(entry.read_text(encoding="utf-8"))
            cfg_payload = raw.get("data", {}).get("config", raw)
            formatted = json.dumps(cfg_payload, indent=2, sort_keys=True) + "\n"
        except (OSError, json.JSONDecodeError):
            continue
        dst = out_dir / out_name
        exported.add(out_name)
        if dst.exists():
            try:
                if dst.read_text(encoding="utf-8") == formatted:
                    continue
            except OSError:
                pass
        dst.write_text(formatted, encoding="utf-8")

    # Remove dashboard snapshots that no longer exist in .storage
    for existing in sorted(out_dir.glob("*.json")):
        if existing.name not in exported:
            existing.unlink()


def import_ui_dashboards(
    config_root: Path,
    repo_subdir: Path,
    target_filter: str = "",
) -> Tuple[bool, str]:
    """
    Explicitly import committed dashboards (`<SUBDIR>/dashboards/dashboard_*.json`
    from Git HEAD) into live `<config_root>/.storage/lovelace.dashboard_*`.

    Safety guarantees:
    - Reads strictly from Git HEAD (never stale working-tree exports).
    - Only updates existing `.storage/lovelace.dashboard_*` files matching
      DASHBOARD_JSON_RE (never creates arbitrary `.storage/` files or touches auth).
    - Validates JSON is an object with a `views` list before writing.
    - Preserves the `.storage` envelope (`version`, `minor_version`, `key`, sibling `data` keys).
    - Backs up each modified `.storage` file into `PRE_PULL_DIR/.storage_dashboards/`
      so `rollback` can restore them.
    - Writes atomically via temp file + `os.replace`.
    """
    if not INCLUDE_DASHBOARDS:
        return False, "Dashboard sync is disabled (HA_GIT_INCLUDE_DASHBOARDS=false)."

    storage_dir = config_root / ".storage"
    if not storage_dir.is_dir():
        return False, f"Home Assistant storage directory not found at {storage_dir}."

    # Optional single-dashboard filter (accepts 'dashboard_home' or 'dashboard_home.json')
    requested_name = ""
    if target_filter:
        cleaned = target_filter.strip().lstrip("/")
        if cleaned.startswith(f"{SUBDIR}/dashboards/"):
            cleaned = cleaned[len(f"{SUBDIR}/dashboards/") :]
        elif cleaned.startswith("dashboards/"):
            cleaned = cleaned[len("dashboards/") :]
        if not cleaned.endswith(".json"):
            cleaned = f"{cleaned}.json"
        m_req = DASHBOARD_JSON_RE.match(cleaned)
        if not m_req or is_path_denied(Path("dashboards") / cleaned):
            return False, f"Invalid dashboard target: '{target_filter}'."
        requested_name = m_req.group(1)

    dash_git_dir = f"{SUBDIR}/dashboards"
    ls_res = run_git(["ls-tree", "--name-only", "HEAD", "--", f"{dash_git_dir}/"])
    if ls_res.returncode != 0:
        return False, f"Failed to list dashboards in Git HEAD:\n{(ls_res.stderr or ls_res.stdout).strip()}"

    candidates: List[Tuple[str, str]] = []
    for raw_path in sorted(ls_res.stdout.splitlines()):
        git_path = raw_path.strip()
        if not git_path:
            continue
        fname = Path(git_path).name
        m = DASHBOARD_JSON_RE.match(fname)
        if not m:
            continue
        dash_name = m.group(1)
        if is_path_denied(Path("dashboards") / fname):
            continue
        if requested_name and dash_name != requested_name:
            continue
        candidates.append((dash_name, git_path))

    if not candidates:
        if requested_name:
            return False, f"Dashboard '{requested_name}.json' not found in Git HEAD under {dash_git_dir}/."
        return False, f"No dashboard_*.json files found in Git HEAD under {dash_git_dir}/."

    backup_dir = PRE_PULL_DIR / ".storage_dashboards"
    updated: List[str] = []
    unchanged: List[str] = []
    skipped_missing: List[str] = []
    errors: List[str] = []

    for dash_name, git_path in candidates:
        storage_file = storage_dir / f"lovelace.{dash_name}"
        if not storage_file.is_file() or storage_file.is_symlink():
            skipped_missing.append(dash_name)
            continue

        blob_res = run_git(["show", f"HEAD:{git_path}"])
        if blob_res.returncode != 0:
            errors.append(f"{dash_name}: git show failed")
            continue

        try:
            new_cfg = json.loads(blob_res.stdout)
        except json.JSONDecodeError as exc:
            errors.append(f"{dash_name}: invalid JSON in Git HEAD ({exc})")
            continue

        if not isinstance(new_cfg, dict) or not isinstance(new_cfg.get("views"), list):
            errors.append(f"{dash_name}: expected JSON object with a 'views' list")
            continue

        try:
            existing_raw = json.loads(storage_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{dash_name}: failed reading live storage file ({exc})")
            continue

        if not isinstance(existing_raw, dict):
            errors.append(f"{dash_name}: unexpected live storage format")
            continue

        existing_data = existing_raw.get("data")
        if isinstance(existing_data, dict) and "config" in existing_data:
            if existing_data.get("config") == new_cfg:
                unchanged.append(dash_name)
                continue
            new_envelope = dict(existing_raw)
            new_data = dict(existing_data)
            new_data["config"] = new_cfg
            new_envelope["data"] = new_data
        else:
            if existing_raw == new_cfg:
                unchanged.append(dash_name)
                continue
            new_envelope = {
                "version": existing_raw.get("version", 1),
                "minor_version": existing_raw.get("minor_version", 1),
                "key": existing_raw.get("key", f"lovelace.{dash_name}"),
                "data": {"config": new_cfg},
            }

        # Backup live .storage dashboard before writing
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(storage_file, backup_dir / storage_file.name)

        # Atomic write to .storage
        payload = json.dumps(new_envelope, indent=2, ensure_ascii=False) + "\n"
        tmp_path = storage_dir / f".{storage_file.name}.ha_git.tmp"
        try:
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, storage_file)
        except OSError as exc:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            errors.append(f"{dash_name}: write failed ({exc})")
            continue

        updated.append(dash_name)

    # Re-export so repo working tree stays cleanly aligned with live .storage
    export_ui_dashboards(config_root, repo_subdir)
    bumped_resources = refresh_lovelace_resource_versions(config_root)

    if errors:
        return False, "Dashboard import errors:\n  - " + "\n  - ".join(errors)

    parts: List[str] = []
    if updated:
        parts.append(
            f"Imported {len(updated)} dashboard(s) from Git HEAD into .storage/ "
            f"({', '.join(updated)}). Previous copies backed up; restart HA to apply."
        )
    if unchanged:
        parts.append(f"Already up to date: {', '.join(unchanged)}.")
    if skipped_missing:
        parts.append(
            f"Skipped (not registered in .storage/): {', '.join(skipped_missing)}."
        )
    if bumped_resources:
        parts.append(
            f"Updated Lovelace resource cache-buster for {', '.join(bumped_resources)} (restart HA to apply)."
        )
    if not parts:
        parts.append("No dashboards were updated.")
    return True, " ".join(parts)


def refresh_lovelace_resource_versions(config_root: Path) -> List[str]:
    """
    Update `?v=<sha8>` cache-busting query params in `<config_root>/.storage/lovelace_resources`
    for allow-listed `www/*.js` files synced from Git so browsers and HA Companion apps
    fetch updated custom cards instead of serving stale cached JS.

    Safety guarantees:
    - Only updates `.storage/lovelace_resources` if it already exists as a regular non-symlink file.
    - Only modifies items whose URL path maps strictly to `/local/<file>` for allow-listed `www/` files.
    - Preserves all other resources, query params, and the `.storage` envelope.
    - Writes atomically via temp file + `os.replace`.
    """
    storage_dir = config_root / ".storage"
    res_file = storage_dir / "lovelace_resources"
    if not res_file.is_file() or res_file.is_symlink():
        return []

    allowed_www: Dict[str, str] = {}
    for rel in sorted(ALLOWED_ROOT_FILES):
        if not rel.startswith("www/"):
            continue
        fname = rel[len("www/") :]
        if "/" in fname or not fname:
            continue
        local_file = config_root / "www" / fname
        if not local_file.is_file() or local_file.is_symlink():
            continue
        try:
            digest = hashlib.sha256(local_file.read_bytes()).hexdigest()[:8]
        except OSError:
            continue
        allowed_www[f"/local/{fname}"] = digest

    if not allowed_www:
        return []

    try:
        envelope = json.loads(res_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    if not isinstance(envelope, dict):
        return []
    data = envelope.get("data")
    if not isinstance(data, dict):
        return []
    items = data.get("items")
    if not isinstance(items, list):
        return []

    updated_files: List[str] = []
    changed = False
    new_items: List[object] = []

    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            new_items.append(item)
            continue
        raw_url = item["url"]
        parsed = urllib.parse.urlsplit(raw_url)
        if parsed.scheme or parsed.netloc or parsed.path not in allowed_www:
            new_items.append(item)
            continue

        digest = allowed_www[parsed.path]
        q_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        new_q: List[Tuple[str, str]] = []
        replaced_v = False
        for k, v in q_pairs:
            if k == "v":
                if not replaced_v:
                    new_q.append(("v", digest))
                    replaced_v = True
            else:
                new_q.append((k, v))
        if not replaced_v:
            new_q.append(("v", digest))

        new_url = urllib.parse.urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                urllib.parse.urlencode(new_q),
                parsed.fragment,
            )
        )
        if new_url != raw_url:
            item_copy = dict(item)
            item_copy["url"] = new_url
            new_items.append(item_copy)
            changed = True
            fname = parsed.path[len("/local/") :]
            if fname not in updated_files:
                updated_files.append(fname)
        else:
            new_items.append(item)

    if not changed:
        return []

    new_envelope = dict(envelope)
    new_data = dict(data)
    new_data["items"] = new_items
    new_envelope["data"] = new_data

    payload = json.dumps(new_envelope, indent=2, ensure_ascii=False) + "\n"
    tmp_path = storage_dir / ".lovelace_resources.ha_git.tmp"
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, res_file)
    except OSError:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return []

    return updated_files


def restore_dashboard_backups(config_root: Path) -> List[str]:
    """Restore any `.storage/lovelace.dashboard_*` backups captured before dashboard import."""
    backup_dir = PRE_PULL_DIR / ".storage_dashboards"
    storage_dir = config_root / ".storage"
    restored: List[str] = []
    if not backup_dir.is_dir() or not storage_dir.is_dir():
        return restored
    for entry in sorted(backup_dir.iterdir()):
        if not entry.is_file() or entry.is_symlink():
            continue
        m = DASHBOARD_FILE_RE.match(entry.name)
        if not m:
            continue
        target = storage_dir / entry.name
        tmp_path = storage_dir / f".{entry.name}.ha_git.tmp"
        shutil.copy2(entry, tmp_path)
        os.replace(tmp_path, target)
        restored.append(m.group(1))
    return restored


def sync_config_to_repo(include_dashboards: bool = True) -> None:
    repo_subdir = REPO_DIR / SUBDIR
    sync_dir(CONFIG_DIR, repo_subdir)
    if include_dashboards:
        export_ui_dashboards(CONFIG_DIR, repo_subdir)


def reset_dashboard_exports_to_head() -> None:
    """Reset one-way dashboard exports in repo subdir to HEAD so git pull/checkout stays clean."""
    dash_rel = f"{SUBDIR}/dashboards"
    run_git(["checkout", "HEAD", "--", dash_rel])
    run_git(["clean", "-fd", "--", dash_rel])


def has_local_changes(include_dashboards: bool = True) -> List[str]:
    sync_config_to_repo(include_dashboards=include_dashboards)
    if not include_dashboards:
        reset_dashboard_exports_to_head()
    res = run_git(["status", "--porcelain", "-uall", "--", SUBDIR])
    return [l.rstrip() for l in res.stdout.splitlines() if l.strip()] if res.returncode == 0 else []


def create_pre_pull_snapshot() -> None:
    if PRE_PULL_DIR.exists():
        shutil.rmtree(PRE_PULL_DIR)
    sync_dir(CONFIG_DIR, PRE_PULL_DIR)
    run_git(["tag", "-f", "pre-pull-backup", "HEAD"])


def checkout_branch(target: str) -> Tuple[bool, str]:
    target = normalize_branch_name(target)
    err = validate_branch_name(target)
    if err:
        return False, err

    # Check if local branch exists
    has_local = run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{target}"]).returncode == 0
    if has_local:
        res = run_git(["checkout", target])
    else:
        # Check if remote origin/<target> exists
        has_remote = (
            run_git(["show-ref", "--verify", "--quiet", f"refs/remotes/origin/{target}"]).returncode
            == 0
        )
        if not has_remote:
            return False, f"Branch '{target}' does not exist locally or on origin."
        res = run_git(["checkout", "-b", target, "--track", f"origin/{target}"])

    if res.returncode != 0:
        return False, f"Checkout failed: {(res.stderr or res.stdout).strip()}"
    return True, f"Checked out branch '{target}'."


# ---------------------------------------------------------------------------
# Action Handlers
# ---------------------------------------------------------------------------
def handle_status() -> Dict:
    changes = has_local_changes()
    msg = (
        f"Status refreshed ({len(changes)} local change(s))."
        if changes
        else "Status refreshed (working tree clean)."
    )
    return get_status_snapshot("status", True, msg)


def handle_fetch() -> Dict:
    res = run_git(["fetch", "--prune", "origin"])
    if res.returncode != 0:
        return get_status_snapshot(
            "fetch", False, f"git fetch failed:\n{(res.stderr or res.stdout).strip()}"
        )
    changes = has_local_changes()
    msg = f"Fetched origin successfully ({len(changes)} local change(s))."
    return get_status_snapshot("fetch", True, msg)


def handle_pull(target_branch: str) -> Dict:
    changes = has_local_changes(include_dashboards=False)
    if changes:
        sync_config_to_repo(include_dashboards=True)
        return get_status_snapshot(
            "pull",
            False,
            f"Blocked pull: {len(changes)} uncommitted local file(s) detected. "
            f"Commit & Push or Stash Local Changes first.",
        )

    fetch_res = run_git(["fetch", "--prune", "origin"])
    if fetch_res.returncode != 0:
        sync_config_to_repo(include_dashboards=True)
        return get_status_snapshot(
            "pull", False, f"git fetch failed:\n{(fetch_res.stderr or fetch_res.stdout).strip()}"
        )

    cur_branch = run_git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    branch = normalize_branch_name(target_branch) if target_branch else cur_branch

    create_pre_pull_snapshot()

    if branch != cur_branch:
        ok, co_msg = checkout_branch(branch)
        if not ok:
            sync_config_to_repo(include_dashboards=True)
            return get_status_snapshot("pull", False, co_msg)

    pull_res = run_git(["pull", "--ff-only", "origin", branch])
    if pull_res.returncode != 0:
        sync_config_to_repo(include_dashboards=True)
        return get_status_snapshot(
            "pull",
            False,
            f"Fast-forward pull failed on '{branch}' (branch may have diverged):\n"
            f"{(pull_res.stderr or pull_res.stdout).strip()}",
        )

    repo_subdir = REPO_DIR / SUBDIR
    if repo_subdir.exists():
        sync_dir(repo_subdir, CONFIG_DIR)
    bumped_resources = refresh_lovelace_resource_versions(CONFIG_DIR)
    export_ui_dashboards(CONFIG_DIR, repo_subdir)

    out = (pull_res.stdout or pull_res.stderr or "Pulled successfully.").strip()
    res_note = (
        f"\nBumped Lovelace resource cache-buster for {', '.join(bumped_resources)} (restart HA to apply)."
        if bumped_resources
        else ""
    )
    return get_status_snapshot(
        "pull",
        True,
        f"Pulled '{branch}' and synced {SUBDIR}/ -> /config.\n{out}\n"
        f"(Saved pre-pull rollback snapshot; live .storage dashboards preserved.){res_note}",
    )


def handle_checkout(target_branch: str) -> Dict:
    target_branch = normalize_branch_name(target_branch)
    if not target_branch:
        return get_status_snapshot("checkout", False, "No target branch specified.")
    changes = has_local_changes(include_dashboards=False)
    if changes:
        sync_config_to_repo(include_dashboards=True)
        return get_status_snapshot(
            "checkout",
            False,
            f"Blocked branch switch: {len(changes)} uncommitted local file(s). "
            f"Commit & Push or Stash Local Changes first.",
        )

    run_git(["fetch", "--prune", "origin"])
    create_pre_pull_snapshot()
    ok, msg = checkout_branch(target_branch)
    if not ok:
        sync_config_to_repo(include_dashboards=True)
        return get_status_snapshot("checkout", False, msg)

    repo_subdir = REPO_DIR / SUBDIR
    if repo_subdir.exists():
        sync_dir(repo_subdir, CONFIG_DIR)
    bumped_resources = refresh_lovelace_resource_versions(CONFIG_DIR)
    export_ui_dashboards(CONFIG_DIR, repo_subdir)
    res_note = (
        f" Bumped Lovelace resource cache-buster for {', '.join(bumped_resources)} (restart HA to apply)."
        if bumped_resources
        else ""
    )
    return get_status_snapshot(
        "checkout",
        True,
        f"{msg} Synced {SUBDIR}/ -> /config (saved pre-pull rollback snapshot).{res_note}",
    )


def handle_create_branch(new_branch: str) -> Dict:
    err = validate_branch_name(new_branch)
    if err:
        return get_status_snapshot("create_branch", False, err)

    # Mirror local edits first so they carry over onto the new branch
    sync_config_to_repo(include_dashboards=True)
    res = run_git(["checkout", "-b", new_branch])
    if res.returncode != 0:
        return get_status_snapshot(
            "create_branch",
            False,
            f"Failed to create branch '{new_branch}': {(res.stderr or res.stdout).strip()}",
        )
    return get_status_snapshot(
        "create_branch", True, f"Created and switched to branch '{new_branch}'."
    )


def handle_stage_all() -> Dict:
    sync_config_to_repo(include_dashboards=True)
    res = run_git(["add", "-A", "--", SUBDIR])
    if res.returncode != 0:
        return get_status_snapshot("stage_all", False, f"git add failed:\n{(res.stderr or res.stdout).strip()}")
    _, staged, _, _ = parse_porcelain_changes()
    return get_status_snapshot("stage_all", True, f"Selected (staged) all {len(staged)} changed file(s).")


def handle_unstage_all() -> Dict:
    sync_config_to_repo(include_dashboards=True)
    run_git(["reset", "HEAD", "--", SUBDIR])
    return get_status_snapshot("unstage_all", True, "Cleared all staged file selections.")


def handle_toggle_stage(selection: str) -> Dict:
    sync_config_to_repo(include_dashboards=True)
    raw = selection.strip()
    if not raw or raw == "(no changed files)":
        return get_status_snapshot("toggle_stage", False, "No file selected in picker.")

    is_currently_staged = raw.startswith("[x]")
    cleaned = re.sub(r"^\[[x ]\]\s*", "", raw).strip()

    is_dir_entry = False
    if cleaned.startswith("DIR:"):
        is_dir_entry = True
        cleaned = cleaned[len("DIR:") :].strip()
        cleaned = re.sub(r"\s*\(\d+\)\s*$", "", cleaned).strip().rstrip("/")

    rel_path = Path(cleaned)
    if ".." in rel_path.parts or rel_path.is_absolute() or not cleaned:
        return get_status_snapshot("toggle_stage", False, f"Invalid file path: '{cleaned}'.")
    if is_path_denied(rel_path):
        return get_status_snapshot("toggle_stage", False, f"Blocked denied path: '{cleaned}'.")

    git_target = f"{SUBDIR}/{rel_path.as_posix()}"
    if is_currently_staged:
        res = run_git(["reset", "HEAD", "--", git_target])
        verb = "Unstaged"
    else:
        res = run_git(["add", "-A", "--", git_target])
        verb = "Staged"

    if res.returncode != 0:
        return get_status_snapshot(
            "toggle_stage", False, f"Failed to update selection for '{cleaned}':\n{(res.stderr or res.stdout).strip()}"
        )
    label = f"folder '{cleaned}/'" if is_dir_entry else f"'{cleaned}'"
    return get_status_snapshot("toggle_stage", True, f"{verb} {label}.")


def stage_selected_paths(file_path_arg: str) -> Tuple[bool, str]:
    """
    Stages '__ALL__' or a JSON array of relative paths (strictly inside SUBDIR).
    Returns (ok, error_message).
    """
    sync_config_to_repo(include_dashboards=True)
    if file_path_arg == "__ALL__":
        res = run_git(["add", "-A", "--", SUBDIR])
        if res.returncode != 0:
            return False, f"git add failed:\n{(res.stderr or res.stdout).strip()}"
        return True, ""

    try:
        items = json.loads(file_path_arg)
        if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
            return False, "Invalid file selection payload."
    except json.JSONDecodeError:
        items = [file_path_arg]

    targets: List[str] = []
    for raw in items:
        cleaned = raw.strip().lstrip("/")
        if cleaned.startswith(f"{SUBDIR}/"):
            cleaned = cleaned[len(SUBDIR) + 1 :]
        if not cleaned:
            continue
        rel = Path(cleaned)
        if ".." in rel.parts or rel.is_absolute():
            return False, f"Invalid path in selection: '{cleaned}'."
        if is_path_denied(rel):
            return False, f"Blocked denied path in selection: '{cleaned}'."
        targets.append(f"{SUBDIR}/{rel.as_posix()}")

    run_git(["reset", "HEAD", "--", SUBDIR])
    if not targets:
        return True, ""

    # Stage in chunks to stay well below OS arg limits
    chunk_size = 50
    for i in range(0, len(targets), chunk_size):
        res = run_git(["add", "-A", "--"] + targets[i : i + chunk_size])
        if res.returncode != 0:
            return False, f"git add failed:\n{(res.stderr or res.stdout).strip()}"
    return True, ""


def handle_stage_batch(file_path_arg: str) -> Dict:
    ok, err = stage_selected_paths(file_path_arg)
    if not ok:
        return get_status_snapshot("stage_batch", False, err)
    _, staged, _, _ = parse_porcelain_changes()
    return get_status_snapshot("stage_batch", True, f"Staged {len(staged)} selected file(s).")


def handle_commit_push(message: str, file_path_arg: str = "") -> Dict:
    cur_branch = run_git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if cur_branch in PROTECTED_BRANCHES:
        return get_status_snapshot(
            "commit_push",
            False,
            f"Blocked: Direct pushes to '{cur_branch}' are permanently disabled. "
            f"Create or switch to a feature branch first, then open a PR on GitHub.",
        )

    sync_config_to_repo(include_dashboards=True)

    # If the UI checkbox card passed an explicit selection, apply it atomically now
    if file_path_arg:
        ok, err = stage_selected_paths(file_path_arg)
        if not ok:
            return get_status_snapshot("commit_push", False, err)

    # Check explicitly staged (selected) files
    staged_res = run_git(["diff", "--cached", "--name-only", "--", SUBDIR])
    staged = [f.strip() for f in staged_res.stdout.splitlines() if f.strip()] if staged_res.returncode == 0 else []

    commit_note = ""
    if staged:
        # Pre-flight secret scan on the EXACT staged blobs
        findings = scan_staged_blobs(staged)
        if findings:
            run_git(["reset", "HEAD", "--", SUBDIR])
            listed = "\n  - ".join(findings[:15])
            return get_status_snapshot(
                "commit_push",
                False,
                f"BLOCKED BY SECRET SCANNER! Refused commit to public repo:\n  - {listed}\n"
                f"Unstaged all files. Move secrets to secrets.yaml (!secret ...) before committing.",
            )

        clean_msg = message.strip()
        if not clean_msg:
            clean_msg = f"HA config update {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}"

        cm_res = run_git(["commit", "-m", clean_msg])
        if cm_res.returncode != 0:
            return get_status_snapshot(
                "commit_push",
                False,
                f"git commit failed:\n{(cm_res.stderr or cm_res.stdout).strip()}",
            )
        commit_note = f"Committed {len(staged)} selected file(s): \"{clean_msg}\".\n"
    else:
        # Check if there are already unpushed local commits
        ab_res = run_git(["rev-list", "--count", f"origin/{cur_branch}..HEAD"])
        unpushed = (
            int(ab_res.stdout.strip())
            if ab_res.returncode == 0 and ab_res.stdout.strip().isdigit()
            else 0
        )
        if unpushed == 0:
            _, _, unstaged, _ = parse_porcelain_changes()
            if unstaged:
                return get_status_snapshot(
                    "commit_push",
                    False,
                    f"No files selected to commit ({len(unstaged)} changed file(s) available). "
                    f"Check the files you want (or click Select All) first.",
                )
            return get_status_snapshot(
                "commit_push", True, "Working tree clean and branch is already up to date with origin."
            )

    push_res = run_git(["push", "-u", "origin", cur_branch])
    if push_res.returncode != 0:
        return get_status_snapshot(
            "commit_push",
            False,
            f"{commit_note}git push failed:\n{(push_res.stderr or push_res.stdout).strip()}",
        )

    return get_status_snapshot(
        "commit_push",
        True,
        f"{commit_note}Pushed cleanly to origin/{cur_branch} (secret scan: passed).",
    )


def handle_stash() -> Dict:
    changes = has_local_changes(include_dashboards=False)
    if not changes:
        sync_config_to_repo(include_dashboards=True)
        return get_status_snapshot("stash", True, "Nothing to stash — YAML working tree is clean.")

    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    res = run_git(["stash", "push", "-u", "-m", f"HA UI stash {ts}", "--", SUBDIR])
    if res.returncode != 0:
        sync_config_to_repo(include_dashboards=True)
        return get_status_snapshot("stash", False, f"git stash failed: {(res.stderr or res.stdout).strip()}")

    sync_dir(REPO_DIR / SUBDIR, CONFIG_DIR)
    refresh_lovelace_resource_versions(CONFIG_DIR)
    export_ui_dashboards(CONFIG_DIR, REPO_DIR / SUBDIR)
    return get_status_snapshot(
        "stash",
        True,
        f"Stashed {len(changes)} local YAML change(s) and restored clean HEAD into /config.",
    )


def handle_stash_pop() -> Dict:
    changes = has_local_changes(include_dashboards=False)
    if changes:
        sync_config_to_repo(include_dashboards=True)
        return get_status_snapshot(
            "stash_pop",
            False,
            "Working tree has uncommitted YAML changes. Commit or discard before popping stash.",
        )
    res = run_git(["stash", "pop"])
    if res.returncode != 0:
        sync_config_to_repo(include_dashboards=True)
        return get_status_snapshot(
            "stash_pop", False, f"git stash pop failed:\n{(res.stderr or res.stdout).strip()}"
        )
    sync_dir(REPO_DIR / SUBDIR, CONFIG_DIR)
    refresh_lovelace_resource_versions(CONFIG_DIR)
    export_ui_dashboards(CONFIG_DIR, REPO_DIR / SUBDIR)
    return get_status_snapshot(
        "stash_pop", True, "Popped latest stash and applied files to /config."
    )


def handle_discard() -> Dict:
    run_git(["checkout", "HEAD", "--", SUBDIR])
    run_git(["clean", "-fd", "--", SUBDIR])
    repo_subdir = REPO_DIR / SUBDIR
    if repo_subdir.exists():
        sync_dir(repo_subdir, CONFIG_DIR)
    refresh_lovelace_resource_versions(CONFIG_DIR)
    export_ui_dashboards(CONFIG_DIR, repo_subdir)
    return get_status_snapshot(
        "discard", True, f"Discarded uncommitted local YAML changes and restored HEAD into /config."
    )


def handle_import_dashboards(file_path_arg: str = "") -> Dict:
    ok, msg = import_ui_dashboards(CONFIG_DIR, REPO_DIR / SUBDIR, target_filter=file_path_arg)
    return get_status_snapshot("import_dashboards", ok, msg)


def handle_rollback() -> Dict:
    restored_from = []
    has_tag = run_git(["rev-parse", "--verify", "--quiet", "refs/tags/pre-pull-backup"]).returncode == 0
    if has_tag:
        res = run_git(["reset", "--hard", "pre-pull-backup"])
        if res.returncode == 0:
            restored_from.append("git tag pre-pull-backup")
    if PRE_PULL_DIR.exists():
        sync_dir(PRE_PULL_DIR, CONFIG_DIR)
        sync_dir(PRE_PULL_DIR, REPO_DIR / SUBDIR)
        restored_from.append("local pre-pull file snapshot")
    refresh_lovelace_resource_versions(CONFIG_DIR)
    restored_dashes = restore_dashboard_backups(CONFIG_DIR)
    if restored_dashes:
        restored_from.append(f".storage dashboards ({', '.join(restored_dashes)})")
    export_ui_dashboards(CONFIG_DIR, REPO_DIR / SUBDIR)
    if not restored_from:
        return get_status_snapshot(
            "rollback", False, "No pre-pull backup snapshot or tag exists yet."
        )
    return get_status_snapshot(
        "rollback",
        True,
        f"Rolled back /config using {' + '.join(restored_from)}. Run Check Config & Reload/Restart.",
    )


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="Home Assistant Safe Git Sync Engine")
    parser.add_argument(
        "--action",
        required=True,
        choices=[
            "status",
            "fetch",
            "pull",
            "checkout",
            "create_branch",
            "commit_push",
            "stage_all",
            "unstage_all",
            "toggle_stage",
            "stage_batch",
            "stash",
            "stash_pop",
            "discard",
            "rollback",
            "import_dashboards",
        ],
    )
    parser.add_argument("--branch", default="")
    parser.add_argument("--message", default="")
    parser.add_argument("--file-path", default="")
    parser.add_argument("--author-name", default="")
    parser.add_argument("--author-email", default="")
    args = parser.parse_args()

    global GIT_AUTHOR_NAME, GIT_AUTHOR_EMAIL
    branch = urllib.parse.unquote_plus(args.branch).strip()
    message = urllib.parse.unquote_plus(args.message).strip()
    file_path = urllib.parse.unquote_plus(args.file_path).strip()
    author_name = urllib.parse.unquote_plus(args.author_name).strip()
    author_email = urllib.parse.unquote_plus(args.author_email).strip()
    if author_name:
        GIT_AUTHOR_NAME = author_name
    if author_email:
        GIT_AUTHOR_EMAIL = author_email
    # Persist non-empty author identity into repo-local .git/config if repo exists
    if (REPO_DIR / ".git").exists():
        if author_name:
            run_git(["config", "user.name", author_name])
        if author_email:
            run_git(["config", "user.email", author_email])

    try:
        if not (REPO_DIR / ".git").exists():
            result = get_status_snapshot(
                args.action,
                False,
                f"Git repo not initialized at {REPO_DIR}. Run the one-time setup in SETUP.md.",
            )
        elif args.action == "status":
            result = handle_status()
        elif args.action == "fetch":
            result = handle_fetch()
        elif args.action == "pull":
            result = handle_pull(branch)
        elif args.action == "checkout":
            result = handle_checkout(branch)
        elif args.action == "create_branch":
            result = handle_create_branch(branch)
        elif args.action == "commit_push":
            result = handle_commit_push(message, file_path)
        elif args.action == "stage_all":
            result = handle_stage_all()
        elif args.action == "unstage_all":
            result = handle_unstage_all()
        elif args.action == "toggle_stage":
            result = handle_toggle_stage(file_path)
        elif args.action == "stage_batch":
            result = handle_stage_batch(file_path)
        elif args.action == "stash":
            result = handle_stash()
        elif args.action == "stash_pop":
            result = handle_stash_pop()
        elif args.action == "discard":
            result = handle_discard()
        elif args.action == "rollback":
            result = handle_rollback()
        elif args.action == "import_dashboards":
            result = handle_import_dashboards(file_path)
        else:
            result = get_status_snapshot(args.action, False, f"Unknown action: {args.action}")
    except Exception as exc:
        result = get_status_snapshot(args.action, False, f"Unhandled error: {exc}")

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
