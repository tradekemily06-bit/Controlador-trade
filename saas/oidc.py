from __future__ import annotations

from collections.abc import Callable, Sequence
from urllib.parse import urlparse

from saas.contracts import SaaSRole
from saas.identity import IdentityRequiredError, TrustedIdentity


class OIDCIdentityProvider:
    """Verify OIDC access tokens and resolve an authorized tenant membership.

    The provider deliberately requires application-supplied token, membership,
    and revocation callbacks. It never trusts a tenant or role supplied outside
    the verified token plus the authoritative membership resolver.
    """

    _SUPPORTED_ALGORITHMS = frozenset({"RS256", "PS256", "ES256"})

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_uri: str,
        token_provider: Callable[[], str | None],
        membership_resolver: Callable[[str, str, SaaSRole], bool],
        revocation_checker: Callable[[str, str], bool],
        tenant_claim: str = "tenant_id",
        role_claim: str = "role",
        algorithms: Sequence[str] = ("RS256",),
        leeway_seconds: int = 30,
        jwt_module=None,
        jwks_client=None,
    ) -> None:
        self.issuer = self._https_url(issuer, "issuer")
        self.audience = self._required(audience, "audience")
        self.jwks_uri = self._https_url(jwks_uri, "jwks_uri")
        self.token_provider = self._required_callable(token_provider, "token_provider")
        self.membership_resolver = self._required_callable(membership_resolver, "membership_resolver")
        self.revocation_checker = self._required_callable(revocation_checker, "revocation_checker")
        self.tenant_claim = self._required(tenant_claim, "tenant_claim")
        self.role_claim = self._required(role_claim, "role_claim")
        normalized_algorithms = tuple(dict.fromkeys(algorithms))
        if not normalized_algorithms or any(a not in self._SUPPORTED_ALGORITHMS for a in normalized_algorithms):
            raise ValueError("algorithms must be a non-empty subset of RS256, PS256, ES256")
        self.algorithms = normalized_algorithms
        if not isinstance(leeway_seconds, int) or isinstance(leeway_seconds, bool) or not 0 <= leeway_seconds <= 120:
            raise ValueError("leeway_seconds must be between 0 and 120")
        self.leeway_seconds = leeway_seconds

        if jwt_module is None:
            try:
                import jwt as jwt_module
            except ImportError as exc:  # pragma: no cover - deployment extra
                raise RuntimeError("Install requirements-identity.txt to enable OIDC verification") from exc
        self._jwt = jwt_module
        if jwks_client is None:
            jwks_client = jwt_module.PyJWKClient(
                self.jwks_uri,
                cache_jwk_set=True,
                lifespan=300,
                timeout=5,
            )
        self._jwks = jwks_client

    @staticmethod
    def _required(value: str, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} is required")
        return value.strip()

    @classmethod
    def _https_url(cls, value: str, field: str) -> str:
        normalized = cls._required(value, field)
        parsed = urlparse(normalized)
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
        ):
            raise ValueError(f"{field} must be an absolute HTTPS URL without credentials, query, or fragment")
        return normalized

    @staticmethod
    def _required_callable(value, field: str):
        if not callable(value):
            raise ValueError(f"{field} must be callable")
        return value

    def resolve_identity(self) -> TrustedIdentity | None:
        token = self.token_provider()
        if token is None or not str(token).strip():
            return None
        token = str(token).strip()
        if len(token) > 65536:
            raise IdentityRequiredError("OIDC access token exceeds the accepted size")
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token:
            return None

        try:
            signing_key = self._jwks.get_signing_key_from_jwt(token).key
            claims = self._jwt.decode(
                token,
                signing_key,
                algorithms=list(self.algorithms),
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "jti"]},
            )
        except self._jwt.PyJWTError as exc:
            raise IdentityRequiredError("OIDC access token is invalid or expired") from exc
        except Exception as exc:
            raise IdentityRequiredError("OIDC signing key could not be resolved") from exc

        subject = claims.get("sub")
        tenant = claims.get(self.tenant_claim)
        jti = claims.get("jti")
        raw_role = claims.get(self.role_claim)
        if not all(isinstance(v, str) and v.strip() for v in (subject, tenant, jti, raw_role)):
            raise IdentityRequiredError("OIDC token is missing subject, tenant, role, or token ID")

        try:
            role = SaaSRole(raw_role.strip().upper())
        except ValueError as exc:
            raise IdentityRequiredError("OIDC token contains an unsupported role") from exc

        # The revocation source and membership resolver are mandatory deployment
        # controls. A JWT signature alone does not prove current tenant membership.
        try:
            revoked = self.revocation_checker(self.issuer, jti.strip())
            active_member = self.membership_resolver(subject.strip(), tenant.strip(), role)
        except Exception as exc:
            raise IdentityRequiredError("OIDC revocation or tenant membership service is unavailable") from exc
        if revoked:
            raise IdentityRequiredError("OIDC access token has been revoked")
        if not active_member:
            raise IdentityRequiredError("subject is not an active member of the requested tenant")

        return TrustedIdentity(
            subject_id=subject.strip(),
            tenant_id=tenant.strip(),
            role=role,
        )
