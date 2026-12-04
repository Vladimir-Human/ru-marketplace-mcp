import pytest
from mcp_core.errors import ChallengeRequiredError


def test_challenge_required_error_is_machine_readable_and_retryable():
    payload = ChallengeRequiredError("complete the browser challenge", provider="taobao").to_dict()

    assert payload["error"] == "challenge_required"
    assert payload["retryable"] is True
    assert payload["requires_user_action"] is True
    assert payload["challenge_type"] == "captcha"
    assert "handoff_expires_at" not in payload
    assert "handoff_id" not in payload


def test_retained_challenge_has_explicit_expiry():
    expiry = "2026-09-12T15:00:00Z"
    payload = ChallengeRequiredError(
        "complete the browser challenge", handoff_expires_at=expiry, handoff_id="opaque-handoff-token"
    ).to_dict()
    assert payload["handoff_expires_at"] == expiry
    assert payload["handoff_id"] == "opaque-handoff-token"


@pytest.mark.req("R-CHALLENGE-ACTION")
def test_challenge_required_says_a_plain_retry_will_not_help():
    """R-CHALLENGE-ACTION: retryable in principle, never self-retryable now."""
    payload = ChallengeRequiredError("complete the browser challenge", provider="citilink").to_dict()

    assert payload["retryable"] is True
    assert payload["retryable_now"] is False
    assert payload["retry_when"] == "after_user_confirmation"
    assert payload["requires_user_action"] is True


@pytest.mark.req("R-CHALLENGE-ACTION")
def test_challenge_without_retention_names_the_unblock_command():
    """R-CHALLENGE-ACTION: with no retained page the action is the real CLI command."""
    payload = ChallengeRequiredError("complete the browser challenge", provider="citilink").to_dict()

    assert "handoff_expires_at" not in payload
    assert "handoff_id" not in payload
    assert "marketplace-mcp unblock citilink" in payload["user_action"]
    assert "retained" not in payload["user_action"].lower()


@pytest.mark.req("R-CHALLENGE-ACTION")
def test_challenge_with_retention_points_at_the_kept_open_tab():
    """R-CHALLENGE-ACTION: a retained page is completed in place, not re-opened."""
    payload = ChallengeRequiredError(
        "complete the browser challenge",
        provider="citilink",
        handoff_expires_at="2026-11-01T15:00:00Z",
        handoff_id="opaque-handoff-token",
    ).to_dict()

    action = payload["user_action"]
    assert "opaque-handoff-token" in action
    assert "marketplace-mcp browser show" in action
    assert "unblock" not in action


@pytest.mark.req("R-CHALLENGE-ACTION")
def test_challenge_accepts_a_source_specific_user_action():
    """R-CHALLENGE-ACTION: a source the CLI cannot unblock states its own step."""
    action = "open wildberries.ru in the scraping-profile Chrome and pass the captcha"
    payload = ChallengeRequiredError("captcha", provider="wb", user_action=action).to_dict()

    assert payload["user_action"] == action


@pytest.mark.req("R-ERRORS")
def test_all_error_codes_and_retryable_partition_are_pinned():
    from mcp_core.errors import ErrorCode

    expected_values = {
        "auth_missing",
        "rate_limited",
        "timeout",
        "transport_down",
        "parser_drift",
        "bad_request",
        "permission_denied",
        "challenge_required",
        "not_found",
    }
    assert {code.value for code in ErrorCode} == expected_values
    retryable = {code for code in ErrorCode if code.retryable}
    assert retryable == {
        ErrorCode.RATE_LIMITED,
        ErrorCode.TIMEOUT,
        ErrorCode.TRANSPORT_DOWN,
        ErrorCode.CHALLENGE_REQUIRED,
    }


@pytest.mark.req("R-ERRORS")
def test_every_connector_error_subclass_serializes_expected_wire_fields():
    from mcp_core.errors import (
        AuthMissingError,
        BadRequestError,
        NotFoundError,
        ParserDriftError,
        PermissionDeniedError,
        RateLimitedError,
        TransportDownError,
        UpstreamTimeoutError,
    )

    assert AuthMissingError("missing", provider="wb").to_dict() == {
        "error": "auth_missing",
        "message": "missing",
        "retryable": False,
        "provider": "wb",
        "status_code": 401,
    }
    assert RateLimitedError("ozon", retry_after_s=45.0).to_dict() == {
        "error": "rate_limited",
        "message": "ozon rate-limited",
        "retryable": True,
        "provider": "ozon",
        "retry_after_s": 45.0,
        "status_code": 429,
    }
    assert UpstreamTimeoutError("slow", provider="dns").to_dict() == {
        "error": "timeout",
        "message": "slow",
        "retryable": True,
        "provider": "dns",
    }
    assert TransportDownError("refused", provider="avito", status_code=503, retry_after_s=10.0).to_dict() == {
        "error": "transport_down",
        "message": "refused",
        "retryable": True,
        "provider": "avito",
        "retry_after_s": 10.0,
        "status_code": 503,
    }
    assert ParserDriftError("shape changed", provider="yandex").to_dict() == {
        "error": "parser_drift",
        "message": "shape changed",
        "retryable": False,
        "provider": "yandex",
    }
    assert BadRequestError("invalid id").to_dict() == {
        "error": "bad_request",
        "message": "invalid id",
        "retryable": False,
        "status_code": 400,
    }
    assert NotFoundError("gone", provider="detmir").to_dict() == {
        "error": "not_found",
        "message": "gone",
        "retryable": False,
        "provider": "detmir",
        "status_code": 404,
    }
    assert PermissionDeniedError("denied").to_dict() == {
        "error": "permission_denied",
        "message": "denied",
        "retryable": False,
        "status_code": 403,
    }


@pytest.mark.req("R-ERRORS", "R-SECRET-REDACTION", "R-OLD-BUILD-INFO.error", "R-ERROR-PASSTHROUGH")
def test_raise_tool_error_and_passthrough_json_redaction_and_old_build(monkeypatch):
    import json

    from fastmcp.exceptions import ToolError
    from mcp_core import errors

    fake_old = {"version": "2.0.0", "released": "2026-01-01", "age_days": 60, "upgrade": "upgrade"}
    monkeypatch.setattr(errors, "old_build_info", lambda: fake_old)

    # Eligible code attaches old_build and redacts proxy credentials from message.
    with pytest.raises(ToolError) as exc_down:
        errors.raise_tool_error(
            errors.TransportDownError("failed via http://u:supersecret@proxy.local:8080", provider="ozon")
        )
    down_payload = json.loads(str(exc_down.value))
    assert down_payload["error"] == "transport_down"
    assert down_payload["old_build"] == fake_old
    assert "supersecret" not in str(exc_down.value)

    # Non-eligible code (bad_request) omits old_build.
    with pytest.raises(ToolError) as exc_bad:
        errors.raise_tool_error(errors.BadRequestError("bad query"))
    bad_payload = json.loads(str(exc_bad.value))
    assert bad_payload["error"] == "bad_request"
    assert "old_build" not in bad_payload

    # raise_tool_error_from preserves ConnectorError fields and fills missing provider only.
    with pytest.raises(ToolError) as exc_pass:
        errors.raise_tool_error_from(errors.UpstreamTimeoutError("deadline"), provider="citilink")
    pass_payload = json.loads(str(exc_pass.value))
    assert pass_payload["error"] == "timeout"
    assert pass_payload["provider"] == "citilink"

    with pytest.raises(ToolError) as exc_keep:
        errors.raise_tool_error_from(errors.RateLimitedError("wb", retry_after_s=12.0), provider="other")
    keep_payload = json.loads(str(exc_keep.value))
    assert keep_payload["error"] == "rate_limited"
    assert keep_payload["provider"] == "wb"
    assert keep_payload["retry_after_s"] == 12.0

    # Generic exception becomes redacted transport_down.
    with pytest.raises(ToolError) as exc_generic:
        errors.raise_tool_error_from(RuntimeError("Bearer leaked-token-xyz"), provider="dns")
    generic_payload = json.loads(str(exc_generic.value))
    assert generic_payload["error"] == "transport_down"
    assert generic_payload["provider"] == "dns"
    assert "leaked-token-xyz" not in str(exc_generic.value)
