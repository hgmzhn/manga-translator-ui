import asyncio
import base64
import contextlib
import io
import os
from typing import List

import numpy as np
from PIL import Image

from ..api_request_params import (
    merge_openai_chat_request_params,
    split_gemini_request_params,
)
from ..config import OcrConfig
from ..custom_api_params import resolve_custom_api_params
from ..runtime_api_resolver import resolve_runtime_api_config
from ..api_key_rotation import (
    APIRotationExhaustedError,
    iter_api_candidates,
    run_with_api_candidates,
)
from ..utils import Quadrilateral
from ..utils.dotenv_utils import load_app_dotenv
from ..utils.image_modes import normalize_rgb_image
from .common import OfflineOCR
from ..utils.curl_cffi_transport import GEMINI_CURL_HEADERS, OPENAI_CURL_HEADERS
from .prompt_loader import (
    DEFAULT_AI_OCR_PROMPT,
    ensure_ai_ocr_prompt_file,
    load_ai_ocr_prompt_file,
)

OPENAI_BROWSER_HEADERS = OPENAI_CURL_HEADERS
GEMINI_BROWSER_HEADERS = GEMINI_CURL_HEADERS

class BaseAPIOCR(OfflineOCR):
    _MODEL_MAPPING = {}

    API_KEY_ENV = ""
    API_BASE_ENV = ""
    MODEL_ENV = ""
    FALLBACK_API_KEY_ENV = ""
    FALLBACK_API_BASE_ENV = ""
    FALLBACK_MODEL_ENV = ""
    DEFAULT_API_BASE = ""
    DEFAULT_MODEL = ""
    BROWSER_HEADERS = {}
    PROVIDER_NAME = "API OCR"
    SUPPORTS_RUNTIME_CONFIG = True
    SUPPORTS_CANCEL_CHECK = True
    ALLOW_EMPTY_LOCAL_API_KEY = False
    RUNTIME_PROVIDER = ""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.device = "cpu"
        self.client = None
        self.api_key = None
        self.base_url = None
        self.model_name = None
        self._client_signature = None
        self._client_loop = None

        is_web_server = os.getenv("MANGA_TRANSLATOR_WEB_SERVER", "false").lower() == "true"
        if not is_web_server:
            try:
                load_app_dotenv(override=True)
            except Exception:
                pass

    async def _load(self, device: str):
        self.device = device or "cpu"
        self.use_gpu = False

    async def _unload(self):
        return None

    def _read_runtime_config(self, runtime_config=None):
        try:
            load_app_dotenv(override=True)
        except Exception:
            pass

        return resolve_runtime_api_config(
            runtime_config,
            feature="ocr",
            provider=self.RUNTIME_PROVIDER,
            api_key_env=self.API_KEY_ENV,
            api_base_env=self.API_BASE_ENV,
            model_env=self.MODEL_ENV,
            fallback_api_key_env=self.FALLBACK_API_KEY_ENV,
            fallback_api_base_env=self.FALLBACK_API_BASE_ENV,
            fallback_model_env=self.FALLBACK_MODEL_ENV,
            default_api_base=self.DEFAULT_API_BASE,
            default_model=self.DEFAULT_MODEL,
            allow_empty_local_api_key=self.ALLOW_EMPTY_LOCAL_API_KEY,
        )

    def _missing_api_key_message(self) -> str:
        message = f"{self.PROVIDER_NAME} is not configured. Set {self.API_KEY_ENV} in .env"
        if self.FALLBACK_API_KEY_ENV:
            message += f" (or fallback {self.FALLBACK_API_KEY_ENV})"
        return message + "."

    async def _close_client(self, client):
        if client is None:
            return
        close_fn = getattr(client, "close", None)
        if not callable(close_fn):
            return
        close_result = close_fn()
        if asyncio.iscoroutine(close_result):
            await close_result

    def _build_ocr_prompt(self, config: OcrConfig) -> str:
        ensure_ai_ocr_prompt_file()
        file_prompt = load_ai_ocr_prompt_file(None)
        if file_prompt:
            return file_prompt
        custom_prompt = (getattr(config, "ai_ocr_custom_prompt", None) or "").strip()
        if custom_prompt:
            return custom_prompt
        return DEFAULT_AI_OCR_PROMPT

    def _normalize_ocr_text(self, text: str) -> str:
        text = (text or "").replace("\r\n", "\n").strip()
        if text.startswith("```") and text.endswith("```"):
            stripped = text.strip("`").strip()
            if "\n" in stripped:
                stripped = stripped.split("\n", 1)[1].strip()
            text = stripped
        return text

    def _encode_region_png_base64(self, region: np.ndarray) -> str:
        image = Image.fromarray(region.astype(np.uint8))
        image = normalize_rgb_image(image)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return base64.b64encode(buffer.getvalue()).decode("ascii")

    def _get_ai_ocr_concurrency(self, config: OcrConfig) -> int:
        try:
            return max(int(getattr(config, "ai_ocr_concurrency", 1) or 1), 1)
        except (TypeError, ValueError):
            return 1

    def _check_cancelled(self, cancel_check) -> None:
        if cancel_check is not None and cancel_check():
            raise asyncio.CancelledError("OCR cancelled")

    async def recognize(
        self,
        image: np.ndarray,
        textlines: List[Quadrilateral],
        config: OcrConfig,
        verbose: bool = False,
        runtime_config=None,
        bubble_mask: np.ndarray = None,
        cancel_check=None,
    ) -> List[Quadrilateral]:
        if bool(getattr(config, 'use_model_bubble_filter', False)):
            threshold = float(getattr(config, 'model_bubble_overlap_threshold', 0.1))
            self.logger.info(f"Model bubble filter enabled (overlap_threshold={threshold:.3f})")
        return await self._infer(
            image,
            textlines,
            config,
            verbose,
            runtime_config=runtime_config,
            bubble_mask=bubble_mask,
            cancel_check=cancel_check,
        )

    async def _recognize_single(
        self,
        img: np.ndarray,
        prompt_text: str,
        runtime_config=None,
        runtime_settings=None,
        custom_params_config=None,
        cancel_check=None,
    ) -> str:
        settings = runtime_settings or self._read_runtime_config(runtime_config)
        if not settings.api_key:
            raise RuntimeError(self._missing_api_key_message())

        async def _request_with_endpoint(endpoint) -> str:
            client = self._create_client(api_key=endpoint.api_key, base_url=endpoint.base_url)
            try:
                text = self._normalize_ocr_text(
                    await self._request_ocr_text(
                        client=client,
                        model_name=endpoint.model_name,
                        img=img,
                        prompt_text=prompt_text,
                        custom_params_config=custom_params_config,
                    )
                )
                return text
            finally:
                await self._close_client(client)

        async def _do_request() -> str:
            return await run_with_api_candidates(
                endpoints=settings.candidates,
                strategy=settings.strategy,
                operation=_request_with_endpoint,
                provider_name=self.PROVIDER_NAME,
                operation_name="OCR request",
                logger=self.logger,
                runtime_config=runtime_config,
                cancel_check=cancel_check,
            )

        return await _do_request()

    async def _infer(
        self,
        image: np.ndarray,
        textlines: List[Quadrilateral],
        config: OcrConfig,
        verbose: bool = False,
        runtime_config=None,
        bubble_mask: np.ndarray = None,
        cancel_check=None,
    ) -> List[Quadrilateral]:
        self._check_cancelled(cancel_check)
        text_height = 48
        ignore_bubble = config.ignore_bubble
        use_model_bubble_filter = bool(getattr(config, "use_model_bubble_filter", False))
        ocr_prompt = self._build_ocr_prompt(config)
        quadrilaterals = list(self._generate_text_direction(textlines))
        output_regions = []
        pending_regions = []
        runtime_settings = self._read_runtime_config(runtime_config)
        if not runtime_settings.api_key:
            raise RuntimeError(self._missing_api_key_message())
        if not iter_api_candidates(runtime_settings.candidates, runtime_settings.strategy):
            raise RuntimeError(
                f"{self.PROVIDER_NAME} has no available API candidates for OCR request."
            )

        try:
            for idx, (q, direction) in enumerate(quadrilaterals):
                self._check_cancelled(cancel_check)
                region_img = q.get_transformed_region(image, direction, text_height)

                if ignore_bubble > 0 or use_model_bubble_filter:
                    if self._should_ignore_region(region_img, ignore_bubble, image, q, config, bubble_mask=bubble_mask):
                        self.logger.info(
                            f"[FILTERED] Region {idx} ignored - Non-bubble area detected "
                            f"(ignore_bubble={ignore_bubble}, model_filter={use_model_bubble_filter})"
                        )
                        self._cleanup_ocr_memory(region_img)
                        continue

                pending_regions.append((idx, q, direction, region_img))
        except BaseException:
            for _, _, _, region_img in pending_regions:
                self._cleanup_ocr_memory(region_img)
            raise

        if not pending_regions:
            return output_regions

        semaphore = asyncio.Semaphore(self._get_ai_ocr_concurrency(config))

        async def _process_region(idx: int, q: Quadrilateral, direction: str, region_img: np.ndarray) -> Quadrilateral:
            try:
                self._check_cancelled(cancel_check)
                async with semaphore:
                    self._check_cancelled(cancel_check)
                    text = await self._recognize_single(
                        region_img,
                        ocr_prompt,
                        runtime_config=runtime_config,
                        runtime_settings=runtime_settings,
                        custom_params_config=(
                            runtime_config if runtime_config is not None else config
                        ),
                        cancel_check=cancel_check,
                    )
                    if text:
                        self.logger.info(f"[OCR] Region {idx}: {text}")
                        q.text = text
                        q.prob = 0.9
                        q.fg_r = q.fg_g = q.fg_b = 0
                        q.bg_r = q.bg_g = q.bg_b = 255
                        q._has_native_color = False
                    else:
                        self.logger.info(f"[OCR] Region {idx}: (empty)")
                        q.text = ""
                        q.prob = 0.0
                        q.fg_r = q.fg_g = q.fg_b = 0
                        q.bg_r = q.bg_g = q.bg_b = 255
                        q._has_native_color = False
            except APIRotationExhaustedError as e:
                self.logger.error(f"[ERROR] Region {idx} OCR failed: {e}")
                raise
            except Exception as e:
                self.logger.error(f"[ERROR] Region {idx} OCR failed: {e}")
                q.text = ""
                q.prob = 0.0
                q.fg_r = q.fg_g = q.fg_b = 0
                q.bg_r = q.bg_g = q.bg_b = 255
                q._has_native_color = False
            finally:
                self._cleanup_ocr_memory(region_img)
            return q

        tasks = [
            asyncio.create_task(_process_region(idx, q, direction, region_img))
            for idx, q, direction, region_img in pending_regions
        ]
        try:
            output_regions.extend(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            with contextlib.suppress(BaseException):
                done, _ = await asyncio.wait(tasks, timeout=2.0)
                for task in done:
                    if not task.cancelled():
                        with contextlib.suppress(BaseException):
                            task.exception()
            raise

        return output_regions

    def _create_client(self, api_key: str, base_url: str):
        raise NotImplementedError

    async def _request_ocr_text(
        self,
        client,
        model_name: str,
        img: np.ndarray,
        prompt_text: str,
        custom_params_config=None,
    ) -> str:
        raise NotImplementedError


class ModelOpenAIOCR(BaseAPIOCR):
    API_KEY_ENV = "OCR_OPENAI_API_KEY"
    API_BASE_ENV = "OCR_OPENAI_API_BASE"
    MODEL_ENV = "OCR_OPENAI_MODEL"
    FALLBACK_API_KEY_ENV = "OPENAI_API_KEY"
    FALLBACK_API_BASE_ENV = "OPENAI_API_BASE"
    FALLBACK_MODEL_ENV = ""
    DEFAULT_API_BASE = "https://api.openai.com/v1"
    DEFAULT_MODEL = "gpt-4o"
    BROWSER_HEADERS = OPENAI_BROWSER_HEADERS
    PROVIDER_NAME = "OpenAI OCR"
    ALLOW_EMPTY_LOCAL_API_KEY = True
    RUNTIME_PROVIDER = "openai"
    _NORMAL_FINISH_REASONS = {"", "stop", "end_turn", "eos"}

    def _create_client(self, api_key: str, base_url: str):
        from ..translators.common import AsyncOpenAICurlCffi

        return AsyncOpenAICurlCffi(
            api_key=api_key,
            base_url=base_url,
            default_headers=self.BROWSER_HEADERS,
            impersonate="chrome",
            timeout=600.0,
            stream_timeout=300.0,
        )

    def _extract_openai_text(self, content) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict):
                    if "text" in item:
                        parts.append(str(item["text"]))
                    elif "content" in item:
                        parts.append(str(item["content"]))
                elif item is not None:
                    parts.append(str(item))
            return "".join(parts)
        if isinstance(content, dict):
            if "text" in content:
                return str(content["text"])
            if "content" in content:
                return str(content["content"])
        return "" if content is None else str(content)

    async def _request_ocr_text(
        self,
        client,
        model_name: str,
        img: np.ndarray,
        prompt_text: str,
        custom_params_config=None,
    ) -> str:
        image_b64 = self._encode_region_png_base64(img)
        custom_api_params = resolve_custom_api_params(
            custom_params_config,
            self.logger,
            model_name=model_name,
            section="ocr",
        )
        request_params = merge_openai_chat_request_params(
            {
                "model": model_name,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt_text},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/png;base64,{image_b64}"},
                            },
                        ],
                    }
                ],
            },
            custom_api_params,
        )
        response = await client.chat.completions.create(
            **request_params,
        )
        choices = getattr(response, "choices", None)
        if not choices:
            raise RuntimeError(f"{self.PROVIDER_NAME} response did not contain choices.")
        choice = choices[0]
        message = getattr(choice, "message", None)
        if message is None:
            raise RuntimeError(f"{self.PROVIDER_NAME} response choice did not contain a message.")
        text = self._extract_openai_text(getattr(message, "content", None))
        if not self._normalize_ocr_text(text):
            refusal = getattr(message, "refusal", None)
            if isinstance(refusal, str):
                refusal = refusal.strip()
            if refusal:
                raise RuntimeError(f"{self.PROVIDER_NAME} refused OCR request: {refusal}")
            finish_reason = getattr(choice, "finish_reason", None)
            finish_reason_value = getattr(finish_reason, "value", finish_reason)
            finish_reason_norm = (
                str(finish_reason_value).strip().lower() if finish_reason_value is not None else ""
            )
            if finish_reason_norm not in self._NORMAL_FINISH_REASONS:
                raise RuntimeError(
                    f"{self.PROVIDER_NAME} response returned empty OCR text "
                    f"(finish_reason={finish_reason})."
                )
            return ""
        return text


class ModelGeminiOCR(BaseAPIOCR):
    API_KEY_ENV = "OCR_GEMINI_API_KEY"
    API_BASE_ENV = "OCR_GEMINI_API_BASE"
    MODEL_ENV = "OCR_GEMINI_MODEL"
    FALLBACK_API_KEY_ENV = "GEMINI_API_KEY"
    FALLBACK_API_BASE_ENV = "GEMINI_API_BASE"
    FALLBACK_MODEL_ENV = ""
    DEFAULT_API_BASE = "https://generativelanguage.googleapis.com"
    DEFAULT_MODEL = "gemini-1.5-flash"
    BROWSER_HEADERS = GEMINI_BROWSER_HEADERS
    PROVIDER_NAME = "Gemini OCR"
    RUNTIME_PROVIDER = "gemini"
    _NORMAL_FINISH_REASONS = {"STOP"}
    SAFETY_SETTINGS = [
        {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "OFF"},
        {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "OFF"},
        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "OFF"},
        {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "OFF"},
    ]

    def _create_client(self, api_key: str, base_url: str):
        from ..translators.common import AsyncGeminiCurlCffi

        return AsyncGeminiCurlCffi(
            api_key=api_key,
            base_url=base_url,
            default_headers=self.BROWSER_HEADERS,
            impersonate="chrome",
            timeout=600.0,
            stream_timeout=300.0,
        )

    def _extract_gemini_text(self, response) -> str:
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return getattr(response, "text", "") or ""
        content = getattr(candidates[0], "content", None)
        parts = getattr(content, "parts", None) or []
        return "".join(part.text for part in parts if getattr(part, "text", None))

    def _validate_and_extract_gemini_text(self, response) -> str:
        from ..translators.common import (
            extract_gemini_response_diagnostics,
            format_gemini_response_diagnostics,
            gemini_diagnostics_indicate_safety,
        )

        text = self._extract_gemini_text(response)
        if self._normalize_ocr_text(text):
            return text

        diagnostics = extract_gemini_response_diagnostics(response)
        block_reason = (diagnostics.get("block_reason_str") or "").strip().upper()
        if block_reason and block_reason != "BLOCK_REASON_UNSPECIFIED":
            raise RuntimeError(
                f"{self.PROVIDER_NAME} response was blocked "
                f"({format_gemini_response_diagnostics(diagnostics)})."
            )
        if gemini_diagnostics_indicate_safety(diagnostics):
            raise RuntimeError(
                f"{self.PROVIDER_NAME} response was blocked "
                f"({format_gemini_response_diagnostics(diagnostics)})."
            )
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            raise RuntimeError(
                f"{self.PROVIDER_NAME} response did not contain candidates "
                f"({format_gemini_response_diagnostics(diagnostics)})."
            )
        finish_reason = (diagnostics.get("finish_reason_str") or "").strip().upper()
        if finish_reason not in self._NORMAL_FINISH_REASONS:
            raise RuntimeError(
                f"{self.PROVIDER_NAME} response returned empty OCR text "
                f"({format_gemini_response_diagnostics(diagnostics)})."
            )
        return ""

    async def _request_ocr_text(
        self,
        client,
        model_name: str,
        img: np.ndarray,
        prompt_text: str,
        custom_params_config=None,
    ) -> str:
        image_b64 = self._encode_region_png_base64(img)
        custom_api_params = resolve_custom_api_params(
            custom_params_config,
            self.logger,
            model_name=model_name,
            section="ocr",
        )
        request_overrides, generation_overrides = split_gemini_request_params(custom_api_params)
        request_kwargs = {
            "model": model_name,
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt_text},
                        {
                            "inlineData": {
                                "mimeType": "image/png",
                                "data": image_b64,
                            }
                        },
                    ],
                }
            ],
            "safetySettings": self.SAFETY_SETTINGS,
        }
        if generation_overrides:
            request_kwargs["generationConfig"] = generation_overrides
        request_kwargs.update(request_overrides)
        response = await client.models.generate_content(**request_kwargs)
        return self._validate_and_extract_gemini_text(response)
