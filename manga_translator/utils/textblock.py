# import copy
import math
import re
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from functools import cached_property
from typing import Any, List, Optional, Tuple

import cv2
import numpy as np
import py3langid as langid
from shapely.geometry import MultiPoint, Polygon

from .generic import clean_text_for_langid, color_difference, fg_bg_compare
from .log import get_logger
from .panel import get_panels_from_array

logger = get_logger('textblock')

# from ..detection.ctd_utils.utils.imgproc_utils import union_area, xywh2xyxypoly

# LANG_LIST = ['eng', 'ja', 'unknown']
# LANGCLS2IDX = {'eng': 0, 'ja': 1, 'unknown': 2}

# determines render direction
LANGUAGE_ORIENTATION_PRESETS = {
    'CHS': 'auto',
    'CHT': 'auto',
    'CSY': 'h',
    'NLD': 'h',
    'ENG': 'h',
    'FRA': 'h',
    'DEU': 'h',
    'HUN': 'h',
    'ITA': 'h',
    'JPN': 'auto',
    'KOR': 'h',
    'POL': 'h',
    'PTB': 'h',
    'ROM': 'h',
    'RUS': 'h',
    'ESP': 'h',
    'THA': 'h',
    'TRK': 'h',
    'UKR': 'h',
    'VIN': 'h',
    'ARA': 'h',
    'PER': 'h',
    'FIL': 'h'
}


def _normalize_direction_token(direction):
    if hasattr(direction, 'value'):
        direction = direction.value
    if not isinstance(direction, str):
        return direction

    normalized = direction.lower()
    return {
        'horizontal': 'h',
        'vertical': 'v',
        'h': 'h',
        'v': 'v',
        # Legacy saved values encode reading order as well as orientation.
        # Reading order now comes from the language, independently of h/v.
        'hr': 'h',
        'vr': 'v',
        'auto': 'auto',
    }.get(normalized, normalized)


def _is_rich_text_value(value: Any) -> bool:
    from ..rendering.rich_text import is_rich_text_document

    return is_rich_text_document(value)


def _normalize_rich_translation_value(value: Any) -> Any:
    from ..rendering.rich_text import RichTextDocument, ensure_rich_text_document, is_rich_text_document

    if value in (None, ''):
        return None
    if isinstance(value, RichTextDocument):
        return value.to_dict()
    if is_rich_text_document(value):
        return ensure_rich_text_document(value).to_dict()
    raise TypeError('translation_rich must be a richtext.v1 dict or RichTextDocument')


def _translation_plain_text(value: Any) -> str:
    from ..rendering.rich_text import plain_text_of

    return plain_text_of(value)


_EXPLICIT_BREAK_SPLIT_RE = re.compile(r'\s*(?:\[BR\]|【BR】|<br\s*/?>|\r?\n)\s*', re.IGNORECASE)


def count_explicit_break_segments(text: Any) -> int:
    """Count non-empty segments split by explicit [BR]/<br>/newline markers."""
    if not text:
        return 0
    plain = text if isinstance(text, str) else _translation_plain_text(text)
    if not plain:
        return 0
    return len([seg for seg in _EXPLICIT_BREAK_SPLIT_RE.split(plain) if seg.strip()])


def resolve_effective_region_line_count(region: Any) -> int:
    """Resolve effective line/column count from lines, estimated_line_count, and block-box [BR] markers."""
    if region is None:
        return 1
    lines = region.get('lines') if isinstance(region, dict) else getattr(region, 'lines', None)
    line_count = 1
    if lines is not None:
        try:
            line_count = max(int(len(lines)), 1)
        except TypeError:
            line_count = 1
    if line_count <= 1:
        est = region.get('estimated_line_count') if isinstance(region, dict) else getattr(region, 'estimated_line_count', None)
        if isinstance(est, (int, float)) and int(est) > line_count:
            line_count = int(est)
    if line_count <= 1:
        is_block = region.get('is_block_box', False) if isinstance(region, dict) else getattr(region, 'is_block_box', False)
        if is_block:
            translation = region.get('translation', '') if isinstance(region, dict) else getattr(region, 'translation', '')
            break_segments = count_explicit_break_segments(translation)
            if break_segments > line_count:
                line_count = break_segments
    return max(1, int(line_count))


def _is_finite_rect_like(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return False
    try:
        return all(math.isfinite(float(v)) for v in value)
    except (TypeError, ValueError):
        return False


def _is_finite_quad_like(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return False
    for point in value:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            return False
        try:
            if not (math.isfinite(float(point[0])) and math.isfinite(float(point[1]))):
                return False
        except (TypeError, ValueError):
            return False
    return True


def _resolve_region_base_center(region_data: dict) -> Optional[Tuple[float, float]]:
    base_center = region_data.get('center')
    if isinstance(base_center, (list, tuple, np.ndarray)) and len(base_center) >= 2:
        try:
            cx, cy = float(base_center[0]), float(base_center[1])
            if math.isfinite(cx) and math.isfinite(cy):
                return cx, cy
        except (TypeError, ValueError):
            pass

    lines = region_data.get('lines')
    if lines is None:
        return None
    try:
        pts = np.asarray(lines, dtype=np.float64).reshape(-1, 2)
        if pts.shape[0] == 0:
            return None
        cx = float(pts[:, 0].min() + pts[:, 0].max()) / 2.0
        cy = float(pts[:, 1].min() + pts[:, 1].max()) / 2.0
        if math.isfinite(cx) and math.isfinite(cy):
            return cx, cy
    except (TypeError, ValueError):
        return None
    return None


def apply_saved_render_frame_to_region_dict(region_data: dict) -> None:
    """Resolve persisted white-frame / render-box local geometry into world render center or perspective quad.

    Mirrors editor export center/perspective resolution for authored disk JSON
    loaded directly by ``load_text`` (``skip_font_scaling=True``).
    """
    if not isinstance(region_data, dict):
        return
    if region_data.get('perspective_quad') is not None:
        return

    custom_quad = region_data.get('white_frame_quad_local')
    render_quad = region_data.get('render_box_quad_local')
    custom_box = region_data.get('white_frame_rect_local')
    render_box = region_data.get('render_box_rect_local')
    has_custom_quad = _is_finite_quad_like(custom_quad)
    has_render_quad = _is_finite_quad_like(render_quad)
    has_custom = bool(region_data.get('has_custom_white_frame', False))
    if has_custom_quad and 'has_custom_white_frame' not in region_data:
        has_custom = True

    effective_quad = None
    if has_custom and has_custom_quad:
        effective_quad = custom_quad
    elif has_render_quad:
        effective_quad = render_quad
    elif has_custom_quad:
        effective_quad = custom_quad

    if effective_quad is not None:
        base_center = _resolve_region_base_center(region_data)
        if base_center is None:
            return
        try:
            angle = float(region_data.get('angle') or 0.0)
            if not math.isfinite(angle):
                return
        except (TypeError, ValueError):
            return
        cx, cy = base_center
        rad = math.radians(angle)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        quad_world = [
            [
                cx + float(x) * cos_a - float(y) * sin_a,
                cy + float(x) * sin_a + float(y) * cos_a,
            ]
            for x, y in effective_quad[:4]
        ]
        region_data['perspective_quad'] = quad_world
        region_data['center'] = [
            sum(p[0] for p in quad_world) / 4.0,
            sum(p[1] for p in quad_world) / 4.0,
        ]
        return

    effective_box = None
    if has_custom and _is_finite_rect_like(custom_box):
        effective_box = custom_box
    elif _is_finite_rect_like(render_box):
        effective_box = render_box
    elif _is_finite_rect_like(custom_box):
        effective_box = custom_box
    if effective_box is None:
        return

    base_center = _resolve_region_base_center(region_data)
    if base_center is None:
        return
    try:
        angle = float(region_data.get('angle') or 0.0)
        if not math.isfinite(angle):
            return
        left, top, right, bottom = (float(v) for v in effective_box)
    except (TypeError, ValueError):
        return

    cx, cy = base_center
    lx = (left + right) / 2.0
    ly = (top + bottom) / 2.0
    rad = math.radians(angle)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    region_data['center'] = [
        cx + lx * cos_a - ly * sin_a,
        cy + lx * sin_a + ly * cos_a,
    ]


class TextBlock(object):
    """
    Object that stores a block of text made up of textlines.
    """
    def __init__(self, lines: List[Tuple[int, int, int, int]],
                 texts: List[str] = None,
                 language: str = 'unknown',
                 font_size: float = -1,
                 angle: float = 0,
                 translation: Any = "",
                 translation_raw: str = "",
                 translation_rich: Any = None,
                 fg_color: Tuple[float] = (0, 0, 0),
                 bg_color: Tuple[float] = (0, 0, 0),
                 line_spacing = 1.,
                 letter_spacing = 1.,
                 font_family: str = "",
                 direction: str = 'auto',
                 alignment: str = 'auto',
                 _bounding_rect: List = None,
                 default_stroke_width = 0.2,
                 source_lang: str = "",
                 target_lang: str = "",
                 opacity: float = 1.,
                 shadow_radius: float = 0.,
                 shadow_strength: float = 1.,
                 shadow_color: Tuple = (0, 0, 0),
                 shadow_offset: List = [0, 0],
                 prob: float = 1,
                 layout_mode: str = 'default',
                 adjust_bg_color: bool = True,  # 是否自动调整描边颜色
                 **kwargs) -> None:
        self.lines = np.array(lines, dtype=np.float64)
        # 编辑器透视白框：世界坐标四边形 [左上, 右上, 右下, 左下]；
        # None 表示普通矩形/旋转矩形。由编辑器导出流程注入。
        quad = kwargs.get('perspective_quad')
        try:
            self.perspective_quad = (
                np.asarray(quad, dtype=np.float32).reshape(4, 2)
                if quad is not None
                else None
            )
        except (TypeError, ValueError):
            self.perspective_quad = None
        # self.lines.sort()
        self.language = language
        self.font_size = round(font_size)
        self.angle = angle
        self._direction = direction

        self.texts = texts if texts is not None else []
        self.text = texts[0]
        if self.text and len(texts) > 1:
            for txt in texts[1:]:
                first_cjk = '\u3000' <= self.text[-1] <= '\u9fff'
                second_cjk = txt and ('\u3000' <= txt[0] <= '\u9fff')
                if first_cjk or second_cjk :
                    self.text += txt
                else :
                    self.text += ' ' + txt
        self.prob = prob
        self.layout_mode = layout_mode

        # 译文/富文本入库：用 is_rich_text_document 显式类型分派。
        # 解析失败一律"丢样式、保区域"：translation_rich 置 None、其余字段照常
        # 构造，绝不让 ValueError/TypeError 穿出构造函数——否则 load_text 会把
        # 整个区域连同原文、坐标一起丢掉并覆盖回写工程文件（F04）。
        self.translation_rich = None
        if _is_rich_text_value(translation):
            try:
                rich_value = _normalize_rich_translation_value(translation)
                plain_value = _translation_plain_text(rich_value)
            except (ValueError, TypeError) as exc:
                logger.warning(
                    f'Invalid rich text passed as translation, discarding styling and keeping the region: {exc}'
                )
                rich_value, plain_value = None, ''
            self.translation = plain_value
            self.translation_rich = rich_value
        else:
            self.translation = translation

        if translation_rich is not None:
            try:
                explicit_rich = _normalize_rich_translation_value(translation_rich)
            except (ValueError, TypeError) as exc:
                logger.warning(
                    'Invalid translation_rich discarded, keeping plain translation '
                    f'{self.translation[:50]!r}: {exc}'
                )
                explicit_rich = None
            if explicit_rich is not None:
                if not self.translation:
                    # 先经 setter 写纯文本，再挂富文本（setter 会清 rich，故顺序如此）
                    self.translation = _translation_plain_text(explicit_rich)
                self.translation_rich = explicit_rich

        # 替换前译文(YAML 规则应用前的原始版本)。空时回填 translation,
        # 保证字段永不为空 — 编辑器和导出可放心读取。
        self.translation_raw = translation_raw if isinstance(translation_raw, str) and translation_raw else _translation_plain_text(self.translation)

        # Handle color from UI (hex string) or backend (RGB tuple)
        font_color_hex = kwargs.get('font_color')
        if isinstance(font_color_hex, str) and font_color_hex.startswith('#') and len(font_color_hex) == 7:
            try:
                r = int(font_color_hex[1:3], 16)
                g = int(font_color_hex[3:5], 16)
                b = int(font_color_hex[5:7], 16)
                self.fg_colors = (r, g, b)
            except (ValueError, TypeError):
                self.fg_colors = fg_color # Fallback to the fg_color parameter
        else:
            self.fg_colors = fg_color # Default behavior

        self.bg_colors = bg_color

        # self.stroke_width = stroke_width
        self.font_family: str = font_family
        self.line_spacing = line_spacing
        self.letter_spacing = letter_spacing
        self._alignment = alignment
        self._source_lang = source_lang
        self.target_lang = target_lang

        self._bounding_rect = _bounding_rect
        self.default_stroke_width = default_stroke_width
        self.adjust_bg_color = adjust_bg_color  # 使用传入的参数

        self.opacity = opacity
        self.shadow_radius = shadow_radius
        self.shadow_strength = shadow_strength
        self.shadow_color = shadow_color
        self.shadow_offset = shadow_offset

        # 整块检测器（如 koharu_layout_highres）附带的版面元数据，支持 JSON 往返持久化
        self.is_block_box: bool = bool(kwargs.get('is_block_box', False))
        raw_est_lines = kwargs.get('estimated_line_count')
        if (
            isinstance(raw_est_lines, (int, float))
            and not isinstance(raw_est_lines, bool)
            and int(raw_est_lines) >= 1
        ):
            self.estimated_line_count: Optional[int] = int(raw_est_lines)
        else:
            self.estimated_line_count = None
        raw_detected_dir = _normalize_direction_token(kwargs.get('detected_direction'))
        self.detected_direction: Optional[str] = raw_detected_dir if raw_detected_dir in ('h', 'v') else None
        raw_det_label = kwargs.get('det_label')
        self.det_label: Optional[str] = (
            raw_det_label.strip().lower()
            if isinstance(raw_det_label, str) and raw_det_label.strip()
            else None
        )
        raw_sub_lines = kwargs.get('sub_lines')
        self.sub_lines: Optional[List] = (
            list(raw_sub_lines)
            if isinstance(raw_sub_lines, list) and len(raw_sub_lines) >= 2
            else None
        )

        # 可选：从 JSON 读取的渲染中心（优先于 lines 自动计算中心）
        center_override = kwargs.get('center', None)
        self._center_override = None
        if isinstance(center_override, (list, tuple, np.ndarray)) and len(center_override) == 2:
            try:
                self._center_override = np.array(
                    [float(center_override[0]), float(center_override[1])],
                    dtype=np.float64
                )
            except (TypeError, ValueError):
                self._center_override = None

        # JSON 中保存的 lines 已经过反旋转，再次序列化时不能按 -angle 二次反旋转
        self._lines_already_unrotated: bool = bool(kwargs.get('_lines_already_unrotated', False))

    @cached_property
    def xyxy(self):
        """Coordinates of the bounding box"""
        x1 = self.lines[..., 0].min()
        y1 = self.lines[..., 1].min()
        x2 = self.lines[..., 0].max()
        y2 = self.lines[..., 1].max()
        return np.array([x1, y1, x2, y2])

    @cached_property
    def xywh(self):
        x1, y1, x2, y2 = self.xyxy
        return np.array([x1, y1, x2-x1, y2-y1])

    @cached_property
    def center(self) -> np.ndarray:
        if self._center_override is not None:
            return self._center_override
        xyxy = np.array(self.xyxy)
        return (xyxy[:2] + xyxy[2:]) / 2

    @cached_property
    def unrotated_polygons(self) -> np.ndarray:
        polygons = self.lines.reshape(-1, 8)
        if self.angle != 0:
            polygons = rotate_polygons(self.center, polygons, self.angle)
        return polygons

    @cached_property
    def unrotated_min_rect(self) -> np.ndarray:
        polygons = self.unrotated_polygons
        min_x = polygons[:, ::2].min()
        min_y = polygons[:, 1::2].min()
        max_x = polygons[:, ::2].max()
        max_y = polygons[:, 1::2].max()
        min_bbox = np.array([[min_x, min_y, max_x, min_y, max_x, max_y, min_x, max_y]])
        return min_bbox.reshape(-1, 4, 2).astype(np.int64)

    @cached_property
    def min_rect(self) -> np.ndarray:
        polygons = self.unrotated_polygons
        min_x = polygons[:, ::2].min()
        min_y = polygons[:, 1::2].min()
        max_x = polygons[:, ::2].max()
        max_y = polygons[:, 1::2].max()
        min_bbox = np.array([[min_x, min_y, max_x, min_y, max_x, max_y, min_x, max_y]])
        if self.angle != 0:
            min_bbox = rotate_polygons(self.center, min_bbox, -self.angle)
        return min_bbox.clip(0).reshape(-1, 4, 2).astype(np.int64)

    @cached_property
    def polygon_aspect_ratio(self) -> float:
        """width / height"""
        polygons = self.unrotated_polygons.reshape(-1, 4, 2)
        middle_pts = (polygons[:, [1, 2, 3, 0]] + polygons) / 2
        norm_v = np.linalg.norm(middle_pts[:, 2] - middle_pts[:, 0], axis=1)
        norm_h = np.linalg.norm(middle_pts[:, 1] - middle_pts[:, 3], axis=1)
        return np.mean(norm_h / norm_v)

    @cached_property
    def unrotated_size(self) -> Tuple[float, float]:
        """Returns width and height of unrotated bbox"""
        polygons = self.min_rect.reshape(-1, 4, 2)
        middle_pts = (polygons[:, [1, 2, 3, 0]] + polygons) / 2
        norm_h = np.mean(np.linalg.norm(middle_pts[:, 1] - middle_pts[:, 3], axis=1))
        norm_v = np.mean(np.linalg.norm(middle_pts[:, 2] - middle_pts[:, 0], axis=1))
        return norm_h, norm_v

    @cached_property
    def aspect_ratio(self) -> float:
        """width / height"""
        return self.unrotated_size[0] / self.unrotated_size[1]

    @property
    def polygon_object(self) -> Polygon:
        min_rect = self.min_rect[0]
        return MultiPoint([tuple(min_rect[0]), tuple(min_rect[1]), tuple(min_rect[2]), tuple(min_rect[3])]).convex_hull

    @property
    def area(self) -> float:
        return self.polygon_object.area

    @property
    def real_area(self) -> float:
        lines = self.lines.reshape((-1, 2))
        return MultiPoint([tuple(l) for l in lines]).convex_hull.area
    
    def normalized_width_list(self) -> List[float]:
        polygons = self.unrotated_polygons
        width_list = []
        for polygon in polygons:
            width_list.append((polygon[[2, 4]] - polygon[[0, 6]]).sum())
        width_list = np.array(width_list)
        width_list = width_list / np.sum(width_list)
        return width_list.tolist()

    def __len__(self):
        return len(self.lines)

    def __getitem__(self, idx):
        return self.lines[idx]

    @property
    def translation(self) -> str:
        return self._translation

    @translation.setter
    def translation(self, value: Any) -> None:
        new_plain = _translation_plain_text(value)
        changed = getattr(self, '_translation', None) != new_plain
        self._translation = new_plain
        # 等值赋值不视为编辑：后处理循环（OpenCC 未命中、部分翻译返回、后字典
        # 无替换等）会把现值原样写回，此时保留 translation_rich；
        # 只有纯文本真正变化时才失效富文本。
        if changed and hasattr(self, 'translation_rich'):
            self.translation_rich = None

    def set_translation_rich(
        self,
        value: Any,
        *,
        sync_plain: bool = False,
    ) -> None:
        self.translation_rich = _normalize_rich_translation_value(value)
        if sync_plain:
            self._translation = _translation_plain_text(self.translation_rich)

    def ensure_translation_rich_from_legacy_breaks(self) -> bool:
        from ..rendering.rich_text import has_legacy_line_breaks, legacy_line_breaks_to_document

        if self.translation_rich is not None:
            return False
        if not has_legacy_line_breaks(self.translation):
            return False
        document = legacy_line_breaks_to_document(self.translation)
        self.translation_rich = document.to_dict()
        return True

    def to_dict(self):
        """Serializes the TextBlock to a dictionary, only including necessary fields."""
        # Note: The UI might add/use other fields like 'center' which it calculates itself.
        # This export is from the perspective of the backend pipeline.
        
        # 将倾斜的多边形反旋转成正矩形（配合angle字段使用）
        if getattr(self, '_lines_already_unrotated', False):
            if self._center_override is not None:
                center_x = float(self._center_override[0])
                center_y = float(self._center_override[1])
            else:
                all_vertices = self.lines.reshape((-1, 2)).astype(np.float32)
                if len(all_vertices) >= 3:
                    (center_x, center_y), _, _ = cv2.minAreaRect(all_vertices)
                elif len(all_vertices) > 0:
                    center_x = float(np.mean(all_vertices[:, 0]))
                    center_y = float(np.mean(all_vertices[:, 1]))
                else:
                    center_x, center_y = 0.0, 0.0
            new_lines = self.lines.tolist()
        else:
            # 计算中心点：使用 lines 的最小外接矩形中心（而非顶点均值）
            all_vertices = self.lines.reshape((-1, 2)).astype(np.float32)
            if len(all_vertices) >= 3:
                (center_x, center_y), _, _ = cv2.minAreaRect(all_vertices)
            elif len(all_vertices) > 0:
                center_x = float(np.mean(all_vertices[:, 0]))
                center_y = float(np.mean(all_vertices[:, 1]))
            else:
                center_x, center_y = 0.0, 0.0
            
            # 反旋转角度（将倾斜的坐标旋转回正）
            angle_rad = -math.radians(self.angle)  # 负号表示反旋转
            cos_a = math.cos(angle_rad)
            sin_a = math.sin(angle_rad)
            
            new_lines = []
            for line_poly in self.lines:
                unrotated_poly = []
                for x, y in line_poly:
                    # 平移到原点
                    dx = x - center_x
                    dy = y - center_y
                    # 旋转
                    new_x = dx * cos_a - dy * sin_a
                    new_y = dx * sin_a + dy * cos_a
                    # 平移回去
                    unrotated_poly.append([new_x + center_x, new_y + center_y])
                new_lines.append(unrotated_poly)

        # 保存时走一遍对比度检查，确保 fg/bg 颜色有足够差异
        fg_out, bg_out = self.get_font_colors()

        # 如果渲染管线已计算出 dst_points，将其转为 render_box_rect_local 保存。
        # 这是样式计算后的渲染框，不等同于用户手动白框。
        render_box_extra = {}
        if hasattr(self, 'dst_points') and self.dst_points is not None:
            try:
                pts_world = np.array(self.dst_points).reshape(-1, 2)
                if len(pts_world) >= 4:
                    angle_rad = math.radians(self.angle)
                    cos_a, sin_a = math.cos(angle_rad), math.sin(angle_rad)
                    local_pts = np.array([
                        (dx * cos_a + dy * sin_a, -dx * sin_a + dy * cos_a)
                        for wx, wy in pts_world[:4]
                        for dx, dy in [(wx - center_x, wy - center_y)]
                    ])
                    cpx = float(np.mean(local_pts[:, 0]))
                    cpy = float(np.mean(local_pts[:, 1]))
                    width = float(np.hypot(local_pts[1, 0] - local_pts[0, 0],
                                           local_pts[1, 1] - local_pts[0, 1]))
                    height = float(np.hypot(local_pts[3, 0] - local_pts[0, 0],
                                            local_pts[3, 1] - local_pts[0, 1]))
                    if width > 0 and height > 0:
                        hw, hh = width / 2.0, height / 2.0
                        render_box_extra = {
                            'render_box_rect_local': [cpx - hw, cpy - hh, cpx + hw, cpy + hh],
                        }
            except Exception:
                pass

        result = {
            'lines': new_lines,
            'center': [float(center_x), float(center_y)],
            'texts': self.texts,
            'text': self.text,
            'translation': self.translation,
            'translation_raw': self.translation_raw,
            'angle': self.angle,
            'font_size': self.font_size,  # 保存最终渲染的字体大小
            'fg_colors': fg_out,
            'bg_colors': bg_out,
            'direction': self.direction,
            'alignment': self.alignment,
            'target_lang': self.target_lang,
            'source_lang': self.source_lang,
            'line_spacing': self.line_spacing,
            'letter_spacing': self.letter_spacing,
            'stroke_width': self.default_stroke_width,
            'prob': self.prob,
            'font_family': getattr(self, 'font_family', ''),
        }
        if self.translation_rich is not None:
            from ..rendering.rich_text import is_redundant_plain_document

            if not is_redundant_plain_document(self.translation_rich, self.translation):
                result['translation_rich'] = self.translation_rich
        if getattr(self, 'is_block_box', False):
            result['is_block_box'] = True
            result['estimated_line_count'] = resolve_effective_region_line_count(self)
        else:
            est_lines = getattr(self, 'estimated_line_count', None)
            if isinstance(est_lines, (int, float)) and not isinstance(est_lines, bool) and int(est_lines) >= 1:
                result['estimated_line_count'] = int(est_lines)
        detected_dir = _normalize_direction_token(getattr(self, 'detected_direction', None))
        if detected_dir in ('h', 'v'):
            result['detected_direction'] = detected_dir
        det_label = getattr(self, 'det_label', None)
        if isinstance(det_label, str) and det_label.strip():
            result['det_label'] = det_label.strip().lower()
        sub_lines = getattr(self, 'sub_lines', None)
        if getattr(self, 'is_block_box', False) and isinstance(sub_lines, list) and len(sub_lines) >= 2:
            result['sub_lines'] = sub_lines
        result.update(render_box_extra)
        return result

    def get_transformed_region(self, img: np.ndarray, line_idx: int, textheight: int, maxwidth: int = None) -> np.ndarray:
        im_h, im_w = img.shape[:2]

        line = np.round(np.array(self.lines[line_idx])).astype(np.int64)

        x1, y1, x2, y2 = line[:, 0].min(), line[:, 1].min(), line[:, 0].max(), line[:, 1].max()
        x1 = np.clip(x1, 0, im_w)
        y1 = np.clip(y1, 0, im_h)
        x2 = np.clip(x2, 0, im_w)
        y2 = np.clip(y2, 0, im_h)
        img_croped = img[y1: y2, x1: x2]
        
        direction = 'v' if self.src_is_vertical else 'h'

        src_pts = line.copy()
        src_pts[:, 0] -= x1
        src_pts[:, 1] -= y1
        middle_pnt = (src_pts[[1, 2, 3, 0]] + src_pts) / 2
        vec_v = middle_pnt[2] - middle_pnt[0]   # vertical vectors of textlines
        vec_h = middle_pnt[1] - middle_pnt[3]   # horizontal vectors of textlines
        norm_v = np.linalg.norm(vec_v)
        norm_h = np.linalg.norm(vec_h)

        if textheight is None:
            if direction == 'h' :
                textheight = int(norm_v)
            else:
                textheight = int(norm_h)
        
        if norm_v <= 0 or norm_h <= 0:
            print('invalid textpolygon to target img')
            return np.zeros((textheight, textheight, 3), dtype=np.uint8)
        ratio = norm_v / norm_h

        if direction == 'h' :
            h = int(textheight)
            w = int(round(textheight / ratio))
            dst_pts = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]]).astype(np.float32)
            M, _ = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)
            if M is None:
                print('invalid textpolygon to target img')
                return np.zeros((textheight, textheight, 3), dtype=np.uint8)
            region = cv2.warpPerspective(img_croped, M, (w, h))
        elif direction == 'v' :
            w = int(textheight)
            h = int(round(textheight * ratio))
            dst_pts = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]]).astype(np.float32)
            M, _ = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)
            if M is None:
                print('invalid textpolygon to target img')
                return np.zeros((textheight, textheight, 3), dtype=np.uint8)
            region = cv2.warpPerspective(img_croped, M, (w, h))
            region = cv2.rotate(region, cv2.ROTATE_90_COUNTERCLOCKWISE)

        if maxwidth is not None:
            h, w = region.shape[: 2]
            if w > maxwidth:
                region = cv2.resize(region, (maxwidth, h))

        return region

    @property
    def source_lang(self):
        if not self._source_lang:
            cleaned = clean_text_for_langid(self.text)
            self._source_lang = langid.classify(cleaned or self.text)[0]
        return self._source_lang

    def get_translation_for_rendering(self):
        if self.translation_rich is not None:
            return self.translation_rich
        return self.translation

    @property
    def is_bulleted_list(self):
        """
        A determining factor of whether we should be sticking to the strict per textline
        text distribution when rendering.
        """
        if len(self.texts) <= 1:
            return False

        bullet_regexes = [
            r'[^\w\s]', # ○ ... ○ ...
            r'[\d]+\.', # 1. ... 2. ...
            r'[QA]:', # Q: ... A: ...
        ]
        bullet_type_idx = -1
        for line_text in self.texts:
            for i, breg in enumerate(bullet_regexes):
                if re.search(r'(?:[\n]|^)((?:' + breg + r')[\s]*)', line_text):
                    if bullet_type_idx >= 0 and bullet_type_idx != i:
                        return False
                    bullet_type_idx = i
        return bullet_type_idx >= 0

    def set_font_colors(self, fg_colors, bg_colors):
        self.fg_colors = np.array(fg_colors)
        self.bg_colors = np.array(bg_colors)

    def update_font_colors(self, fg_colors: np.ndarray, bg_colors: np.ndarray):
        nlines = len(self)
        if nlines > 0:
            self.fg_colors += fg_colors / nlines
            self.bg_colors += bg_colors / nlines

    def get_font_colors(self, bgr=False):

        frgb = np.array(self.fg_colors)
        brgb = np.array(self.bg_colors)

        if bgr:
            frgb = frgb[::-1]
            brgb = brgb[::-1]

        if self.adjust_bg_color:
            frgb, brgb = fg_bg_compare(frgb, brgb)

        # 颜色是跨编辑器、JSON 和渲染器传递的普通 RGB 值，不应把
        # TextBlock 内部用于计算的 numpy 类型泄漏给调用方。
        return (
            tuple(np.asarray(frgb).reshape(-1).tolist()),
            tuple(np.asarray(brgb).reshape(-1).tolist()),
        )

    @property
    def direction(self):
        """Resolve auto or a legacy input alias to horizontal (h) or vertical (v)."""
        normalized_direction = _normalize_direction_token(self._direction)
        if normalized_direction in ('h', 'v'):
            return normalized_direction

        preset = LANGUAGE_ORIENTATION_PRESETS.get(self.target_lang)
        if preset in ('h', 'v'):
            return preset

        # 若整块检测器（如 koharu_layout_highres）基于字形投影给出了方向提示，自动模式下优先采用。
        detected_direction = _normalize_direction_token(getattr(self, 'detected_direction', None))
        if detected_direction in ('h', 'v'):
            return detected_direction

        # 根据 region 中面积最大的文本框的宽高比判断自动排版方向。
        if len(self.lines) > 0:
            max_area = 0
            largest_box_aspect_ratio = 1
            for line in self.lines:
                area = Polygon(line).area
                if area > max_area:
                    max_area = area
                    x_coords = line[:, 0]
                    y_coords = line[:, 1]
                    width = np.max(x_coords) - np.min(x_coords)
                    height = np.max(y_coords) - np.min(y_coords)
                    largest_box_aspect_ratio = width / height if height > 0 else 1
            return 'v' if largest_box_aspect_ratio < 1 else 'h'

        # 没有检测框时，使用区域整体的宽高比。
        return 'v' if self.aspect_ratio < 1 else 'h'

    @property
    def vertical(self):
        return self.direction == 'v'

    @property
    def horizontal(self):
        return self.direction == 'h'

    @property
    def alignment(self):
        """Render alignment(/gravity) determined through used language."""
        if self._alignment in ('left', 'center', 'right'):
            return self._alignment
        effective_line_count = resolve_effective_region_line_count(self)
        if effective_line_count == 1:
            return 'center'

        if self.direction == 'h':
            return 'right' if self.target_lang in ('ARA', 'PER') else 'center'
        return 'left'

    @property
    def stroke_width(self):
        # 如果用户手动指定了描边颜色（adjust_bg_color=False），则强制使用设定的宽度
        if not self.adjust_bg_color:
            return self.default_stroke_width
            
        diff = color_difference(*self.get_font_colors())
        if diff > 15:
            return self.default_stroke_width
        return 0


def rotate_polygons(center, polygons, rotation, new_center=None, to_int=True):
    if rotation == 0:
        return polygons
    if new_center is None:
        new_center = center
    rotation = np.deg2rad(rotation)
    s, c = np.sin(rotation), np.cos(rotation)
    polygons = polygons.astype(np.float32)

    polygons[:, 1::2] -= center[1]
    polygons[:, ::2] -= center[0]
    rotated = np.copy(polygons)
    rotated[:, 1::2] = polygons[:, 1::2] * c - polygons[:, ::2] * s
    rotated[:, ::2] = polygons[:, 1::2] * s + polygons[:, ::2] * c
    rotated[:, 1::2] += new_center[1]
    rotated[:, ::2] += new_center[0]
    if to_int:
        return rotated.astype(np.int64)
    return rotated


def _simple_sort(regions: List[TextBlock], right_to_left: bool) -> List[TextBlock]:
    """
    A simple fallback sorting logic. Sorts regions from top to bottom,
    then by x-coordinate based on reading direction.
    """
    sorted_regions = []
    # Sort primarily by the y-coordinate of the center
    for region in sorted(regions, key=lambda r: r.center[1]):
        for i, sorted_region in enumerate(sorted_regions):
            # If the current region is clearly below a sorted region, continue
            if region.center[1] > sorted_region.xyxy[3]:
                continue
            # If the current region is clearly above a sorted region, it means we went too far
            if region.center[1] < sorted_region.xyxy[1]:
                sorted_regions.insert(i, region)
                break

            # y-center of the region is within the y-range of the sorted_region, so sort by x instead
            if right_to_left and region.center[0] > sorted_region.center[0]:
                sorted_regions.insert(i, region)
                break
            if not right_to_left and region.center[0] < sorted_region.center[0]:
                sorted_regions.insert(i, region)
                break
        else:
            # If the loop finishes without breaking, append the region to the end
            sorted_regions.append(region)
    
    return sorted_regions
    

def _sort_panels_fill(panels: List[Tuple[int, int, int, int]], right_to_left: bool) -> List[Tuple[int, int, int, int]]:
    """Return panels in desired reading order.

    1. Panels are processed row-by-row from top to bottom (smallest *y1* first).
    2. Inside a row we proceed from right to left (*x1* descending when RTL, ascending otherwise).
    3. **Key point**: when moving horizontally, every panel that *roughly* shares
       the same x-range (both *x1* and *x2* close) with the current one is treated
       as a vertical stack and is inserted immediately after the current panel
       (top-to-bottom).  This mirrors how humans read stacked panels.

    The logic assumes panels fill the whole page (common in manga pages).
    """

    if not panels:
        return panels

    # Make a working copy we can pop from.
    remaining = sorted(list(panels), key=lambda p: p[1])  # sort by top-y first
    ordered: List[Tuple[int, int, int, int]] = []

    # Dynamic thresholds based on average panel size for reasonable robustness.
    avg_w = np.mean([p[2] - p[0] for p in remaining])
    avg_h = np.mean([p[3] - p[1] for p in remaining])
    _X_THR = max(10, avg_w * 0.1)   # panels whose x-range differs <10% width are considered same column
    Y_THR = max(10, avg_h * 0.3)   # y-difference to decide panels are on the same row

    while remaining:
        # Start a new row from the current top-most panel
        base_y = remaining[0][1]

        # Gather all panels whose top-y 距离 base_y 不超过阈值 → 同一行
        row = []
        i = 0
        while i < len(remaining):
            if abs(remaining[i][1] - base_y) <= Y_THR:
                row.append(remaining.pop(i))
            else:
                i += 1

        # Sort that row right-to-left (或 LTR) 再加入
        row.sort(key=lambda p: (-p[0] if right_to_left else p[0]))
        ordered.extend(row)
 
    return ordered


def sort_regions(
    regions: List[TextBlock],
    right_to_left: bool = True,
    img: np.ndarray = None,
    force_simple_sort: bool = False,
    panels: Optional[List[Tuple[float, float, float, float]]] = None,
) -> List[TextBlock]:
    
    if not regions:
        return []

    # If simple sort is forced, use it and return immediately.
    if force_simple_sort:
        return _simple_sort(regions, right_to_left)

    # 1. Panel detection + sorting within panels
    if panels is not None or img is not None:
        from ..utils import get_logger
        logger = get_logger('textblock')
        try:
            if panels is not None:
                resolved_panels = [
                    (float(p[0]), float(p[1]), float(p[2]), float(p[3]))
                    for p in panels
                    if len(p) >= 4 and float(p[2]) > float(p[0]) and float(p[3]) > float(p[1])
                ]
            else:
                timeout_sec = 60.0
                executor = ThreadPoolExecutor(max_workers=1)
                try:
                    future = executor.submit(get_panels_from_array, img, right_to_left, logger)
                    try:
                        panels_raw = future.result(timeout=timeout_sec)
                    except FuturesTimeoutError:
                        future.cancel()
                        logger.warning(f'Panel detection timeout ({timeout_sec:.0f}s), using simple text sorting')
                        return _simple_sort(regions, right_to_left)
                finally:
                    # Do not block current pipeline thread when panel worker is stuck.
                    executor.shutdown(wait=False, cancel_futures=True)
                # Convert to [x1, y1, x2, y2]
                resolved_panels = [(x, y, x + w, y + h) for x, y, w, h in panels_raw]
            # Use the customised sorter that keeps vertically stacked panels together.
            resolved_panels = _sort_panels_fill(resolved_panels, right_to_left)

            # Assign panel_index to each region
            for r in regions:
                cx, cy = r.center
                r.panel_index = -1
                for idx, (x1, y1, x2, y2) in enumerate(resolved_panels):
                    if x1 <= cx <= x2 and y1 <= cy <= y2:
                        r.panel_index = idx
                        break
                if r.panel_index < 0:
                    # If not inside any panel, find the closest one
                    dists = [
                        ((max(x1-cx, 0, cx-x2))**2 + (max(y1-cy, 0, cy-y2))**2, i)
                        for i, (x1, y1, x2, y2) in enumerate(resolved_panels)
                    ]
                    if dists:
                        r.panel_index = min(dists)[1]

            # Group by panel_index, then recursively call sort_regions (without img for coordinate sorting)
            grouped = {}
            for r in regions:
                grouped.setdefault(r.panel_index, []).append(r)
            
            sorted_all = []
            # Ensure panels that couldn't be assigned are handled (e.g., panel_index=-1)
            # and sorted based on their panel index.
            for pi in sorted(grouped.keys()):
                panel_sorted = sort_regions(grouped[pi], right_to_left, img=None, force_simple_sort=False)
                sorted_all += panel_sorted
            return sorted_all
            
        except (cv2.error, MemoryError, Exception) as e:
            # When panel detection fails, use simple sort, log a warning but continue translation.
            logger.warning(f'Panel detection failed ({e.__class__.__name__}: {str(e)[:100]}), using simple text sorting')
            
            # Use the simple sorting logic as a fallback.
            return _simple_sort(regions, right_to_left)

    # 2. Smart sorting (if img is None and not forced simple)
    xs = [r.center[0] for r in regions]
    ys = [r.center[1] for r in regions]
    
    # 改进的分散度计算：使用标准差
    if len(regions) > 1:
        x_std = np.std(xs) if len(xs) > 1 else 0
        y_std = np.std(ys) if len(ys) > 1 else 0
        
        # 使用标准差比值来判断排列方向
        is_horizontal = x_std > y_std
    else:
        # 只有一个文本块时，默认为纵向
        is_horizontal = False

    sorted_regions = []
    if is_horizontal:
        # 横向更分散：先 x 再 y
        primary = sorted(regions, key=lambda r: -r.center[0] if right_to_left else r.center[0])
        group, prev = [], None
        for r in primary:
            cx = r.center[0]
            if prev is not None and abs(cx - prev) > 20:
                group.sort(key=lambda r: r.center[1])
                sorted_regions += group
                group = []
            group.append(r)
            prev = cx
        if group:
            group.sort(key=lambda r: r.center[1])
            sorted_regions += group
    else:
        # 纵向更分散：先 y 再 x
        primary = sorted(regions, key=lambda r: r.center[1])
        group, prev = [], None
        for r in primary:
            cy = r.center[1]
            if prev is not None and abs(cy - prev) > 15:
                group.sort(key=lambda r: -r.center[0] if right_to_left else r.center[0])
                sorted_regions += group
                group = []
            group.append(r)
            prev = cy
        if group:
            group.sort(key=lambda r: -r.center[0] if right_to_left else r.center[0])
            sorted_regions += group
    
    return sorted_regions


def visualize_textblocks(
    canvas: np.ndarray,
    blk_list: List[TextBlock],
    show_panels: bool = False,
    img_rgb: np.ndarray = None,
    right_to_left: bool = True,
    panels: Optional[List[Tuple[float, float, float, float]]] = None,
):
    lw = max(round(sum(canvas.shape) / 2 * 0.003), 2)  # line width
    
    # Panel detection and drawing
    resolved_panels = None
    if show_panels and (panels is not None or img_rgb is not None):
        try:
            if panels is not None:
                resolved_panels = [
                    (float(p[0]), float(p[1]), float(p[2]), float(p[3]))
                    for p in panels
                    if len(p) >= 4 and float(p[2]) > float(p[0]) and float(p[3]) > float(p[1])
                ]
            else:
                panels_raw = get_panels_from_array(img_rgb, rtl=right_to_left)
                resolved_panels = [(x, y, x + w, y + h) for x, y, w, h in panels_raw]
            # Use the customised sorter that keeps vertically stacked panels together.
            resolved_panels = _sort_panels_fill(resolved_panels, right_to_left)
            
            # Draw panel boxes and order
            for panel_idx, (x1, y1, x2, y2) in enumerate(resolved_panels):
                cv2.rectangle(canvas, (int(x1), int(y1)), (int(x2), int(y2)), (255, 0, 255), lw)  # Magenta color for panels
                # Put panel number inside the box with deep blue color for better visibility and aesthetics
                cv2.putText(canvas, str(panel_idx), (int(x1)+5, int(y1)+60), cv2.FONT_HERSHEY_SIMPLEX, 
                           lw/2, (200, 100, 0), max(lw-1, 1), cv2.LINE_AA)
        except Exception as e:
            from ..utils import get_logger
            logger = get_logger('textblock')
            logger.warning(f'Panel visualization failed: {e}')
    
    for i, blk in enumerate(blk_list):
        bx1, by1, bx2, by2 = blk.xyxy
        cv2.rectangle(canvas, (int(bx1), int(by1)), (int(bx2), int(by2)), (127, 255, 127), lw)
        for j, line in enumerate(blk.lines):
            cv2.putText(canvas, str(j), tuple(line[0].astype(int)), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255,127,0), 1)
            cv2.polylines(canvas, [line.astype(np.int64)], True, (0,127,255), 2)
        cv2.polylines(canvas, [blk.min_rect], True, (127,127,0), 2)
        cv2.putText(canvas, str(i), (int(bx1), int(by1) + lw), 0, lw / 3, (255,127,127), max(lw-1, 1), cv2.LINE_AA)
        center = [int((bx1 + bx2)/2), int((by1 + by2)/2)]
        
        angle_text = 'a: %.2f' % blk.angle
        x_text = 'x: %s' % bx1
        y_text = 'y: %s' % by1
        
        # 添加描边效果，文本居中
        def put_text_with_outline(text, center_x, y, font_size=0.8, thickness=2, color=(127,127,255)):
            
            (text_width, text_height), baseline = cv2.getTextSize(
                text, cv2.FONT_HERSHEY_SIMPLEX, font_size, thickness)
            text_x = center_x - text_width // 2
            
            # 绘制描边
            for dx, dy in [(-1,-1), (-1,1), (1,-1), (1,1), (-2,0), (2,0), (0,-2), (0,2)]:
                cv2.putText(canvas, text, (text_x+dx, y+dy), 
                          cv2.FONT_HERSHEY_SIMPLEX, font_size, (35,24,22), thickness)
            # 绘制原始颜色的主文本
            cv2.putText(canvas, text, (text_x, y), 
                      cv2.FONT_HERSHEY_SIMPLEX, font_size, color, thickness)
        
        # 在文本框水平中央位置绘制带描边的文本
        center_x = center[0]  
        put_text_with_outline(angle_text, center_x, center[1] - 10)
        put_text_with_outline(x_text, center_x, center[1] + 15)
        put_text_with_outline(y_text, center_x, center[1] + 40)
    return canvas
