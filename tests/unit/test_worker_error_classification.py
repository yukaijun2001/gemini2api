"""Worker 4xx errors must not be mistaken for expired accounts."""
from app.core.account_pool import _is_identity_failure, _is_retryable
from app.core.browser_worker_client import BrowserWorkerError
from app.core.gemini_client import classify_error


def test_prompt_too_long_422_is_not_an_identity_or_retryable_failure():
    exc = BrowserWorkerError(
        "browser-worker HTTP 422: [{'type': 'string_too_long', "
        "'loc': ['body', 'prompt'], 'msg': 'String should have at most 20000 characters', "
        "'input': '... identity sign in ... tool schema ...'}]"
    )
    assert _is_identity_failure(exc) is False
    assert _is_retryable(exc) is False
    assert classify_error(exc) == (422, "invalid_request_error", None)


def test_real_identity_failure_is_still_detected():
    exc = BrowserWorkerError(
        "browser-worker page identity did not match the account email"
    )
    assert _is_identity_failure(exc) is True
