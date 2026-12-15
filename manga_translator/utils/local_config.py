"""纯 Python 配置与环境变量加载器（零 Qt 依赖，供 CLI 与桌面服务层共用）。"""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import TypeAdapter

from ..config import Config
from ..custom_api_params import (
    ensure_custom_api_params_file,
    migrate_legacy_custom_api_params_config,
)
from ..runtime_paths import get_config_path
from .dotenv_utils import (
    APP_DOTENV_PATH_ENV,
    load_app_dotenv,
    read_dotenv_file,
    remove_invalid_dotenv_lines,
)

logger = logging.getLogger(__name__)


def resolve_app_dotenv_path(root_dir: str) -> str:
    """解析应用 `.env` 文件路径：打包版位于 exe 同级，源码版位于仓库根目录。"""
    if getattr(sys, "frozen", False):
        return os.path.join(os.path.dirname(sys.executable), ".env")
    return os.path.join(root_dir, ".env")


def initialize_app_dotenv(
    root_dir: str,
    *,
    logger_instance: Optional[logging.Logger] = None,
) -> Tuple[str, Dict[str, str], Optional[str]]:
    """初始化 `.env` 路径、清理无效行并加载环境变量。"""
    log = logger_instance or logger
    env_path = resolve_app_dotenv_path(root_dir)
    os.environ[APP_DOTENV_PATH_ENV] = env_path
    deferred_error: Optional[str] = None

    try:
        removed = remove_invalid_dotenv_lines(env_path)
        if removed:
            log.warning(f"Removed {removed} unparseable configuration lines from .env")
    except Exception as exc:
        deferred_error = f"{env_path}: {exc}"
        log.error(f"Failed to remove unparseable .env lines: {exc}")

    try:
        env_values = read_dotenv_file(env_path)
        load_app_dotenv(env_path, override=True)
    except Exception as exc:
        log.error(f"Failed to load .env: {exc}")
        env_values = {}

    return env_path, env_values, deferred_error


def ensure_default_prompt_and_param_files(
    *,
    logger_instance: Optional[logging.Logger] = None,
) -> None:
    """确保本地默认提示词与自定义 API 参数文件已就绪。"""
    log = logger_instance or logger
    try:
        from ..colorization.prompt_loader import ensure_ai_colorizer_prompt_file
        from ..ocr.prompt_loader import ensure_ai_ocr_prompt_file
        from ..rendering.prompt_loader import ensure_ai_renderer_prompt_file

        ensure_custom_api_params_file(logger=log)
        ensure_ai_ocr_prompt_file()
        ensure_ai_renderer_prompt_file()
        ensure_ai_colorizer_prompt_file()
    except Exception as exc:
        log.error(f"Failed to create local configuration template: {exc}")


def safe_merge_config_dict(
    base_dict: Dict[str, Any],
    source_dict: Dict[str, Any],
    validator: Callable[[Dict[str, Any]], Any],
    *,
    logger_instance: Optional[logging.Logger] = None,
) -> Tuple[Dict[str, Any], List[Tuple[str, Any, str]]]:
    """逐键安全深层合并配置字典；单键校验失败时恢复原值并记录错误。"""
    log = logger_instance or logger
    merged = copy.deepcopy(base_dict)
    error_keys: List[Tuple[str, Any, str]] = []

    def _deep_update(target: Dict[str, Any], source: Dict[str, Any], path: str = "") -> None:
        for key, value in source.items():
            current_path = f"{path}.{key}" if path else key
            try:
                if (
                    isinstance(value, dict)
                    and key in target
                    and isinstance(target[key], dict)
                ):
                    _deep_update(target[key], value, current_path)
                else:
                    old_value = target.get(key)
                    target[key] = value
                    try:
                        validator(merged)
                    except Exception as validate_err:
                        target[key] = old_value
                        error_keys.append((current_path, value, str(validate_err)))
                        log.warning(
                            f"Invalid value for configuration key '{current_path}': {value}; using default: {old_value}"
                        )
            except Exception as exc:
                error_keys.append((current_path, value, str(exc)))
                log.warning(
                    f"Failed to load configuration key '{current_path}': {exc}; keeping default value"
                )

    _deep_update(merged, source_dict)
    return merged, error_keys


def sync_config_dict(template: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    """按默认模板结构同步用户配置字典（增补新键、删除废弃键、保留用户值）。"""
    result: Dict[str, Any] = {}
    for key, template_val in template.items():
        if key in user:
            user_val = user[key]
            if isinstance(template_val, dict) and isinstance(user_val, dict):
                result[key] = sync_config_dict(template_val, user_val)
            else:
                result[key] = user_val
        else:
            result[key] = template_val
    return result


def _dict_to_namespace(data: Any) -> Any:
    if isinstance(data, dict):
        return _ConfigNode({k: _dict_to_namespace(v) for k, v in data.items()})
    if isinstance(data, list):
        return [_dict_to_namespace(v) for v in data]
    return data


class _ConfigNode:
    """支持属性访问与缺失字段容错的轻量配置节点。"""

    def __init__(self, data: Dict[str, Any]):
        for key, value in data.items():
            setattr(self, key, value)

    def __getattr__(self, _name: str) -> Any:
        return None


class LocalConfigSnapshot:
    """与 `AppSettings` 在 CLI 消费侧兼容的无 Qt 配置快照。"""

    def __init__(self, data: Dict[str, Any]):
        self._data = copy.deepcopy(data)
        self.app = _dict_to_namespace(self._data.get("app") or {})
        for key, value in self._data.items():
            if key != "app":
                setattr(self, key, _dict_to_namespace(value))

    def model_dump(self) -> Dict[str, Any]:
        return copy.deepcopy(self._data)


_BOOL_ADAPTER = TypeAdapter(bool)

_CLI_COMPAT_ROOT_DEFAULTS: Dict[str, Any] = {
    "filter_text_enabled": True,
    "mask_dilation_offset": 70,
}

_CLI_COMPAT_SECTION_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "app": {"last_output_path": ""},
    "translator": {
        "target_lang": "CHS",
        "high_quality_prompt_path": "dict/prompt_example.yaml",
    },
    "ocr": {
        "use_hybrid_ocr": True,
        "secondary_ocr": "mocr",
        "prob": 0.1,
    },
    "detector": {
        "box_threshold": 0.5,
        "unclip_ratio": 2.5,
    },
    "inpainter": {
        "inpainter": "lama_mpe",
        "inpainting_precision": "fp32",
    },
    "render": {
        "disable_auto_wrap": True,
        "font_size_minimum": 0,
        "font_family": "",
        "disable_system_fonts": False,
        "line_spacing": 1.0,
        "letter_spacing": 1.0,
    },
    "cli": {
        "format": "不指定",
        "overwrite": True,
        "save_text": True,
        "load_text": False,
        "template": False,
        "generate_and_export": False,
        "colorize_only": False,
        "upscale_only": False,
        "inpaint_only": False,
    },
}

_EXTRA_BOOL_PATHS: Tuple[Tuple[str, ...], ...] = (
    ("filter_text_enabled",),
    ("render", "disable_system_fonts"),
    ("cli", "load_text"),
    ("cli", "template"),
    ("cli", "generate_and_export"),
    ("cli", "colorize_only"),
    ("cli", "upscale_only"),
    ("cli", "inpaint_only"),
)


def _default_local_config_dict() -> Dict[str, Any]:
    base = Config().model_dump(mode="json")
    for key, value in _CLI_COMPAT_ROOT_DEFAULTS.items():
        base[key] = value
    for section, defaults in _CLI_COMPAT_SECTION_DEFAULTS.items():
        target_section = base.setdefault(section, {})
        if isinstance(target_section, dict):
            target_section.update(copy.deepcopy(defaults))
    return base


def _validate_engine_sections(candidate: Dict[str, Any]) -> Config:
    if "app" in candidate:
        app_section = candidate["app"]
        if not isinstance(app_section, dict):
            raise ValueError("app section must be a JSON object")
        last_output_path = app_section.get("last_output_path", "")
        if not isinstance(last_output_path, str):
            raise ValueError("app.last_output_path must be a string")

    explicit_keys = {
        "render",
        "upscale",
        "translator",
        "detector",
        "colorizer",
        "inpainter",
        "ocr",
        "cli",
        "force_simple_sort",
        "kernel_size",
        "mask_dilation_offset",
        "use_custom_api_params",
    }
    engine_payload: Dict[str, Any] = {}
    for key in explicit_keys:
        if key not in candidate:
            continue
        val = candidate[key]
        if isinstance(val, dict) and key in Config.model_fields:
            sub_model = Config.model_fields[key].annotation
            if hasattr(sub_model, "model_fields"):
                known_fields = set(sub_model.model_fields.keys())
                engine_payload[key] = {
                    sub_k: sub_v
                    for sub_k, sub_v in val.items()
                    if sub_k in known_fields
                }
                continue
        engine_payload[key] = val
    return Config.model_validate(engine_payload)


def _validate_and_normalize_local_config(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """校验引擎/App/CLI 扩展字段并将规范化后的值回写到配置字典。"""
    validated = _validate_engine_sections(candidate)
    normalized = copy.deepcopy(candidate)
    engine_dumped = validated.model_dump(mode="json")

    for key, value in engine_dumped.items():
        if isinstance(value, dict) and isinstance(normalized.get(key), dict):
            normalized[key].update(value)
        else:
            normalized[key] = value

    for path in _EXTRA_BOOL_PATHS:
        if len(path) == 1:
            key = path[0]
            if key in normalized:
                normalized[key] = _BOOL_ADAPTER.validate_python(normalized[key])
        else:
            section, key = path
            section_dict = normalized.get(section)
            if isinstance(section_dict, dict) and key in section_dict:
                section_dict[key] = _BOOL_ADAPTER.validate_python(section_dict[key])

    return normalized


class LocalConfigService:
    """无 Qt 依赖的本地 CLI 配置加载服务。"""

    def __init__(self, root_dir: str, *, config_dir: Optional[str] = None):
        self.logger = logging.getLogger(__name__)
        self.root_dir = root_dir
        self.env_path, self._env_values, _ = initialize_app_dotenv(
            root_dir, logger_instance=self.logger
        )
        if config_dir is not None:
            self.default_config_path = os.path.join(config_dir, "config-example.json")
            self.user_config_path = os.path.join(config_dir, "config.json")
        else:
            self.default_config_path = get_config_path("config-example.json")
            self.user_config_path = get_config_path("config.json")
        self.config_path: Optional[str] = None
        self._current_dict: Dict[str, Any] = _default_local_config_dict()

        ensure_default_prompt_and_param_files(logger_instance=self.logger)
        self._load_configs_with_priority()

    def load_config_file(self, config_path: str) -> bool:
        """加载并逐键验证 JSON 配置文件。"""
        try:
            if not os.path.exists(config_path):
                self.logger.error(f"Configuration file does not exist: {config_path}")
                return False

            with open(config_path, "r", encoding="utf-8") as f:
                loaded_data = migrate_legacy_custom_api_params_config(json.load(f))

            if not isinstance(loaded_data, dict):
                self.logger.error("Invalid configuration root: expected JSON object")
                return False

            base_dict = _default_local_config_dict()
            merged, error_keys = safe_merge_config_dict(
                base_dict,
                loaded_data,
                _validate_and_normalize_local_config,
                logger_instance=self.logger,
            )

            try:
                self._current_dict = _validate_and_normalize_local_config(merged)
            except Exception as final_err:
                self.logger.error(f"Configuration validation failed; using defaults: {final_err}")
                self._current_dict = _default_local_config_dict()

            if error_keys:
                self.logger.warning(
                    f"Replaced {len(error_keys)} invalid configuration entries with default values:"
                )
                for key_path, bad_value, _err in error_keys[:5]:
                    self.logger.warning(f"  - {key_path}: {bad_value}")
                if len(error_keys) > 5:
                    self.logger.warning(f"  ... and {len(error_keys) - 5} more")

            self.config_path = config_path
            return True
        except json.JSONDecodeError as exc:
            self.logger.error(f"Invalid configuration JSON: {exc}; using default configuration")
            self._current_dict = _default_local_config_dict()
            return False
        except Exception as exc:
            self.logger.error(f"Failed to load configuration file: {exc}; using default configuration")
            self._current_dict = _default_local_config_dict()
            return False

    def _load_configs_with_priority(self) -> None:
        if os.path.exists(self.default_config_path):
            self.load_config_file(self.default_config_path)

        if os.path.exists(self.user_config_path):
            self.load_config_file(self.user_config_path)
            self.config_path = self.user_config_path
        elif os.path.exists(self.default_config_path):
            try:
                os.makedirs(os.path.dirname(self.user_config_path), exist_ok=True)
                with open(self.default_config_path, "r", encoding="utf-8") as src:
                    config_data = json.load(src)
                with open(self.user_config_path, "w", encoding="utf-8") as dst:
                    json.dump(config_data, dst, indent=2, ensure_ascii=False)
                self.config_path = self.user_config_path
            except Exception as exc:
                self.logger.error(f"Failed to create user configuration: {exc}")
                self.config_path = self.default_config_path

    def get_config(self) -> LocalConfigSnapshot:
        return LocalConfigSnapshot(self._current_dict)
