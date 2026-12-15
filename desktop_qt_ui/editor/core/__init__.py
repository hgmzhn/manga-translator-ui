"""向后兼容导出层：共享基础设施已上移至 ``core`` 包。"""

from core.async_job_manager import AsyncJobManager
from core.resource_manager import ResourceManager
from core.resources import ImageResource
from core.types import MaskType

__all__ = [
    "MaskType",
    "ImageResource",
    "AsyncJobManager",
    "ResourceManager",
]
