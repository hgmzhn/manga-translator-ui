---
title: 仅检测
description: 仅执行文本区域检测并保存检测框到工程 JSON，跳过 OCR、翻译、修复与渲染，便于在编辑器中人工勘误后再继续翻译
pageId: workflows.detect-only
lang: zh-CN
outline: [2, 4]
lastUpdated: true
---

# 仅检测

当希望先批量跑完检测、在编辑器里集中增删或调整文本框（例如剔除误检的拟声词、补画漏检气泡、修正合并框），再统一消耗 OCR 与翻译 API 额度时，使用“仅检测”工作流。它只执行条件上色、条件超分、检测与文本行合并，把检测框与掩码缓存保存到工程 JSON，并跳过 OCR、翻译、蒙版细化、修复与渲染。

勘误完成后，可以直接在编辑器顶栏点击“继续翻译”，或在翻译页切换到[基于已有框翻译](./translate-from-boxes.md)完成后续流程。十一种工作流的整体边界见[输出目录与工作流](../desktop/translation/output-directory-and-workflow.md)，汇总表见[工作流矩阵](../reference/workflow-matrix.md)；编辑器中高可见度勘误框线见[显示、对比与排列](../desktop/editor/display-compare-and-arrange.md)，一键续翻入口见[编辑器工具栏与菜单](../desktop/editor/toolbar-and-menus.md)。

## 什么时候用

- 输入：主输入图片（与正常翻译相同的文件发现规则），不需要工程 JSON、TXT 或配对图等副文件前置。
- 执行阶段：条件上色（`colorizer.colorizer != none` 时）→ 条件超分（`upscale.upscale_ratio` 有值时）→ 文本检测 → 文本行合并 → 保存工程 JSON。
- 跳过阶段：OCR、文字取色、翻译、蒙版细化、图像修复、排版渲染，以及主输出图写入。
- API 校验：后端按当前工作流实际包含的阶段进行 API 校验；因此除非启用了 AI 上色器，否则“仅检测”不需要配置翻译、OCR 或渲染 API Key。
- 输出文件：每张图的工程 JSON（`manga_translator_work/json/<stem>_translations.json`），标记 `detect_only: true` 与 `skip_font_scaling: false`，并保存原始检测掩码缓存（若检测器原生支持，还会一并缓存气泡掩码与分镜框）；启用条件上色或超分时写编辑器底图。不生成主输出图，也不写入编辑器精炼蒙版（避免打开编辑器时自动触发修补）。
- 工作流字段：下拉框第 9 项，运行时写入 `cli.detect_only=true`；GUI 切换保证十个工作流布尔字段互斥。

## 运行这个流程

### 选择仅检测工作流

1. 打开翻译页，在“翻译流程模式：”下拉框中选择“仅检测”。
2. 页面标题变为“仅检测”，副标题显示提示：“提示：仅检测文本框并保存到 JSON，不执行 OCR、翻译、修复和渲染；可在编辑器中增删改框后，再使用“基于已有框翻译”完成后续流程”。
3. 开始按钮变为“开始检测”；添加图片或文件夹后点击即可启动。
4. 任务完成后会弹出确认框“检测完成，成功保存 N 个文件的检测框。是否在编辑器中打开以修正文本框？”，选择“是”即可直接进入编辑器校框。

在翻译页与编辑器右侧的文件列表中，通过“仅检测”生成的草稿页面会显示蓝色 **“已检测”** 状态点，与绿色“已翻译”和灰色“未翻译”区分开。进入编辑器查看“已检测”页面时，未选中文本框会自动以高可见度实线蓝框（极小框附加暖橙色外扩定位圈）绘制，方便肉眼查漏补缺。

## 处理顺序

### 处理阶段与输出

```mermaid
flowchart LR
    Input["主输入图片"] --> Pre["条件：上色 -> 超分"]
    Pre --> Detect["检测"]
    Detect --> HasLine{"检测到文字行?"}
    HasLine -->|否| Empty["保存空 regions 的 detect_only JSON"]
    HasLine -->|是| Merge["填入占位文本并执行文本行合并"]
    Merge --> Clean["清空占位文本并输出区域框"]
    Clean --> Save["写入工程 JSON（detect_only=true + 检测掩码缓存）"]
    Save -. "跳过" .-> Skip["OCR / 取色 / 翻译 / 蒙版细化 / 修复 / 渲染 / 主输出图"]
```

- 检测阶段若未检测到任何文字行，仍会写入空 `regions` 且带 `detect_only: true` 的工程 JSON，不会报错中断。
- 为了让文本行合并逻辑正常工作，阶段内部会为检测行临时填入占位文本，合并后再清空文本与译文字段，不锁定字号（`skip_font_scaling: false`），以便后续翻译时按实际译文重新排版。
- 原始检测笔画蒙版（以及原生支持气泡/分镜的检测器如 `koharu_layout_highres` 产出的气泡掩码与分镜框）会编码到独立缓存字段，供[基于已有框翻译](./translate-from-boxes.md)直接复用，而不会写入编辑器精炼蒙版。

### 与并发、批大小和互斥的关系

- `batch_concurrent` 不兼容：桌面控制层与核心都会按非并发处理。
- 单图批次：核心自动将该模式视为 `force_single_batch=true`（`batch_size=1`）并关闭高质量批量模式，保证每页检测与 JSON 写入稳定落盘。
- 批量管理隔离：批量管理页按“已翻译”范围筛选时会自动排除 `detect_only: true` 的仅检测草稿。

## 输入、输出与限制

- `cli.overwrite=false`：开始前检查每张图对应的工程 JSON 是否已存在；若已存在则跳过该图片，保留已有检测框或翻译数据。
- 在编辑器中调整“已检测”页面的文本框并保存时，会保留 `detect_only: true` 状态；只有执行了蒙版编辑保存或运行“基于已有框翻译”完成整页翻译后，才会清除 `detect_only` 标记并转为“已翻译”。
- 本模式只产生检测（以及已启用的条件上色/超分）的模型与显存成本，不产生 OCR、翻译 API、修复和渲染成本。

## 继续阅读 {#related-pages}

- 配套下一步：[基于已有框翻译](./translate-from-boxes.md) · [编辑器工具栏与菜单（继续翻译按钮）](../desktop/editor/toolbar-and-menus.md) · [编辑器布局与文件列表（已检测状态）](../desktop/editor/layout-and-file-list.md)
- 其它工作流：[正常翻译流程](./normal.md) · [仅修复](./inpaint-only.md) · [导出原文](./export-original.md) · [导出翻译](./export-translation.md) · [仅翻译（JSON）](./translate-json-only.md) · [导入翻译并渲染](./import-translation-and-render.md)
- 汇总索引：[工作流矩阵](../reference/workflow-matrix.md) · [输出目录与工作流](../desktop/translation/output-directory-and-workflow.md) · [模式专用工作流与模板对齐](../desktop/settings/mode-specific.md)
