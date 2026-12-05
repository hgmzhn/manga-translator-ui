"""向后兼容导出层：实现已上移至 ``core.resource_manager``。"""

from core.resource_manager import (
    ResourceManager,
    _current_process_memory_bytes,
    _estimate_image_bytes,
    _release_gpu_memory,
    _trim_working_set,
)

__all__ = [
    "ResourceManager",
    "_current_process_memory_bytes",
    "_estimate_image_bytes",
    "_release_gpu_memory",
    "_trim_working_set",
]
