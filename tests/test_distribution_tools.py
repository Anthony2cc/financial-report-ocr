from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


launch = _load("financial_ocr_skill_launch", ROOT / "skills/financial-report-ocr/scripts/launch.py")
installer = _load("financial_ocr_skill_installer", ROOT / "install_skill.py")
distribution = _load("financial_ocr_distribution", ROOT / "scripts/build_distribution_zip.py")


def _fake_app(path: Path) -> Path:
    (path / "scripts").mkdir(parents=True)
    (path / "scripts" / "agent_runner.py").write_text("", encoding="utf-8")
    (path / "报表模板.xls").write_bytes(b"template")
    return path


def test_launch_app_root_priority_and_package_layout(tmp_path):
    explicit = _fake_app(tmp_path / "explicit app")
    env_root = _fake_app(tmp_path / "env app")
    packaged = _fake_app(tmp_path / "bundle" / "app")
    pointer_app = _fake_app(tmp_path / "pointer app")
    pointer = tmp_path / "install.json"
    pointer.write_text(json.dumps({"app_root": str(pointer_app), "protocol_major": 1}), encoding="utf-8-sig")
    package_file = (tmp_path / "bundle" / "skills" / "financial-report-ocr" / "scripts" / "launch.py")
    package_file.parent.mkdir(parents=True)
    package_file.touch()
    dev_file = tmp_path / "development" / "skills" / "financial-report-ocr" / "scripts" / "launch.py"
    dev_file.parent.mkdir(parents=True)
    dev_file.touch()

    assert launch.locate_app(explicit, environ={"FINANCIAL_OCR_APP": str(env_root)}, pointer=pointer,
                             package_file=package_file) == explicit
    assert launch.locate_app(environ={"FINANCIAL_OCR_APP": str(env_root)}, pointer=pointer,
                             package_file=package_file) == env_root
    assert launch.locate_app(environ={}, pointer=pointer, package_file=package_file) == packaged
    assert launch.locate_app(environ={}, pointer=pointer, package_file=dev_file) == pointer_app
    developer = _fake_app(tmp_path / "development")
    assert launch.locate_app(environ={}, pointer=pointer, package_file=dev_file) == developer


@pytest.mark.parametrize("system, expected", [
    ("Darwin", "home/Library/Application Support/FinancialReportOCR/install.json"),
    ("Windows", "local/FinancialReportOCR/install.json"),
    ("Linux", "config/financial-report-ocr/install.json"),
])
def test_installer_and_launcher_agree_on_pointer(tmp_path, system, expected):
    env = {"LOCALAPPDATA": str(tmp_path / "local"), "XDG_CONFIG_HOME": str(tmp_path / "config")}
    for module in (installer, launch):
        assert module.pointer_path(environ=env, system=system, home=tmp_path / "home") == tmp_path / expected


def test_launcher_rejects_invalid_pointers_and_returns_json_errors(tmp_path, capsys):
    pointer = tmp_path / 'install.json'
    app = _fake_app(tmp_path / '应用')
    for invalid in ('[1]', 'broken', json.dumps({'app_root': str(app), 'protocol_major': 2})):
        pointer.write_text(invalid, encoding='utf-8')
        assert launch.read_install_pointer(pointer) is None
    for args, code in [(['--app-root', str(tmp_path / '不存在'), 'check'], 'APP_NOT_FOUND'),
                       (['--app-root'], 'USAGE'), ([], 'USAGE')]:
        assert launch.main(args) == 1
        message = json.loads(capsys.readouterr().out)
        assert message['schema'] == 'financial_ocr.agent.v1' and message['code'] == code


def test_launch_resolves_caller_paths_with_spaces_and_chinese(tmp_path):
    cwd = tmp_path / "临时 工作区"
    cwd.mkdir()
    values = launch._absolute_option_paths(
        ["run", "--pdf", "输入 文件.pdf", "--output=交付 文件", "--page-config", "页码.json", "--overlay=修订.json"], cwd
    )
    assert values == ["run", "--pdf", str((cwd / "输入 文件.pdf").resolve()),
                      "--output=" + str((cwd / "交付 文件").resolve()), "--page-config",
                      str((cwd / "页码.json").resolve()), '--overlay=' + str(cwd / '修订.json')]


def test_launcher_isolates_unresolvable_user_paths(tmp_path, monkeypatch, capsys):
    expand = Path.expanduser

    def expand_user(path):
        if path.parts and path.parts[0] == '~未知用户':
            raise RuntimeError('unresolvable home')
        return expand(path)

    monkeypatch.setattr(Path, 'expanduser', expand_user)
    assert launch.main(['--app-root', '~未知用户/应用', 'check']) == 1
    assert json.loads(capsys.readouterr().out)['code'] == 'APP_NOT_FOUND'
    for option in ('--output', '--overlay', '--page-config'):
        assert launch.main(['run', option + '=~未知用户/路径']) == 1
        assert json.loads(capsys.readouterr().out)['code'] == 'INVALID_PATH'
    cwd = tmp_path / '调用 目录'
    args = launch._absolute_option_paths(['run', '--pdf', '~未知用户/错误.pdf', '--pdf=财报 原件.pdf'], cwd)
    assert args == ['run', '--pdf', str(cwd / '~未知用户/错误.pdf'), '--pdf=' + str(cwd / '财报 原件.pdf')]


@pytest.mark.parametrize('args', [['check', '--no-install'], ['--no-install', 'check', '--setup'],
                                  ['run', '--pdf', '财报.pdf', '--offline']])
def test_launcher_forwards_utf8_and_suppresses_install(tmp_path, args, monkeypatch):
    app = _fake_app(tmp_path / '工具 包')
    python = app / '运行环境' / 'python'
    calls = []

    def bootstrap(candidate, *, install):
        assert candidate == app and install is False
        return python

    def capture(command, *, cwd, env):
        calls.append(command)
        assert cwd == app and env['PYTHONIOENCODING'] == 'utf-8' and env['PYTHONUTF8'] == '1'
        return subprocess.CompletedProcess(command, 2)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(launch, '_ensure_runtime', bootstrap)
    monkeypatch.setattr(launch.subprocess, 'run', capture)
    assert launch.main(['--app-root', app.name, *args]) == 2
    command, = calls
    assert command[:5] == [str(python), '-X', 'utf8', '-m', 'scripts.agent_runner']
    if 'run' in args:
        assert str(tmp_path / '财报.pdf') in command
    else:
        assert '--no-install' in command


@pytest.mark.parametrize("mode", ["link", "copy"])
def test_install_skill_modes_write_portable_pointer(tmp_path, mode):
    source = tmp_path / "skill source"
    source.mkdir()
    (source / "SKILL.md").write_text("---\nname: financial-report-ocr\n---\n", encoding="utf-8")
    (source / '__pycache__').mkdir()
    (source / '__pycache__' / 'launch.pyc').touch()
    home = tmp_path / "home"
    app_root = _fake_app(tmp_path / "app")
    env = {"XDG_CONFIG_HOME": str(tmp_path / "config"), "LOCALAPPDATA": str(tmp_path / "local")}
    installed = installer.install_skill(source, target="codex", mode=mode, home=home,
                                        environ=env, app_root=app_root)
    destination = installed[0]
    assert destination.joinpath("SKILL.md").is_file()
    if os.name != 'nt' or mode == 'copy':
        assert destination.is_symlink() is (mode == "link")
    if not destination.is_symlink():
        assert not (destination / '__pycache__').exists()
    pointer = installer.pointer_path(home=home, environ=env)
    data = json.loads(pointer.read_text(encoding="utf-8"))
    assert data == {"app_root": str(app_root.resolve()), "protocol_major": 1}
    assert installer.uninstall_skill(target="codex", home=home, environ=env) == [destination]
    assert not pointer.exists() and (source / 'SKILL.md').is_file()


def test_install_all_from_cli_and_dispatch_copied_launcher_from_unrelated_cwd(tmp_path, monkeypatch):
    home = tmp_path / '用户 目录'
    for key in ('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'XDG_CONFIG_HOME'):
        monkeypatch.setenv(key, str(home))
    monkeypatch.delenv('FINANCIAL_OCR_APP', raising=False)
    monkeypatch.chdir(tmp_path)
    app = _fake_app(tmp_path / '离线 工具包' / 'app')
    assert installer.main(['--app-root', str(app), '--target', 'all', '--mode', 'copy']) == 0
    for target in installer.TARGETS:
        script = installer.target_root(target) / installer.SKILL_NAME / 'scripts' / 'launch.py'
        assert script.is_file()
    result = subprocess.run([sys.executable, str(script), 'check', '--no-install'], cwd=tmp_path,
                            capture_output=True, encoding='utf-8', timeout=15)
    payload = json.loads(result.stdout)
    assert payload['code'] == 'RUNTIME_UNAVAILABLE' and payload['app_root'] == str(app)
    assert installer.main(['--target', 'claude', '--uninstall']) == 0
    assert installer.pointer_path().exists()
    assert installer.main(['--target', 'all', '--uninstall']) == 0
    assert not installer.pointer_path().exists()


def test_install_never_removes_unmanaged_directories(tmp_path):
    existing = installer.target_root('codex', home=tmp_path) / installer.SKILL_NAME
    existing.mkdir(parents=True)
    saved = existing / 'user.txt'
    saved.write_text('keep', encoding='utf-8')
    with pytest.raises(ValueError, match='非托管'):
        installer.install_skill(ROOT / 'skills' / installer.SKILL_NAME, home=tmp_path, target='codex')
    with pytest.raises(ValueError, match='非托管'):
        installer.uninstall_skill(home=tmp_path, target='codex')
    assert saved.read_text(encoding='utf-8') == 'keep'


def test_distribution_zip_uses_custom_readme_and_passes_hygiene_audit(tmp_path):
    readme = tmp_path / "普通用户说明.md"
    readme.write_text("包内说明文本。\n", encoding="utf-8")
    archive_path = distribution.build_distribution_zip(
        output=tmp_path / "输出 路径", readme=readme, repo_root=ROOT
    )

    with zipfile.ZipFile(archive_path) as archive:
        names = set(archive.namelist())
        prefix = distribution.DIST_NAME + "/"
        assert prefix + "README.md" in names
        assert prefix + "app/bootstrap.py" in names
        assert prefix + "app/src/runtime_config.py" in names
        assert prefix + "app/scripts/agent_runner.py" in names
        assert prefix + "install_skill.py" in names
        assert prefix + "skills/financial-report-ocr/scripts/launch.py" in names
        assert prefix + 'app/scripts/verify_offline_distribution.py' not in names
        assert prefix + 'app/.env.example' in names
        assert json.loads(archive.read(prefix + 'app/release.json'))['template_sha256'] == distribution._template_sha()
        assert {Path(name).parts[1] for name in names} == distribution.ROOT_FILES | {'app', 'skills'}
        assert archive.read(prefix + "README.md").decode("utf-8") == "包内说明文本。\n"
        assert not any(".env" in Path(name).parts or name.endswith("/mineru-api.md") for name in names)
        assert not any(name.lower().endswith((".pdf", ".xlsx")) for name in names)
        assert not any(any(part in distribution.EXCLUDED_PARTS for part in Path(name).parts) for name in names)


def test_distribution_rejects_secret_without_replacing_previous_release(tmp_path):
    readme = tmp_path / '说明.md'
    readme.write_text('MINERU_API_TOKEN=synthetic-test-value\n', encoding='utf-8-sig')
    previous = tmp_path / 'release.zip'
    previous.write_bytes(b'previous')
    with pytest.raises(RuntimeError, match='Possible credential') as raised:
        distribution.build_distribution_zip(output=previous, readme=readme)
    assert 'synthetic-test-value' not in str(raised.value)
    assert previous.read_bytes() == b'previous'


def test_distribution_ignores_untracked_files_and_rejects_private_data(tmp_path):
    subprocess.run(['git', 'init', '-q'], cwd=tmp_path, check=True)
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'untracked.py').touch()
    (tmp_path / 'src' / 'tracked.py').touch()
    subprocess.run(['git', 'add', 'src/tracked.py'], cwd=tmp_path, check=True)
    candidates = distribution._tracked_candidates(tmp_path)
    assert 'src/tracked.py' in candidates and 'src/untracked.py' not in candidates
    for path in ['.env', 'mineru-api.md', 'src/cache/data.py', 'rules/报表.pdf', 'rules/financial_report.json', 'app/.git/config',
                 'output/previous.xls', 'scripts/build_distribution_zip.py', 'tmp/debug.py', '../src/user.py']:
        assert not distribution._allowed_app_path(path)

