"""
Photoshop PSD 导出模块
使用 ExtendScript (.jsx) 生成可编辑的 PSD 文件
"""

import logging
import os
import platform
import subprocess
import tempfile

# import math
from typing import Optional

from . import Context
from .generic import purify_color, snap_gray
from ..rendering.rich_text import plain_text_of

logger = logging.getLogger(__name__)


def resolve_photoshop_font(config) -> str | None:
    """获取 PSD 文本层使用的渲染字体。"""
    render_cfg = getattr(config, 'render', None)
    font_family = getattr(render_cfg, 'font_family', None)
    if isinstance(font_family, str) and font_family.strip():
        return font_family.strip()
    return None


def _translation_plain_text(value) -> str:
    # 薄委托：富文本→纯文本的唯一实现在 rendering.rich_text.plain_text_of
    return plain_text_of(value)


# 对齐方式映射到 Photoshop 的 Justification 枚举
ALIGNMENT_TO_PS_JUSTIFICATION = {
    "left": "Justification.LEFT",
    "right": "Justification.RIGHT",
    "center": "Justification.CENTER",
}

# 文字方向映射
DIRECTION_TO_PS_DIRECTION = {
    "h": "Direction.HORIZONTAL",
    "v": "Direction.VERTICAL",
    "hr": "Direction.HORIZONTAL",  # 从右到左，需要额外处理
    "vr": "Direction.VERTICAL",
}


# JSX 脚本模板
JSX_TEMPLATE = """
#target photoshop

// 设置单位为像素
app.preferences.rulerUnits = Units.PIXELS;
app.preferences.typeUnits = TypeUnits.PIXELS;

// 定义错误日志文件路径
var ERROR_FILE_PATH = '{error_file}';

// 字体查找函数：根据字体名称查找 PostScript 名称
// Photoshop 的 textItem.font 需要使用 PostScript 名称
function findFontPostScriptName(fontName) {{
    if (!fontName) return null;
    
    var lowerName = fontName.toLowerCase();
    var fonts = app.fonts;
    
    // 第一轮：精确匹配 PostScript 名称（不区分大小写）
    for (var i = 0; i < fonts.length; i++) {{
        if (fonts[i].postScriptName.toLowerCase() === lowerName) {{
            return fonts[i].postScriptName;
        }}
    }}
    
    // 第二轮：精确匹配字体名称（不区分大小写）
    for (var i = 0; i < fonts.length; i++) {{
        if (fonts[i].name.toLowerCase() === lowerName) {{
            return fonts[i].postScriptName;
        }}
    }}
    
    // 第三轮：精确匹配字体家族名称（不区分大小写）
    for (var i = 0; i < fonts.length; i++) {{
        if (fonts[i].family.toLowerCase() === lowerName) {{
            return fonts[i].postScriptName;
        }}
    }}
    
    // 第四轮：部分匹配（字体名称包含搜索词）
    for (var i = 0; i < fonts.length; i++) {{
        var psName = fonts[i].postScriptName.toLowerCase();
        var name = fonts[i].name.toLowerCase();
        var family = fonts[i].family.toLowerCase();
        
        if (psName.indexOf(lowerName) !== -1 || 
            name.indexOf(lowerName) !== -1 || 
            family.indexOf(lowerName) !== -1) {{
            return fonts[i].postScriptName;
        }}
    }}
    
    // 第五轮：搜索词包含在字体名称中（反向匹配）
    for (var i = 0; i < fonts.length; i++) {{
        var psName = fonts[i].postScriptName.toLowerCase();
        var name = fonts[i].name.toLowerCase();
        var family = fonts[i].family.toLowerCase();
        
        if (lowerName.indexOf(psName) !== -1 || 
            lowerName.indexOf(name) !== -1 || 
            lowerName.indexOf(family) !== -1) {{
            return fonts[i].postScriptName;
        }}
    }}
    
    return null;
}}

// 縦中横（Tate-chu-yoko）处理函数
// 通过设置 baselineDirection 为 "Crs " (Cross) 实现
function applyTateChuYoko(textLayer, charStart, charEnd, fontSize) {{
    try {{
        app.activeDocument.activeLayer = textLayer;
        
        var idsetd = charIDToTypeID("setd");
        var desc1 = new ActionDescriptor();
        var idnull = charIDToTypeID("null");
        var ref1 = new ActionReference();
        ref1.putEnumerated(charIDToTypeID("TxLr"), charIDToTypeID("Ordn"), charIDToTypeID("Trgt"));
        desc1.putReference(idnull, ref1);
        
        var idT = charIDToTypeID("T   ");
        var desc2 = new ActionDescriptor();
        var idTxtt = charIDToTypeID("Txtt");
        var list1 = new ActionList();
        var desc3 = new ActionDescriptor();
        
        desc3.putInteger(charIDToTypeID("From"), charStart);
        desc3.putInteger(charIDToTypeID("T   "), charEnd);
        
        var idTxtS = charIDToTypeID("TxtS");
        var desc4 = new ActionDescriptor();
        desc4.putBoolean(stringIDToTypeID("styleSheetHasParent"), true);
        
        // 保留字体大小
        var idPxl = charIDToTypeID("#Pxl");
        desc4.putUnitDouble(charIDToTypeID("Sz  "), idPxl, fontSize);
        desc4.putUnitDouble(stringIDToTypeID("impliedFontSize"), idPxl, fontSize);
        
        // 关键：设置 baselineDirection 为 "Crs " (Cross) 实现縦中横
        var idbaselineDirection = stringIDToTypeID("baselineDirection");
        desc4.putEnumerated(idbaselineDirection, idbaselineDirection, charIDToTypeID("Crs "));
        
        desc3.putObject(idTxtS, idTxtS, desc4);
        list1.putObject(idTxtt, desc3);
        desc2.putList(idTxtt, list1);
        desc1.putObject(idT, charIDToTypeID("TxLr"), desc2);
        
        executeAction(idsetd, desc1, DialogModes.NO);
        $.writeln('Applied TateChuYoko at position ' + charStart + '-' + charEnd);
        return true;
    }} catch (e) {{
        $.writeln('WARNING: Failed to apply TateChuYoko: ' + e.message);
        return false;
    }}
}}

// 查找文本中需要縦中横的字符位置
function findTateChuYokoPositions(text) {{
    var positions = [];
    var tcyChars = ['⁉', '⁈', '‼', '⁇'];
    
    for (var i = 0; i < text.length; i++) {{
        var ch = text.charAt(i);
        for (var j = 0; j < tcyChars.length; j++) {{
            if (ch === tcyChars[j]) {{
                positions.push([i, i + 1]);
                break;
            }}
        }}
    }}
    return positions;
}}

try {{
    // 打开原始图片
    var inputFile = new File('{input_file}');
    
    // 检查文件是否存在
    if (!inputFile.exists) {{
        $.writeln('ERROR: Input file does not exist: ' + inputFile.fsName);
        throw new Error('Input file does not exist: ' + inputFile.fsName);
    }}
    
    $.writeln('Opening input file: ' + inputFile.fsName);
    var doc = app.open(inputFile);
    $.writeln('Document opened successfully');
    
    // 设置文档颜色模式为 RGB（如果不是的话）
    try {{
        if (doc.mode != DocumentMode.RGB) {{
            $.writeln('Converting to RGB mode');
            doc.changeMode(ChangeMode.RGB);
        }}
    }} catch (modeError) {{
        $.writeln('WARNING: Could not convert to RGB mode: ' + modeError.message);
    }}
    
    // 重命名背景层或第一个图层为"原图"
    // Photoshop 2020+ 打开纯色PNG时可能不创建背景层，而是普通图层
    var originalLayer = null;
    
    try {{
        // 尝试获取背景层
        if (doc.backgroundLayer) {{
            originalLayer = doc.backgroundLayer;
            $.writeln('Found background layer');
        }}
    }} catch (e) {{
        $.writeln('No background layer found: ' + e.message);
    }}
    
    // 如果没有背景层，使用第一个图层（最底层）
    if (!originalLayer && doc.layers.length > 0) {{
        originalLayer = doc.layers[doc.layers.length - 1];
        $.writeln('Using bottom layer as original: ' + originalLayer.name);
    }}
    
    // 重命名并锁定原图层
    if (originalLayer) {{
        originalLayer.name = '原图 (original)';
        originalLayer.allLocked = true;
        $.writeln('Original layer renamed and locked');
    }} else {{
        $.writeln('WARNING: No original layer found');
    }}
    
    {inpainted_layer_code}
    
    {mask_layer_code}
    
    {text_layers_code}
    
    // 保存为 PSD
    var psdFile = new File('{output_file}');
    $.writeln('Saving PSD to: ' + psdFile.fsName);
    var psdOptions = new PhotoshopSaveOptions();
    psdOptions.embedColorProfile = true;
    psdOptions.alphaChannels = true;
    psdOptions.layers = true;
    psdOptions.spotColors = true;
    
    doc.saveAs(psdFile, psdOptions, true);
    $.writeln('PSD saved successfully');
    doc.close(SaveOptions.DONOTSAVECHANGES);
    $.writeln('Document closed');
    
}} catch (e) {{
    var errorMsg = 'ERROR: ' + e.message + '\\nLine: ' + e.line + '\\nFile: ' + (e.fileName || 'unknown');
    $.writeln(errorMsg);
    
    // 写入错误文件
    try {{
        var errFile = new File(ERROR_FILE_PATH);
        errFile.open('w');
        errFile.write(errorMsg);
        errFile.close();
    }} catch (writeErr) {{
        $.writeln('Failed to write error file: ' + writeErr.message);
    }}
}}
"""

# 单个文本层的 JSX 代码模板
# 按 BallonsTranslator 的顺序：类型 -> contents -> position -> width/height -> size
# 使用点文本（PointText），没有边界框限制
TEXT_LAYER_TEMPLATE = """
    // 文本层 {index}: {name}
    var textLayer{index} = doc.artLayers.add();
    textLayer{index}.kind = LayerKind.TEXT;
    textLayer{index}.name = '{name}';
    
    var textItem{index} = textLayer{index}.textItem;
    // 点文本：不设置 kind，默认就是 POINTTEXT
    
    {font_setup_code}

    // 根据文档分辨率调整尺寸值（Photoshop 内部使用 72 DPI 作为基准）
    // 设置属性顺序：方向 -> 对齐 -> 位置 -> 内容 -> 大小
    var dpiScale{index} = 72 / doc.resolution;
    
    textItem{index}.direction = {direction};
    textItem{index}.justification = {justification};
    textItem{index}.position = [{x}, {y}];
    textItem{index}.contents = '{text}';
    textItem{index}.size = new UnitValue({font_size} * dpiScale{index}, 'pt');
    
    // 设置文字颜色
    var textColor{index} = new SolidColor();
    textColor{index}.rgb.red = {color_r};
    textColor{index}.rgb.green = {color_g};
    textColor{index}.rgb.blue = {color_b};
    textItem{index}.color = textColor{index};
    
    {tracking_code}
    {leading_code}
    {rotation_code}
    {tcy_code}
"""

# 修复图层代码模板
INPAINTED_LAYER_TEMPLATE = """
    // 添加修复后的图层
    $.writeln('Adding inpainted layer from: {inpainted_file}');
    var inpaintedFile = new File('{inpainted_file}');
    if (!inpaintedFile.exists) {{
        $.writeln('WARNING: Inpainted file does not exist');
    }} else {{
        var inpaintedDoc = app.open(inpaintedFile);
        inpaintedDoc.activeLayer.duplicate(doc, ElementPlacement.PLACEATBEGINNING);
        inpaintedDoc.close(SaveOptions.DONOTSAVECHANGES);
        doc.activeLayer.name = '修复图 (inpainted)';
        $.writeln('Inpainted layer added successfully');
    }}
"""

# 遮罩层代码模板
MASK_LAYER_TEMPLATE = """
    // 添加遮罩层
    $.writeln('Adding mask layer from: {mask_file}');
    var maskFile = new File('{mask_file}');
    if (!maskFile.exists) {{
        $.writeln('WARNING: Mask file does not exist');
    }} else {{
        var maskDoc = app.open(maskFile);
        maskDoc.activeLayer.duplicate(doc, ElementPlacement.PLACEATBEGINNING);
        maskDoc.close(SaveOptions.DONOTSAVECHANGES);
        doc.activeLayer.name = '遮罩 (mask)';
        $.writeln('Mask layer added successfully');
    }}
"""


def escape_jsx_string(text: str) -> str:
    """转义 JSX 字符串中的特殊字符（用于单引号包裹的字符串）"""
    if not text:
        return ""
    # 必须先处理反斜杠，再处理其他转义
    text = text.replace("\\", "\\\\")   # 反斜杠（如果文本中有）
    text = text.replace("'", "\\'")    # 单引号
    text = text.replace("\n", "\\r")   # 换行符（PS 使用 \r）
    text = text.replace("\r", "\\r")   # 回车符
    text = text.replace("\t", "    ")  # 制表符转为空格
    text = text.replace("\t", "    ")  # 制表符转为空格
    
    # 使用正则替换 [BR] 及其周围的空白，并不区分大小写
    # 支持半角 [BR] 和全角 【BR】
    import re
    text = re.sub(r'\s*(?:\[|【)BR(?:\]|】)\s*', '\\r', text, flags=re.IGNORECASE)

    # 终极处理：处理所有可能的垂直空白符
    # 包括 \n, \r, \u2028 (Line Separator), \u2029 (Paragraph Separator), \v (Vertical Tab), \f (Form Feed)
    # 这一步将所有的物理换行都转换为转义的 \r 字符
    text = re.sub(r'[\r\n\u2028\u2029\v\f]+', '\\r', text)
    
    return text


def escape_jsx_path(path: str) -> str:
    """将文件路径转换为可安全嵌入 JSX 单引号字符串的形式。

    Photoshop 的 ExtendScript 使用单引号包裹路径；路径中的英文单引号
    必须转义，否则会提前结束字符串并导致脚本语法错误。Windows 反斜杠
    同时统一转换为正斜杠，避免被 JSX 当作转义序列解析。
    """
    if not path:
        return ""

    # 先统一路径分隔符，再转义 JSX 字符串中的特殊字符。
    return path.replace("\\", "/").replace("'", "\\'")


# 竖排文字中需要縦中横（横排显示）的符号映射
# 将多字符符号替换为单个全角字符，避免竖排时分开显示
VERTICAL_HORIZONTAL_MAP = {
    # 组合标点 -> 单个全角字符
    "!?": "⁉",      # 感叹问号组合
    "?!": "⁈",      # 问号感叹组合
    "!!": "‼",      # 双感叹号
    "??": "⁇",      # 双问号
    # 半角 -> 全角（竖排时显示更好）
    "!": "！",
    "?": "？",
}


def preprocess_vertical_text(text: str, is_vertical: bool) -> str:
    """
    预处理竖排文字，处理縦中横（横排内嵌）
    
    Args:
        text: 原始文本
        is_vertical: 是否为竖排文字
        
    Returns:
        处理后的文本
    """
    if not is_vertical or not text:
        return text
    
    result = text
    
    # 处理全角符号组合（中文翻译常用全角）
    result = result.replace("！？", "⁉")
    result = result.replace("？！", "⁈")
    result = result.replace("！！", "‼")
    result = result.replace("？？", "⁇")
    
    # 处理半角符号组合
    result = result.replace("!?", "⁉")
    result = result.replace("?!", "⁈")
    result = result.replace("!!", "‼")
    result = result.replace("??", "⁇")
    
    # 单个半角 -> 全角
    result = result.replace("!", "！")
    result = result.replace("?", "？")
    
    return result


def generate_text_layer_jsx(index: int, text_region, default_font: str, line_spacing: float = None) -> str:
    """生成单个文本层的 JSX 代码"""
    
    # 文字方向（提前判断，用于文本预处理）
    direction = text_region.direction
    is_vertical = direction.startswith('v') if direction else False
    
    # 文本内容（使用翻译后的文本）
    # 先进行竖排文字预处理（縦中横等）
    raw_text = _translation_plain_text(text_region.translation)
    processed_text = preprocess_vertical_text(raw_text, is_vertical)
    text = escape_jsx_string(processed_text)
    
    # 双重保险：强制移除所有可能的物理换行符，防止脚本语法错误
    if '\n' in text or '\r' in text:
        # 如果 escape_jsx_string 没有处理干净（理论上不应发生），这里强制处理
        logger.warning(f"Text layer {index} still contains physical line breaks, removing them")
        text = text.replace('\n', '\\r').replace('\r', '\\r')
    
    if not text:
        logger.warning(f"Text layer {index} has an empty translation, skipping")
        return ""
    
    logger.debug(f"Text layer {index}: source='{' '.join(text_region.text)[:30]}', translation='{raw_text[:30]}'")
    
    # 位置和尺寸 - 使用渲染阶段计算的 dst_points
    # dst_points 是 shape (1, 4, 2) 的数组，包含4个角点
    pts = text_region.dst_points.reshape(-1, 2)
    x_min = float(pts[:, 0].min())
    y_min = float(pts[:, 1].min())
    x_max = float(pts[:, 0].max())
    y_max = float(pts[:, 1].max())
    w = x_max - x_min
    h = y_max - y_min
    
    # 文字方向（PS枚举值）
    direction_ps = DIRECTION_TO_PS_DIRECTION.get(direction, "Direction.HORIZONTAL")
    
    # 计算行数 (使用与 escape_jsx_string 相同的正则逻辑)
    import re
    # 支持半角 [BR] 和全角 【BR】
    num_lines = len(re.split(r'\s*(?:\[|【)BR(?:\]|】)\s*', raw_text, flags=re.IGNORECASE))
    
    # 字体大小
    font_size = text_region.font_size
    
    # 行间距系数 (leading factor)
    # 竖排基准间距 0.2, 横排基准间距 0.01
    base_spacing = 0.2 if is_vertical else 0.01
    multiplier = line_spacing if line_spacing is not None else 1.0
    leading_factor = 1.0 + base_spacing * multiplier
    
    # 点文本的 position
    # 居中对齐时，position 应该是第一行(横排)或第一列(竖排)的基线中心点
    # 需要根据行数进行修正，让整体文本块居中
    
    box_center_x = x_min + w / 2
    box_center_y = y_min + h / 2
    
    # 计算 leading 的像素近似值 (px)
    # font_size 本身是像素值(px)，因为 text_region.font_size 来自图像分析
    line_height_px = font_size * leading_factor
    
    if is_vertical:
        # 竖排：顶对齐 (Justification.LEFT 通常对应 Start/Top)
        # y 是顶部
        y = y_min
        
        # x 是第一列的中心
        # 列从右向左排，所以第一列在最右侧
        # 为了让Block整体水平居中：
        offset_x = (num_lines - 1) * line_height_px / 2
        x = box_center_x + offset_x
        
        justification = "Justification.LEFT"
        
    else:
        # 横排：居中对齐 (Justification.CENTER)
        # x 保持中心
        x = box_center_x
        
        # y 是第一行的基线
        baseline_offset = font_size * 0.35
        offset_y = (num_lines - 1) * line_height_px / 2
        y = box_center_y - offset_y + baseline_offset
        
        justification = "Justification.CENTER"
    
    # 颜色
    # 从 JSON 读到的旧字色也要过灰收敛，PSD 里不能留脏灰；
    # 被描边/底色冲淡的颜色按色相提纯。
    _psd_fg = tuple(purify_color(snap_gray(text_region.fg_colors)))
    color_r, color_g, color_b = _psd_fg[:3] if len(_psd_fg) >= 3 else (0, 0, 0)
    
    # 字间距（tracking）- 不设置，使用 Photoshop 默认值
    tracking_code = ""
    
    # 行间距（leading）
    # 确保数值是 float
    leading_val_px = float(font_size) * float(leading_factor)
    # 使用 toFixed(2) 确保 JS 中是数字
    leading_code = f"""
    var leadingVal{index} = {leading_val_px} * dpiScale{index};
    textItem{index}.useAutoLeading = false;
    textItem{index}.leading = new UnitValue(leadingVal{index}, 'pt');
    """
    
    # 旋转
    rotation_code = ""
    if abs(text_region.angle) > 1:  # 只有角度大于1度才旋转
        # 直接使用原始角度值
        rotation_code = f"textLayer{index}.rotate({text_region.angle}, AnchorPosition.MIDDLECENTER);"
    
    # 縦中横处理（仅竖排文字）
    tcy_code = ""
    if is_vertical:
        tcy_chars = ['⁉', '⁈', '‼', '⁇']
        has_tcy = any(c in processed_text for c in tcy_chars)
        if has_tcy:
            tcy_code = f"""
    // 应用 Photoshop 縦中横
    var tcyPositions{index} = findTateChuYokoPositions(textItem{index}.contents);
    var tcyFontSize{index} = {font_size};
    for (var ti{index} = 0; ti{index} < tcyPositions{index}.length; ti{index}++) {{
        applyTateChuYoko(textLayer{index}, tcyPositions{index}[ti{index}][0], tcyPositions{index}[ti{index}][1], tcyFontSize{index});
    }}
"""
    
    # 字体设置代码
    if default_font:
        font_setup_code = f"""// 查找字体的 PostScript 名称
    var requestedFont{index} = '{default_font}';
    var fontPS{index} = findFontPostScriptName(requestedFont{index});
    
    if (!fontPS{index}) {{
        var msg = 'Font not found: "' + requestedFont{index} + '". Please install this font or use a different font.';
        $.writeln('ERROR: ' + msg);
        var errFile = new File(ERROR_FILE_PATH);
        errFile.open('w');
        errFile.write(msg);
        errFile.close();
        throw new Error(msg);
    }}
    
    $.writeln('Font mapping: "' + requestedFont{index} + '" -> "' + fontPS{index} + '"');
    
    // 设置字体（使用 PostScript 名称）
    try {{
        textItem{index}.font = fontPS{index};
    }} catch (e) {{
        var msg = 'Failed to set font "' + fontPS{index} + '": ' + e.message;
        $.writeln('ERROR: ' + msg);
        var errFile = new File(ERROR_FILE_PATH);
        errFile.open('w');
        errFile.write(msg);
        errFile.close();
        throw new Error(msg);
    }}
"""
    else:
        font_setup_code = f"""// 使用 Photoshop 默认字体
    $.writeln('Using Photoshop default font for layer {index}');
"""
    
    # 文本层名称：使用译文，但必须移除所有换行符以免破坏 JSX 语法
    # 1. 删除 [BR] 及全角 【BR】 (替换为空字符串)
    safe_name = re.sub(r'\s*(?:\[|【)BR(?:\]|】)\s*', '', text_region.translation, flags=re.IGNORECASE)
    # 2. 删除所有物理换行符 (替换为空字符串)
    safe_name = re.sub(r'[\r\n\u2028\u2029\v\f]+', '', safe_name)
    # 3. 转义特殊字符并截断
    name = escape_jsx_string(safe_name[:50])

    return TEXT_LAYER_TEMPLATE.format(
        index=index,
        name=name,
        text=text,
        x=x,
        y=y,
        w=w,
        h=h,
        font_size=font_size,
        color_r=color_r,
        color_g=color_g,
        color_b=color_b,
        justification=justification,
        direction=direction_ps,
        is_vertical='true' if is_vertical else 'false',
        tracking_code=tracking_code,
        leading_code=leading_code,
        rotation_code=rotation_code,
        tcy_code=tcy_code,
        font_setup_code=font_setup_code,
    )


def get_psd_output_path(image_path: str) -> str:
    """
    获取PSD文件的输出路径
    
    在原图所在目录下创建 manga_translator_work/psd/ 文件夹
    
    Args:
        image_path: 原图路径
        
    Returns:
        PSD文件的完整路径
    """
    # 获取原图所在目录和文件名
    image_dir = os.path.dirname(os.path.abspath(image_path))
    image_name = os.path.basename(image_path)
    base_name, _ = os.path.splitext(image_name)
    
    # 创建 manga_translator_work/psd 目录
    psd_dir = os.path.join(image_dir, 'manga_translator_work', 'psd')
    os.makedirs(psd_dir, exist_ok=True)
    
    # 生成PSD文件路径
    psd_path = os.path.join(psd_dir, f"{base_name}.psd")
    
    return psd_path


def _save_image_like_to_temp(image_data, target_path: str) -> bool:
    """将当前会话图像数据保存为临时文件，供 PSD 导出复用。"""
    try:
        import numpy as np
        from PIL import Image

        if image_data is None:
            return False

        if isinstance(image_data, Image.Image):
            image_to_save = image_data.copy()
        elif isinstance(image_data, np.ndarray):
            image_to_save = Image.fromarray(image_data)
        else:
            logger.warning(f"Unsupported PSD image type: {type(image_data)}")
            return False

        if image_to_save.mode == 'CMYK':
            image_to_save = image_to_save.convert('RGB')

        image_to_save.save(target_path)
        return True
    except Exception as e:
        logger.warning(f"Failed to save temporary PSD image: {e}")
        return False


def photoshop_export(output_file: str, ctx: Context, default_font: str = None, image_path: str = None, verbose: bool = False, result_path_fn=None, line_spacing: float = None, script_only: bool = False):
    """
    使用 Photoshop 导出 PSD 文件
    
    图层结构（从下到上）：
    1. 原图 (original) - 优先使用 editor_base，回退原图，锁定
    2. 修复图 (inpainted) - 优先使用当前会话修复图，回退工作目录
    3. 遮罩 (mask) - 如果有
    4. 文字图层 - 可编辑
    
    Args:
        output_file: 输出 PSD 文件路径
        ctx: 翻译上下文，包含图片和文本区域信息
        default_font: 默认字体名称，如果为 None 则使用 Photoshop 默认字体
        image_path: 原图路径（用于查找 editor_base 和工作目录中的修复图）
        verbose: 是否启用调试模式（保存JSX脚本到result文件夹）
        result_path_fn: 结果路径生成函数（用于保存调试脚本）
        line_spacing: 行间距系数
        script_only: 如果为True，只生成JSX脚本而不执行Photoshop
    """
    
    # 如果 default_font 是文件路径，提取字体名称
    if default_font and (os.path.sep in default_font or '/' in default_font or default_font.endswith('.ttf') or default_font.endswith('.otf')):
        # 从路径中提取文件名（不含扩展名）作为字体名称
        font_basename = os.path.splitext(os.path.basename(default_font))[0]
        logger.warning(f"Detected a file path in default_font: {default_font}")
        logger.warning(f"Extracted font name: {font_basename}")
        logger.warning("Tip: Select a font name from the system font list instead of using a font file path")
        default_font = font_basename
    
    # 创建临时文件（只用于修复图和遮罩）
    temp_dir = tempfile.gettempdir()
    inpainted_file = os.path.join(temp_dir, ".ps_inpainted.png")
    mask_file = os.path.join(temp_dir, ".ps_mask.png")
    jsx_file = os.path.join(temp_dir, ".ps_script.jsx")
    error_file = os.path.join(temp_dir, ".ps_error.txt")
    
    # 清理旧的错误文件
    if os.path.exists(error_file):
        try:
            os.unlink(error_file)
        except Exception:
            pass
    
    try:
        # PSD底图优先使用 editor_base，保持与编辑器中的“原图层”一致
        if not image_path or not os.path.exists(image_path):
            raise ValueError(f'Original image path is invalid or the file does not exist: {image_path}')

        from .path_manager import find_work_image_path, get_inpainted_path

        work_image_path = find_work_image_path(image_path)
        if work_image_path and os.path.exists(work_image_path):
            input_file = work_image_path
            logger.info(f"Using editor_base as the PSD base image: {input_file}")
        else:
            input_file = image_path
            logger.info(f"Falling back to the original image as the PSD base image: {input_file}")

        # 修复图优先使用当前会话结果，避免吃到磁盘旧图
        inpainted_layer_code = ""
        if hasattr(ctx, 'img_inpainted') and ctx.img_inpainted is not None and _save_image_like_to_temp(ctx.img_inpainted, inpainted_file):
            inpainted_layer_code = INPAINTED_LAYER_TEMPLATE.format(
                inpainted_file=escape_jsx_path(inpainted_file)
            )
            logger.info("Using the current session result as the PSD inpainted image")
        elif image_path:
            inpainted_path = get_inpainted_path(image_path, create_dir=False)
            if os.path.exists(inpainted_path):
                inpainted_layer_code = INPAINTED_LAYER_TEMPLATE.format(
                    inpainted_file=escape_jsx_path(inpainted_path)
                )
                logger.info(f"Falling back to the working directory for the PSD inpainted image: {inpainted_path}")
            else:
                logger.debug(f"No usable inpainted image found: {inpainted_path}")
        
        # 蒙版层 - 不添加
        mask_layer_code = ""
        
        # 生成文本层代码
        if default_font:
            logger.info(f"Using font for PSD export: {default_font}")
        else:
            logger.info("Using the Photoshop default font for PSD export")
        text_layers_code = ""
        if hasattr(ctx, 'text_regions') and ctx.text_regions:
            filtered_regions = [r for r in ctx.text_regions if r.translation]
            logger.info(f"Preparing to add {len(filtered_regions)} text layers to the PSD")
            for i, region in enumerate(filtered_regions):
                text_layers_code += generate_text_layer_jsx(i, region, default_font, line_spacing)
        
        # 生成完整的 JSX 脚本
        # 路径转义：统一使用正斜杠，并转义单引号，避免破坏 JSX 字符串。
        jsx_script = JSX_TEMPLATE.format(
            input_file=escape_jsx_path(input_file),
            output_file=escape_jsx_path(output_file),
            error_file=escape_jsx_path(error_file),
            inpainted_layer_code=inpainted_layer_code,
            mask_layer_code=mask_layer_code,
            text_layers_code=text_layers_code,
        )
        
        # 保存 JSX 脚本（使用UTF-8 BOM编码，确保Photoshop能正确读取中文）
        with open(jsx_file, 'w', encoding='utf-8-sig') as f:
            f.write(jsx_script)
        
        logger.info(f"Generated JSX script: {jsx_file}")
        
        # 如果启用verbose模式或script_only模式
        saved_script_path = None
        if verbose or script_only:
            try:
                image_name = os.path.basename(image_path) if image_path else "unknown"
                base_name, _ = os.path.splitext(image_name)

                if script_only and image_path:
                    # script_only 模式下，保存到 manga_translator_work/psd
                    image_dir = os.path.dirname(os.path.abspath(image_path))
                    psd_dir = os.path.join(image_dir, 'manga_translator_work', 'psd')
                    os.makedirs(psd_dir, exist_ok=True)
                    debug_jsx_path = os.path.join(psd_dir, f"{base_name}_photoshop_script.jsx")
                elif result_path_fn:
                    # verbose 模式或无 image_path，保存到 result 目录
                    debug_jsx_path = result_path_fn(f"{base_name}_photoshop_script.jsx")
                else:
                    debug_jsx_path = None

                if debug_jsx_path:
                    with open(debug_jsx_path, 'w', encoding='utf-8') as f:
                        f.write(jsx_script)
                    saved_script_path = debug_jsx_path
                    logger.info(f"📝 JSX script saved: {debug_jsx_path}")
            except Exception as e:
                logger.warning(f"Failed to save JSX script: {e}")
        
        # 如果只生成脚本，直接返回
        if script_only:
            logger.info("✅ Script generation only: JSX script saved, skipping Photoshop execution")
            if saved_script_path:
                logger.info(f"   Script path: {saved_script_path}")
            return
        
        # 执行 Photoshop
        ps_executable = find_photoshop_executable()
        if not ps_executable:
            raise FileNotFoundError(
                'Photoshop executable not found. Ensure Photoshop is installed or set PHOTOSHOP_PATH to the Photoshop.exe path.'
            )
        
        logger.info(f"Using Photoshop: {ps_executable}")
        logger.info(f"Executing script: {jsx_file}")
        
        # 运行 Photoshop（不等待进程退出，只等待 PSD 文件生成）
        import time
        
        # 记录输出文件修改时间（如果已存在）
        old_mtime = os.path.getmtime(output_file) if os.path.exists(output_file) else 0
        
        # 启动 Photoshop（不等待）
        process = subprocess.Popen(
            [ps_executable, '-r', jsx_file],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        
        # 轮询等待 PSD 文件生成（最多等待 300 秒）
        timeout = 300
        poll_interval = 0.5
        elapsed = 0
        
        while elapsed < timeout:
            time.sleep(poll_interval)
            elapsed += poll_interval
            
            # 检查 PSD 文件是否生成/更新
            if os.path.exists(output_file):
                new_mtime = os.path.getmtime(output_file)
                if new_mtime > old_mtime and os.path.getsize(output_file) > 0:
                    # 文件已生成，等待一小段时间确保写入完成
                    time.sleep(0.5)
                    break
        
        # 读取输出（非阻塞）
        try:
            stdout, stderr = process.communicate(timeout=1)
            if stdout:
                stdout_text = stdout.decode('utf-8', errors='replace')
                logger.info(f"Photoshop output:\n{stdout_text}")
            if stderr:
                stderr_text = stderr.decode('utf-8', errors='replace')
                logger.warning(f"Photoshop error output:\n{stderr_text}")
        except subprocess.TimeoutExpired:
            # Photoshop 还在运行，这是正常的
            pass
            
        # 检查是否有脚本错误报告
        if os.path.exists(error_file):
            with open(error_file, 'r') as f:
                error_msg = f.read()
            logger.error(f"Photoshop script execution error: {error_msg}")
            raise RuntimeError(f'Photoshop script error: {error_msg}')
        
        # 检查 PSD 文件是否成功生成
        if os.path.exists(output_file) and os.path.getsize(output_file) > 0:
            logger.info(f"PSD file generated: {output_file}")
        else:
            if elapsed >= timeout:
                raise RuntimeError(f'Photoshop execution timed out ({timeout}s); PSD file was not generated')
            else:
                raise RuntimeError(f'Failed to generate PSD file: {output_file}')
        
    finally:
        # 清理临时文件
        for temp_file in [inpainted_file, mask_file, error_file]:
            if os.path.exists(temp_file):
                try:
                    os.unlink(temp_file)
                except Exception as e:
                    logger.warning(f"Failed to delete temporary file {temp_file}: {e}")
        
        # 如果不是verbose模式且不是script_only模式，删除JSX脚本
        if not verbose and not script_only and os.path.exists(jsx_file):
            try:
                os.unlink(jsx_file)
            except Exception as e:
                logger.warning(f"Failed to delete JSX script {jsx_file}: {e}")


def _normalize_photoshop_path(value) -> Optional[str]:
    """接受带引号的可执行文件路径或安装目录，并确认目标是文件。"""
    if not isinstance(value, str):
        return None
    path = value.strip()
    if len(path) >= 2 and path[0] == path[-1] and path[0] in ('"', "'"):
        path = path[1:-1]
    if not path:
        return None
    path = os.path.expanduser(os.path.expandvars(path))
    if platform.system() == "Windows" and os.path.isdir(path):
        path = os.path.join(path, "Photoshop.exe")
    return path if os.path.isfile(path) else None


def _find_photoshop_from_environment() -> Optional[str]:
    """检查进程环境及 Windows 已保存的变量，兼容启动后修改系统变量。"""
    value = os.getenv("PHOTOSHOP_PATH")
    if value:
        path = _normalize_photoshop_path(value)
        if path:
            logger.info(f"Found Photoshop via environment variable: {path}")
            return path
        logger.warning(f"The file specified by PHOTOSHOP_PATH does not exist: {value!r}")

    if platform.system() != "Windows":
        return None
    try:
        import winreg
    except ImportError:
        return None

    # os.environ 是进程启动时的快照，系统设置里刚保存的值可能尚未继承。
    for hkey, subkey, source in [
        (winreg.HKEY_CURRENT_USER, r"Environment", 'user environment variable'),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment", 'system environment variable'),
    ]:
        try:
            with winreg.OpenKey(hkey, subkey) as key:
                value, _ = winreg.QueryValueEx(key, "PHOTOSHOP_PATH")
            path = _normalize_photoshop_path(value)
            if path:
                logger.info(f"Found Photoshop via {source}: {path}")
                return path
            logger.warning(f"The file specified by {source} PHOTOSHOP_PATH does not exist: {value!r}")
        except OSError as e:
            logger.debug(f"Failed to read {source} PHOTOSHOP_PATH: {e}")
    return None


def find_photoshop_from_registry() -> Optional[str]:
    """
    从 Windows 注册表查找 Photoshop 安装路径
    
    Returns:
        Photoshop 可执行文件路径，如果未找到则返回 None
    """
    if platform.system() != "Windows":
        return None
    
    try:
        import winreg
    except ImportError:
        logger.warning("Cannot import winreg, skipping registry lookup")
        return None
    
    # App Paths 的默认值直接指向可执行文件，不受安装盘符限制。
    for hkey in [winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE]:
        for view in [winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY]:
            try:
                with winreg.OpenKey(
                    hkey, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Photoshop.exe",
                    0, winreg.KEY_READ | view,
                ) as key:
                    value, _ = winreg.QueryValueEx(key, "")
                ps_exe = _normalize_photoshop_path(value)
                if ps_exe:
                    logger.info(f"Found Photoshop via the App Paths registry: {ps_exe}")
                    return ps_exe
            except OSError:
                continue

    # 可能的注册表路径
    registry_paths = [
        # Photoshop CC 及更新版本
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Adobe\Photoshop"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Adobe\Photoshop"),
        # 32位程序在64位系统上的路径
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Adobe\Photoshop"),
    ]
    
    for hkey, subkey_path in registry_paths:
        try:
            # 打开 Photoshop 主键
            with winreg.OpenKey(hkey, subkey_path) as key:
                # 枚举所有版本子键
                i = 0
                versions = []
                while True:
                    try:
                        version_key = winreg.EnumKey(key, i)
                        versions.append(version_key)
                        i += 1
                    except OSError:
                        break
                
                # 按版本号降序排序（优先使用最新版本）
                versions.sort(reverse=True)
                
                # 尝试每个版本
                for version in versions:
                    try:
                        version_path = f"{subkey_path}\\{version}"
                        with winreg.OpenKey(hkey, version_path) as version_key:
                            # 尝试读取 ApplicationPath 或 InstallPath
                            for value_name in ["ApplicationPath", "InstallPath", "Path"]:
                                try:
                                    install_path, _ = winreg.QueryValueEx(version_key, value_name)
                                    ps_exe = _normalize_photoshop_path(install_path)
                                    if ps_exe:
                                        logger.info(f"Found Photoshop via the registry: {ps_exe}")
                                        return ps_exe
                                except FileNotFoundError:
                                    continue
                    except Exception as e:
                        logger.debug(f"Failed to read registry version {version}: {e}")
                        continue
        except FileNotFoundError:
            continue
        except Exception as e:
            logger.debug(f"Failed to read registry path {subkey_path}: {e}")
            continue
    
    return None


def find_photoshop_executable() -> Optional[str]:
    """
    查找 Photoshop 可执行文件路径
    
    查找顺序：
    1. 环境变量 PHOTOSHOP_PATH（含 Windows 当前保存的用户/系统变量）
    2. Windows 注册表（仅 Windows）
    3. 常见安装路径
    4. 遍历 Adobe 目录
    
    Returns:
        Photoshop 可执行文件的完整路径，如果未找到则返回 None
    """
    
    # 1. 优先使用环境变量
    ps_path = _find_photoshop_from_environment()
    if ps_path:
        return ps_path
    
    system = platform.system()
    
    if system == "Windows":
        # 2. 从注册表查找（最可靠）
        ps_path = find_photoshop_from_registry()
        if ps_path:
            return ps_path
        
        # 3. Windows 常见安装路径
        possible_paths = [
            r"C:\Program Files\Adobe\Adobe Photoshop 2024\Photoshop.exe",
            r"C:\Program Files\Adobe\Adobe Photoshop 2023\Photoshop.exe",
            r"C:\Program Files\Adobe\Adobe Photoshop 2022\Photoshop.exe",
            r"C:\Program Files\Adobe\Adobe Photoshop 2021\Photoshop.exe",
            r"C:\Program Files\Adobe\Adobe Photoshop CC 2019\Photoshop.exe",
            r"C:\Program Files\Adobe\Adobe Photoshop CC 2018\Photoshop.exe",
        ]
        
        # 也检查 Program Files (x86)
        program_files_x86 = os.getenv("ProgramFiles(x86)")
        if program_files_x86:
            for path in list(possible_paths):
                x86_path = path.replace(r"C:\Program Files", program_files_x86)
                possible_paths.append(x86_path)
        
        # 搜索所有可能的路径
        for path in possible_paths:
            if os.path.exists(path):
                logger.info(f"Found Photoshop in a common location: {path}")
                return path
        
        # 4. 遍历 Program Files 中的 Adobe 目录
        for program_files_var in ["ProgramFiles", "ProgramFiles(x86)"]:
            program_files = os.getenv(program_files_var)
            if not program_files:
                continue
            
            adobe_dir = os.path.join(program_files, "Adobe")
            if os.path.exists(adobe_dir):
                try:
                    folders = sorted(os.listdir(adobe_dir), reverse=True)  # 降序，优先新版本
                    for folder in folders:
                        if "Photoshop" in folder:
                            ps_exe = os.path.join(adobe_dir, folder, "Photoshop.exe")
                            if os.path.exists(ps_exe):
                                logger.info(f"Found Photoshop in the Adobe directory: {ps_exe}")
                                return ps_exe
                except Exception as e:
                    logger.debug(f"Failed to scan the Adobe directory: {e}")
    
    elif system == "Darwin":  # macOS
        possible_paths = [
            "/Applications/Adobe Photoshop 2024/Adobe Photoshop 2024.app/Contents/MacOS/Adobe Photoshop 2024",
            "/Applications/Adobe Photoshop 2023/Adobe Photoshop 2023.app/Contents/MacOS/Adobe Photoshop 2023",
            "/Applications/Adobe Photoshop 2022/Adobe Photoshop 2022.app/Contents/MacOS/Adobe Photoshop 2022",
            "/Applications/Adobe Photoshop 2021/Adobe Photoshop 2021.app/Contents/MacOS/Adobe Photoshop 2021",
            "/Applications/Adobe Photoshop CC 2019/Adobe Photoshop CC 2019.app/Contents/MacOS/Adobe Photoshop CC 2019",
        ]
        
        for path in possible_paths:
            if os.path.exists(path):
                logger.info(f"Found Photoshop in a common location: {path}")
                return path
    
    logger.warning("Photoshop installation not found")
    return None


def test_photoshop_installation() -> bool:
    """
    测试 Photoshop 是否已正确安装并可用
    
    Returns:
        如果 Photoshop 可用返回 True，否则返回 False
    """
    ps_exe = find_photoshop_executable()
    if not ps_exe:
        logger.error("Photoshop installation not found")
        return False
    
    logger.info(f"Found Photoshop: {ps_exe}")
    return True
