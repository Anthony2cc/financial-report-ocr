"""MinerU v4 upload, durable callbacks/resumable polling, and SHA256 disk cache.

Markdown and JSON are default exports of the official ZIP response. Do not
request ``extra_formats=['md']``: that parameter accepts docx/html/latex only.
The cache stores raw extraction independently from the original page map.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import time
import zipfile
from uuid import uuid4
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import requests
from .cancellation import TaskCancelled, check_cancelled, cancellable_sleep

log = logging.getLogger(__name__)
_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024


class MinerUError(RuntimeError):
    """A sanitized service/cache error, without credentials or signed URLs."""


def file_sha256(path: Path | str) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_token(token_file: Path | str | None = None) -> Optional[str]:
    """Resolve the shared credential sources without exposing the token."""
    from .runtime_config import _read_token_file, resolve_mineru_credential

    project_root = Path(__file__).resolve().parents[1]
    path = Path(token_file).expanduser().absolute() if token_file else None
    token, _ = resolve_mineru_credential(project_root, token_file=path)
    if not token and path:
        _read_token_file(path, required=True)
        raise MinerUError("尚未配置 MinerU API Key，请点击右上角“MinerU 设置”填写并保存")
    return token


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


@dataclass(frozen=True)
class MinerUResult:
    pdf_sha256: str
    cache_dir: Path
    markdown_path: Path
    content_list_path: Optional[Path]
    layout_path: Optional[Path]
    metadata_path: Path
    cache_hit: bool


class MinerUClient:
    def __init__(self, token: Optional[str] = None, cache_dir: Path | str = "cache/mineru",
                 *, model_version: str = "vlm", language: str = "ch",
                 base_url: str = "https://mineru.net/api/v4", timeout: float = 1800,
                 poll_interval: float = 5, request_timeout: float = 90,
                 session: Optional[requests.Session] = None,
                 progress: Optional[Callable[[str], None]] = None, offline: bool = False,
                 callback=None, callback_fallback_interval: float = 120):
        self.token = token or load_token()
        self.cache_dir = Path(cache_dir)
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.request_timeout = request_timeout
        self.session = session or requests.Session()
        self.progress = progress or log.info
        self.offline = offline
        self.callback = callback
        self.callback_fallback_interval = max(30, callback_fallback_interval)
        self.options = {"model_version": model_version, "language": language,
                        "is_table_rec": True, "is_formula_rec": True}
        self.options_hash = hashlib.sha256(json.dumps(self.options, sort_keys=True).encode()).hexdigest()[:16]

    def with_model(self, model_version: str):
        """Share transport and policy while retaining a model-specific cache."""
        return MinerUClient(self.token, self.cache_dir, model_version=model_version,
                            language=self.options['language'], base_url=self.base_url,
                            timeout=self.timeout, poll_interval=self.poll_interval,
                            request_timeout=self.request_timeout, session=self.session,
                            progress=self.progress, offline=self.offline, callback=self.callback,
                            callback_fallback_interval=self.callback_fallback_interval)

    def _request(self, method: str, url: str, *, authenticated: bool = True, **kwargs):
        headers = {"Authorization": "Bearer " + self.token} if authenticated and self.token else {}
        # Authorization only travels to official API calls, never storage/CDN URLs.
        method = method.upper()
        base_path = urlsplit(self.base_url).path.rstrip("/")
        request_path = urlsplit(url).path.rstrip("/")
        retryable_batch_post = (
            method == "POST"
            and request_path == f"{base_path}/file-urls/batch"
        )
        for attempt in range(3):
            check_cancelled()
            try:
                response = self.session.request(method, url, headers=headers,
                                                timeout=self.request_timeout, **kwargs)
            except requests.RequestException as exc:
                check_cancelled()
                if (method == "GET" or retryable_batch_post) and attempt < 2:
                    self.progress(f"网络连接暂未成功，准备第 {attempt + 2} 次请求")
                    cancellable_sleep(min(2 ** attempt, 4))
                    continue
                error_type = type(exc).__name__
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", error_type):
                    error_type = "RequestException"
                log.warning("MinerU %s request failed (%s).", method, error_type)
                # Keep the concrete exception class in the server log only.
                # The task card must remain understandable to a non-technical
                # reviewer and must never expose transport/library names.
                raise MinerUError(
                    "连接 MinerU 识别服务失败，请点击“重新提交”继续处理（无需重新填页码）"
                ) from None
            try:
                check_cancelled()
            except TaskCancelled:
                response.close()
                raise
            if (response.status_code in (429, 502, 503, 504)
                    and (method == "GET" or retryable_batch_post) and attempt < 2):
                response.close()
                if retryable_batch_post:
                    self.progress(
                        f"网络连接暂未成功，准备第 {attempt + 2} 次请求（HTTP {response.status_code}）"
                    )
                else:
                    self.progress(f"远端暂时繁忙（HTTP {response.status_code}），准备第 {attempt + 2} 次请求")
                cancellable_sleep(min(2 ** attempt, 4))
                continue
            if not 200 <= response.status_code < 300:
                response.close()
                raise MinerUError(f"MinerU 识别服务暂时不可用（HTTP {response.status_code}），请稍后点击“重新提交”")
            return response
        raise MinerUError("连接 MinerU 识别服务失败，请点击“重新提交”继续处理（无需重新填页码）")

    def _api(self, method: str, endpoint: str, **kwargs) -> dict:
        response = self._request(method, self.base_url + endpoint, **kwargs)
        try:
            payload = response.json()
        except (ValueError, TypeError):
            raise MinerUError("MinerU 返回的识别结果格式无法读取，请点击“重新提交”继续处理") from None
        finally:
            response.close()
        if payload.get("code") != 0:
            # Do not echo server messages: they can embed signed links/user content.
            raise MinerUError("MinerU 识别服务拒绝了本次请求，请点击“重新提交”继续处理")
        if not isinstance(payload.get("data"), dict):
            raise MinerUError("MinerU 返回结果缺少识别数据，请点击“重新提交”继续处理")
        return payload["data"]

    @contextmanager
    def _lock(self, directory: Path):
        from .file_lock import FileLock, FileLockTimeout
        directory.mkdir(parents=True, exist_ok=True)
        try:
            with FileLock(directory / ".lock", timeout=self.timeout, poll_interval=.5):
                yield
        except FileLockTimeout:
            raise MinerUError("同一份报告正在由其他任务处理，请稍后重新提交") from None

    def _cached(self, directory: Path, digest: str) -> Optional[MinerUResult]:
        metadata_path = directory / "metadata.json"
        if not metadata_path.exists():
            return None
        try:
            metadata = json.loads(metadata_path.read_text())
            if metadata["pdf_sha256"] != digest or metadata["options"] != self.options:
                return None
            for name, checksum in metadata["artifact_sha256"].items():
                path = directory / name
                if not path.is_file() or file_sha256(path) != checksum:
                    return None
            if "full.md" not in metadata["artifact_sha256"]:
                return None
        except (OSError, ValueError, KeyError):
            return None
        return MinerUResult(digest, directory, directory / "full.md",
                            directory / "content_list.json" if "content_list.json" in metadata["artifact_sha256"] else None,
                            directory / "layout.json" if "layout.json" in metadata["artifact_sha256"] else None,
                            metadata_path, True)

    def _extract(self, archive, directory: Path) -> dict[str, str]:
        """Read a seekable ZIP without retaining the compressed archive in RAM."""
        try:
            # Accept bytes for existing callers; network downloads use a file.
            source = io.BytesIO(archive) if isinstance(archive, bytes) else archive
            with zipfile.ZipFile(source) as zipped:
                members = [m for m in zipped.infolist() if not m.is_dir()]
                if sum(m.file_size for m in members) > 1024 * 1024 * 1024:
                    raise MinerUError("MinerU 识别结果文件过大，无法安全解压，请重新提交任务")
                # Read named members without extractall, eliminating path traversal.
                choices = {
                    "full.md": [m for m in members if Path(m.filename).name == "full.md"],
                    "content_list.json": [m for m in members if Path(m.filename).name.endswith("content_list.json")],
                    "layout.json": [m for m in members if Path(m.filename).name in ("layout.json", "middle.json")
                                    or Path(m.filename).name.endswith("_middle.json")],
                }
                if not choices["full.md"]:
                    choices["full.md"] = [m for m in members if m.filename.endswith(".md")]
                checksums = {}
                for name, matches in choices.items():
                    if not matches:
                        continue
                    if len(matches) != 1:
                        raise MinerUError("MinerU 识别结果文件重复，无法确认正确内容，请重新提交任务")
                # Validate every required member before replacing any artifact.
                with tempfile.TemporaryDirectory(prefix="extract-", dir=directory) as staging:
                    for name, matches in choices.items():
                        if not matches:
                            continue
                        value = zipped.read(matches[0])
                        (Path(staging) / name).write_bytes(value)
                        checksums[name] = hashlib.sha256(value).hexdigest()
                    markdown = Path(staging) / "full.md"
                    if not markdown.is_file() or not markdown.read_bytes().strip():
                        from .md_parser import _load_content_blocks, _load_page_local_tables
                        content = Path(staging) / "content_list.json"
                        layout = Path(staging) / "layout.json"
                        blocks = []
                        if content.is_file():
                            try:
                                blocks = _load_content_blocks(content, {})
                            except (ValueError, TypeError):
                                pass
                        if layout.is_file():
                            try:
                                blocks = _load_page_local_tables(layout, content, {}, content_blocks=blocks)
                            except (ValueError, TypeError, KeyError):
                                pass
                        text = "\n\n".join(block.table_html or block.text for block in blocks)
                        if not text.strip():
                            raise MinerUError("MinerU 识别结果中没有可读取的文字，请重新提交任务")
                        markdown.write_text(text, encoding="utf-8")
                        checksums["full.md"] = file_sha256(markdown)
                    for name in checksums:
                        os.replace(Path(staging) / name, directory / name)
                return checksums
        except (zipfile.BadZipFile, ValueError):
            raise MinerUError("MinerU 返回的结果文件已损坏或格式不正确，请重新提交任务") from None

    def _download_artifacts(self, url, directory):
        self.progress("MinerU 识别完成，开始下载结果文件")
        response = self._request("GET", url, authenticated=False, stream=True)
        try:
            with tempfile.TemporaryFile(mode="w+b", dir=directory) as archive:
                size = 0
                last_notice = time.monotonic()
                for chunk in response.iter_content(1024 * 1024):
                    check_cancelled()
                    size += len(chunk)
                    if size > _MAX_ARCHIVE_BYTES:
                        raise MinerUError("MinerU 识别结果文件超过 512 MiB，无法处理，请重新提交任务")
                    archive.write(chunk)
                    if time.monotonic() - last_notice >= 5:
                        self.progress(f"正在下载 MinerU 结果：已接收 {size / 1024 / 1024:.1f} MiB")
                        last_notice = time.monotonic()
                archive.seek(0)
                self.progress(f"结果下载完成（{size / 1024 / 1024:.1f} MiB），正在解压并核验 Markdown 和表格布局")
                return self._extract(archive, directory)
        finally:
            response.close()

    def parse(self, pdf_path: Path | str) -> MinerUResult:
        check_cancelled()
        pdf_path = Path(pdf_path)
        digest = file_sha256(pdf_path)
        directory = self.cache_dir / digest / self.options_hash
        self.progress("检查 OCR 内容缓存；如有同文件任务正在处理，等待其释放缓存锁")
        with self._lock(directory):
            cached = self._cached(directory, digest)
            if cached:
                self.progress("命中 MinerU 识别缓存，直接读取结果，无需上传或远端排队")
                return cached
            if self.offline:
                raise MinerUError("本地没有可用的识别缓存；离线模式不会发起网络请求")
            if not self.token:
                raise MinerUError("尚未配置 MinerU API Key，请点击右上角“MinerU 设置”填写并保存")
            state_path = directory / "task.json"
            state = json.loads(state_path.read_text()) if state_path.exists() else {}
            if state.get("failed"):
                state_path.rename(directory / ("task-failed-" + uuid4().hex + ".json"))
                state = {}
                self.progress("前次远端任务失败，已保留记录，本次重新提交")
            registration = state.get('callback_id')
            if registration and self.callback:
                if state.get('batch_id') and not self.callback.bind(registration, state['batch_id'], digest):
                    registration = None
            else:
                registration = None
            if not state.get("uploaded"):
                # Resume an uncertain prior upload by first checking its task.
                if state.get("batch_id"):
                    self.progress("发现已提交的 MinerU 任务，正在确认上传状态")
                    status = self._api("GET", "/extract-results/batch/" + state["batch_id"])
                    items = status.get("extract_result", [])
                    if items and items[0].get("state") not in ("waiting-file", "failed"):
                        state["uploaded"] = True
                        _write_json(state_path, state)
                    else:
                        state_path.rename(directory / ("task-incomplete-" + uuid4().hex + ".json"))
                        if registration:
                            self.callback.consumed(registration)
                        state, registration = {}, None
                        self.progress("前次任务未收到可处理文件，已保留记录，重新申请上传")
                if not state.get("uploaded"):
                    callback_fields = {}
                    if self.callback:
                        registration, callback_fields = self.callback.register(digest, registration)
                    self.progress("正在向 MinerU 申请上传地址")
                    data = self._api("POST", "/file-urls/batch", json={
                        **self.options, **callback_fields, "files": [{"name": "sliced_merged.pdf", "data_id": digest}]
                    })
                    urls = data.get("file_urls", [])
                    if not data.get("batch_id") or len(urls) != 1:
                        raise MinerUError("MinerU 未返回有效的上传地址，请点击“重新提交”继续处理")
                    state = {"batch_id": data["batch_id"], "data_id": digest, "uploaded": False}
                    if registration:
                        state['callback_id'] = registration
                    _write_json(state_path, state)
                    if registration:
                        self.callback.bind(registration, state['batch_id'], digest)
                    self.progress(f"正在上传 PDF（{pdf_path.stat().st_size / 1024 / 1024:.1f} MiB）")
                    upload_started = time.monotonic()
                    with pdf_path.open("rb") as stream:
                        self._request("PUT", urls[0], authenticated=False, data=stream).close()
                    state["uploaded"] = True
                    _write_json(state_path, state)
                    self.progress(f"PDF 上传成功，耗时 {time.monotonic() - upload_started:.1f} 秒；等待 MinerU 处理")
            else:
                self.progress("恢复已上传的 MinerU 任务，继续等待结果，无需重复上传")
            polling_started = time.monotonic()
            deadline = polling_started + self.timeout
            last_status, last_notice = None, polling_started
            next_fallback = polling_started + self.callback_fallback_interval
            if registration:
                self.progress(f"已启用 MinerU 回调通知；收到并验签后立即下载，每 {int(self.callback_fallback_interval)} 秒查询一次作为丢失通知兜底")
            elif self.callback:
                self.progress("正在自动查询 MinerU 识别结果（回调信息不完整，系统会继续等待）")
            state_labels = {'pending': 'MinerU 远端排队中', 'waiting-file': 'MinerU 等待文件接收确认',
                            'running': 'MinerU 正在识别', 'converting': 'MinerU 正在转换结果',
                            'done': 'MinerU 识别已完成', 'failed': 'MinerU 识别失败'}
            while time.monotonic() < deadline:
                check_cancelled()
                data = self.callback.result(registration) if registration else None
                if registration and data is None and time.monotonic() < next_fallback:
                    now = time.monotonic()
                    if now - last_notice >= 30:
                        self.progress(f"等待 MinerU 回调通知；已等待 {int(now - polling_started)} 秒")
                        last_notice = now
                    # Notification wakes this wait immediately; timeout only
                    # maintains local logs and low-frequency recovery queries.
                    self.callback.wait(registration, min(30, next_fallback-now, max(0,deadline-now)))
                    continue
                from_callback = data is not None
                if not from_callback:
                    if registration:
                        self.progress("暂未收到 MinerU 完成回调，执行低频兜底查询")
                    try:
                        data = self._api("GET", "/extract-results/batch/" + state["batch_id"])
                    except MinerUError:
                        if not registration:
                            raise
                        self.progress("兜底查询暂未成功，继续等待回调通知；远端任务已保留")
                        next_fallback = time.monotonic() + self.callback_fallback_interval
                        continue
                    next_fallback = time.monotonic() + self.callback_fallback_interval
                items = data.get("extract_result", [])
                item = next((item for item in items if item.get("data_id") == digest), items[0] if len(items) == 1 else None)
                status = item.get("state") if item else "pending"
                status = status if isinstance(status, str) and status in state_labels else 'unknown'
                detail = (item or {}).get('extract_progress') or {}
                done_pages = detail.get('extracted_pages') if isinstance(detail, dict) else None
                total_pages = detail.get('total_pages') if isinstance(detail, dict) else None
                valid_pages = (type(done_pages) is int and type(total_pages) is int
                               and 0 <= done_pages <= total_pages <= 500 and total_pages > 0)
                snapshot = (status, done_pages if valid_pages else None, total_pages if valid_pages else None)
                now = time.monotonic()
                # A stable pending state is still useful evidence of life.
                # Persist only allowlisted status and poll time, never signed URLs,
                # token values or free-form vendor messages.
                if snapshot != last_status or now - last_notice >= 30:
                    label = state_labels.get(status, 'MinerU 返回未知任务状态，继续查询')
                    if valid_pages:
                        label += f"，已识别 {done_pages} / {total_pages} 页"
                    self.progress(f"{label}；已等待 {int(now - polling_started)} 秒")
                    state['remote_state'] = status if status in state_labels else 'unknown'
                    state['polled_at_utc'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                    _write_json(state_path, state)
                    last_status, last_notice = snapshot, now
                if status == "failed":
                    state["failed"] = True
                    _write_json(state_path, state)
                    if registration: self.callback.consumed(registration)
                    raise MinerUError("MinerU 识别失败，请点击“重新提交”继续处理；如仍失败请检查原 PDF")
                if status == "done":
                    if from_callback: self.progress("已收到并验证 MinerU 完成回调")
                    url = item.get("full_zip_url")
                    if not url:
                        raise MinerUError("MinerU 已完成识别但没有返回结果文件，请点击“重新提交”继续处理")
                    checksums = self._download_artifacts(url, directory)
                    _write_json(directory / "metadata.json", {
                        "cache_version": 1, "pdf_sha256": digest, "options": self.options,
                        "batch_id": state["batch_id"], "artifact_sha256": checksums,
                        "created_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    })
                    result = self._cached(directory, digest)
                    assert result is not None
                    if registration: self.callback.consumed(registration)
                    self.progress("MinerU 结果已下载、核验并保存到本地缓存")
                    return MinerUResult(result.pdf_sha256, result.cache_dir, result.markdown_path,
                                        result.content_list_path, result.layout_path, result.metadata_path, False)
                if not registration:
                    cancellable_sleep(min(self.poll_interval, max(0, deadline - time.monotonic())))
            self.progress("等待 MinerU 超时；已保留远端任务，下次重试会继续查询，无需重新上传")
            raise MinerUError("等待 MinerU 识别结果超时，点击“重新提交”即可继续获取结果")
