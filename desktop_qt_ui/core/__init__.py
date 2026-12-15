"""桌面端共享核心基础设施（配置模型、任务循环、资源缓存与导出数据契约）。"""

from __future__ import annotations

from importlib import import_module

_EXPORTS = {
    "AppSettings": ("core.config_models", "AppSettings"),
    "AsyncJobManager": ("core.async_job_manager", "AsyncJobManager"),
    "ExportBase": ("core.export_models", "ExportBase"),
    "ImageResource": ("core.resources", "ImageResource"),
    "InpaintKey": ("core.export_models", "InpaintKey"),
    "MaskType": ("core.types", "MaskType"),
    "ResourceManager": ("core.resource_manager", "ResourceManager"),
    "normalize_binary_mask": ("core.export_models", "normalize_binary_mask"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value
