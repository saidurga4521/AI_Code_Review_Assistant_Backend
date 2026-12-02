import hashlib
import hmac
import json
import logging
from typing import Optional

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ai_code_review_assistant_backend.config import settings
from ai_code_review_assistant_backend.db.models import (
    GitHubInstallation,
    PRReview,
    Repository,
    WebhookDelivery,
)
from ai_code_review_assistant_backend.db.session import SessionLocal, get_db
from ai_code_review_assistant_backend.services.github_app_service import (
    fetch_pull_request_diff,
    fetch_push_diff,
    invalidate_installation_token,
    mark_installation_uninstalled,
    mark_repositories_disconnected,
    upsert_github_repository,
)
from ai_code_review_assistant_backend.services.review_service import review_pull_request

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/webhooks",
    tags=["Github Webhooks"],
)


def verify_github_signature(
    payload_bytes: bytes,
    signature_header: Optional[str],
    secret: Optional[str],
) -> bool:
    """
    Verifies that the request came from GitHub using HMAC-SHA256 on the raw request body.
    """
    if not secret:
        # Local development fallback when GITHUB_WEBHOOK_SECRET is unset
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False

    expected_signature = "sha256=" + hmac.new(
        key=secret.encode("utf-8"),
        msg=payload_bytes,
        digestmod=hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(expected_signature, signature_header)


def _record_delivery_if_new(
    db: Session,
    delivery_id: Optional[str],
    event_type: str,
) -> bool:
    """
    Record `X-GitHub-Delivery` atomically to prevent duplicate processing on GitHub retries.
    Returns True if this delivery is new, False if already processed.
    """
    if not delivery_id:
        return True

    existing = (
        db.query(WebhookDelivery)
        .filter(WebhookDelivery.delivery_id == delivery_id)
        .first()
    )
    if existing:
        return False

    try:
        db.add(WebhookDelivery(delivery_id=delivery_id, event_type=event_type))
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _run_background_review(
    repo_id: int,
    installation_id: Optional[int],
    repo_full_name: str,
    pr_number: Optional[int],
    commit_sha: Optional[str],
    before_sha: Optional[str],
    inline_diff_text: Optional[str],
    fallback_diff_url: Optional[str],
) -> None:
    """
    Background worker that fetches the PR/Push diff (using GitHub App installation token when available)
    and executes `review_pull_request()` using an independent DB session.
    """
    db = SessionLocal()
    try:
        # Guard against duplicate reviews for the exact same commit SHA
        if commit_sha:
            duplicate_query = db.query(PRReview).filter(
                PRReview.repo_id == repo_id,
                PRReview.commit_hash == commit_sha,
            )
            if pr_number is not None:
                duplicate_query = duplicate_query.filter(PRReview.pr_number == pr_number)
            if duplicate_query.first():
                logger.info(
                    "Skipping duplicate review for repo_id=%s pr=%s commit=%s",
                    repo_id,
                    pr_number,
                    commit_sha,
                )
                return

        diff_text = inline_diff_text
        if not diff_text:
            use_app_auth = (
                installation_id is not None
                and bool(settings.GITHUB_APP_ID)
                and bool(settings.GITHUB_PRIVATE_KEY)
            )
            if use_app_auth:
                if pr_number is not None:
                    diff_text = fetch_pull_request_diff(
                        installation_id=installation_id,
                        repo_full_name=repo_full_name,
                        pr_number=pr_number,
                    )
                elif commit_sha:
                    diff_text = fetch_push_diff(
                        installation_id=installation_id,
                        repo_full_name=repo_full_name,
                        before_sha=before_sha,
                        after_sha=commit_sha,
                    )
            elif fallback_diff_url:
                with httpx.Client(timeout=20.0, follow_redirects=True) as client:
                    resp = client.get(
                        fallback_diff_url,
                        headers={"User-Agent": "AI-Code-Review-Assistant/1.0"},
                    )
                    resp.raise_for_status()
                    diff_text = resp.text

        if not diff_text or not diff_text.strip():
            logger.info("Skipping review for repo_id=%s: empty diff.", repo_id)
            return

        review_pull_request(
            repo_id=repo_id,
            diff_text=diff_text,
            db=db,
            pr_number=pr_number,
            commit_sha=commit_sha,
        )
    except Exception:
        db.rollback()
        logger.exception(
            "Background AI review failed for repo_id=%s pr=%s commit=%s",
            repo_id,
            pr_number,
            commit_sha,
        )
    finally:
        db.close()


@router.post("/github", status_code=status.HTTP_202_ACCEPTED)
async def github_webhook_handler(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
    x_github_event: Optional[str] = Header(None, alias="X-GitHub-Event"),
    x_github_delivery: Optional[str] = Header(None, alias="X-GitHub-Delivery"),
    db: Session = Depends(get_db),
):
    """
    Centralized multi-tenant GitHub App webhook receiver.
    Handles installation lifecycle events, repository sync events, and async PR/push reviews.
    """
    # 1. Read raw request body & verify HMAC signature
    raw_body = await request.body()

    if not verify_github_signature(raw_body, x_hub_signature_256, settings.GITHUB_WEBHOOK_SECRET):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing GitHub webhook signature (X-Hub-Signature-256).",
        )

    # 2. Handle GitHub handshake 'ping' event
    if x_github_event == "ping":
        return {
            "status": "ok",
            "message": "GitHub Webhook handshake successful!",
        }

    supported_events = (
        "installation",
        "installation_repositories",
        "pull_request",
        "push",
    )
    if x_github_event not in supported_events:
        return {
            "status": "ignored",
            "message": f"Event '{x_github_event}' is not processed.",
        }

    # 3. Parse JSON payload
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload.",
        )

    # 4. Deduplicate GitHub delivery retries
    if not _record_delivery_if_new(db, x_github_delivery, x_github_event):
        return {
            "status": "duplicate",
            "message": f"Delivery '{x_github_delivery}' already processed.",
        }

    # 5. Handle GitHub App installation lifecycle events
    if x_github_event == "installation":
        action = payload.get("action")
        inst_data = payload.get("installation") or {}
        installation_id = inst_data.get("id")
        if not installation_id:
            raise HTTPException(status_code=400, detail="Missing installation ID.")

        if action == "deleted":
            mark_installation_uninstalled(db, installation_id)
            return {"status": "uninstalled", "installation_id": installation_id}

        installation = (
            db.query(GitHubInstallation)
            .filter(GitHubInstallation.installation_id == installation_id)
            .first()
        )

        if action == "suspend" and installation:
            invalidate_installation_token(installation_id)
            installation.is_active = False
            db.commit()
            return {"status": "suspended", "installation_id": installation_id}

        if action in ("created", "unsuspend", "new_permissions_accepted") and installation:
            installation.is_active = True
            for gh_repo in payload.get("repositories", []):
                upsert_github_repository(
                    db=db,
                    repo_data=gh_repo,
                    installation_id=installation_id,
                    user_id=installation.user_id,
                )
            db.commit()
            return {"status": "synced", "installation_id": installation_id}

        return {
            "status": "acknowledged",
            "message": f"Installation action '{action}' recorded (awaiting user callback link).",
        }

    # 6. Handle repository additions/removals on an existing installation
    if x_github_event == "installation_repositories":
        inst_data = payload.get("installation") or {}
        installation_id = inst_data.get("id")
        installation = (
            db.query(GitHubInstallation)
            .filter(
                GitHubInstallation.installation_id == installation_id,
                GitHubInstallation.is_active.is_(True),
            )
            .first()
        )
        if not installation:
            return {
                "status": "ignored",
                "message": "Installation is not linked to a website user yet.",
            }

        for gh_repo in payload.get("repositories_added", []):
            upsert_github_repository(
                db=db,
                repo_data=gh_repo,
                installation_id=installation_id,
                user_id=installation.user_id,
            )
        db.commit()

        removed_ids = [
            r.get("id") for r in payload.get("repositories_removed", []) if r.get("id")
        ]
        mark_repositories_disconnected(db, removed_ids, installation_id)

        return {
            "status": "updated",
            "installation_id": installation_id,
            "added": len(payload.get("repositories_added", [])),
            "removed": len(removed_ids),
        }

    # 7. Handle 'pull_request' and 'push' events
    repo_data = payload.get("repository") or {}
    github_repo_id = repo_data.get("id")
    repo_full_name = repo_data.get("full_name") or repo_data.get("name")
    clone_url = repo_data.get("clone_url")
    installation_id = (payload.get("installation") or {}).get("id")

    before_sha = None
    if x_github_event == "pull_request":
        action = payload.get("action")
        if action not in ("opened", "synchronize", "reopened"):
            return {
                "status": "ignored",
                "message": f"PR action '{action}' does not require an automated review.",
            }
        pr_data = payload.get("pull_request") or {}
        pr_number = pr_data.get("number")
        commit_sha = (pr_data.get("head") or {}).get("sha")
        diff_url = pr_data.get("diff_url")
    else:
        if payload.get("deleted"):
            return {
                "status": "ignored",
                "message": "Branch deletion push ignored.",
            }
        pr_number = None
        before_sha = payload.get("before")
        commit_sha = payload.get("after")
        compare_url = payload.get("compare")
        diff_url = f"{compare_url}.diff" if compare_url else None

    # 8. Resolve repository in PostgreSQL (or auto-register if linked to an active installation)
    repo = None
    if github_repo_id:
        repo = db.query(Repository).filter(Repository.github_repo_id == github_repo_id).first()
    if not repo and clone_url:
        repo = db.query(Repository).filter(Repository.clone_url == clone_url).first()
    if not repo and repo_full_name:
        repo = db.query(Repository).filter(
            (Repository.name == repo_full_name) | (Repository.name == repo_data.get("name"))
        ).first()

    if not repo and installation_id:
        installation = (
            db.query(GitHubInstallation)
            .filter(
                GitHubInstallation.installation_id == installation_id,
                GitHubInstallation.is_active.is_(True),
            )
            .first()
        )
        if installation:
            repo = upsert_github_repository(
                db=db,
                repo_data=repo_data,
                installation_id=installation_id,
                user_id=installation.user_id,
            )
            db.commit()
            db.refresh(repo)

    if not repo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repository '{repo_full_name}' is not registered or linked to an active installation.",
        )

    if repo.connection_status in ("DISCONNECTED", "UNINSTALLED"):
        return {
            "status": "ignored",
            "message": f"Repository '{repo.name}' has connection status '{repo.connection_status}'.",
        }

    # Check duplicate commit before queueing background work
    if commit_sha:
        dup_q = db.query(PRReview).filter(
            PRReview.repo_id == repo.id,
            PRReview.commit_hash == commit_sha,
        )
        if pr_number is not None:
            dup_q = dup_q.filter(PRReview.pr_number == pr_number)
        if dup_q.first():
            return {
                "status": "skipped",
                "message": f"Commit '{commit_sha}' was already reviewed.",
            }

    # 9. Queue asynchronous AI review so webhook returns immediately
    effective_installation_id = installation_id or repo.installation_id
    background_tasks.add_task(
        _run_background_review,
        repo_id=repo.id,
        installation_id=effective_installation_id,
        repo_full_name=repo.name,
        pr_number=pr_number,
        commit_sha=commit_sha,
        before_sha=before_sha,
        inline_diff_text=payload.get("diff_text"),
        fallback_diff_url=diff_url,
    )

    return {
        "status": "queued",
        "repository": repo.name,
        "pr_number": pr_number,
        "commit_sha": commit_sha,
    }
