import os
import sys
from types import SimpleNamespace

import pytest

import bootstrap
import start_web
from src import mineru_client
from src.mineru_client import MinerUError, load_token
from src.runtime_config import resolve_mineru_credential
from webapp import config


def test_resolve_mineru_credential_priority_and_source_labels(tmp_path, monkeypatch):
    data = tmp_path / "web data"
    data.mkdir()
    (tmp_path / ".env").write_text("\ufeffMINERU_API_TOKEN=dotenv-secret\n", encoding="utf-8")
    (data / "mineru-api.md").write_text('token = "web-secret"\n', encoding="utf-8")
    legacy = tmp_path / "legacy.md"
    legacy.write_text("token = 'legacy-secret'\n", encoding="utf-8")

    monkeypatch.delenv("MINERU_API_TOKEN", raising=False)
    monkeypatch.delenv("MINERU_TOKEN", raising=False)
    monkeypatch.setenv("FINANCIAL_TOKEN_FILE", str(legacy))
    token, source = resolve_mineru_credential(tmp_path, data_dir=data)
    assert (token, source) == ("dotenv-secret", "dotenv")

    monkeypatch.setenv("MINERU_TOKEN", "env-secret")
    token, source = resolve_mineru_credential(tmp_path, data_dir=data)
    assert (token, source) == ("env-secret", "env")

    monkeypatch.delenv("MINERU_TOKEN")
    (tmp_path / ".env").unlink()
    token, source = resolve_mineru_credential(tmp_path, data_dir=data)
    assert (token, source) == ("web-secret", "webui_saved")

    (data / "mineru-api.md").unlink()
    token, source = resolve_mineru_credential(tmp_path, data_dir=data)
    assert (token, source) == ("legacy-secret", "token_file")


def test_resolve_uses_default_webui_path_and_never_returns_source_secret(tmp_path, monkeypatch):
    monkeypatch.delenv("MINERU_API_TOKEN", raising=False)
    monkeypatch.delenv("MINERU_TOKEN", raising=False)
    monkeypatch.delenv("FINANCIAL_DATA_DIR", raising=False)
    target = tmp_path / "output" / "webui" / "mineru-api.md"
    target.parent.mkdir(parents=True)
    target.write_text("token = \"default-secret\"\n", encoding="utf-8")
    token, source = resolve_mineru_credential(tmp_path)
    assert token == "default-secret"
    assert source == "webui_saved"
    assert "default-secret" not in source


def test_load_token_keeps_explicit_malformed_file_error(tmp_path, monkeypatch):
    monkeypatch.setattr(mineru_client, '__file__', str(tmp_path / 'src' / 'mineru_client.py'))
    monkeypatch.delenv("MINERU_API_TOKEN", raising=False)
    monkeypatch.delenv("MINERU_TOKEN", raising=False)
    monkeypatch.delenv("FINANCIAL_DATA_DIR", raising=False)
    path = tmp_path / "mineru-api.md"
    path.write_text("not a token assignment\n", encoding="utf-8")
    with pytest.raises(MinerUError, match="尚未配置 MinerU API Key"):
        load_token(path)


@pytest.mark.parametrize('process_paths', [True, False])
def test_web_and_agent_share_saved_credential_paths(tmp_path, monkeypatch, process_paths):
    root = tmp_path / '程序 目录'
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(start_web, 'ROOT', root)
    monkeypatch.setattr(config, 'ROOT', root)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('FINANCIAL_HOST', '127.0.0.1')
    monkeypatch.setenv('FINANCIAL_PORT', '8000')
    monkeypatch.delenv('MINERU_API_TOKEN', raising=False)
    monkeypatch.delenv('MINERU_TOKEN', raising=False)
    monkeypatch.setenv('FINANCIAL_DATA_DIR', '进程 目录' if process_paths else '')
    monkeypatch.setenv('FINANCIAL_TOKEN_FILE', '~/进程 文件.md' if process_paths else '')
    (root / '.env').write_text('FINANCIAL_DATA_DIR="配置 目录"\nFINANCIAL_TOKEN_FILE="~/配置 文件.md"\n',
                               encoding='utf-8-sig')
    prefix = '进程' if process_paths else '配置'
    data = root / f'{prefix} 目录'
    data.mkdir()
    saved = data / 'mineru-api.md'
    saved.write_text('token = "web-secret"', encoding='utf-8')
    legacy = tmp_path / f'{prefix} 文件.md'
    legacy.write_text('token = "legacy-secret"', encoding='utf-8')
    assert resolve_mineru_credential(root) == ('web-secret', 'webui_saved')
    assert start_web.run_server(check=True) == 0
    settings = config.Settings.from_env()
    assert settings.data == data.resolve()
    assert settings.token_file == legacy.resolve()
    assert resolve_mineru_credential(settings.root, settings.data, settings.token_file) == ('web-secret', 'webui_saved')
    saved.unlink()
    assert resolve_mineru_credential(settings.root, settings.data, settings.token_file) == ('legacy-secret', 'token_file')
    assert resolve_mineru_credential(root) == ('legacy-secret', 'token_file')


def test_relative_app_root_runs_import_and_install_from_app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / '程序 目录'
    python = bootstrap.venv_python(root)
    python.parent.mkdir(parents=True)
    python.touch()
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs['cwd']))
        return SimpleNamespace(returncode=1 if len(calls) == 1 else 0)

    monkeypatch.setattr(bootstrap.subprocess, 'run', run)
    assert bootstrap.ensure_venv(root.name) == python
    assert [command[1] for command, _ in calls] == ['-c', '-m', '-c']
    assert all(command[0] == str(python) and cwd == root for command, cwd in calls)


def test_venv_python_does_not_resolve_symlink(tmp_path):
    link_root = tmp_path / "link"
    target_root = tmp_path / "target"
    target_root.mkdir()
    link_root.symlink_to(target_root, target_is_directory=True)
    assert bootstrap.venv_python(link_root) == link_root / ".venv" / "bin" / "python"


def test_ensure_venv_sets_utf8_and_reports_missing_without_install(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    with pytest.raises(RuntimeError, match=".venv is missing"):
        bootstrap.ensure_venv(tmp_path, install=False)
    assert os.environ["PYTHONUTF8"] == "1"
    assert os.environ["PYTHONIOENCODING"] == "utf-8"


def test_ensure_venv_serializes_validation_with_shared_lock(tmp_path, monkeypatch):
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    entered = []

    class RecordingLock:
        def __init__(self, path, **kwargs):
            self.path = path

        def __enter__(self):
            entered.append(self.path)

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(bootstrap, "FileLock", RecordingLock)
    monkeypatch.setattr(bootstrap, "_check_imports", lambda candidate, extras: candidate == python)
    assert bootstrap.ensure_venv(tmp_path, install=False) == python
    assert entered == [tmp_path / ".venv.lock"]


def test_bootstrap_install_keeps_pip_output_off_stdout(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    bootstrap._install(tmp_path / ".venv" / "bin" / "python", tmp_path, "web")
    assert calls[0][1]["stdout"] is sys.stderr
