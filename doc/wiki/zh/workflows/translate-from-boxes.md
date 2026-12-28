---
title: 基于已有框翻译
description: 读取工程 JSON 中已保存的文本框（跳过检测），依次执行 OCR、取色、翻译、蒙版细化、修复与渲染并输出成品图
pageId: workflows.translate-from-boxes
lang: zh-CN
outline: [2, 4]
lastUpdated: true
---

# 基于已有框翻译

当已经通过[仅检测](./detect-only.md)生成并在编辑器中人工校对好文本框（或在编辑器中手动绘制并保存了文本框），希望严格按这些框体直接完成 OCR、取色、翻译、去字与排版渲染时，使用“基于已有框翻译”工作流。它跳过文本检测，从既有工程 JSON 载入框体并继续执行完整后续流水线。

除了在翻译页下拉框中批量运行，也可以在编辑器顶栏直接点击 **“继续翻译”** 下拉按钮，一键翻译当前页或列表中的全部“已检测”页面（详见[编辑器工具栏与菜单](../desktop/editor/toolbar-and-menus.md)）。十一种工作流总览见[工作流矩阵](../reference/workflow-matrix.md)与[输出目录与工作流](../desktop/translation/output-directory-and-workflow.md)。

## 什么时候用

- 输入与前置：主输入图片，且每张图必须已存在工程 JSON（优先读取 `manga_translator_work/json/<stem>_translations.json`，兼容旧位置 `<图片目录>/<stem>_translations.json`）。缺少工程 JSON 时该图片明确失败，不会自动回退到检测阶段。
- 执行阶段：条件上色 → 条件超分 → 载入已有文本框与缓存掩码 → OCR → 文字取色 → 翻译 → 蒙版细化 → 修复 → 排版渲染。
- 跳过阶段：文本检测（`DETECT`）。若 JSON 中缓存了检测阶段保存的原始笔画蒙版、气泡掩码或分镜框，会在尺寸对齐后直接复用；对用户在编辑器中新增或扩大的自定义框，自动补充蒙版种子。
- 输出文件：主输出图、修复图（修复完成后）以及更新后的工程 JSON。当输入来自 `detect_only: true` 草稿时，即使未勾选 `cli.save_text`，翻译完成后也会强制回写工程 JSON 并清除 `detect_only` 标记，避免列表残留“已检测”状态。
- 工作流字段：下拉框第 10 项，运行时写入 `cli.translate_from_boxes=true`；GUI 切换保证十个工作流布尔字段互斥。

## 运行这个流程

### 方式一：在翻译页批量运行

1. 打开翻译页，在“翻译流程模式：”下拉框中选择“基于已有框翻译”。
2. 页面标题变为“基于已有框翻译”，副标题显示提示：“提示：读取已有 JSON 中的文本框（跳过检测），依次执行 OCR、翻译、修复和渲染”。
3. 开始按钮变为“基于已有框翻译”；添加已校好框的图片或文件夹后点击启动。
4. 完成后会弹出确认框询问是否在编辑器中打开结果。

### 方式二：在编辑器顶栏一键“继续翻译”

在编辑器中校完框后，无需切回翻译页改工作流模式，直接点击顶栏 **“继续翻译”** 下拉按钮：

- **翻译当前页（基于已有框）**：若当前页存在至少一个文本框，自动保存未落盘的修框改动（尚无工程 JSON 时也会先落盘），以 `force_overwrite=true` 对当前页执行“基于已有框翻译”。
- **翻译全部已检测页（N）**：先保存当前页未落盘改动，再收集编辑器文件列表中所有处于蓝色“已检测”状态的页面，按顺序批量执行“基于已有框翻译”。

执行期间按钮自动禁用并显示“翻译中...”，且不会改动翻译页原本选中的工作流模式。完成后，编辑器会自动热重载当前页与待刷新页面，右侧文件列表状态从蓝色“已检测”切换为绿色“已翻译”，并弹出完成提示。

## 处理顺序

### 处理阶段与输出

```mermaid
flowchart LR
    Input["主输入图片 + 已有工程 JSON"] --> Pre["条件：上色 -> 超分"]
    Pre --> Load["载入 JSON 文本框与掩码/气泡缓存（跳过检测）"]
    Load --> OCR["OCR 与文字取色"]
    OCR --> Trans["翻译（支持高质量批量模式）"]
    Trans --> Mask["蒙版细化（复用缓存 + 补全自定义新框）"]
    Mask --> Inpaint["图像修复"]
    Inpaint --> Render["排版渲染"]
    Render --> Out["主输出图 + 修复图 + 更新后的工程 JSON（清除 detect_only）"]
    Load -. "跳过" .-> Skip["文本检测"]
```

- 载入框体时，若用户在编辑器里手动改过框尺寸，后端会按新框体重新评估行分布并保留合理的字号上限；空译文草稿的默认全局字体不会误锁单框字体。
- 复用缓存的气泡掩码与分镜框时，会按当前工作图尺寸做对齐，确保条件上色或超分前后坐标一致。
- 与正常翻译一样支持高质量翻译批量模式（`supports_hq_batch=true`）以及跳过页上下文衔接（`context_eligible_on_skip=true`）。

### 与并发和互斥的关系

- `batch_concurrent` 不兼容：桌面控制层与核心都会按非并发处理。
- 多个工作流字段同时为 `true` 时，在 `resolve_workflow_mode()` 中 `translate_from_boxes` 优先级最高（索引 10）；GUI 切换始终保证十个字段互斥。

## 输入、输出与限制

- 缺失工程 JSON：翻译页直接运行且对应图片没有工程 JSON 时会抛出文件未找到错误（开启 `ignore_errors` 时记录为单图失败并继续后续文件），不会自动触发检测。
- `cli.overwrite=false`：在翻译页运行时按主输出图是否已存在决定是否跳过；在编辑器顶栏点击“继续翻译”时默认以 `force_overwrite=true` 覆盖刷新当前成品。
- 若在“仅检测”阶段开启了上色或超分，再运行“基于已有框翻译”时请保持一致的预处理设置，避免编辑器底图与本次工作图尺寸不一致。
- 本模式跳过检测模型，仍会产生 OCR、翻译 API、修复与渲染对应的模型、显存与 API 成本。

## 继续阅读 {#related-pages}

- 配套上一步：[仅检测](./detect-only.md)
- 编辑器一键入口与状态：[编辑器工具栏与菜单](../desktop/editor/toolbar-and-menus.md) · [编辑器布局与文件列表](../desktop/editor/layout-and-file-list.md)
- 其它工作流：[正常翻译流程](./normal.md) · [导入翻译并渲染](./import-translation-and-render.md) · [仅翻译（JSON）](./translate-json-only.md) · [仅修复](./inpaint-only.md)
- 汇总索引：[工作流矩阵](../reference/workflow-matrix.md) · [输出目录与工作流](../desktop/translation/output-directory-and-workflow.md) · [模式专用工作流与模板对齐](../desktop/settings/mode-specific.md)
