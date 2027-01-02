"""Custom OAuth2 implementation for EKZ."""

from __future__ import annotations

import base64
import logging
from typing import Any

from aiohttp import ClientTimeout
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import AUTH_IMPL_PUBLIC_CLIENT

_LOGGER = logging.getLogger(__name__)

_TOKEN_REQUEST_TIMEOUT = ClientTimeout(total=30)


def pkce_implementation_domain(client_id: str) -> str:
    """Return a per-client_id implementation key so multiple PKCE entries don't collide."""
    return f"{AUTH_IMPL_PUBLIC_CLIENT}_{client_id}"


class EKZOAuth2Implementation(config_entry_oauth2_flow.LocalOAuth2Implementation):
    """Custom OAuth2 implementation for EKZ.

    Supports both confidential clients (client_id + client_secret, sent via
    HTTP Basic auth) and public clients (client_id only, using PKCE). The
    client type is auto-detected from whether a client_secret is present.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        domain: str,
        client_id: str,
        client_secret: str,
        authorize_url: str,
        token_url: str,
    ) -> None:
        """Initialize, detecting confidential vs. public client type."""
        super().__init__(
            hass, domain, client_id, client_secret, authorize_url, token_url
        )
        self._is_public_client = not client_secret
        self._pkce_code_verifier: str | None = (
            config_entry_oauth2_flow.LocalOAuth2ImplementationWithPkce.generate_code_verifier()
            if self._is_public_client
            else None
        )

    @property
    def extra_authorize_data(self) -> dict[str, Any]:
        """Extra data that needs to be appended to the authorize url."""
        if not self._is_public_client or self._pkce_code_verifier is None:
            return {}
        return {
            "code_challenge": config_entry_oauth2_flow.LocalOAuth2ImplementationWithPkce.compute_code_challenge(
                self._pkce_code_verifier
            ),
            "code_challenge_method": "S256",
        }

    def _encode_credentials(self) -> str:
        """Encode client credentials as Base64 for HTTP Basic auth."""
        credentials = f"{self.client_id}:{self.client_secret}"
        return base64.b64encode(credentials.encode()).decode()

    async def async_resolve_external_data(self, external_data: Any) -> dict[str, Any]:
        """Resolve external data to tokens.

        Confidential clients authenticate via HTTP Basic auth (EKZ requires
        this NOT in the request body). Public clients have no client_secret
        and instead authenticate via PKCE, sending client_id and
        code_verifier in the body.
        """
        data: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": str(external_data["code"]),
            "redirect_uri": str(external_data["state"]["redirect_uri"]),
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}

        if self._is_public_client:
            data["client_id"] = self.client_id
            if self._pkce_code_verifier is not None:
                data["code_verifier"] = self._pkce_code_verifier
        else:
            headers["Authorization"] = f"Basic {self._encode_credentials()}"

        return await self._async_token_request(data, headers)

    async def _async_refresh_token(self, token: dict[str, Any]) -> dict[str, Any]:
        """Refresh tokens, using HTTP Basic auth or PKCE depending on client type."""
        data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": str(token["refresh_token"]),
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}

        if self._is_public_client:
            data["client_id"] = self.client_id
        else:
            headers["Authorization"] = f"Basic {self._encode_credentials()}"

        new_token = await self._async_token_request(data, headers)
        return {**token, **new_token}

    async def _async_token_request(
        self, data: dict[str, str], headers: dict[str, str]
    ) -> dict[str, Any]:
        """POST a token request and return the decoded JSON response."""
        session = async_get_clientsession(self.hass)
        async with session.post(
            self.token_url,
            headers=headers,
            data=data,
            timeout=_TOKEN_REQUEST_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                error_text = await resp.text()
                _LOGGER.debug(
                    "Token request failed with %s: %s",
                    resp.status,
                    error_text,
                )
            resp.raise_for_status()
            result: dict[str, Any] = await resp.json()
            return result
