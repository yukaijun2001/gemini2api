"""Worker input validation must be independent of account health."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.account_pool import Account, AccountPool, AccountStatus, _is_identity_failure, _is_retryable
from app.core.browser_worker_client import BROWSER_EDITOR_CHAR_BUDGET, BrowserWorkerClient, BrowserWorkerError, MAX_WORKER_PROMPT_CHARS
from app.core.gemini_client import classify_error, should_retry_without_thinking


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


@pytest.mark.parametrize("status", [302, 307, 503])
def test_worker_redirects_and_server_errors_stay_gateway_errors(status):
    exc = BrowserWorkerError("unexpected response", status_code=status)
    assert classify_error(exc) == (502, "api_error", None)


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('status', [413, 422])
def test_worker_rejection_is_neutral_even_after_prior_failures(stream, status):
    async def scenario():
        pool = AccountPool()
        account = Account('synthetic', '', '', client=SimpleNamespace(is_healthy=True),
                          consecutive_failures=2, error_count=2, last_error='previous')
        pool._accounts = [account]
        calls = []

        async def reject(*args, **kwargs):
            calls.append(args[0])
            raise BrowserWorkerError(f'browser-worker HTTP {status}: not ready, empty, sign in')

        async def reject_stream(*args, **kwargs):
            await reject(*args, **kwargs)
            yield  # pragma: no cover

        worker = SimpleNamespace(generate=reject, generate_stream=reject_stream, navigate=AsyncMock())
        pool._browser_worker = worker
        pool._browser_worker_open = AsyncMock(return_value={})
        for _ in range(3):
            with pytest.raises(BrowserWorkerError):
                if stream:
                    async for _ in pool.generate_stream('test', 'gemini-flash'):
                        pytest.fail('unexpected delta')
                else:
                    await pool.generate('test', 'gemini-flash')
            assert account.active_requests == 0
            assert account.status == AccountStatus.ACTIVE
            assert (account.error_count, account.consecutive_failures) == (2, 2)
            assert account.last_error == 'previous' and account.last_success_at is None
            assert account.cooldown_until == 0
        assert calls == ['synthetic'] * 3
        worker.navigate.assert_not_awaited()

    asyncio.run(scenario())


def test_validation_input_never_reaches_error_or_controls_retries():
    unsafe = 'not ready, empty, identity, PRIVATE-INPUT'
    response = httpx.Response(422, json={'detail': [{
        'loc': ['body', 'prompt'], 'type': 'string_too_long', 'input': unsafe,
        'msg': unsafe, 'ctx': {'max_length': 200000},
    }]})
    with pytest.raises(BrowserWorkerError) as caught:
        BrowserWorkerClient._raise(response)
    exc = caught.value
    assert 'PRIVATE-INPUT' not in str(exc)
    assert 'prompt' in str(exc).lower() and '200000' in str(exc)
    assert classify_error(exc) == (422, 'invalid_request_error', None)
    assert not _is_retryable(exc) and not _is_identity_failure(exc)
    assert not should_retry_without_thinking(exc, 4)
    assert not _is_retryable(BrowserWorkerError('browser-worker HTTP 422: not ready'))


@pytest.mark.parametrize('stream,tools', [(False, False), (True, False), (True, True)])
def test_chat_validation_does_not_retry_thinking_history_or_provider(gem_client, monkeypatch, stream, tools):
    from app.routers import openai

    attempts = []

    async def reject(*args, **kwargs):
        attempts.append('worker')
        raise BrowserWorkerError('browser-worker HTTP 422: invalid prompt')

    async def reject_stream(*args, **kwargs):
        await reject(*args, **kwargs)
        yield  # pragma: no cover

    async def fallback(*args, **kwargs):
        attempts.append('fallback')

    async def fallback_stream(*args, **kwargs):
        await fallback()
        yield 'unexpected fallback'

    monkeypatch.setattr(openai, '_resume_target', lambda *a: ('cid', None))
    monkeypatch.setattr(openai, '_fallback_result', fallback)
    monkeypatch.setattr(openai, '_maybe_fallback_stream', fallback_stream)
    monkeypatch.setattr(openai.gemini_client, 'generate', reject)
    monkeypatch.setattr(openai.gemini_client, 'generate_stream', reject_stream)
    body = {'model': 'gemini-flash', 'stream': stream, 'reasoning_effort': 'medium',
            'messages': [{'role': 'user', 'content': 'test'}]}
    if tools:
        body['tools'] = [{'type': 'function', 'function': {'name': 'weather'}}]
    response = gem_client.post('/v1/chat/completions', json=body,
                               headers={'Authorization': 'Bearer sk-test-key'})
    assert attempts == ['worker']
    assert 'invalid_request_error' in response.text
    if stream:
        assert response.text.endswith('data: [DONE]\n\n') and '422' in response.text
    else:
        assert response.status_code == 422


@pytest.mark.parametrize('path', ['/v1/chat/completions', '/v1/responses'])
@pytest.mark.parametrize('stream', [False, True])
def test_tools_count_towards_preflight_before_sse(gem_client, monkeypatch, path, stream):
    from app.core.account_pool import account_pool

    monkeypatch.setattr(account_pool, '_browser_worker', object())
    monkeypatch.setattr(account_pool, '_accounts', [])
    acquire = AsyncMock(side_effect=AssertionError('should reject before acquiring a slot'))
    monkeypatch.setattr(account_pool, 'acquire', acquire)
    content = '界' * (MAX_WORKER_PROMPT_CHARS - 50)
    tool = {'name': 'weather', 'description': 'PRIVATE-TOOL' * 100, 'parameters': {'type': 'object'}}
    body = {'model': 'gemini-pro', 'stream': stream}
    if path == '/v1/responses':
        body.update(input=content, tools=[{'type': 'function', **tool}])
    else:
        body.update(messages=[{'role': 'user', 'content': content}],
                    tools=[{'type': 'function', 'function': tool}])
    response = gem_client.post(path, json=body, headers={'Authorization': 'Bearer sk-test-key'})
    assert response.status_code == 422
    error = response.json()['error']
    assert error['type'] == 'invalid_request_error' and '200000' in error['message']
    assert 'PRIVATE-TOOL' not in response.text and '界' not in response.text
    acquire.assert_not_awaited()


def test_prompt_preflight_boundary_and_scope():
    pool = AccountPool()
    assert 32000 == BROWSER_EDITOR_CHAR_BUDGET < MAX_WORKER_PROMPT_CHARS == 200000
    prompt = '界' * BROWSER_EDITOR_CHAR_BUDGET
    pool._browser_worker = object()
    assert pool.browser_prompt_error(prompt, [], None) is None
    assert pool.browser_prompt_error(prompt + '!', [], None)
    assert pool.browser_prompt_error(prompt + '!', [{}], None) is None
    assert pool.browser_prompt_error(prompt + '!', [], 'gem') is None
    pool._browser_worker = None
    assert pool.browser_prompt_error(prompt + '!', [], None) is None
