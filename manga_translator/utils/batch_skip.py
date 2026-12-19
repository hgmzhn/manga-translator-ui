"""Backend-owned input skipping, result ordering, and resume-context planning."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

from ..config import Translator
from ..image_formats import SUPPORTED_IMAGE_EXTENSIONS
from .generic import Context
from .path_manager import (
    find_json_path,
    get_original_txt_path,
    get_translated_txt_path,
)

logger = logging.getLogger("manga_translator")


@dataclass(frozen=True)
class SkipDecision:
    reason: str
    message: str
    output_path: str | None
    context_eligible: bool = False


@dataclass
class BatchInputPlan:
    source_items: list[tuple]
    pending_items: list[tuple]
    skipped_contexts: list[Context]
    source_order: dict[str, int]
    resume_pages: list[tuple[int, str, list[dict]]]
    resume_order: dict[str, int]
    skipped_orders: frozenset[int] = field(default_factory=frozenset)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped_contexts)

    def merge_results(self, processed_contexts: list[Context]) -> list[Context]:
        combined = [*self.skipped_contexts, *processed_contexts]
        combined.sort(
            key=lambda ctx: self.source_order.get(
                path_key(getattr(ctx, "image_name", "")),
                self.source_order.get(
                    normalize_path(getattr(ctx, "image_name", "")),
                    len(self.source_order),
                ),
            )
        )
        return combined


def input_path(item: Any) -> str:
    image = item[0] if isinstance(item, tuple) else item
    return str(
        getattr(image, "name", None)
        or getattr(image, "image_name", None)
        or image
        or ""
    )


def normalize_path(path: str) -> str:
    return os.path.abspath(os.path.normpath(str(path)))


def path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(str(path))))


def _is_non_empty_file(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def _format_is_explicit(output_format: Any) -> bool:
    text = str(output_format or "").strip().lower()
    return bool(text and text not in {"none", "不指定", "not specified"})


def _scan_output_directory(
    directory: str,
    dir_cache: dict[str, tuple[dict[str, str], dict[str, str]]],
) -> tuple[dict[str, str], dict[str, str]]:
    cache_key = os.path.normcase(os.path.abspath(os.path.normpath(directory)))
    cached = dir_cache.get(cache_key)
    if cached is not None:
        return cached

    exact_map: dict[str, str] = {}
    stem_map: dict[str, str] = {}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    if entry.stat(follow_symlinks=False).st_size <= 0:
                        continue
                    full_path = os.path.normpath(entry.path)
                except OSError:
                    continue
                exact_map[entry.name.casefold()] = full_path
                stem, ext = os.path.splitext(entry.name)
                if ext.lower() in SUPPORTED_IMAGE_EXTENSIONS:
                    stem_map.setdefault(stem.casefold(), full_path)
    except OSError:
        pass

    result = (exact_map, stem_map)
    dir_cache[cache_key] = result
    return result


def _find_existing_image_output(
    expected_output_path: str,
    save_info: dict,
    dir_cache: dict[str, tuple[dict[str, str], dict[str, str]]],
) -> str | None:
    target_dir = os.path.dirname(expected_output_path)
    exact_map, stem_map = _scan_output_directory(target_dir, dir_cache)
    expected_name = os.path.basename(expected_output_path)
    exact_hit = exact_map.get(expected_name.casefold())
    if exact_hit:
        return exact_hit
    if not _format_is_explicit(save_info.get("format")):
        stem = os.path.splitext(expected_name)[0].casefold()
        return stem_map.get(stem)
    return None


def _skip_decision(
    translator,
    image_path: str,
    config,
    save_info: dict | None,
    dir_cache: dict[str, tuple[dict[str, str], dict[str, str]]] | None = None,
) -> SkipDecision | None:
    if not save_info or save_info.get("overwrite", True):
        return None

    if translator.translate_json_only:
        required_path = get_original_txt_path(image_path, create_dir=False)
        if not os.path.exists(required_path):
            return SkipDecision(
                reason="missing_required_original_text",
                message=f"Original text file does not exist: {os.path.basename(required_path)}",
                output_path=None,
            )
        return None

    if translator.template and translator.save_text:
        output_path = get_original_txt_path(image_path, create_dir=False)
        if _is_non_empty_file(output_path):
            return SkipDecision(
                reason="existing_original_text",
                message=f"Original text file already exists: {os.path.basename(output_path)}",
                output_path=output_path,
            )
        return None

    if translator.generate_and_export:
        output_path = get_translated_txt_path(image_path, create_dir=False)
        if _is_non_empty_file(output_path):
            return SkipDecision(
                reason="existing_translated_text",
                message=f"Translation file already exists: {os.path.basename(output_path)}",
                output_path=output_path,
            )
        return None

    try:
        expected_output_path = translator._calculate_output_path(
            image_path, save_info, create_dir=False
        )
    except TypeError:
        expected_output_path = translator._calculate_output_path(image_path, save_info)

    cache = dir_cache if dir_cache is not None else {}
    existing_output_path = _find_existing_image_output(
        expected_output_path, save_info, cache
    )
    if not existing_output_path:
        return None
    output_path = existing_output_path

    translator_type = getattr(getattr(config, "translator", None), "translator", None)
    context_eligible = (
        not translator.load_text
        and not translator.colorize_only
        and not translator.upscale_only
        and not translator.inpaint_only
        and not translator.replace_translation
        and translator_type
        in {
            Translator.openai,
            Translator.gemini,
            Translator.openai_hq,
            Translator.gemini_hq,
        }
    )
    return SkipDecision(
        reason="existing_output",
        message=f"Output file already exists: {os.path.basename(output_path)}",
        output_path=output_path,
        context_eligible=context_eligible,
    )


def _load_resume_pages(
    source_paths: list[str],
    eligible_skipped_keys: set[str],
    context_size: int,
) -> tuple[
    list[tuple[int, str, list[dict]]],
    dict[str, int],
]:
    if context_size <= 0 or not eligible_skipped_keys or not source_paths:
        return [], {}

    resume_order = {path_key(image_path): order for order, image_path in enumerate(source_paths)}
    resume_pages: list[tuple[int, str, list[dict]]] = []

    for order, image_path in enumerate(source_paths):
        if path_key(image_path) not in eligible_skipped_keys:
            continue
        json_path = find_json_path(image_path)
        if not json_path:
            logger.warning("Resume context skipped: JSON not found for %s", image_path)
            continue
        try:
            with open(json_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            image_data = (
                next(iter(data.values())) if isinstance(data, dict) and data else None
            )
            regions = (
                image_data
                if isinstance(image_data, list)
                else (
                    image_data.get("regions", [])
                    if isinstance(image_data, dict)
                    else []
                )
            )
            entries = []
            for region in regions:
                if not isinstance(region, dict):
                    continue
                original_text = region.get("text")
                translated_text = region.get("translation")
                if not original_text or not translated_text:
                    continue
                lines = region.get("lines")
                region_count = len(lines) if isinstance(lines, list) else 1
                entries.append(
                    {
                        "text": original_text,
                        "translation": translated_text,
                        "original_region_count": max(region_count, 1),
                    }
                )
            if entries:
                resume_pages.append((order, image_path, entries))
                logger.info(
                    "[Resume Context] Loaded %s entries from skipped page %s",
                    len(entries),
                    os.path.basename(image_path),
                )
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Resume context failed for %s: %s", image_path, exc)

    return resume_pages, resume_order


def plan_batch_inputs(
    translator, items: list[tuple], save_info: dict | None
) -> BatchInputPlan:
    """Plan one complete ordered task before image materialization starts."""
    source_items = list(items)
    pending_items = []
    skipped_contexts = []
    source_paths = [normalize_path(input_path(item)) for item in source_items]
    source_order = {}
    for index, path in enumerate(source_paths):
        source_order.setdefault(path_key(path), index)

    eligible_skipped_keys = set()
    skipped_orders: set[int] = set()
    dir_cache: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
    for index, (item, normalized_source_path) in enumerate(zip(source_items, source_paths)):
        image_path = input_path(item)
        try:
            decision = _skip_decision(
                translator, image_path, item[1], save_info, dir_cache
            )
        except (OSError, TypeError, ValueError) as exc:
            logger.warning(
                "Failed to check existing output for %s: %s", image_path, exc
            )
            decision = None

        if decision is None:
            pending_items.append(item)
            continue

        ctx = Context(
            image_name=image_path,
            success=True,
            skipped=True,
            skip_reason=decision.reason,
            skip_message=decision.message,
            output_path=decision.output_path,
            context_eligible=decision.context_eligible,
        )
        skipped_contexts.append(ctx)
        skipped_orders.add(index)
        if decision.context_eligible:
            eligible_skipped_keys.add(path_key(normalized_source_path))
        logger.info("Skipping %s: %s", os.path.basename(image_path), decision.message)

    resume_pages, resume_order = _load_resume_pages(
        source_paths,
        eligible_skipped_keys,
        int(getattr(translator, "context_size", 0) or 0),
    )
    return BatchInputPlan(
        source_items=source_items,
        pending_items=pending_items,
        skipped_contexts=skipped_contexts,
        source_order=source_order,
        resume_pages=resume_pages,
        resume_order=resume_order,
        skipped_orders=frozenset(skipped_orders),
    )


def _lookup_order(order_map: dict[str, int], raw_path: str) -> int | None:
    if not order_map or not raw_path:
        return None
    found = order_map.get(path_key(raw_path))
    if found is not None:
        return found
    return order_map.get(normalize_path(raw_path))


def slice_batch_indices(
    items: list[tuple],
    max_batch_size: int,
    resume_pages: list[tuple[int, str, list[dict]]],
    resume_order: dict[str, int],
    *,
    source_order: dict[str, int] | None = None,
    skipped_orders: set[int] | frozenset[int] | None = None,
) -> list[tuple[int, int]]:
    """Split batches at size limits and any skipped-page gap or context boundary."""
    if not items:
        return []

    gap_orders = {order for order, _path, _entries in resume_pages}
    if skipped_orders:
        gap_orders |= set(skipped_orders)
    effective_order = source_order if source_order else resume_order

    max_batch_size = max(1, int(max_batch_size or 1))
    batches = []
    batch_start = 0
    while batch_start < len(items):
        batch_end = batch_start + 1
        while batch_end < min(batch_start + max_batch_size, len(items)):
            previous_order = _lookup_order(effective_order, input_path(items[batch_end - 1]))
            current_order = _lookup_order(effective_order, input_path(items[batch_end]))
            if previous_order is not None and current_order is not None:
                has_gap = (source_order is not None and current_order - previous_order > 1) or any(
                    previous_order < order < current_order for order in gap_orders
                )
                if has_gap:
                    break
            batch_end += 1
        batches.append((batch_start, batch_end))
        batch_start = batch_end
    return batches
