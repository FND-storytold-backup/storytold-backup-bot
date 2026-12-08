#!/usr/bin/env python3
"""
Discover all public repositories in the source GitHub organization (default: storytold),
compare against the target backup organization, and split only changed/missing repos
into size-balanced batches for parallel GitHub Actions execution.

Safety guarantee:
If the source organization is unreachable, returns 404, or returns 0 repositories,
this script exits with a non-zero code so existing backups are NEVER touched.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import sys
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
        }
    )
    if token:
        session.headers["Authorization"] = f"Bearer {token}"
    return session


def fetch_org_repos(
    session: requests.Session, org: str, repo_type: str = "all"
) -> list[dict[str, Any]]:
    repos: list[dict[str, Any]] = []
    page = 1
    while True:
        resp = session.get(
            f"{API_BASE}/orgs/{org}/repos",
            params={"per_page": 100, "page": page, "type": repo_type},
            timeout=30,
        )
        if resp.status_code == 404:
            raise RuntimeError(f"Organization '{org}' not found (HTTP 404).")
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return repos


def fetch_latest_release_summary(
    session: requests.Session, owner: str, repo: str
) -> tuple[str | None, dict[str, int]]:
    """Return (tag_name, {asset_name: asset_size}) for the latest release, or (None, {})."""
    resp = session.get(
        f"{API_BASE}/repos/{owner}/{repo}/releases/latest",
        timeout=30,
    )
    if resp.status_code == 404:
        return None, {}
    resp.raise_for_status()
    data = resp.json()
    tag = data.get("tag_name")
    assets = {a["name"]: int(a.get("size", 0)) for a in data.get("assets", [])}
    return tag, assets


def needs_sync(
    session: requests.Session,
    source_org: str,
    target_org: str,
    src_repo: dict[str, Any],
    tgt_repo: dict[str, Any] | None,
    force_full: bool,
    skip_releases: bool,
) -> tuple[bool, str]:
    name = src_repo["name"]

    if force_full:
        return True, "forced"

    if tgt_repo is None:
        return True, "new_repo"

    src_pushed = src_repo.get("pushed_at") or ""
    tgt_pushed = tgt_repo.get("pushed_at") or ""
    if src_pushed > tgt_pushed:
        return True, f"git_updated ({tgt_pushed} -> {src_pushed})"

    if not skip_releases:
        src_tag, src_assets = fetch_latest_release_summary(session, source_org, name)
        if src_tag is not None:
            tgt_tag, tgt_assets = fetch_latest_release_summary(
                session, target_org, name
            )
            if tgt_tag != src_tag:
                return True, f"new_release ({tgt_tag} -> {src_tag})"
            if tgt_assets != src_assets:
                return True, f"release_assets_changed ({src_tag})"

    return False, "up_to_date"


def split_balanced_batches(
    repos: list[dict[str, Any]], max_batches: int
) -> list[list[str]]:
    """Distribute repos across batches using greedy bin packing by repo size."""
    if not repos:
        return []
    num_batches = min(max_batches, len(repos))
    sorted_repos = sorted(repos, key=lambda r: int(r.get("size", 0)), reverse=True)
    buckets: list[list[str]] = [[] for _ in range(num_batches)]
    loads: list[int] = [0] * num_batches

    for repo in sorted_repos:
        idx = min(range(num_batches), key=lambda i: loads[i])
        buckets[idx].append(repo["name"])
        loads[idx] += int(repo.get("size", 0)) + 1000  # base overhead per repo

    return [b for b in buckets if b]


def main() -> int:
    source_org = os.environ.get("SOURCE_ORG", "storytold").strip()
    target_org = os.environ.get("TARGET_ORG", "").strip()
    token = os.environ.get("MIRROR_TOKEN", "").strip()
    force_full = os.environ.get("FORCE_FULL_SYNC", "false").lower() == "true"
    skip_releases = os.environ.get("SKIP_RELEASES", "false").lower() == "true"
    only_repos_raw = os.environ.get("ONLY_REPOS", "").strip()
    max_batches = max(1, int(os.environ.get("MAX_BATCHES", "6")))
    dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"

    if not target_org and not dry_run:
        print("::error::TARGET_ORG is not set.", file=sys.stderr)
        return 1

    session = make_session(token)

    print(f"Fetching repositories from source org: {source_org}...")
    try:
        src_repos = fetch_org_repos(session, source_org, repo_type="public")
    except Exception as exc:
        print(
            f"::error::Failed to fetch source org '{source_org}': {exc}. "
            "Aborting safely without touching existing backups.",
            file=sys.stderr,
        )
        return 1

    if not src_repos:
        print(
            f"::error::Source org '{source_org}' returned 0 repositories. "
            "Aborting safely to protect existing backups.",
            file=sys.stderr,
        )
        return 1

    if only_repos_raw:
        allowed = {r.strip() for r in only_repos_raw.split(",") if r.strip()}
        src_repos = [r for r in src_repos if r["name"] in allowed]
        print(f"Filtered to ONLY_REPOS ({len(src_repos)} matched): {sorted(allowed)}")

    tgt_map: dict[str, dict[str, Any]] = {}
    if not dry_run:
        print(f"Fetching existing repositories from target org: {target_org}...")
        tgt_repos = fetch_org_repos(session, target_org, repo_type="all")
        tgt_map = {r["name"]: r for r in tgt_repos}
        print(
            f"Source repos: {len(src_repos)} | Existing target repos: {len(tgt_map)}"
        )
    else:
        print(f"[DRY_RUN] Source repos found: {len(src_repos)}")

    to_sync: list[dict[str, Any]] = []
    skipped = 0

    def check_one(repo: dict[str, Any]) -> tuple[dict[str, Any], bool, str]:
        if dry_run:
            return repo, True, "dry_run"
        flag, reason = needs_sync(
            session=session,
            source_org=source_org,
            target_org=target_org,
            src_repo=repo,
            tgt_repo=tgt_map.get(repo["name"]),
            force_full=force_full,
            skip_releases=skip_releases,
        )
        return repo, flag, reason

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for repo, flag, reason in pool.map(check_one, src_repos):
            if flag:
                to_sync.append(repo)
                print(f"  [SYNC] {repo['name']} ({repo.get('size', 0)} KB) -> {reason}")
            else:
                skipped += 1

    batches = split_balanced_batches(to_sync, max_batches=max_batches)
    matrix = {"include": [{"batch_id": i + 1, "repos": b} for i, b in enumerate(batches)]}

    print(
        f"\nSummary: total={len(src_repos)}, to_sync={len(to_sync)}, "
        f"skipped={skipped}, batches={len(batches)}"
    )

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write(f"has_work={'true' if batches else 'false'}\n")
            fh.write(f"total_repos={len(src_repos)}\n")
            fh.write(f"sync_count={len(to_sync)}\n")
            fh.write(f"matrix={json.dumps(matrix)}\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
