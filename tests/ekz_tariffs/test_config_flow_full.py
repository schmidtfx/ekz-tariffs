"""Comprehensive config flow, reauth, reconfigure, options, and credentials tests."""

from __future__ import annotations

import base64
import json
import re
from unittest.mock import patch

import aiohttp
import pytest
from custom_components.ekz_tariffs.api import EkzAuthError
from custom_components.ekz_tariffs.application_credentials import (
    async_get_auth_implementation,
    async_get_authorization_server,
    async_get_description_placeholders,
)
from custom_components.ekz_tariffs.config_flow import (
    EkzTariffsConfigFlow,
    _decode_jwt_sub,
    _entry_account_id,
    _extract_oauth_account_id,
)
from custom_components.ekz_tariffs.const import (
    API_BASE,
    API_EMS_LINK_STATUS_PATH,
    AUTH_IMPL_PUBLIC_CLIENT,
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
    DOMAIN,
    OAUTH2_AUTHORIZE,
    OAUTH2_TOKEN,
    OAUTH_CLIENT_TYPE_CONFIDENTIAL,
    OAUTH_CLIENT_TYPE_PUBLIC,
    REGIONAL_FEE_NONE,
)
from custom_components.ekz_tariffs.oauth_impl import EKZOAuth2Implementation
from homeassistant import config_entries
from homeassistant.components.application_credentials import (
    ClientCredential,
    async_import_client_credential,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry


def _make_jwt(payload: dict[str, object]) -> str:
    """Create an unsigned test JWT carrying the given JSON payload."""
    header = (
        base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode())
        .decode()
        .rstrip("=")
    )
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{header}.{body}.sig"


@pytest.mark.asyncio
async def test_application_credentials_helpers(hass: HomeAssistant) -> None:
    cred = ClientCredential("my-id", "my-secret")
    impl = await async_get_auth_implementation(hass, DOMAIN, cred)
    assert isinstance(impl, EKZOAuth2Implementation)
    assert impl.client_id == "my-id"
    assert impl.client_secret == "my-secret"

    server = await async_get_authorization_server(hass)
    assert server.authorize_url == OAUTH2_AUTHORIZE
    assert server.token_url == OAUTH2_TOKEN

    placeholders = await async_get_description_placeholders(hass)
    assert "more_info_url" in placeholders
    assert "oauth_info_url" in placeholders


@pytest.mark.asyncio
async def test_public_config_flow_error_recovery_and_duplicate(
    hass: HomeAssistant,
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC}
    )
    assert result["step_id"] == "public_config"

    # Connection error
    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        side_effect=aiohttp.ClientError("network down"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_NAME: "400F",
                CONF_INCLUDE_VAT: True,
                CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
            },
        )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    # Unexpected error
    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        side_effect=RuntimeError("boom"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_NAME: "400F",
                CONF_INCLUDE_VAT: True,
                CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
            },
        )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}

    # Recovery succeeds
    with (
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
            return_value=[],
        ),
        patch(
            "custom_components.ekz_tariffs.async_setup_entry",
            return_value=True,
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_NAME: "400F",
                CONF_INCLUDE_VAT: True,
                CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
            },
        )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TARIFF_NAME] == "400F"

    # Duplicate tariff aborts
    dup = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    dup = await hass.config_entries.flow.async_configure(
        dup["flow_id"], {CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC}
    )
    dup = await hass.config_entries.flow.async_configure(
        dup["flow_id"],
        {
            CONF_TARIFF_NAME: "400F",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
    )
    assert dup["type"] == FlowResultType.ABORT
    assert dup["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_public_client_empty_id_shows_error_and_recovers(
    hass: HomeAssistant, current_request_with_host
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AUTH_TYPE: AUTH_TYPE_OAUTH}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_OAUTH_CLIENT_TYPE: OAUTH_CLIENT_TYPE_PUBLIC}
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CLIENT_ID: "   "}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_CLIENT_ID: "invalid_client_id"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CLIENT_ID: "valid-client"}
    )
    assert result["type"] == FlowResultType.EXTERNAL_STEP


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("linking_response", "expect_linking_form"),
    [
        (
            {
                "link_status": "link_required",
                "linking_process_redirect_uri": "https://portal.ekz.ch/link?token="
                + "x" * 60,
            },
            True,
        ),
        ({"link_status": "link_established"}, False),
    ],
)
async def test_oauth_ems_linking_and_entry_creation(
    hass: HomeAssistant,
    aioclient_mock,
    linking_response: dict[str, str],
    expect_linking_form: bool,
) -> None:
    flow = EkzTariffsConfigFlow()
    flow.hass = hass
    flow.context = {"source": config_entries.SOURCE_USER}
    flow.flow_id = "test-flow-id"
    flow._public_client_id = "pkce-client-1"

    assert flow.logger.name == "custom_components.ekz_tariffs.config_flow"

    aioclient_mock.get(
        re.compile(re.escape(f"{API_BASE}{API_EMS_LINK_STATUS_PATH}")),
        json=linking_response,
    )
    result = await flow.async_oauth_create_entry(
        {
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {
                "access_token": "tok",
                "id_token": _make_jwt({"sub": "ekz-acct-initial"}),
            },
        }
    )

    if expect_linking_form:
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "ems_linking"
        assert result["description_placeholders"]["truncated_url"].endswith("...")
        result = await flow.async_step_ems_linking({})

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "ems_linking_complete"

    result = await flow.async_step_ems_linking_complete(
        {CONF_INCLUDE_VAT: True, CONF_REGIONAL_FEE: True}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_AUTH_TYPE] == AUTH_TYPE_OAUTH
    assert result["data"][CONF_ACCOUNT_ID] == "ekz-acct-initial"
    assert result["data"][CONF_CLIENT_ID] == "pkce-client-1"
    assert result["data"][CONF_INCLUDE_VAT] is True
    assert result["data"][CONF_REGIONAL_FEE] is True


@pytest.mark.asyncio
async def test_oauth_setup_aborts_duplicate_legacy_entry_by_account_id(
    hass: HomeAssistant,
) -> None:
    """Adding an account already configured under legacy ekz_tariffs_oauth aborts."""
    legacy_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-legacy",
            "token": {
                "access_token": "legacy-tok",
                "id_token": _make_jwt({"sub": "ekz-legacy-user"}),
            },
        },
        unique_id=f"{DOMAIN}_oauth",
    )
    legacy_entry.add_to_hass(hass)

    # 1. Early abort in async_oauth_create_entry before creating a new EMS link
    flow = EkzTariffsConfigFlow()
    flow.hass = hass
    flow.context = {"source": config_entries.SOURCE_USER}
    flow.flow_id = "dup-early"
    result = await flow.async_oauth_create_entry(
        {
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {
                "access_token": "new-tok",
                "id_token": _make_jwt({"sub": "ekz-legacy-user"}),
            },
        }
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"

    # 2. Guard in async_step_ems_linking_complete also aborts concurrent flows
    flow2 = EkzTariffsConfigFlow()
    flow2.hass = hass
    flow2.context = {"source": config_entries.SOURCE_USER}
    flow2.flow_id = "dup-late"
    flow2.oauth_data = {
        "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
        "token": {
            "access_token": "new-tok",
            "id_token": _make_jwt({"sub": "ekz-legacy-user"}),
        },
    }
    flow2.ems_instance_id = "ems-new"
    result2 = await flow2.async_step_ems_linking_complete(
        {CONF_INCLUDE_VAT: False, CONF_REGIONAL_FEE: False}
    )
    assert result2["type"] == FlowResultType.ABORT
    assert result2["reason"] == "already_configured"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [aiohttp.ClientError("timeout"), EkzAuthError("401"), RuntimeError("unexpected")],
)
async def test_oauth_ems_linking_error_falls_through_to_complete(
    hass: HomeAssistant, exc: Exception
) -> None:
    flow = EkzTariffsConfigFlow()
    flow.hass = hass
    flow.context = {"source": config_entries.SOURCE_USER}
    flow.flow_id = "test-flow-err"

    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsOAuthApi.check_ems_link_status",
        side_effect=exc,
    ):
        result = await flow.async_oauth_create_entry(
            {"auth_implementation": DOMAIN, "token": {"access_token": "tok"}}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "ems_linking_complete"


@pytest.mark.asyncio
async def test_jwt_account_id_helpers() -> None:
    """Exercise JWT `sub` extraction and entry account-ID fallback branches."""
    assert _decode_jwt_sub(123) is None
    assert _decode_jwt_sub("not-a-jwt") is None
    assert _decode_jwt_sub("hdr.!!!invalid!!!.sig") is None
    list_body = base64.urlsafe_b64encode(b"[1, 2]").decode().rstrip("=")
    assert _decode_jwt_sub(f"hdr.{list_body}.sig") is None
    assert _decode_jwt_sub(_make_jwt({"sub": "   "})) is None
    assert _decode_jwt_sub(_make_jwt({"sub": "user-42"})) == "user-42"

    assert _extract_oauth_account_id("not-a-mapping") is None
    assert _extract_oauth_account_id({"access_token": "opaque"}) is None
    assert (
        _extract_oauth_account_id(
            {
                "id_token": _make_jwt({"sub": "id-sub"}),
                "access_token": _make_jwt({"sub": "access-sub"}),
            }
        )
        == "id-sub"
    )
    assert (
        _extract_oauth_account_id({"access_token": _make_jwt({"sub": "access-sub"})})
        == "access-sub"
    )

    e_data = MockConfigEntry(domain=DOMAIN, data={CONF_ACCOUNT_ID: "acct-1"})
    assert _entry_account_id(e_data) == "acct-1"

    e_tok = MockConfigEntry(
        domain=DOMAIN, data={"token": {"id_token": _make_jwt({"sub": "acct-2"})}}
    )
    assert _entry_account_id(e_tok) == "acct-2"

    e_uid = MockConfigEntry(domain=DOMAIN, data={}, unique_id=f"{DOMAIN}_oauth_acct-3")
    assert _entry_account_id(e_uid) == "acct-3"

    e_none = MockConfigEntry(domain=DOMAIN, data={}, unique_id=f"{DOMAIN}_oauth")
    assert _entry_account_id(e_none) is None


@pytest.mark.asyncio
async def test_reauth_flow_public_pkce_client(
    hass: HomeAssistant, current_request_with_host
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_ACCOUNT_ID: "ekz-user-1",
            CONF_EMS_INSTANCE_ID: "ems-123",
            CONF_CLIENT_ID: "pkce-client",
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {"access_token": "old-token"},
        },
        unique_id=f"{DOMAIN}_oauth_ekz-user-1",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] == FlowResultType.EXTERNAL_STEP

    # Wrong account aborts and leaves existing tokens & ems_instance_id untouched
    wrong_flow = EkzTariffsConfigFlow()
    wrong_flow.hass = hass
    wrong_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    wrong_result = await wrong_flow.async_oauth_create_entry(
        {
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {
                "access_token": "other-token",
                "id_token": _make_jwt({"sub": "ekz-user-2"}),
            },
        }
    )
    assert wrong_result["type"] == FlowResultType.ABORT
    assert wrong_result["reason"] == "wrong_account"
    assert entry.data["token"]["access_token"] == "old-token"
    assert entry.data[CONF_EMS_INSTANCE_ID] == "ems-123"

    # Missing subject when expected account ID is known also aborts
    missing_sub_flow = EkzTariffsConfigFlow()
    missing_sub_flow.hass = hass
    missing_sub_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    missing_sub_res = await missing_sub_flow.async_oauth_create_entry(
        {
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {"access_token": "opaque-token"},
        }
    )
    assert missing_sub_res["type"] == FlowResultType.ABORT
    assert missing_sub_res["reason"] == "wrong_account"

    # Matching account succeeds and updates tokens
    flow = EkzTariffsConfigFlow()
    flow.hass = hass
    flow.context = {"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id}
    flow._public_client_id = "pkce-client"
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        finish = await flow.async_oauth_create_entry(
            {
                "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
                "token": {
                    "access_token": "new-token",
                    "id_token": _make_jwt({"sub": "ekz-user-1"}),
                },
            }
        )
    assert finish["type"] == FlowResultType.ABORT
    assert finish["reason"] == "reauth_successful"
    assert entry.data["token"]["access_token"] == "new-token"
    assert entry.data[CONF_ACCOUNT_ID] == "ekz-user-1"


@pytest.mark.asyncio
async def test_reauth_flow_confidential_client(
    hass: HomeAssistant, current_request_with_host
) -> None:
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("conf-id", "conf-secret")
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-123",
            "auth_implementation": DOMAIN,
            "token": {"access_token": "old-token"},
        },
        unique_id=f"{DOMAIN}_oauth",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] == FlowResultType.EXTERNAL_STEP


@pytest.mark.asyncio
async def test_reconfigure_flow_public_api(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400D",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400D",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_public_400D",
    )
    other = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400ST",
        data={CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC, CONF_TARIFF_NAME: "400ST"},
        unique_id=f"{DOMAIN}_public_400ST",
    )
    entry.add_to_hass(hass)
    other.add_to_hass(hass)

    # Start reconfigure
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    # Error when API fails, then recover
    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        side_effect=aiohttp.ClientError("offline"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_NAME: "400D1",
                CONF_INCLUDE_VAT: True,
                CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
            },
        )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    # Success switching to 400D1
    with (
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
            return_value=[],
        ),
        patch.object(hass.config_entries, "async_reload", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_NAME: "400D1",
                CONF_INCLUDE_VAT: True,
                CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
            },
        )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_TARIFF_NAME] == "400D1"
    assert entry.data[CONF_INCLUDE_VAT] is True
    assert entry.title == "EKZ 400D1"
    assert entry.unique_id == f"{DOMAIN}_public_400D1"

    # Switching to an already-configured tariff aborts
    dup = await entry.start_reconfigure_flow(hass)
    dup = await hass.config_entries.flow.async_configure(
        dup["flow_id"],
        {
            CONF_TARIFF_NAME: "400ST",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
    )
    assert dup["type"] == FlowResultType.ABORT
    assert dup["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_reconfigure_flow_oauth_public_and_confidential(
    hass: HomeAssistant, current_request_with_host
) -> None:
    pkce_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_ACCOUNT_ID: "ekz-user-1",
            CONF_EMS_INSTANCE_ID: "ems-1",
            CONF_CLIENT_ID: "old-client",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: False,
            "token": {"access_token": "old-tok"},
        },
        unique_id=f"{DOMAIN}_oauth_ekz-user-1",
    )
    pkce_entry.add_to_hass(hass)

    result = await pkce_entry.start_reconfigure_flow(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure_oauth"

    # Empty client_id rejected
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_INCLUDE_VAT: True,
            CONF_REGIONAL_FEE: True,
            CONF_CLIENT_ID: "   ",
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_CLIENT_ID: "invalid_client_id"}

    # Changing client_id redirects to OAuth authorization instead of saving stale tokens
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_INCLUDE_VAT: True,
            CONF_REGIONAL_FEE: True,
            CONF_CLIENT_ID: " new-client ",
        },
    )
    assert result["type"] == FlowResultType.EXTERNAL_STEP
    assert pkce_entry.data[CONF_CLIENT_ID] == "old-client"
    assert pkce_entry.data["token"]["access_token"] == "old-tok"

    # Completing OAuth callback for reconfigure with wrong account aborts
    wrong_reconf = EkzTariffsConfigFlow()
    wrong_reconf.hass = hass
    wrong_reconf.context = {
        "source": config_entries.SOURCE_RECONFIGURE,
        "entry_id": pkce_entry.entry_id,
    }
    wrong_reconf._public_client_id = "new-client"
    wrong_reconf._reconfigure_updates = {
        CONF_INCLUDE_VAT: True,
        CONF_REGIONAL_FEE: True,
        CONF_CLIENT_ID: "new-client",
    }
    wrong_res = await wrong_reconf.async_oauth_create_entry(
        {
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {
                "access_token": "wrong-tok",
                "id_token": _make_jwt({"sub": "ekz-user-99"}),
            },
        }
    )
    assert wrong_res["type"] == FlowResultType.ABORT
    assert wrong_res["reason"] == "wrong_account"
    assert pkce_entry.data[CONF_CLIENT_ID] == "old-client"

    # Completing OAuth callback for reconfigure with matching account saves client_id & tokens
    ok_reconf = EkzTariffsConfigFlow()
    ok_reconf.hass = hass
    ok_reconf.context = {
        "source": config_entries.SOURCE_RECONFIGURE,
        "entry_id": pkce_entry.entry_id,
    }
    ok_reconf._public_client_id = "new-client"
    ok_reconf._reconfigure_updates = {
        CONF_INCLUDE_VAT: True,
        CONF_REGIONAL_FEE: True,
        CONF_CLIENT_ID: "new-client",
    }
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        ok_res = await ok_reconf.async_oauth_create_entry(
            {
                "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
                "token": {
                    "access_token": "new-tok",
                    "id_token": _make_jwt({"sub": "ekz-user-1"}),
                },
            }
        )
    assert ok_res["type"] == FlowResultType.ABORT
    assert ok_res["reason"] == "reconfigure_successful"
    assert pkce_entry.data[CONF_CLIENT_ID] == "new-client"
    assert pkce_entry.data["token"]["access_token"] == "new-tok"
    assert pkce_entry.data[CONF_INCLUDE_VAT] is True
    assert pkce_entry.data[CONF_REGIONAL_FEE] is True

    # Unchanged client_id saves VAT/regional_fee directly without OAuth redirect
    same_client = await pkce_entry.start_reconfigure_flow(hass)
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        same_res = await hass.config_entries.flow.async_configure(
            same_client["flow_id"],
            {
                CONF_INCLUDE_VAT: False,
                CONF_REGIONAL_FEE: False,
                CONF_CLIENT_ID: "new-client",
            },
        )
    assert same_res["type"] == FlowResultType.ABORT
    assert same_res["reason"] == "reconfigure_successful"
    assert pkce_entry.data[CONF_INCLUDE_VAT] is False

    # Confidential OAuth entry (no client_id field)
    conf_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-2",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_oauth_2",
    )
    conf_entry.add_to_hass(hass)

    result = await conf_entry.start_reconfigure_flow(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure_oauth"
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_INCLUDE_VAT: True, CONF_REGIONAL_FEE: True},
        )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"


@pytest.mark.asyncio
async def test_options_flow_oauth_saves_changes(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-1",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: False,
        },
        unique_id=f"{DOMAIN}_oauth",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_INCLUDE_VAT: True, CONF_REGIONAL_FEE: True},
        )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_INCLUDE_VAT] is True
    assert entry.data[CONF_REGIONAL_FEE] is True


@pytest.mark.asyncio
async def test_confidential_client_flow_with_credentials_starts_auth(
    hass: HomeAssistant, current_request_with_host
) -> None:
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("cid", "csecret")
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AUTH_TYPE: AUTH_TYPE_OAUTH}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_OAUTH_CLIENT_TYPE: OAUTH_CLIENT_TYPE_CONFIDENTIAL}
    )
    assert result["type"] == FlowResultType.EXTERNAL_STEP
