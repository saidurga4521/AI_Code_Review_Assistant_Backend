from typing import List, Optional
from pydantic import BaseModel, Field
from ai_code_review_assistant_backend.schemas.repository import RepositoryResponse


class GitHubConnectUrlResponse(BaseModel):
    install_url: str


class GitHubCallbackRequest(BaseModel):
    installation_id: int = Field(..., description="GitHub App installation ID")
    setup_action: Optional[str] = Field(None, description="install or update")
    code: Optional[str] = Field(None, description="OAuth code from GitHub callback if OAuth is enabled")
    state: Optional[str] = Field(None, description="Signed state token tying installation to website user")


class GitHubInstallationStatusResponse(BaseModel):
    connected: bool
    installation_id: Optional[int] = None
    account_login: Optional[str] = None
    account_type: Optional[str] = None
    manage_url: Optional[str] = None
    connected_repos_count: int = 0


class GitHubCallbackResponse(BaseModel):
    status: str
    installation_id: int
    account_login: Optional[str] = None
    synced_repositories: List[RepositoryResponse] = []
