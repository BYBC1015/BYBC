"""Execution capability must belong to the actual CLI, never another UI cache."""
import json
from types import SimpleNamespace

import pytest

from codex_bridge import model_catalog as discovery
from codex_bridge.agent_runtime import AgentDecisionError
from codex_bridge.codex_exec import CodexExecRunner
from codex_bridge.model_allocator import allocate_task_model, decide_model
from codex_bridge.model_errors import model_startup_reason
from codex_hub.model_catalog import normalize_codex_catalog


def catalog(*names, source='app-server'):
    return normalize_codex_catalog({'source': source, 'models': [
        {'model': name, 'supportedReasoningEfforts': [{'reasoningEffort': 'high'}]}
        for name in names]})


def cache(tmp_path):
    (tmp_path/'models_cache.json').write_text(json.dumps(catalog('desktop-only-model')))
    cli = tmp_path/'codex.exe'
    cli.touch()
    return cli


def test_executor_uses_exact_cli_and_not_desktop_cache(tmp_path, monkeypatch):
    cli = cache(tmp_path)
    calls = []
    def live(path, timeout):
        calls.append(path)
        return catalog('execution-model')
    monkeypatch.setattr(discovery, '_read_app_server_catalog', live)
    result = discovery.discover_codex_catalog(cli, tmp_path, execution_cli=True)
    assert calls == [cli]
    assert [m['model'] for m in result['models']] == ['execution-model']
    assert result['source'] == 'app-server'
    assert discovery.discover_codex_catalog(cli, tmp_path)['models'][0]['model'] == 'desktop-only-model'
    assert calls == [cli]


@pytest.mark.parametrize('failure', [TimeoutError, OSError, RuntimeError])
def test_failed_live_discovery_cannot_advertise_desktop_models(tmp_path, monkeypatch, failure):
    cli = cache(tmp_path)
    def live(*args):
        raise failure('private diagnostic')
    monkeypatch.setattr(discovery, '_read_app_server_catalog', live)
    assert discovery.discover_codex_catalog(cli, tmp_path, execution_cli=True) == catalog(source='unavailable')


def test_missing_executor_does_not_query_an_unrelated_cli(tmp_path, monkeypatch):
    cache(tmp_path)
    monkeypatch.setattr(discovery.shutil, 'which', lambda *_: pytest.fail('wrong executor'))
    monkeypatch.setattr(discovery, '_read_app_server_catalog', lambda *_: pytest.fail('no executor'))
    assert discovery.discover_codex_catalog(None, tmp_path, execution_cli=True)['models'] == []


def test_live_empty_catalog_and_outage_replace_prior_catalog_until_recovery(monkeypatch):
    calls = []
    replies = [catalog('old-model'), catalog(), catalog(source='unavailable'), catalog('new-model')]
    def discover(*args, **kwargs):
        assert kwargs == {'execution_cli': True}
        calls.append(1)
        return replies[len(calls)-1]
    monkeypatch.setattr(discovery, 'discover_codex_catalog', discover)
    provider = discovery.CodexModelCatalogProvider(cli_path='exact-cli', execution_cli=True)
    assert provider.get_catalog() == replies[0]
    assert provider.get_catalog() == replies[0] and len(calls) == 1
    for expected in replies[1:]:
        provider._refreshed_at = -10000
        assert provider.get_catalog() == expected
    assert len(calls) == 4


REJECTION = "The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account."
STARTUP = '2026-12-14T02:11:56.864678Z WARN codex_core::session::startup_prewarm: startup websocket prewarm setup failed: '


def test_startup_diagnostic_is_allowlisted_and_does_not_copy_private_text():
    reason = model_startup_reason(STARTUP + REJECTION + '\nprivate prompt and api_key=private-value')
    assert 'CLI 账户不支持所选模型' in reason
    assert 'private' not in reason and 'gpt-6.3' not in reason
    assert model_startup_reason('ERROR: ' + REJECTION) == reason
    assert model_startup_reason(REJECTION) == ''
    assert model_startup_reason('用户说：' + STARTUP + REJECTION) == ''
    assert model_startup_reason('ERROR: private-value') == ''
    executor = object.__new__(CodexExecRunner)
    assert executor._safe_error_detail(STARTUP + REJECTION) == reason


def test_planner_rejection_is_explained_but_never_authorizes_automatic_retry(tmp_path):
    cli = tmp_path/'codex.exe';cli.touch()
    context = {'models': catalog('gpt-6.3-astra')['models'], 'selection': None}
    config = SimpleNamespace(codex_cli_path=cli, codex_exec_output_dir=tmp_path, backend_options={})
    calls = []
    def run(*args, **kwargs):
        calls.append(1)
        return SimpleNamespace(returncode=1, stderr=STARTUP + REJECTION)
    def decider(config, context):
        return decide_model(config, context, SimpleNamespace(run=run))
    client = SimpleNamespace(hub='https://example.invalid', _json=lambda *_: context)
    with pytest.raises(AgentDecisionError, match='CLI 账户不支持所选模型'):
        allocate_task_model(config, client, 'project', 9, decider=decider)
    assert json.loads(next(tmp_path.rglob('task-9.json')).read_text())['stage'] == 'failed'
    with pytest.raises(AgentDecisionError, match='不会自动重复调用'):
        allocate_task_model(config, client, 'project', 9, decider=decider)
    assert len(calls) == 1


def test_runner_uses_live_catalog_only_for_automatic_codex(tmp_path):
    from codex_bridge.runner import BridgeRunner
    from test_agent_runtime import config_for
    config = config_for(tmp_path)
    config.auto_execute_codex = True
    assert BridgeRunner(config)._model_catalog.execution_cli is True
    config.auto_execute_codex = False
    assert BridgeRunner(config)._model_catalog.execution_cli is False
