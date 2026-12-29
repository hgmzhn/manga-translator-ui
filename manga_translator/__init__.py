import os

import colorama

from .utils.dotenv_utils import load_app_dotenv

colorama.init(autoreset=True)
load_app_dotenv(override=False)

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
