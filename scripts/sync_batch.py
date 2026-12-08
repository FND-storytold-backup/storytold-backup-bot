#!/usr/bin/env python3
"""
Mirror a batch of repositories from SOURCE_ORG (storytold) into TARGET_ORG:
  1. Ensures each target repository exists as a Private repository.
  2. Mirrors all Git branches and tags safely (avoiding GitHub's hidden refs/pull/*).
  3. Mirrors the latest GitHub Release and ALL of its assets (all OS builds) via streaming.
  4. Immediately cleans up temporary files after each repository/asset to stay within
     GitHub Actions runner disk limits.
  5. Never deletes existing backups if the upstream repo disappears or fails to clone.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

API_BASE = "https://api.github.com"


def make_session(token: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "storytold-backup-bot",
            "Authorization": f"Bearer {token}",
        }
    )
    return session


def run_git(
    args: list[str], cwd: str | None = None, secret_to_mask: str = ""
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        stderr = proc.stderr
        stdout = proc.stdout
        if secret_to_mask:
            stderr = stderr.replace(secret_to_mask, "***")
            stdout = stdout.replace(secret_to_mask, "***")
        raise RuntimeError(
            f"git {' '.join(args[:3])} failed (exit {proc.returncode}):\n{stderr or stdout}"
        )
    return proc


def ensure_target_repo(
    session: requests.Session,
    source_org: str,
    target_org: str,
    repo_name: str,
) -> dict[str, Any]:
    """Fetch source repo metadata and ensure matching private repo exists in target_org."""
    src_resp = session.get(f"{API_BASE}/repos/{source_org}/{repo_name}", timeout=30)
    src_resp.raise_for_status()
    src_meta = src_resp.json()

    tgt_resp = session.get(f"{API_BASE}/repos/{target_org}/{repo_name}", timeout=30)
    if tgt_resp.status_code == 200:
        return src_meta
    if tgt_resp.status_code != 404:
        tgt_resp.raise_for_status()

    print(f"  Creating private repo {target_org}/{repo_name}...")
    payload = {
        "name": repo_name,
        "description": (src_meta.get("description") or "")[:350],
        "homepage": src_meta.get("homepage") or "",
        "private": True,
        "has_issues": False,
        "has_projects": False,
        "has_wiki": False,
        "auto_init": False,
    }
    create_resp = session.post(
        f"{API_BASE}/orgs/{target_org}/repos", json=payload, timeout=30
    )
    create_resp.raise_for_status()
    return src_meta


def mirror_git(
    source_org: str,
    target_org: str,
    repo_name: str,
    token: str,
    default_branch: str | None,
    session: requests.Session,
) -> None:
    src_url = f"https://github.com/{source_org}/{repo_name}.git"
    tgt_url = f"https://x-access-token:{token}@github.com/{target_org}/{repo_name}.git"

    with tempfile.TemporaryDirectory(prefix=f"git-{repo_name}-") as tmpdir:
        bare_dir = os.path.join(tmpdir, f"{repo_name}.git")
        print(f"  Cloning {source_org}/{repo_name} (bare)...")
        run_git(["clone", "--bare", src_url, bare_dir], secret_to_mask=token)

        # Safety check: never push an empty/corrupted upstream over an existing backup
        count_proc = run_git(["rev-list", "--all", "--count"], cwd=bare_dir)
        commit_count = int(count_proc.stdout.strip() or "0")
        if commit_count == 0:
            print(f"  [WARN] Upstream {repo_name} has 0 commits; skipping git push.")
            return

        run_git(["config", "http.postBuffer", "524288000"], cwd=bare_dir)

        print(
            f"  Pushing branches & tags ({commit_count} commits) to {target_org}/{repo_name}..."
        )
        try:
            run_git(
                [
                    "push",
                    "--prune",
                    "--force",
                    tgt_url,
                    "+refs/heads/*:refs/heads/*",
                    "+refs/tags/*:refs/tags/*",
                ],
                cwd=bare_dir,
                secret_to_mask=token,
            )
        except RuntimeError as exc:
            print(
                f"  [WARN] Bulk push failed for {repo_name}; retrying in chunked mode..."
            )
            _chunked_git_push(
                bare_dir=bare_dir,
                tgt_url=tgt_url,
                default_branch=default_branch,
                token=token,
                original_err=exc,
            )

    if default_branch:
        patch_resp = session.patch(
            f"{API_BASE}/repos/{target_org}/{repo_name}",
            json={"default_branch": default_branch},
            timeout=30,
        )
        if patch_resp.status_code not in (200, 422):
            patch_resp.raise_for_status()


def _chunked_git_push(
    bare_dir: str,
    tgt_url: str,
    default_branch: str | None,
    token: str,
    original_err: Exception,
) -> None:
    """Push default branch first, then remaining branches and tags in small chunks
    to avoid GitHub's 'Internal Server Error' on repos with many refs or large packs."""
    refs_proc = run_git(
        ["for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags"],
        cwd=bare_dir,
    )
    all_refs = [
        r.strip()
        for r in refs_proc.stdout.splitlines()
        if r.strip() and r.strip() != "refs/heads/HEAD"
    ]
    if not all_refs:
        raise original_err

    heads = [r for r in all_refs if r.startswith("refs/heads/")]
    tags = [r for r in all_refs if r.startswith("refs/tags/")]

    # Push default branch first so the bulk of Git objects lands in a single ref
    if default_branch:
        default_ref = f"refs/heads/{default_branch}"
        if default_ref in heads:
            print(f"  [chunked] Pushing default branch {default_branch} first...")
            run_git(
                ["push", "--force", tgt_url, f"+{default_ref}:{default_ref}"],
                cwd=bare_dir,
                secret_to_mask=token,
            )
            heads = [r for r in heads if r != default_ref]

    chunk_size = 30
    for label, ref_list in [("branches", heads), ("tags", tags)]:
        for i in range(0, len(ref_list), chunk_size):
            chunk = ref_list[i : i + chunk_size]
            refspecs = [f"+{r}:{r}" for r in chunk]
            print(
                f"  [chunked] Pushing {label} {i + 1}-{i + len(chunk)}/{len(ref_list)}..."
            )
            run_git(
                ["push", "--force", tgt_url, *refspecs],
                cwd=bare_dir,
                secret_to_mask=token,
            )


def mirror_latest_release(
    session: requests.Session,
    source_org: str,
    target_org: str,
    repo_name: str,
) -> None:
    src_rel_resp = session.get(
        f"{API_BASE}/repos/{source_org}/{repo_name}/releases/latest",
        timeout=30,
    )
    if src_rel_resp.status_code == 404:
        print(f"  No published release for {repo_name}; skipping releases.")
        return
    src_rel_resp.raise_for_status()
    src_rel = src_rel_resp.json()

    tag_name = src_rel["tag_name"]
    rel_name = src_rel.get("name") or tag_name
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    body = (src_rel.get("body") or "") + (
        f"\n\n---\n_Backed up from `{source_org}/{repo_name}` (`{tag_name}`) at {now_utc}_"
    )

    # Check if target already has a release for this tag
    encoded_tag = urllib.parse.quote(tag_name, safe="")
    tgt_rel_resp = session.get(
        f"{API_BASE}/repos/{target_org}/{repo_name}/releases/tags/{encoded_tag}",
        timeout=30,
    )

    if tgt_rel_resp.status_code == 200:
        tgt_rel = tgt_rel_resp.json()
        print(f"  Target release '{tag_name}' already exists; checking assets...")
    elif tgt_rel_resp.status_code == 404:
        print(f"  Creating target release '{tag_name}'...")
        create_resp = session.post(
            f"{API_BASE}/repos/{target_org}/{repo_name}/releases",
            json={
                "tag_name": tag_name,
                "name": rel_name,
                "body": body,
                "draft": False,
                "prerelease": bool(src_rel.get("prerelease", False)),
            },
            timeout=30,
        )
        create_resp.raise_for_status()
        tgt_rel = create_resp.json()
    else:
        tgt_rel_resp.raise_for_status()
        return

    existing_assets: dict[str, tuple[int, int]] = {
        a["name"]: (int(a["id"]), int(a.get("size", 0)))
        for a in tgt_rel.get("assets", [])
    }

    upload_base = tgt_rel["upload_url"].split("{")[0]
    src_assets = src_rel.get("assets", [])
    print(f"  Syncing {len(src_assets)} release assets for '{tag_name}'...")

    uploaded = 0
    skipped = 0

    with tempfile.TemporaryDirectory(prefix=f"rel-{repo_name}-") as tmpdir:
        for asset in src_assets:
            asset_name = asset["name"]
            asset_size = int(asset.get("size", 0))
            download_url = asset["browser_download_url"]
            content_type = asset.get("content_type") or "application/octet-stream"

            if asset_name in existing_assets:
                existing_id, existing_size = existing_assets[asset_name]
                if existing_size == asset_size:
                    skipped += 1
                    continue
                # Size mismatch -> delete stale asset before re-uploading
                del_resp = session.delete(
                    f"{API_BASE}/repos/{target_org}/{repo_name}/releases/assets/{existing_id}",
                    timeout=30,
                )
                del_resp.raise_for_status()

            local_path = Path(tmpdir) / asset_name
            try:
                # Stream download from source
                with session.get(download_url, stream=True, timeout=300) as dl:
                    dl.raise_for_status()
                    with open(local_path, "wb") as out_f:
                        for chunk in dl.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                out_f.write(chunk)

                # Stream upload to target release
                upload_url = f"{upload_base}?name={urllib.parse.quote(asset_name)}"
                with open(local_path, "rb") as in_f:
                    up_resp = session.post(
                        upload_url,
                        data=in_f,
                        headers={
                            "Content-Type": content_type,
                            "Content-Length": str(local_path.stat().st_size),
                        },
                        timeout=600,
                    )
                    up_resp.raise_for_status()
                uploaded += 1
            finally:
                if local_path.exists():
                    local_path.unlink()

    print(
        f"  Release '{tag_name}' done: uploaded={uploaded}, already_present={skipped}"
    )


def main() -> int:
    source_org = os.environ.get("SOURCE_ORG", "storytold").strip()
    target_org = os.environ.get("TARGET_ORG", "").strip()
    token = os.environ.get("MIRROR_TOKEN", "").strip()
    skip_releases = os.environ.get("SKIP_RELEASES", "false").lower() == "true"
    repos_json = os.environ.get("BATCH_REPOS_JSON", "[]")

    if not target_org or not token:
        print("::error::TARGET_ORG and MIRROR_TOKEN must be set.", file=sys.stderr)
        return 1

    repos: list[str] = json.loads(repos_json)
    if not repos:
        print("No repositories in this batch.")
        return 0

    session = make_session(token)
    succeeded: list[str] = []
    failed: list[tuple[str, str]] = []

    for idx, repo_name in enumerate(repos, start=1):
        print(f"\n=== [{idx}/{len(repos)}] Syncing {source_org}/{repo_name} ===")
        try:
            src_meta = ensure_target_repo(session, source_org, target_org, repo_name)
            mirror_git(
                source_org=source_org,
                target_org=target_org,
                repo_name=repo_name,
                token=token,
                default_branch=src_meta.get("default_branch"),
                session=session,
            )
            if not skip_releases:
                mirror_latest_release(session, source_org, target_org, repo_name)
            succeeded.append(repo_name)
        except Exception as exc:
            msg = str(exc)
            print(f"::error::Failed to sync {repo_name}: {msg}", file=sys.stderr)
            failed.append((repo_name, msg))

    print("\n================ BATCH SUMMARY ================")
    print(f"Succeeded ({len(succeeded)}): {', '.join(succeeded) or 'none'}")
    if failed:
        print(f"Failed ({len(failed)}):")
        for name, err in failed:
            print(f"  - {name}: {err}")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
