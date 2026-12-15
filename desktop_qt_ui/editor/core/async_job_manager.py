"""向后兼容导出层：实现已上移至 ``core.async_job_manager``。"""

from core.async_job_manager import AsyncJobManager

__all__ = ["AsyncJobManager"]
