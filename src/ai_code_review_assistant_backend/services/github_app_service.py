import os
import secrets
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import jwt
from sqlalchemy.orm import Session

from ai_code_review_assistant_backend.config import settings
from ai_code_review_assistant_backend.db.models import GitHubInstallation, Repository

GITHUB_API_BASE = "https://api.github.com"

# Thread-safe in-memory cache: { installation_id: {"token": str, "expires_at": datetime} }
_installation_token_cache: Dict[int, Dict[str, Any]] = {}
_token_cache_lock = threading.Lock()


def _normalize_private_key(raw_key: Optional[str]) -> str:
    """Normalize multiline or \\n-escaped PEM private keys from environment variables."""
    if not raw_key:
        raise ValueError("GITHUB_PRIVATE_KEY is not configured.")
    return (
        raw_key.strip()
        .strip('"')
        .strip("'")
        .replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\r\n", "\n")
    )


def create_github_app_jwt() -> str:
    """
    Generate a short-lived RS256 JWT signed with the GitHub App's private key.
    Used to authenticate as the GitHub App itself (9-minute lifetime; GitHub max is 10 minutes).
    """
    if not settings.GITHUB_APP_ID:
        raise ValueError("GITHUB_APP_ID is not configured.")

    private_key = _normalize_private_key(settings.GITHUB_PRIVATE_KEY)
    now = int(time.time())

    payload = {
        "iat": now - 60,        # Back-date 60s to tolerate clock drift
        "exp": now + (9 * 60),  # 9 minutes
        "iss": str(settings.GITHUB_APP_ID),
    }
    return jwt.encode(payload, private_key, algorithm="RS256")


def _app_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {create_github_app_jwt()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _installation_headers(token: str, accept: str = "application/vnd.github+json") -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }


def get_installation_access_token(installation_id: int) -> str:
    """
    Return a valid installation access token for `installation_id`.
    Reuses the cached token if >2 minutes remain before expiry; otherwise generates a fresh one.
    """
    now = datetime.now(timezone.utc)
    with _token_cache_lock:
        cached = _installation_token_cache.get(installation_id)
        if cached and cached["expires_at"] > now + timedelta(minutes=2):
            return cached["token"]

    url = f"{GITHUB_API_BASE}/app/installations/{installation_id}/access_tokens"
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(url, headers=_app_headers())
        resp.raise_for_status()
        data = resp.json()

    token = data["token"]
    expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
    with _token_cache_lock:
        _installation_token_cache[installation_id] = {
            "token": token,
            "expires_at": expires_at,
        }
    return token


def invalidate_installation_token(installation_id: int) -> None:
    """Evict a cached installation token on uninstall or auth error."""
    with _token_cache_lock:
        _installation_token_cache.pop(installation_id, None)


def create_github_state_token(user_id: int) -> str:
    """Create a signed short-lived state token tying a GitHub redirect back to `user_id`."""
    payload = {
        "sub": str(user_id),
        "purpose": "github_app_install",
        "nonce": secrets.token_urlsafe(16),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=15),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.ALGORITHM)


def verify_github_state_token(state: str, expected_user_id: int) -> bool:
    """Verify that the signed state token belongs to `expected_user_id`."""
    try:
        payload = jwt.decode(state, settings.JWT_SECRET_KEY, algorithms=[settings.ALGORITHM])
        return (
            payload.get("purpose") == "github_app_install"
            and payload.get("sub") == str(expected_user_id)
        )
    except jwt.PyJWTError:
        return False


def get_installation_details(installation_id: int) -> Dict[str, Any]:
    """Fetch authoritative installation metadata from GitHub using App JWT."""
    url = f"{GITHUB_API_BASE}/app/installations/{installation_id}"
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(url, headers=_app_headers())
        resp.raise_for_status()
        return resp.json()


def verify_oauth_installation_access(code: str, installation_id: int) -> bool:
    """
    When GITHUB_CLIENT_ID & GITHUB_CLIENT_SECRET are configured, exchange the OAuth code
    and confirm the authenticating GitHub user actually has access to `installation_id`.
    """
    if not settings.GITHUB_CLIENT_ID or not settings.GITHUB_CLIENT_SECRET:
        return True

    with httpx.Client(timeout=15.0) as client:
        token_resp = client.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={
                "client_id": settings.GITHUB_CLIENT_ID,
                "client_secret": settings.GITHUB_CLIENT_SECRET,
                "code": code,
            },
        )
        token_resp.raise_for_status()
        user_access_token = token_resp.json().get("access_token")
        if not user_access_token:
            return False

        inst_resp = client.get(
            f"{GITHUB_API_BASE}/user/installations",
            headers=_installation_headers(user_access_token),
        )
        inst_resp.raise_for_status()
        installations = inst_resp.json().get("installations", [])
        return any(inst.get("id") == installation_id for inst in installations)


def fetch_installation_repositories(installation_id: int) -> List[Dict[str, Any]]:
    """Fetch all repositories accessible to `installation_id` using an installation token."""
    token = get_installation_access_token(installation_id)
    repos: List[Dict[str, Any]] = []
    page = 1

    with httpx.Client(timeout=20.0) as client:
        while True:
            resp = client.get(
                f"{GITHUB_API_BASE}/installation/repositories",
                headers=_installation_headers(token),
                params={"per_page": 100, "page": page},
            )
            resp.raise_for_status()
            data = resp.json()
            batch = data.get("repositories", [])
            repos.extend(batch)
            if len(batch) < 100:
                break
            page += 1

    return repos


def upsert_github_repository(
    db: Session,
    repo_data: Dict[str, Any],
    installation_id: int,
    user_id: int,
) -> Repository:
    """
    Create or update a Repository row from GitHub API or webhook metadata.
    Never reassigns a repository owned by a different website user.
    """
    github_repo_id = repo_data.get("id")
    full_name = repo_data.get("full_name") or repo_data.get("name")
    clone_url = repo_data.get("clone_url") or (
        f"https://github.com/{full_name}.git" if full_name else None
    )
    default_branch = repo_data.get("default_branch") or "main"
    is_private = bool(repo_data.get("private", False))

    repo = None
    if github_repo_id:
        repo = db.query(Repository).filter(Repository.github_repo_id == github_repo_id).first()
    if not repo and full_name:
        repo = db.query(Repository).filter(Repository.name == full_name).first()

    if repo:
        if repo.user_id is not None and repo.user_id != user_id:
            raise PermissionError(
                f"Repository '{full_name}' is already connected to another user account."
            )
        repo.user_id = user_id
        repo.name = full_name
        repo.clone_url = clone_url or repo.clone_url
        repo.default_branch = default_branch
        repo.github_repo_id = github_repo_id or repo.github_repo_id
        repo.installation_id = installation_id
        repo.is_private = is_private
        repo.connection_status = "CONNECTED"
    else:
        repo = Repository(
            user_id=user_id,
            name=full_name,
            clone_url=clone_url,
            default_branch=default_branch,
            status="UNINDEXED",
            github_repo_id=github_repo_id,
            installation_id=installation_id,
            is_private=is_private,
            connection_status="CONNECTED",
        )
        db.add(repo)

    return repo


def sync_installation_repositories(
    db: Session,
    installation_id: int,
    user_id: int,
) -> List[Repository]:
    """
    Pull all repositories currently authorized on GitHub for `installation_id`,
    upsert them as CONNECTED, and mark any previously linked repos no longer present as DISCONNECTED.
    """
    gh_repos = fetch_installation_repositories(installation_id)
    active_gh_ids = set()
    synced: List[Repository] = []

    for gh_repo in gh_repos:
        if gh_repo.get("id"):
            active_gh_ids.add(gh_repo["id"])
        repo = upsert_github_repository(
            db=db,
            repo_data=gh_repo,
            installation_id=installation_id,
            user_id=user_id,
        )
        synced.append(repo)

    existing_inst_repos = (
        db.query(Repository)
        .filter(Repository.installation_id == installation_id)
        .all()
    )
    for existing in existing_inst_repos:
        if existing.github_repo_id and existing.github_repo_id not in active_gh_ids:
            existing.connection_status = "DISCONNECTED"

    db.commit()
    for repo in synced:
        db.refresh(repo)
    return synced


def mark_repositories_disconnected(
    db: Session,
    github_repo_ids: List[int],
    installation_id: int,
) -> None:
    if not github_repo_ids:
        return
    repos = (
        db.query(Repository)
        .filter(
            Repository.installation_id == installation_id,
            Repository.github_repo_id.in_(github_repo_ids),
        )
        .all()
    )
    for repo in repos:
        repo.connection_status = "DISCONNECTED"
    db.commit()


def mark_installation_uninstalled(db: Session, installation_id: int) -> None:
    invalidate_installation_token(installation_id)
    installation = (
        db.query(GitHubInstallation)
        .filter(GitHubInstallation.installation_id == installation_id)
        .first()
    )
    if installation:
        installation.is_active = False

    repos = (
        db.query(Repository)
        .filter(Repository.installation_id == installation_id)
        .all()
    )
    for repo in repos:
        repo.connection_status = "UNINSTALLED"
    db.commit()


def fetch_pull_request_diff(installation_id: int, repo_full_name: str, pr_number: int) -> str:
    """
    Fetch PR diff via GitHub REST API using an installation access token.
    Works for BOTH public and private repositories.
    """
    token = get_installation_access_token(installation_id)
    url = f"{GITHUB_API_BASE}/repos/{repo_full_name}/pulls/{pr_number}"
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        resp = client.get(
            url,
            headers=_installation_headers(token, accept="application/vnd.github.v3.diff"),
        )
        resp.raise_for_status()
        return resp.text


def fetch_push_diff(
    installation_id: int,
    repo_full_name: str,
    before_sha: Optional[str],
    after_sha: str,
) -> str:
    """
    Fetch push diff via GitHub REST API using an installation access token.
    Handles initial branch pushes (all-zero `before_sha`) cleanly.
    """
    token = get_installation_access_token(installation_id)
    zero_sha = "0" * 40
    if not before_sha or before_sha == zero_sha:
        url = f"{GITHUB_API_BASE}/repos/{repo_full_name}/commits/{after_sha}"
    else:
        url = f"{GITHUB_API_BASE}/repos/{repo_full_name}/compare/{before_sha}...{after_sha}"

    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        resp = client.get(
            url,
            headers=_installation_headers(token, accept="application/vnd.github.v3.diff"),
        )
        resp.raise_for_status()
        return resp.text


def _extract_owner_repo(repo: Repository) -> Optional[str]:
    if repo.name and "/" in repo.name:
        return repo.name.strip()
    if repo.clone_url and "github.com/" in repo.clone_url:
        part = repo.clone_url.split("github.com/", 1)[1].rstrip("/")
        if part.endswith(".git"):
            part = part[:-4]
        if "/" in part:
            return part
    return None


def download_repository_archive(repo: Repository, target_dir: str) -> str:
    """
    Download and safely extract a GitHub repository zipball into `target_dir`.
    Uses an installation access token when available (supporting private repos).
    Returns the extracted repository root directory path.
    """
    repo_full_name = _extract_owner_repo(repo)
    if not repo_full_name:
        raise ValueError(f"Cannot determine GitHub 'owner/repo' for repository '{repo.name}'.")

    branch = repo.default_branch or "main"
    zip_url = f"{GITHUB_API_BASE}/repos/{repo_full_name}/zipball/{branch}"

    use_app_auth = (
        repo.installation_id is not None
        and bool(settings.GITHUB_APP_ID)
        and bool(settings.GITHUB_PRIVATE_KEY)
    )
    if use_app_auth:
        token = get_installation_access_token(repo.installation_id)
        headers = _installation_headers(token)
    else:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "AI-Code-Review-Assistant/1.0",
        }

    zip_path = os.path.join(target_dir, "repo.zip")
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        resp = client.get(zip_url, headers=headers)
        resp.raise_for_status()
        with open(zip_path, "wb") as f:
            f.write(resp.content)

    extract_base = Path(target_dir) / "extracted"
    extract_base.mkdir(parents=True, exist_ok=True)
    base_resolved = extract_base.resolve()

    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            dest_path = (extract_base / member.filename).resolve()
            if not str(dest_path).startswith(str(base_resolved)):
                raise ValueError("Unsafe path detected in repository archive.")
        zf.extractall(extract_base)

    # GitHub zipballs wrap files inside a single top-level `<owner>-<repo>-<sha>` folder
    subdirs = [p for p in extract_base.iterdir() if p.is_dir()]
    if len(subdirs) == 1:
        return str(subdirs[0])
    return str(extract_base)
