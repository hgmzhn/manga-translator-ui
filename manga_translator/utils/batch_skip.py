"""Backend-owned input skipping, result ordering, and resume-context planning."""

from __future__ import annotations

import logging
import os
from bisect import bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from ..config import Translator
from ..output_paths import (
    OutputFileIndex,
    OutputLayout,
    path_key,
    read_project_regions,
    valid_output,
)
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
    resume_entries: list[dict] | None = None
    json_path: str | None = None
    project_verified: bool = False


@dataclass
class BatchInputPlan:
    source_items: list[tuple]
    pending_items: list[tuple]
    skipped_contexts: list[Context]
    source_order: dict[str, int]
    resume_pages: list[tuple[int, str, list[dict]]]
    resume_order: dict[str, int]
    pending_orders: tuple[int, ...] = ()
    skipped_orders: frozenset[int] = field(default_factory=frozenset)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped_contexts)

    def merge_results(self, processed_contexts: list[Context]) -> list[Context]:
        # Load errors are emitted before rendered pages in a batch. Reserve each
        # exact occurrence, including skips, before pairing any path-only results.
        reserved = {ctx.batch_input_index: ctx for ctx in self.skipped_contexts}
        pending = [index for index in range(len(self.source_items)) if index not in reserved]
        remaining = []
        for ctx in processed_contexts:
            position = getattr(ctx, "batch_pending_index", None)
            if position is not None:
                index = pending[position]
                ctx.batch_input_index = index
                reserved[index] = ctx
            else:
                remaining.append(ctx)
        positions = defaultdict(deque)
        for index in pending:
            if index not in reserved:
                positions[path_key(input_path(self.source_items[index]))].append(index)
        results = list(reserved.items())
        for ctx in remaining:
            queue = positions[path_key(getattr(ctx, "image_name", "") or "")]
            results.append((queue.popleft() if queue else len(self.source_items), ctx))
        return [ctx for _, ctx in sorted(results, key=lambda pair: pair[0])]


def input_path(item: Any) -> str:
    image = item[0] if isinstance(item, tuple) else item
    if isinstance(image, os.PathLike):
        return os.fspath(image)
    return str(
        getattr(image, "name", None)
        or getattr(image, "image_name", None)
        or image
        or ""
    )


def normalize_path(path: str) -> str:
    return os.path.abspath(os.path.normpath(str(path)))


def _skip_decision(
    translator,
    image_path: str,
    config,
    save_info: dict | None,
    index: OutputFileIndex,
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
        if valid_output(output_path, text_output=True):
            return SkipDecision(
                reason="existing_original_text",
                message=f"Original text file already exists: {os.path.basename(output_path)}",
                output_path=output_path,
            )
        return None

    if translator.generate_and_export:
        output_path = get_translated_txt_path(image_path, create_dir=False)
        if valid_output(output_path, text_output=True):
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

    output_path = index.find(
        expected_output_path,
        layout=save_info["output_layout"],
        source=image_path,
        allow_alternate=save_info["output_layout"].allow_other_format(
            image_path, save_info.get("format")
        ),
    )
    if not output_path:
        return None

    direct_paste = translator.replace_translation and getattr(
        getattr(config, "render", None), "enable_template_alignment", False
    )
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
    custom_json = getattr(translator, "text_output_file", None)
    needs_project = not direct_paste and (translator.load_text or translator.save_text or custom_json)
    resume = context_eligible and int(getattr(translator, "context_size", 0) or 0) > 0
    regions = None
    project = None
    project_verified = False
    if needs_project or resume:
        project = custom_json or find_json_path(image_path)
        if project:
            regions = read_project_regions(project, image_path, sidecar=not custom_json)
            project_verified = regions is not None
        if needs_project and regions is None:
            return SkipDecision(
                "existing_output_without_project",
                "Existing image preserved. No matching project JSON is available. "
                "Enable overwrite to regenerate the image and project together.",
                output_path,
            )
    return SkipDecision(
        reason="existing_output",
        message=f"Output file already exists: {os.path.basename(output_path)}",
        output_path=output_path,
        context_eligible=context_eligible,
        resume_entries=_resume_entries(regions) if resume and regions else None,
        json_path=project if project_verified else None,
        project_verified=project_verified,
    )


def _resume_entries(regions: list) -> list[dict]:
    """Keep only the text history of the page that actually passed validation."""
    entries = []
    for region in regions:
        if not isinstance(region, dict) or not region.get("text") or not region.get("translation"):
            continue
        lines = region.get("lines")
        entries.append({
            "text": region["text"],
            "translation": region["translation"],
            "original_region_count": max(len(lines), 1) if isinstance(lines, list) else 1,
        })
    return entries


def plan_batch_inputs(
    translator, items: list[tuple], save_info: dict | None
) -> BatchInputPlan:
    """Plan one complete ordered task before image materialization starts."""
    source_items = list(items)
    pending_items = []
    pending_orders = []
    skipped_contexts = []
    source_paths = [normalize_path(input_path(item)) for item in source_items]
    # A retry may contain only a non-contiguous subset of the original folder.
    positions = (save_info or {}).get("source_positions")
    if positions is None:
        positions = range(len(source_items))
    elif len(positions) != len(source_items):
        raise ValueError("source_positions must align with the input pages")
    if save_info and "output_layout" not in save_info:
        save_info = dict(save_info, output_layout=OutputLayout(save_info.get("input_folders", ()), source_paths))
    source_order = {}
    for position, path in zip(positions, source_paths):
        source_order.setdefault(path_key(path), position)

    resume_pages = []
    skipped_orders: set[int] = set()
    output_index = OutputFileIndex()
    for index, item in enumerate(source_items):
        image_path = input_path(item)
        try:
            decision = _skip_decision(
                translator, image_path, item[1], save_info, output_index
            )
        except (OSError, TypeError, ValueError) as exc:
            logger.warning(
                "Failed to check existing output for %s: %s", image_path, exc
            )
            decision = None

        if decision is None:
            pending_items.append(item)
            pending_orders.append(positions[index])
            continue

        ctx = Context(
            image_name=image_path,
            success=True,
            skipped=True,
            skip_reason=decision.reason,
            batch_input_index=index,
            skip_message=decision.message,
            output_path=decision.output_path,
            context_eligible=decision.context_eligible,
            json_path=decision.json_path,
            _json_path_verified=decision.project_verified,
        )
        skipped_contexts.append(ctx)
        skipped_orders.add(positions[index])
        if decision.resume_entries:
            resume_pages.append((positions[index], source_paths[index], decision.resume_entries))
        logger.info("Skipping %s: %s", os.path.basename(image_path), decision.message)

    return BatchInputPlan(
        source_items=source_items,
        pending_items=pending_items,
        skipped_contexts=skipped_contexts,
        source_order=source_order,
        resume_pages=resume_pages,
        resume_order=source_order.copy() if resume_pages else {},
        pending_orders=tuple(pending_orders),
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
    pending_orders: tuple[int, ...] | None = None,
    source_order: dict[str, int] | None = None,
    skipped_orders: set[int] | frozenset[int] | None = None,
) -> list[tuple[int, int]]:
    """Split batches at size limits and any skipped-page gap or context boundary."""
    if not items:
        return []

    limit = max(1, int(max_batch_size or 1))
    if limit == 1 or len(items) == 1:
        return [(i, i + 1) for i in range(len(items))]

    # The full plan supplies per-occurrence offsets, including repeated input paths.
    # Older callers may only have JSON history, which covers a subset of skipped pages.
    if pending_orders is not None and len(pending_orders) == len(items):
        orders = pending_orders
        gaps = None
    else:
        orders = [_lookup_order(source_order or resume_order, input_path(item)) for item in items]
        gaps = None if source_order else sorted(
            {order for order, _, _ in resume_pages}.union(skipped_orders or ())
        )

    batches = []
    start = 0
    for i in range(1, len(items)):
        previous, current = orders[i - 1], orders[i]
        split = i - start >= limit
        if not split and previous is not None and current is not None:
            if gaps is None:
                split = current != previous + 1
            elif gaps:
                pos = bisect_right(gaps, previous)
                split = pos < len(gaps) and gaps[pos] < current
        if split:
            batches.append((start, i))
            start = i
    batches.append((start, len(items)))
    return batches
