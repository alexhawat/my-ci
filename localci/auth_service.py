"""Optional dashboard login orchestration."""

from __future__ import annotations

from localci.auth_config import AuthConfig, load_auth_config
from localci.auth_mailer import SignupMailer, SmtpSignupMailer
from localci.auth_providers import GitHubOAuthProvider
from localci.auth_store import AuthStore


class AuthService:
    def __init__(self, controller, config: AuthConfig, mailer: SignupMailer | None = None):
        self.controller = controller
        self.config = config
        self.store = AuthStore(controller.store)
        self.github = GitHubOAuthProvider()
        self.mailer: SignupMailer | None = mailer
        if config.signup_enabled and self.mailer is None:
            self.mailer = SmtpSignupMailer.from_config(config)

    @classmethod
    def from_controller(cls, controller) -> AuthService | None:
        config = load_auth_config(controller.base_url)
        if config is None:
            return None
        return cls(controller, config)

    def seed_admin(self) -> None:
        email = self.config.admin_email
        password = self.config.admin_password
        if not email or not password:
            return
        if self.store.user_by_email(email):
            return
        self.store.create_local_user(email, password)
