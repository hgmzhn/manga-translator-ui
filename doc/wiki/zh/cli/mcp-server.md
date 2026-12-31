---
title: MCP / Agent 服务
description: 通过零额外依赖的标准 MCP stdio 服务接入外部多模态 Agent，完成检测、审框、精修、重修底图、翻译与离屏重渲
pageId: cli.mcp-server
lang: zh-CN
outline: [2, 4]
lastUpdated: true
---

# MCP / Agent 服务

Manga Translator UI 内置了无头页面与 AI 管线服务层（`manga_translator/agent_service.py`）和零额外依赖的标准 **MCP（Model Context Protocol）stdio 服务**（`manga_translator/mcp_server.py`），让外部多模态 Agent（Antigravity、Claude Code、Codex、Cursor 等）可以直接完成漫画检测、审框、翻译、精修、重修底图与离屏重渲闭环，并与桌面编辑器工程数据 100% 兼容。

仓库内同步提供精简版快速参考：`doc/MCP_SERVER.md`。

## 核心特性 {#features}

- **零额外依赖**：标准库实现 UTF-8 JSON-RPC 2.0 over stdio，OS 文件描述符级隔离 `stdout` 与 `stdin`，现有便携包与虚拟环境开箱即用。
- **按需显存、进度心跳与协作取消**：Phase 1（7 个工具）0 GPU 显存占用；Phase 2（4 个 AI 管线工具）串行执行，支持 MCP 标准 `notifications/progress` 逐页进度心跳、`notifications/cancelled` 协作式取消、`.env` 按修改时间热重载，以及 `unload_after=true` / `unload_models` 显式回收显存。
- **无损工程兼容**：完整保留 `mask_raw`、`mask_is_refined`、`detect_only`、`detect_*` 缓存、画笔/印章/贴片层与局部富文本样式，自动同步 `translation_map.json` 和 `last_export_dir`，永不覆写原图、`inpainted` 或 `editor_base`；未显式传 `output_dir` 且配置了 `last_output_path` 时，自动落盘到 `<last_output_path>/<源漫画目录名>`。
- **路径沙箱与只读注解**：支持 `--allowed-roots` / `MTU_MCP_ALLOWED_ROOTS` 将漫画与配置读写限制在指定目录内；所有工具均声明 MCP `ToolAnnotations`（只读工具标 `readOnlyHint=true`），预览图默认长边 ≤ 1600px JPEG 并支持局部裁剪放大。

## 快速接入 {#quick-start}

### 方式一：桌面端「关于」页一键复制（推荐）

1. 打开桌面软件左侧底部的 **「关于」** 页，找到 **「MCP / Agent 集成」** 卡片。
2. （可选）选择允许访问的漫画根目录（留空则不限制）。
3. 点击 **「复制 AI 安装引导词」**，直接发给 Antigravity / Claude Code / Cursor / Codex，让 AI 自动合并写入本机 MCP 配置文件（自动保留已有其他 MCP 配置）；或点击 **「复制 MCP 配置」** / **「预览配置」** 手动粘贴 `mcpServers` JSON。

> 启动所需的 Qt 离屏与 PyTorch / ROCm / MIOpen 默认环境变量会由 `manga_translator.mcp_server` 自动设置，生成的 JSON 仅保留 `PYTHONPATH`、`MANGA_TRANSLATOR_ENV_PATH` 与 `PYTHONUTF8`。

### 方式二：命令行生成配置

在项目根目录运行：

```bash
python -m manga_translator.mcp_server --print-config --allowed-roots "D:/manga"
```

将输出的 `mcpServers` JSON 粘贴到客户端配置中即可。MCP stdio 由客户端按需拉起，无需在桌面软件中常驻开启服务。

### 命令行参数与环境变量

| 参数 | 环境变量 | 说明 |
| --- | --- | --- |
| `--allowed-roots DIR [...]` | `MTU_MCP_ALLOWED_ROOTS`（按系统路径分隔符拼接） | 限制允许访问的根目录；未指定时不限制 |
| `--config PATH` | `MTU_MCP_CONFIG_PATH` | 默认使用的配置文件（默认自动读取 `config/config.json`） |
| `--output-dir DIR` | `MTU_MCP_OUTPUT_DIR` | 默认渲染输出目录 |
| `--log-level LEVEL` | — | `stderr` 日志级别（默认 `WARNING`） |
| `--print-config` | — | 打印客户端配置 JSON 并退出 |

## 可用工具（共 11 个） {#tools}

### Phase 1：精修、术语表、字体查询与秒级重渲（0 GPU 显存）

| 工具名 | 作用 |
| --- | --- |
| `list_pages` | 按自然页码顺序扫描目录，返回每页状态（`unprocessed` / `detected` / `translated`）、文本框数、蒙版/底图状态及路径。 |
| `get_book_texts` | 一次性导出整本精简文本视图（页码 + `#id` + 原文 + 译文 + `estimated_line_count`），适合整本称呼、术语与语气校对。 |
| `inspect_page` | 读取单页结构化区域详情，生成高对比度 `#0, #1, ...` 编号叠加 JPEG 预览；支持 `crop_region_id` / `crop_bbox` 局部放大与 `include_image_data=true` 内联预览。 |
| `edit_regions` | 原子批量增、删、改区域；改译文时对富文本做最小 diff 同步保留局部样式；新建区域自动估算合理初始字号，支持自动 `.bak` 备份。 |
| `rerender_page` | 复用已有 `inpainted` 底图及叠加层执行 Qt 离屏单页/批量重渲；支持回写字号与替换文本，并内置 `missing_fonts`、`missing_glyphs`、`overlapping_regions`、`low_contrast_regions` 等零显存诊断告警。 |
| `manage_glossary` | 列出、读取、新建或原子合并 `<app_dir>/dict/` 目录下的用户术语表与提示词（自动排除系统模板并防符号链接逃逸）。 |
| `list_fonts` | 按需搜索或列出项目 `fonts/` 目录下的字体文件（不含 OS 系统字体），返回文件名到精确 Qt `font_family` 的映射与当前配置的字体；支持 `query` 多关键词模糊过滤。 |

### Phase 2：分阶段 AI 管线与显存管理

| 工具名 | 作用 |
| --- | --- |
| `run_detect` | 执行「仅检测」（`detect_only`），将文本框与检测缓存写入 `_translations.json` 并生成编号叠加预览图，供审框删改。 |
| `run_translate_from_boxes` | 读取已审好的 `_translations.json` 文本框续跑 OCR → 取色 → 翻译 → 蒙版精炼 → 修复 → 渲染；传 `skip_translation=true` 时仅跑本地 OCR/取色/修图，交由多模态 Agent 接管译文与视觉 QA。 |
| `re_inpaint_page` | 删框、移框或补框后按当前区域重建蒙版并重修 `inpainted` 底图与 `mask_raw`，随后立即重渲；支持 `force_mask_region_ids` 强制按整框多边形覆写掩码清理残笔。 |
| `unload_models` | 显式卸载检测 / OCR / 修复 / 取色 / 超分 / 上色 / 翻译 / 气泡检测 / 语义断句模型并清理 PyTorch CUDA / ROCm 显存缓存。 |

## 典型工作流 {#typical-workflow}

1. **查看进度与术语表**：调用 `list_pages` 与 `manage_glossary(action="list")` 确认页面状态与术语表。
2. **检测与双向审框**：调用 `run_detect`（大批量建议每批 8–12 页），配合 `inspect_page` / `edit_regions` 删掉误检或不需要翻译的拟声词，并补全漏检对白框。
3. **翻译与修底图**：
   - 使用软件内置翻译器：`run_translate_from_boxes(skip_translation=false)`。
   - 使用外部多模态 Agent 视觉翻译：`run_translate_from_boxes(skip_translation=true)` → `edit_regions` 写入译文 → `rerender_page(auto_scale_font=true, apply_text_replacements=true)`。
4. **视觉质检与收尾**：根据 `rerender_page` 诊断结果和预览图微调排版或调用 `re_inpaint_page` 重修局部底图，完成后调用 `unload_models` 回收显存。
