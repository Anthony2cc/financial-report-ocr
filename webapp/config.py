from dataclasses import dataclass
from pathlib import Path
import math
import os
import json
from typing import Optional
from urllib.parse import urlsplit

from src.runtime_config import resolve_credential_paths

ROOT = Path(__file__).resolve().parents[1]

@dataclass
class Settings:
    root: Path = ROOT
    data: Path = ROOT / 'output/webui'
    cache: Path = ROOT / 'cache/mineru'
    token_file: Path = ROOT / 'mineru-api.md'
    offline: bool = False
    disable_ocr_cache: bool = False
    vision_probe: bool = False
    local_probe: str = None
    probe_language: str = 'chi_sim+eng'
    tessdata_dir: Path = None
    probe_timeout: float = 45
    timeout: int = 1800
    max_upload_mb: Optional[int] = None
    username: str = ''
    password: str = ''
    # Bounded parallel task submissions; MinerU's 200-file batch ceiling is
    # a per-request file limit, not a safe per-process concurrency setting.
    ocr_concurrency: int = 8
    mineru_uid: str = ''
    public_url: str = ''
    callback_fallback_interval: float = 120

    def __post_init__(self):
        if self.probe_backend not in ('none', 'tesseract', 'vision'):
            raise ValueError('FINANCIAL_LOCAL_PROBE 必须为 none、tesseract 或 vision')
        if not math.isfinite(self.probe_timeout) or self.probe_timeout <= 0:
            raise ValueError('FINANCIAL_PROBE_TIMEOUT 必须为大于零的有限数值')
        if not 1 <= self.ocr_concurrency <= 16:
            raise ValueError('FINANCIAL_OCR_CONCURRENCY 必须为 1 至 16')
        if self.max_upload_mb is not None and self.max_upload_mb < 1:
            raise ValueError('FINANCIAL_MAX_UPLOAD_MB 必须为正整数')
        if not math.isfinite(self.callback_fallback_interval) or self.callback_fallback_interval < 30:
            raise ValueError('FINANCIAL_CALLBACK_FALLBACK_INTERVAL 必须为不小于 30 的有限秒数')
        self.validate_callback_config(self.mineru_uid, self.public_url)

    @staticmethod
    def validate_callback_config(uid, public_url):
        if len(uid) > 128 or any(char.isspace() or ord(char) < 33 for char in uid):
            raise ValueError('MinerU UID 格式无效')
        if public_url:
            try:
                url = urlsplit(public_url)
                valid = (len(public_url) <= 2048 and url.scheme in ('http', 'https') and url.hostname
                         and not url.username and not url.password and not url.query and not url.fragment
                         and url.path in ('', '/')
                         and not any(char.isspace() for char in public_url))
                _ = url.port
            except ValueError:
                valid = False
            if not valid:
                raise ValueError('请填写此服务的公网 HTTP/HTTPS 根地址，不含账号、查询参数或片段')
            import ipaddress
            try:
                private = not ipaddress.ip_address(url.hostname).is_global
            except ValueError:
                private = url.hostname == 'localhost' or url.hostname.endswith(('.localhost', '.local'))
            if private:
                raise ValueError('MinerU 无法通知本地或内网地址，请使用转发到此服务的公网地址')

    @property
    def callback_config_file(self): return self.data / 'mineru-callback.json'

    def callback_config(self):
        saved = json.loads(self.callback_config_file.read_text(encoding='utf-8')) if self.callback_config_file.is_file() else {}
        uid = self.mineru_uid or saved.get('uid', '')
        public_url = (self.public_url or saved.get('public_url', '')).rstrip('/')
        self.validate_callback_config(uid, public_url)
        return {'uid': uid, 'public_url': public_url, 'enabled': bool(uid and public_url),
                'uid_managed_by_env': bool(self.mineru_uid), 'url_managed_by_env': bool(self.public_url)}

    @property
    def probe_backend(self):
        return self.local_probe if self.local_probe is not None else ('vision' if self.vision_probe else 'tesseract')

    @classmethod
    def from_env(cls):
        data, token_file = resolve_credential_paths(ROOT)
        return cls(root=ROOT, data=data.resolve(),
                   cache=Path(os.getenv('FINANCIAL_CACHE_DIR', str(ROOT/'cache/mineru'))).resolve(),
                   token_file=token_file.resolve(),
                   offline=os.getenv('FINANCIAL_OFFLINE') == '1',
                   disable_ocr_cache=os.getenv('FINANCIAL_DISABLE_OCR_CACHE') == '1',
                   vision_probe=os.getenv('FINANCIAL_VISION_PROBE') == '1',
                   local_probe=os.getenv('FINANCIAL_LOCAL_PROBE'),
                   probe_language=os.getenv('FINANCIAL_PROBE_LANGUAGE', 'chi_sim+eng'),
                   tessdata_dir=Path(os.environ['FINANCIAL_TESSDATA_DIR']).expanduser().resolve() if os.getenv('FINANCIAL_TESSDATA_DIR') else None,
                   probe_timeout=float(os.getenv('FINANCIAL_PROBE_TIMEOUT', '45')),
                   timeout=int(os.getenv('FINANCIAL_OCR_TIMEOUT', '1800')),
                   ocr_concurrency=int(os.getenv('FINANCIAL_OCR_CONCURRENCY', '8')),
                   mineru_uid=os.getenv('MINERU_UID', '').strip(),
                   public_url=os.getenv('FINANCIAL_PUBLIC_URL', '').strip().rstrip('/'),
                   callback_fallback_interval=float(os.getenv('FINANCIAL_CALLBACK_FALLBACK_INTERVAL', '120')),
                   max_upload_mb=(int(os.environ['FINANCIAL_MAX_UPLOAD_MB'])
                                  if os.getenv('FINANCIAL_MAX_UPLOAD_MB') else None),
                   username=os.getenv('FINANCIAL_WEB_USER', ''), password=os.getenv('FINANCIAL_WEB_PASSWORD', ''))

    @property
    def web_token_file(self): return self.data / 'mineru-api.md'

    @property
    def rules(self): return self.root / 'rules'
    @property
    def template(self): return self.root / '报表模板.xls'
