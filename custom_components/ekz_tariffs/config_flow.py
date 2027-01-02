from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import uuid
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from aiohttp import ClientError
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.util import dt as dt_util

from .api import EkzAuthError, EkzTariffsApi, EkzTariffsOAuthApi
from .const import (
    AUTH_TYPE_OAUTH,
    AUTH_TYPE_PUBLIC,
    CONF_ACCOUNT_ID,
    CONF_AUTH_TYPE,
    CONF_CLIENT_ID,
    CONF_EMS_INSTANCE_ID,
    CONF_INCLUDE_VAT,
    CONF_OAUTH_CLIENT_TYPE,
    CONF_REGIONAL_FEE,
    CONF_TARIFF_NAME,
    DEFAULT_TARIFF_NAME,
    DOMAIN,
    OAUTH2_AUTHORIZE,
    OAUTH2_SCOPES,
    OAUTH2_TOKEN,
    OAUTH_CLIENT_TYPE_CONFIDENTIAL,
    OAUTH_CLIENT_TYPE_PUBLIC,
    REGIONAL_FEE_CHOICES,
    REGIONAL_FEE_NONE,
)
from .coordinator import EkzTariffsConfigEntry
from .oauth_impl import EKZOAuth2Implementation, pkce_implementation_domain

_LOGGER = logging.getLogger(__name__)

# 400D expires 2026-12-31 in the EKZ area and is replaced by regional clusters
# 400D1-400D4 from 2027-01-01; 400D_E remains valid for EKZ Einsiedeln.
TARIFF_CHOICES = [
    "400D",
    "400D1",
    "400D2",
    "400D3",
    "400D4",
    "400D_E",
    "400F",
    "400ST",
    "400WP",
    "400L",
    "400LS",
    "16L",
    "16LS",
]

AUTH_TYPE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[AUTH_TYPE_PUBLIC, AUTH_TYPE_OAUTH],
        mode=SelectSelectorMode.LIST,
        translation_key="auth_type",
    )
)

OAUTH_CLIENT_TYPE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[OAUTH_CLIENT_TYPE_CONFIDENTIAL, OAUTH_CLIENT_TYPE_PUBLIC],
        mode=SelectSelectorMode.LIST,
        translation_key="oauth_client_type",
    )
)

TARIFF_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=TARIFF_CHOICES,
        mode=SelectSelectorMode.DROPDOWN,
    )
)

_REGIONAL_FEE_OPTION_TO_API: dict[str, str] = {
    fee.lower(): fee for fee in REGIONAL_FEE_CHOICES
}

REGIONAL_FEE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=list(_REGIONAL_FEE_OPTION_TO_API),
        mode=SelectSelectorMode.DROPDOWN,
        translation_key="regional_fee",
    )
)


def _regional_fee_from_option(option: str) -> str:
    """Map a lowercase selector option key back to the canonical EKZ API identifier."""
    return _REGIONAL_FEE_OPTION_TO_API.get(option.lower(), option)


def _decode_jwt_sub(raw_token: Any) -> str | None:
    """Extract the `sub` claim from a JWT string without signature verification."""
    if not isinstance(raw_token, str):
        return None
    parts = raw_token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
        claims = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    sub = claims.get("sub")
    if isinstance(sub, str) and sub.strip():
        return sub.strip()
    return None


def _extract_oauth_account_id(token: Any) -> str | None:
    """Extract a stable account identifier (`sub`) from an OAuth token payload."""
    if not isinstance(token, Mapping):
        return None
    for key in ("id_token", "access_token"):
        sub = _decode_jwt_sub(token.get(key))
        if sub is not None:
            return sub
    return None


def _entry_account_id(entry: config_entries.ConfigEntry[Any]) -> str | None:
    """Return the persisted or token-derived OAuth account ID for a config entry."""
    account_id = entry.data.get(CONF_ACCOUNT_ID)
    if isinstance(account_id, str) and account_id.strip():
        return account_id.strip()
    extracted = _extract_oauth_account_id(entry.data.get("token"))
    if extracted is not None:
        return extracted
    prefix = f"{DOMAIN}_oauth_"
    if entry.unique_id and entry.unique_id.startswith(prefix):
        suffix = entry.unique_id.removeprefix(prefix)
        if suffix:
            return suffix
    return None


async def _async_test_public_api(
    hass: HomeAssistant,
    tariff_name: str,
    include_vat: bool,
    regional_fee: str,
) -> dict[str, str]:
    """Test connectivity against the EKZ public tariff API."""
    errors: dict[str, str] = {}
    session = async_get_clientsession(hass)
    api = EkzTariffsApi(session)
    today = dt_util.as_local(dt_util.now()).date()
    start = dt_util.start_of_local_day(today)
    end = dt_util.start_of_local_day(today + dt.timedelta(days=1))

    try:
        await api.fetch_tariffs(
            tariff_name=tariff_name,
            start=start,
            end=end,
            incl_vat=include_vat,
            regional_fee=regional_fee,
        )
    except (ClientError, TimeoutError):
        errors["base"] = "cannot_connect"
    except Exception:
        _LOGGER.exception("Unexpected error testing EKZ public API")
        errors["base"] = "unknown"

    return errors


def _public_tariff_schema(
    tariff_name: str = DEFAULT_TARIFF_NAME,
    include_vat: bool = False,
    regional_fee: str = REGIONAL_FEE_NONE,
) -> vol.Schema:
    """Build the shared public API tariff configuration schema."""
    return vol.Schema(
        {
            vol.Required(CONF_TARIFF_NAME, default=tariff_name): TARIFF_SELECTOR,
            vol.Optional(CONF_INCLUDE_VAT, default=include_vat): bool,
            vol.Optional(
                CONF_REGIONAL_FEE, default=regional_fee.lower()
            ): REGIONAL_FEE_SELECTOR,
        }
    )


class _TempOAuthSession:
    """Minimal OAuth session wrapper used during config-flow EMS linking."""

    def __init__(self, token: dict[str, Any]) -> None:
        self._token = token

    @property
    def token(self) -> dict[str, Any]:
        return self._token

    async def async_ensure_token_valid(self) -> None:
        return None


class EkzTariffsConfigFlow(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN
):
    """Config flow to handle EKZ OAuth2 and Public API authentication."""

    DOMAIN = DOMAIN
    VERSION = 1
    MINOR_VERSION = 2

    @staticmethod
    def async_get_options_flow(
        config_entry: EkzTariffsConfigEntry,
    ) -> EkzTariffsOptionsFlow:
        """Get the options flow for this handler."""
        return EkzTariffsOptionsFlow()

    def __init__(self) -> None:
        """Initialize the config flow handler."""
        super().__init__()
        self._public_client_id: str | None = None
        self._reconfigure_updates: dict[str, Any] = {}
        self.oauth_data: dict[str, Any] = {}
        self.ems_instance_id: str = ""
        self.linking_url: str | None = None

    @property
    def logger(self) -> logging.Logger:
        """Return logger."""
        return _LOGGER

    @property
    def extra_authorize_data(self) -> dict[str, Any]:
        """Extra data that needs to be appended to the authorize url."""
        return {
            "scope": " ".join(OAUTH2_SCOPES),
        }

    def _register_pkce_flow_impl(self, client_id: str) -> EKZOAuth2Implementation:
        """Register a per-client PKCE implementation and bind it to this flow."""
        impl = EKZOAuth2Implementation(
            self.hass,
            pkce_implementation_domain(client_id),
            client_id,
            "",
            OAUTH2_AUTHORIZE,
            OAUTH2_TOKEN,
        )
        config_entry_oauth2_flow.async_register_implementation(self.hass, DOMAIN, impl)
        self.flow_impl = impl
        return impl

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initiated by the user - choose authentication type."""
        return await self.async_step_auth_type(user_input)

    async def async_step_auth_type(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle authentication type selection."""
        if user_input is None:
            schema = vol.Schema(
                {
                    vol.Required(
                        CONF_AUTH_TYPE, default=AUTH_TYPE_PUBLIC
                    ): AUTH_TYPE_SELECTOR,
                }
            )
            return self.async_show_form(step_id="auth_type", data_schema=schema)

        auth_type = user_input[CONF_AUTH_TYPE]

        if auth_type == AUTH_TYPE_PUBLIC:
            return await self.async_step_public_config()
        return await self.async_step_oauth_client_type()

    async def async_step_oauth_client_type(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask whether EKZ issued a confidential or public (PKCE) OAuth client."""
        if user_input is None:
            schema = vol.Schema(
                {
                    vol.Required(
                        CONF_OAUTH_CLIENT_TYPE,
                        default=OAUTH_CLIENT_TYPE_CONFIDENTIAL,
                    ): OAUTH_CLIENT_TYPE_SELECTOR,
                }
            )
            return self.async_show_form(step_id="oauth_client_type", data_schema=schema)

        if user_input[CONF_OAUTH_CLIENT_TYPE] == OAUTH_CLIENT_TYPE_PUBLIC:
            return await self.async_step_public_client_config()
        return await self.async_step_pick_implementation()

    async def async_step_public_client_config(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect a public-client Client ID and register a PKCE implementation."""
        errors: dict[str, str] = {}
        if user_input is not None:
            client_id = str(user_input[CONF_CLIENT_ID]).strip()
            if not client_id:
                errors[CONF_CLIENT_ID] = "invalid_client_id"
            else:
                self._public_client_id = client_id
                self._register_pkce_flow_impl(client_id)
                return await self.async_step_auth()

        schema = vol.Schema({vol.Required(CONF_CLIENT_ID): str})
        return self.async_show_form(
            step_id="public_client_config",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_public_config(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle public API tariff configuration."""
        errors: dict[str, str] = {}
        schema = _public_tariff_schema()

        if user_input is not None:
            tariff_name: str = user_input[CONF_TARIFF_NAME]
            include_vat = bool(user_input.get(CONF_INCLUDE_VAT, False))
            regional_fee = _regional_fee_from_option(
                str(user_input.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE))
            )

            await self.async_set_unique_id(f"{DOMAIN}_public_{tariff_name}")
            self._abort_if_unique_id_configured()

            errors = await _async_test_public_api(
                self.hass, tariff_name, include_vat, regional_fee
            )
            if not errors:
                return self.async_create_entry(
                    title=f"EKZ {tariff_name}",
                    data={
                        CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
                        CONF_TARIFF_NAME: tariff_name,
                        CONF_INCLUDE_VAT: include_vat,
                        CONF_REGIONAL_FEE: regional_fee,
                    },
                )

            schema = self.add_suggested_values_to_schema(schema, user_input)

        return self.async_show_form(
            step_id="public_config",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauthentication when OAuth tokens expire or are revoked."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm reauthentication before redirecting to EKZ OAuth."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")

        reauth_entry = self._get_reauth_entry()
        public_client_id: str | None = reauth_entry.data.get(CONF_CLIENT_ID)
        if public_client_id:
            self._public_client_id = public_client_id
            self._register_pkce_flow_impl(public_client_id)
            return await self.async_step_auth()

        return await self.async_step_pick_implementation()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow users to reconfigure an existing entry from the UI."""
        reconfigure_entry = self._get_reconfigure_entry()
        auth_type: str = reconfigure_entry.data.get(CONF_AUTH_TYPE, AUTH_TYPE_PUBLIC)
        if auth_type == AUTH_TYPE_OAUTH:
            return await self.async_step_reconfigure_oauth(user_input)

        errors: dict[str, str] = {}
        current_tariff: str = reconfigure_entry.data.get(
            CONF_TARIFF_NAME, DEFAULT_TARIFF_NAME
        )
        current_include_vat = bool(reconfigure_entry.data.get(CONF_INCLUDE_VAT, False))
        current_regional_fee = str(
            reconfigure_entry.data.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE)
        )
        schema = _public_tariff_schema(
            tariff_name=current_tariff,
            include_vat=current_include_vat,
            regional_fee=current_regional_fee,
        )

        if user_input is not None:
            tariff_name: str = user_input[CONF_TARIFF_NAME]
            include_vat = bool(user_input.get(CONF_INCLUDE_VAT, False))
            regional_fee = _regional_fee_from_option(
                str(user_input.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE))
            )
            new_unique_id = f"{DOMAIN}_public_{tariff_name}"

            if new_unique_id != reconfigure_entry.unique_id and any(
                existing.unique_id == new_unique_id
                and existing.entry_id != reconfigure_entry.entry_id
                for existing in self._async_current_entries()
            ):
                return self.async_abort(reason="already_configured")

            errors = await _async_test_public_api(
                self.hass, tariff_name, include_vat, regional_fee
            )
            if not errors:
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    unique_id=new_unique_id,
                    title=f"EKZ {tariff_name}",
                    data_updates={
                        CONF_TARIFF_NAME: tariff_name,
                        CONF_INCLUDE_VAT: include_vat,
                        CONF_REGIONAL_FEE: regional_fee,
                    },
                )

            schema = self.add_suggested_values_to_schema(schema, user_input)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_reconfigure_oauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration of an OAuth config entry."""
        reconfigure_entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        current_include_vat = bool(reconfigure_entry.data.get(CONF_INCLUDE_VAT))
        current_regional_fee = reconfigure_entry.data.get(
            CONF_REGIONAL_FEE, REGIONAL_FEE_NONE
        )
        regional_fee_default = bool(
            current_regional_fee and current_regional_fee != REGIONAL_FEE_NONE
        )
        fields: dict[vol.Marker, Any] = {
            vol.Optional(CONF_INCLUDE_VAT, default=current_include_vat): bool,
            vol.Optional(CONF_REGIONAL_FEE, default=regional_fee_default): bool,
        }
        if CONF_CLIENT_ID in reconfigure_entry.data:
            fields[
                vol.Required(
                    CONF_CLIENT_ID,
                    default=reconfigure_entry.data[CONF_CLIENT_ID],
                )
            ] = str

        schema = vol.Schema(fields)
        if user_input is not None:
            data_updates: dict[str, Any] = {
                CONF_INCLUDE_VAT: bool(user_input[CONF_INCLUDE_VAT]),
                CONF_REGIONAL_FEE: bool(user_input[CONF_REGIONAL_FEE]),
            }
            client_id_changed = False
            if CONF_CLIENT_ID in user_input:
                client_id = str(user_input[CONF_CLIENT_ID]).strip()
                if not client_id:
                    errors[CONF_CLIENT_ID] = "invalid_client_id"
                else:
                    data_updates[CONF_CLIENT_ID] = client_id
                    client_id_changed = client_id != reconfigure_entry.data.get(
                        CONF_CLIENT_ID
                    )

            if not errors:
                if client_id_changed:
                    self._reconfigure_updates = data_updates
                    self._public_client_id = data_updates[CONF_CLIENT_ID]
                    self._register_pkce_flow_impl(data_updates[CONF_CLIENT_ID])
                    return await self.async_step_auth()

                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data_updates=data_updates,
                )
            schema = self.add_suggested_values_to_schema(schema, user_input)

        return self.async_show_form(
            step_id="reconfigure_oauth",
            data_schema=schema,
            errors=errors,
        )

    def _has_configured_oauth_account(self, account_id: str | None) -> bool:
        """Return True if an existing entry already belongs to this OAuth account."""
        if account_id is None:
            return False
        return any(
            _entry_account_id(existing) == account_id
            for existing in self._async_current_entries()
        )

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Handle OAuth callback completion for setup, reauth, and reconfigure."""
        if self.source in (
            config_entries.SOURCE_REAUTH,
            config_entries.SOURCE_RECONFIGURE,
        ):
            target_entry = (
                self._get_reauth_entry()
                if self.source == config_entries.SOURCE_REAUTH
                else self._get_reconfigure_entry()
            )
            new_account_id = _extract_oauth_account_id(data.get("token"))
            expected_account_id = _entry_account_id(target_entry)
            if expected_account_id is not None and (
                new_account_id is None or new_account_id != expected_account_id
            ):
                return self.async_abort(reason="wrong_account")

            data_updates: dict[str, Any] = {
                **self._reconfigure_updates,
                **data,
            }
            if new_account_id is not None:
                data_updates[CONF_ACCOUNT_ID] = new_account_id
            if self._public_client_id:
                data_updates[CONF_CLIENT_ID] = self._public_client_id

            return self.async_update_reload_and_abort(
                target_entry,
                data_updates=data_updates,
            )

        account_id = _extract_oauth_account_id(data.get("token"))
        if self._has_configured_oauth_account(account_id):
            return self.async_abort(reason="already_configured")

        self.oauth_data = data
        self.ems_instance_id = str(uuid.uuid4())
        return await self.async_step_ems_linking()

    async def async_step_ems_linking(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle EMS linking process by calling the EKZ API."""
        if user_input is None:
            try:
                session = async_get_clientsession(self.hass)
                temp_session = _TempOAuthSession(self.oauth_data["token"])
                api = EkzTariffsOAuthApi(temp_session, session)

                redirect_uri = (
                    f"https://my.home-assistant.io/redirect/ekz-ems-linking?"
                    f"domain={DOMAIN}&flow_id={self.flow_id}"
                )

                link_status_response = await api.check_ems_link_status(
                    self.ems_instance_id, redirect_uri
                )

                _LOGGER.debug("EMS link status response: %s", link_status_response)

                if link_status_response.get("link_status") == "link_required":
                    linking_url = link_status_response.get(
                        "linking_process_redirect_uri"
                    )

                    if linking_url:
                        self.linking_url = str(linking_url)
                        truncated_url = (
                            self.linking_url[:50] + "..."
                            if len(self.linking_url) > 50
                            else self.linking_url
                        )
                        return self.async_show_form(
                            step_id="ems_linking",
                            data_schema=vol.Schema({}),
                            description_placeholders={
                                "linking_url": self.linking_url,
                                "truncated_url": truncated_url,
                            },
                        )

                return await self.async_step_ems_linking_complete()

            except (ClientError, TimeoutError, EkzAuthError) as err:
                _LOGGER.warning("Error checking EMS link status: %s", err)
                return await self.async_step_ems_linking_complete()
            except Exception as err:
                _LOGGER.error("Error checking EMS link status: %s", err, exc_info=True)
                return await self.async_step_ems_linking_complete()

        return await self.async_step_ems_linking_complete()

    async def async_step_ems_linking_complete(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Complete the config flow after EMS linking - ask for VAT and regional fee preferences."""
        if user_input is None:
            schema = vol.Schema(
                {
                    vol.Optional(CONF_INCLUDE_VAT, default=False): bool,
                    vol.Optional(CONF_REGIONAL_FEE, default=False): bool,
                }
            )
            return self.async_show_form(
                step_id="ems_linking_complete", data_schema=schema
            )

        account_id = _extract_oauth_account_id(self.oauth_data.get("token"))
        if self._has_configured_oauth_account(account_id):
            return self.async_abort(reason="already_configured")
        unique_id = f"{DOMAIN}_oauth_{account_id}" if account_id else f"{DOMAIN}_oauth"
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()

        entry_data: dict[str, Any] = {
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: self.ems_instance_id,
            CONF_INCLUDE_VAT: user_input.get(CONF_INCLUDE_VAT, False),
            CONF_REGIONAL_FEE: user_input.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE),
            **self.oauth_data,
        }
        if account_id is not None:
            entry_data[CONF_ACCOUNT_ID] = account_id
        # Public-client flows must persist the client_id so the implementation
        # can be re-registered on Home Assistant restart (it's not stored in
        # Application Credentials, which requires a client_secret).
        if self._public_client_id:
            entry_data[CONF_CLIENT_ID] = self._public_client_id

        return self.async_create_entry(
            title="EKZ Customer Account",
            data=entry_data,
        )


class EkzTariffsOptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for EKZ Tariffs integration."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options, staying consistent with reconfigure."""
        errors: dict[str, str] = {}
        current_include_vat = bool(self.config_entry.data.get(CONF_INCLUDE_VAT, False))
        auth_type = self.config_entry.data.get(CONF_AUTH_TYPE)
        current_regional_fee = self.config_entry.data.get(
            CONF_REGIONAL_FEE, REGIONAL_FEE_NONE
        )

        # OAuth path: checkbox (API returns the customer's actual fees)
        # Public path: dropdowns (user selects tariff/cluster and regional fee)
        if auth_type == AUTH_TYPE_OAUTH:
            regional_fee_default = bool(
                current_regional_fee and current_regional_fee != REGIONAL_FEE_NONE
            )
            schema = vol.Schema(
                {
                    vol.Optional(CONF_INCLUDE_VAT, default=current_include_vat): bool,
                    vol.Optional(CONF_REGIONAL_FEE, default=regional_fee_default): bool,
                }
            )
        else:
            current_tariff_name: str = self.config_entry.data.get(
                CONF_TARIFF_NAME, DEFAULT_TARIFF_NAME
            )
            schema = _public_tariff_schema(
                tariff_name=current_tariff_name,
                include_vat=current_include_vat,
                regional_fee=str(current_regional_fee),
            )

        if user_input is not None:
            updated_data: dict[str, Any] = {
                **self.config_entry.data,
                CONF_INCLUDE_VAT: bool(user_input[CONF_INCLUDE_VAT]),
                CONF_REGIONAL_FEE: user_input[CONF_REGIONAL_FEE],
            }
            new_title = self.config_entry.title
            new_unique_id = self.config_entry.unique_id

            if auth_type != AUTH_TYPE_OAUTH and CONF_TARIFF_NAME in user_input:
                tariff_name = str(user_input[CONF_TARIFF_NAME])
                regional_fee = _regional_fee_from_option(
                    str(user_input[CONF_REGIONAL_FEE])
                )
                candidate_unique_id = f"{DOMAIN}_public_{tariff_name}"
                if candidate_unique_id != self.config_entry.unique_id and any(
                    existing.unique_id == candidate_unique_id
                    and existing.entry_id != self.config_entry.entry_id
                    for existing in self.hass.config_entries.async_entries(DOMAIN)
                ):
                    errors["base"] = "already_configured"
                else:
                    errors = await _async_test_public_api(
                        self.hass,
                        tariff_name,
                        bool(user_input[CONF_INCLUDE_VAT]),
                        regional_fee,
                    )
                    if not errors:
                        updated_data[CONF_TARIFF_NAME] = tariff_name
                        updated_data[CONF_REGIONAL_FEE] = regional_fee
                        new_title = f"EKZ {tariff_name}"
                        new_unique_id = candidate_unique_id

            if not errors:
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    title=new_title,
                    unique_id=new_unique_id,
                    data=updated_data,
                )
                await self.hass.config_entries.async_reload(self.config_entry.entry_id)
                return self.async_create_entry(title="", data={})

            schema = self.add_suggested_values_to_schema(schema, user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
        )
