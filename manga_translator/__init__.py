import os

import colorama
from dotenv import load_dotenv

colorama.init(autoreset=True)

# Load .env without importing manga_translator.utils (which eagerly imports torch).
# Prefer explicit MANGA_TRANSLATOR_ENV_PATH, then repo-root .env, then cwd discovery.
_configured_env_path = os.environ.get("MANGA_TRANSLATOR_ENV_PATH")
if _configured_env_path:
    load_dotenv(_configured_env_path, override=False, encoding="utf-8")
else:
    _repo_env_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"
    )
    if os.path.isfile(_repo_env_path):
        load_dotenv(_repo_env_path, override=False, encoding="utf-8")
    else:
        load_dotenv(override=False, encoding="utf-8")

# AMD ROCm: 在导入 torch 前默认启用 AOTriton SDPA、MIOPEN_FIND_MODE=FAST 与静默 MIOpen 无害 Warning（可通过环境变量或 .env 覆盖）
os.environ.setdefault('TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL', '1')
os.environ.setdefault('MIOPEN_FIND_MODE', 'FAST')
os.environ.setdefault('MIOPEN_LOG_LEVEL', '3')

# 延迟导入，避免在 --help 时加载大型库
def __getattr__(name):
    """延迟导入 MangaTranslator 等类"""
    if name in ['MangaTranslator', 'Config', 'Context']:
        from .manga_translator import Config, Context, MangaTranslator
        globals()[name] = locals()[name]
        return locals()[name]
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")
