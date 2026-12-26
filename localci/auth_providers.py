"""Authentication providers (GitHub OAuth today; extend here later)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx

if TYPE_CHECKING:
    from localci.auth_config import AuthConfig


@dataclass(frozen=True)
class OAuthIdentity:
    github_id: int
    login: str
    email: str | None


class AuthProvider(ABC):
    name: str

    @abstractmethod
    def available(self, config: AuthConfig) -> bool:
        raise NotImplementedError


class GitHubOAuthProvider(AuthProvider):
    name = "github"
    authorize_url = "https://github.com/login/oauth/authorize"
    token_url = "https://github.com/login/oauth/access_token"
    user_url = "https://api.github.com/user"

    def available(self, config: AuthConfig) -> bool:
        return bool(config.github_client_id and config.github_client_secret)

    def oauth_scope(self, config: AuthConfig) -> str:
        scope = "read:user user:email"
        if any(entry.startswith("org:") and entry[4:].strip() for entry in config.github_allowlist):
            scope += " read:org"
        return scope

    def authorize_url_for(self, config: AuthConfig, state: str, redirect_uri: str, challenge: str) -> str:
        params = {
            "client_id": config.github_client_id,
            "redirect_uri": redirect_uri,
            "scope": self.oauth_scope(config),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{self.authorize_url}?{urlencode(params)}"

    async def exchange(self, config: AuthConfig, code: str, redirect_uri: str, verifier: str) -> str:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                self.token_url,
                headers={"Accept": "application/json"},
                json={
                    "client_id": config.github_client_id,
                    "client_secret": config.github_client_secret,
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": redirect_uri,
                },
            )
            response.raise_for_status()
            payload = response.json()
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("GitHub did not return an access token")
        return token

    async def identity(self, access_token: str) -> OAuthIdentity:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {access_token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        async with httpx.AsyncClient(timeout=30) as client:
            user_response = await client.get(self.user_url, headers=headers)
            user_response.raise_for_status()
            user = user_response.json()
            emails_response = await client.get("https://api.github.com/user/emails", headers=headers)
            emails_response.raise_for_status()
            emails = emails_response.json()
            if not isinstance(emails, list):
                raise RuntimeError("GitHub emails response was not a list")
            email = self._verified_email(emails)
        login = user.get("login")
        if not isinstance(login, str) or not login:
            raise RuntimeError("GitHub user response missing login")
        github_id = user.get("id")
        if type(github_id) is not int or not 0 < github_id < 2**63:
            raise RuntimeError("GitHub user response missing numeric ID")
        return OAuthIdentity(github_id=github_id, login=login, email=email)

    def _verified_email(self, emails: list) -> str | None:
        verified = [item for item in emails if item.get("verified") is True and item.get("email")]
        primary = next((item["email"] for item in verified if item.get("primary")), None)
        if primary:
            return primary
        if verified:
            return verified[0]["email"]
        return None

    async def allowed(self, config: AuthConfig, access_token: str, github_id: int) -> bool:
        if not config.github_allowlist:
            return False
        for entry in config.github_allowlist:
            if entry.startswith("org:"):
                org = entry[4:].strip()
                if not org:
                    continue
                if await self._member_of(access_token, org):
                    return True
            elif entry == f"id:{github_id}":
                return True
        return False

    async def _member_of(self, access_token: str, org: str) -> bool:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {access_token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        page = 1
        async with httpx.AsyncClient(timeout=30) as client:
            while page <= 5:
                response = await client.get(
                    "https://api.github.com/user/memberships/orgs",
                    headers=headers,
                    params={"per_page": 100, "page": page},
                )
                response.raise_for_status()
                memberships = response.json()
                if not isinstance(memberships, list) or not memberships:
                    break
                for item in memberships:
                    org_login = ((item.get("organization") or {}).get("login") or "").casefold()
                    if org_login == org.casefold() and item.get("state") == "active":
                        return True
                page += 1
        return False
