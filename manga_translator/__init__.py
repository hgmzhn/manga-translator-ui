import os

from .rocm_device import configure_rocm_environment, load_guarded_dotenv

# AMD ROCm: 在导入 torch 前预加载 .env GPU/ROCm 变量，并在双 A 卡（核显+独显）环境自动优先选择独显，
# 同时默认启用 AOTriton SDPA、MIOPEN_FIND_MODE=FAST 与静默 MIOpen 无害 Warning（可通过环境变量或 .env 覆盖）
configure_rocm_environment()

# Load .env without importing manga_translator.utils (which eagerly imports torch).
# Prefer explicit MANGA_TRANSLATOR_ENV_PATH, then repo-root .env, then cwd discovery.
_configured_env_path = os.environ.get("MANGA_TRANSLATOR_ENV_PATH")
if _configured_env_path:
    load_guarded_dotenv(_configured_env_path, override=False)
else:
    _repo_env_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"
    )
    if os.path.isfile(_repo_env_path):
        load_guarded_dotenv(_repo_env_path, override=False)
    else:
        load_guarded_dotenv(override=False)

import colorama

colorama.init(autoreset=True)

# 延迟导入，避免在 --help 时加载大型库
def __getattr__(name):
    """延迟导入 MangaTranslator 等类"""
    if name in ['MangaTranslator', 'Config', 'Context']:
        from .manga_translator import Config, Context, MangaTranslator
        globals()[name] = locals()[name]
        return locals()[name]
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")
