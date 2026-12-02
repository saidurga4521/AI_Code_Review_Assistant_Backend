from typing import List
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from ai_code_review_assistant_backend.api.v1.auth import get_current_user
from ai_code_review_assistant_backend.config import settings
from ai_code_review_assistant_backend.db.models import GitHubInstallation, Repository, User
from ai_code_review_assistant_backend.db.session import get_db
from ai_code_review_assistant_backend.schemas.github import (
    GitHubCallbackRequest,
    GitHubCallbackResponse,
    GitHubConnectUrlResponse,
    GitHubInstallationStatusResponse,
)
from ai_code_review_assistant_backend.schemas.repository import RepositoryResponse
from ai_code_review_assistant_backend.services.github_app_service import (
    create_github_state_token,
    get_installation_details,
    sync_installation_repositories,
    verify_github_state_token,
    verify_oauth_installation_access,
)

router = APIRouter(
    prefix="/github",
    tags=["GitHub App Integration"],
)


@router.get("/connect-url", response_model=GitHubConnectUrlResponse)
def get_github_connect_url(current_user: User = Depends(get_current_user)):
    """
    Generate the GitHub App installation URL with a signed state token
    linking the installation flow to the currently authenticated user.
    """
    if not settings.GITHUB_APP_SLUG:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="GITHUB_APP_SLUG is not configured on the backend.",
        )

    state = create_github_state_token(current_user.id)
    install_url = f"https://github.com/apps/{settings.GITHUB_APP_SLUG}/installations/new?state={state}"
    return GitHubConnectUrlResponse(install_url=install_url)


@router.post("/callback", response_model=GitHubCallbackResponse)
def complete_github_installation_callback(
    request: GitHubCallbackRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Finalize GitHub App installation after GitHub redirects back to the frontend.
    Verifies ownership, saves the GitHubInstallation <-> User mapping, and syncs selected repos.
    """
    # 1. Verify signed state token if provided
    if request.state and not verify_github_state_token(request.state, current_user.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or expired GitHub installation state token.",
        )

    # 2. If GitHub OAuth credentials are configured, require and verify the OAuth code
    if settings.GITHUB_CLIENT_ID and settings.GITHUB_CLIENT_SECRET:
        if not request.code:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing GitHub OAuth authorization code.",
            )
        try:
            has_access = verify_oauth_installation_access(request.code, request.installation_id)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to verify GitHub installation via OAuth: {str(exc)}",
            )
        if not has_access:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Authenticated GitHub user does not own or manage this installation.",
            )

    # 3. Prevent hijacking an installation already linked to a different website user
    existing_installation = (
        db.query(GitHubInstallation)
        .filter(GitHubInstallation.installation_id == request.installation_id)
        .first()
    )
    if existing_installation and existing_installation.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This GitHub App installation is already linked to another account.",
        )

    # 4. Fetch authoritative installation metadata from GitHub
    try:
        inst_details = get_installation_details(request.installation_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not fetch installation details from GitHub: {str(exc)}",
        )

    account = inst_details.get("account") or {}
    account_login = account.get("login")
    account_type = account.get("type")

    # 5. Upsert GitHubInstallation mapping
    if existing_installation:
        existing_installation.account_login = account_login
        existing_installation.account_type = account_type
        existing_installation.is_active = True
    else:
        installation = GitHubInstallation(
            installation_id=request.installation_id,
            user_id=current_user.id,
            account_login=account_login,
            account_type=account_type,
            is_active=True,
        )
        db.add(installation)
    db.commit()

    # 6. Sync authorized repositories into PostgreSQL for this user
    try:
        synced_repos = sync_installation_repositories(
            db=db,
            installation_id=request.installation_id,
            user_id=current_user.id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Connected installation, but failed to sync repositories: {str(exc)}",
        )

    return GitHubCallbackResponse(
        status="connected",
        installation_id=request.installation_id,
        account_login=account_login,
        synced_repositories=synced_repos,
    )


@router.get("/status", response_model=GitHubInstallationStatusResponse)
def get_github_installation_status(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the current user's GitHub App connection status and repository count."""
    installation = (
        db.query(GitHubInstallation)
        .filter(
            GitHubInstallation.user_id == current_user.id,
            GitHubInstallation.is_active.is_(True),
        )
        .order_by(GitHubInstallation.updated_at.desc())
        .first()
    )

    if not installation:
        return GitHubInstallationStatusResponse(connected=False, connected_repos_count=0)

    connected_count = (
        db.query(Repository)
        .filter(
            Repository.user_id == current_user.id,
            Repository.installation_id == installation.installation_id,
            Repository.connection_status == "CONNECTED",
        )
        .count()
    )

    manage_url = (
        f"https://github.com/settings/installations/{installation.installation_id}"
        if installation.account_type == "User"
        else f"https://github.com/organizations/{installation.account_login}/settings/installations/{installation.installation_id}"
    )

    return GitHubInstallationStatusResponse(
        connected=True,
        installation_id=installation.installation_id,
        account_login=installation.account_login,
        account_type=installation.account_type,
        manage_url=manage_url,
        connected_repos_count=connected_count,
    )


@router.post("/sync", response_model=List[RepositoryResponse])
def sync_user_github_repositories(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Manually re-sync repositories from GitHub for the user's active installation."""
    installation = (
        db.query(GitHubInstallation)
        .filter(
            GitHubInstallation.user_id == current_user.id,
            GitHubInstallation.is_active.is_(True),
        )
        .order_by(GitHubInstallation.updated_at.desc())
        .first()
    )
    if not installation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active GitHub App installation found for this user.",
        )

    try:
        return sync_installation_repositories(
            db=db,
            installation_id=installation.installation_id,
            user_id=current_user.id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to sync repositories from GitHub: {str(exc)}",
        )
