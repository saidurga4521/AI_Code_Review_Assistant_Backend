import hashlib
import hmac
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

# Configure an isolated temporary SQLite database BEFORE importing the FastAPI app
_TEST_TMPDIR = tempfile.TemporaryDirectory()
_TEST_DB_PATH = os.path.join(_TEST_TMPDIR.name, "test_github_integration.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"
os.environ["GITHUB_WEBHOOK_SECRET"] = "test-webhook-secret"
os.environ["GITHUB_APP_ID"] = "123456"
os.environ["GITHUB_APP_SLUG"] = "ai-code-reviewer-test"

from fastapi.testclient import TestClient  # noqa: E402

from ai_code_review_assistant_backend.config import settings  # noqa: E402
from ai_code_review_assistant_backend.db.models import (  # noqa: E402
    GitHubInstallation,
    PRReview,
    Repository,
    User,
    WebhookDelivery,
)
from ai_code_review_assistant_backend.db.session import Base, SessionLocal, engine  # noqa: E402
from ai_code_review_assistant_backend.main import app  # noqa: E402
from ai_code_review_assistant_backend.services import github_app_service  # noqa: E402


def _generate_test_rsa_pem() -> str:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem.decode("utf-8")


TEST_PRIVATE_KEY_PEM = _generate_test_rsa_pem()


def _sign_webhook_payload(payload_bytes: bytes, secret: str) -> str:
    digest = hmac.new(
        key=secret.encode("utf-8"),
        msg=payload_bytes,
        digestmod=hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


class TestGitHubIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        settings.GITHUB_WEBHOOK_SECRET = "test-webhook-secret"
        settings.GITHUB_APP_ID = "123456"
        settings.GITHUB_APP_SLUG = "ai-code-reviewer-test"
        settings.GITHUB_PRIVATE_KEY = TEST_PRIVATE_KEY_PEM
        settings.GITHUB_CLIENT_ID = None
        settings.GITHUB_CLIENT_SECRET = None
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        engine.dispose()
        _TEST_TMPDIR.cleanup()

    def setUp(self):
        github_app_service._installation_token_cache.clear()
        db = SessionLocal()
        try:
            db.query(WebhookDelivery).delete()
            db.query(PRReview).delete()
            db.query(Repository).delete()
            db.query(GitHubInstallation).delete()
            db.query(User).delete()
            db.commit()
        finally:
            db.close()

    def _register_and_login(self, email: str, password: str = "StrongPass123!") -> str:
        reg_resp = self.client.post(
            "/api/v1/auth/register",
            json={"email": email, "password": password, "full_name": "Test Dev"},
        )
        self.assertEqual(reg_resp.status_code, 201, reg_resp.text)

        login_resp = self.client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        self.assertEqual(login_resp.status_code, 200, login_resp.text)
        return login_resp.json()["access_token"]

    def test_github_app_jwt_and_token_cache_refresh(self):
        app_jwt = github_app_service.create_github_app_jwt()
        decoded = jwt.decode(
            app_jwt,
            options={"verify_signature": False},
            algorithms=["RS256"],
        )
        self.assertEqual(decoded["iss"], "123456")
        self.assertEqual(decoded["exp"] - decoded["iat"], 600)

        future_expiry = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"token": "ghs_token_1", "expires_at": future_expiry}
        mock_resp.raise_for_status.return_value = None

        with patch("ai_code_review_assistant_backend.services.github_app_service.httpx.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value.__enter__.return_value
            mock_client.post.return_value = mock_resp

            t1 = github_app_service.get_installation_access_token(9001)
            t2 = github_app_service.get_installation_access_token(9001)
            self.assertEqual(t1, "ghs_token_1")
            self.assertEqual(t2, "ghs_token_1")
            self.assertEqual(mock_client.post.call_count, 1)

            # Force near-expiry to verify automatic refresh
            github_app_service._installation_token_cache[9001]["expires_at"] = (
                datetime.now(timezone.utc) + timedelta(seconds=30)
            )
            mock_resp.json.return_value = {"token": "ghs_token_2", "expires_at": future_expiry}
            t3 = github_app_service.get_installation_access_token(9001)
            self.assertEqual(t3, "ghs_token_2")
            self.assertEqual(mock_client.post.call_count, 2)

    def test_webhook_signature_verification(self):
        payload = json.dumps({"zen": "Keep it logically awesome."}).encode("utf-8")

        # Missing signature -> 401
        resp_missing = self.client.post(
            "/api/v1/webhooks/github",
            content=payload,
            headers={"X-GitHub-Event": "ping", "Content-Type": "application/json"},
        )
        self.assertEqual(resp_missing.status_code, 401)

        # Invalid signature -> 401
        resp_bad = self.client.post(
            "/api/v1/webhooks/github",
            content=payload,
            headers={
                "X-GitHub-Event": "ping",
                "X-Hub-Signature-256": "sha256=deadbeef",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(resp_bad.status_code, 401)

        # Valid signature -> 202
        sig = _sign_webhook_payload(payload, settings.GITHUB_WEBHOOK_SECRET)
        resp_ok = self.client.post(
            "/api/v1/webhooks/github",
            content=payload,
            headers={
                "X-GitHub-Event": "ping",
                "X-Hub-Signature-256": sig,
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(resp_ok.status_code, 202)
        self.assertEqual(resp_ok.json()["status"], "ok")

    def test_installation_callback_sync_and_multi_tenant_isolation(self):
        token_a = self._register_and_login("alice@example.com")
        token_b = self._register_and_login("bob@example.com")

        # 1. Connect URL includes signed state
        connect_resp = self.client.get(
            "/api/v1/github/connect-url",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(connect_resp.status_code, 200)
        install_url = connect_resp.json()["install_url"]
        self.assertIn("ai-code-reviewer-test", install_url)
        state = install_url.split("state=")[1]

        sample_repos = [
            {
                "id": 700001,
                "full_name": "alice/private-api",
                "clone_url": "https://github.com/alice/private-api.git",
                "default_branch": "main",
                "private": True,
            },
            {
                "id": 700002,
                "full_name": "alice/public-ui",
                "clone_url": "https://github.com/alice/public-ui.git",
                "default_branch": "main",
                "private": False,
            },
        ]

        with (
            patch(
                "ai_code_review_assistant_backend.api.v1.github.get_installation_details",
                return_value={"id": 555001, "account": {"login": "alice", "type": "User"}},
            ),
            patch(
                "ai_code_review_assistant_backend.services.github_app_service.fetch_installation_repositories",
                return_value=sample_repos,
            ),
        ):
            cb_resp = self.client.post(
                "/api/v1/github/callback",
                json={"installation_id": 555001, "setup_action": "install", "state": state},
                headers={"Authorization": f"Bearer {token_a}"},
            )
            self.assertEqual(cb_resp.status_code, 200, cb_resp.text)
            body = cb_resp.json()
            self.assertEqual(body["status"], "connected")
            self.assertEqual(len(body["synced_repositories"]), 2)
            alice_repo_id = body["synced_repositories"][0]["id"]

            # Bob cannot hijack Alice's installation_id
            hijack_resp = self.client.post(
                "/api/v1/github/callback",
                json={"installation_id": 555001, "setup_action": "install"},
                headers={"Authorization": f"Bearer {token_b}"},
            )
            self.assertEqual(hijack_resp.status_code, 403)

        # Alice sees status & repos; Bob sees none and gets 403 on Alice's repo/reviews
        status_a = self.client.get("/api/v1/github/status", headers={"Authorization": f"Bearer {token_a}"})
        self.assertEqual(status_a.status_code, 200)
        self.assertTrue(status_a.json()["connected"])
        self.assertEqual(status_a.json()["connected_repos_count"], 2)

        repos_b = self.client.get("/api/v1/repositories/", headers={"Authorization": f"Bearer {token_b}"})
        self.assertEqual(repos_b.status_code, 200)
        self.assertEqual(repos_b.json(), [])

        get_a_as_b = self.client.get(
            f"/api/v1/repositories/{alice_repo_id}",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(get_a_as_b.status_code, 403)

        reviews_a_as_b = self.client.get(
            f"/api/v1/repositories/{alice_repo_id}/reviews",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(reviews_a_as_b.status_code, 403)

    def test_webhook_pr_background_review_and_deduplication(self):
        token_a = self._register_and_login("owner@example.com")

        with (
            patch(
                "ai_code_review_assistant_backend.api.v1.github.get_installation_details",
                return_value={"id": 888001, "account": {"login": "owner", "type": "User"}},
            ),
            patch(
                "ai_code_review_assistant_backend.services.github_app_service.fetch_installation_repositories",
                return_value=[
                    {
                        "id": 900001,
                        "full_name": "owner/secure-service",
                        "clone_url": "https://github.com/owner/secure-service.git",
                        "default_branch": "main",
                        "private": True,
                    }
                ],
            ),
        ):
            cb_resp = self.client.post(
                "/api/v1/github/callback",
                json={"installation_id": 888001, "setup_action": "install"},
                headers={"Authorization": f"Bearer {token_a}"},
            )
            self.assertEqual(cb_resp.status_code, 200)
            repo_id = cb_resp.json()["synced_repositories"][0]["id"]

        pr_payload = {
            "action": "opened",
            "installation": {"id": 888001},
            "repository": {
                "id": 900001,
                "full_name": "owner/secure-service",
                "clone_url": "https://github.com/owner/secure-service.git",
                "default_branch": "main",
                "private": True,
            },
            "pull_request": {
                "number": 17,
                "head": {"sha": "abc123def456"},
                "diff_url": "https://github.com/owner/secure-service/pull/17.diff",
            },
        }
        raw_bytes = json.dumps(pr_payload).encode("utf-8")
        sig = _sign_webhook_payload(raw_bytes, settings.GITHUB_WEBHOOK_SECRET)

        def fake_review_pull_request(repo_id, diff_text, db, pr_number=None, commit_sha=None):
            review = PRReview(
                repo_id=repo_id,
                pr_number=pr_number,
                commit_hash=commit_sha,
                summary="Automated test review",
                risk_level="LOW",
            )
            db.add(review)
            db.commit()
            db.refresh(review)
            return {"review_id": review.id, "risk_level": "LOW", "summary": "Automated test review", "findings_count": 0}

        with (
            patch(
                "ai_code_review_assistant_backend.api.v1.webhooks.fetch_pull_request_diff",
                return_value="diff --git a/app.py b/app.py\n+print('hi')\n",
            ) as mock_fetch_diff,
            patch(
                "ai_code_review_assistant_backend.api.v1.webhooks.review_pull_request",
                side_effect=fake_review_pull_request,
            ) as mock_review,
        ):
            # 1. First PR webhook delivery -> queued & background task executes
            resp1 = self.client.post(
                "/api/v1/webhooks/github",
                content=raw_bytes,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": "delivery-uuid-1",
                    "X-Hub-Signature-256": sig,
                    "Content-Type": "application/json",
                },
            )
            self.assertEqual(resp1.status_code, 202)
            self.assertEqual(resp1.json()["status"], "queued")
            mock_fetch_diff.assert_called_once()
            mock_review.assert_called_once()

            # 2. Exact same delivery ID -> duplicate ignored
            resp2 = self.client.post(
                "/api/v1/webhooks/github",
                content=raw_bytes,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": "delivery-uuid-1",
                    "X-Hub-Signature-256": sig,
                    "Content-Type": "application/json",
                },
            )
            self.assertEqual(resp2.status_code, 202)
            self.assertEqual(resp2.json()["status"], "duplicate")
            self.assertEqual(mock_review.call_count, 1)

            # 3. Different delivery ID, same commit SHA -> skipped
            resp3 = self.client.post(
                "/api/v1/webhooks/github",
                content=raw_bytes,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": "delivery-uuid-2",
                    "X-Hub-Signature-256": sig,
                    "Content-Type": "application/json",
                },
            )
            self.assertEqual(resp3.status_code, 202)
            self.assertEqual(resp3.json()["status"], "skipped")
            self.assertEqual(mock_review.call_count, 1)

        # Verify review is visible via owner's authenticated API
        reviews_resp = self.client.get(
            f"/api/v1/repositories/{repo_id}/reviews",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(reviews_resp.status_code, 200)
        self.assertEqual(len(reviews_resp.json()), 1)
        self.assertEqual(reviews_resp.json()[0]["commit_sha"], "abc123def456")

    def test_installation_repositories_and_uninstall_events(self):
        token_a = self._register_and_login("syncuser@example.com")

        with (
            patch(
                "ai_code_review_assistant_backend.api.v1.github.get_installation_details",
                return_value={"id": 777001, "account": {"login": "syncuser", "type": "User"}},
            ),
            patch(
                "ai_code_review_assistant_backend.services.github_app_service.fetch_installation_repositories",
                return_value=[],
            ),
        ):
            self.client.post(
                "/api/v1/github/callback",
                json={"installation_id": 777001, "setup_action": "install"},
                headers={"Authorization": f"Bearer {token_a}"},
            )

        # Add a repo via installation_repositories webhook
        add_payload = json.dumps(
            {
                "action": "added",
                "installation": {"id": 777001},
                "repositories_added": [
                    {"id": 600001, "full_name": "syncuser/new-repo", "private": True}
                ],
                "repositories_removed": [],
            }
        ).encode("utf-8")
        resp_add = self.client.post(
            "/api/v1/webhooks/github",
            content=add_payload,
            headers={
                "X-GitHub-Event": "installation_repositories",
                "X-GitHub-Delivery": "delivery-add-1",
                "X-Hub-Signature-256": _sign_webhook_payload(add_payload, settings.GITHUB_WEBHOOK_SECRET),
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(resp_add.status_code, 202)
        self.assertEqual(resp_add.json()["added"], 1)

        repos_list = self.client.get("/api/v1/repositories/", headers={"Authorization": f"Bearer {token_a}"}).json()
        self.assertEqual(len(repos_list), 1)
        self.assertEqual(repos_list[0]["connection_status"], "CONNECTED")
        self.assertTrue(repos_list[0]["is_private"])

        # Uninstall app -> repo marked UNINSTALLED
        uninstall_payload = json.dumps(
            {"action": "deleted", "installation": {"id": 777001}}
        ).encode("utf-8")
        resp_uninstall = self.client.post(
            "/api/v1/webhooks/github",
            content=uninstall_payload,
            headers={
                "X-GitHub-Event": "installation",
                "X-GitHub-Delivery": "delivery-uninstall-1",
                "X-Hub-Signature-256": _sign_webhook_payload(uninstall_payload, settings.GITHUB_WEBHOOK_SECRET),
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(resp_uninstall.status_code, 202)
        self.assertEqual(resp_uninstall.json()["status"], "uninstalled")

        repos_after = self.client.get("/api/v1/repositories/", headers={"Authorization": f"Bearer {token_a}"}).json()
        self.assertEqual(repos_after[0]["connection_status"], "UNINSTALLED")
