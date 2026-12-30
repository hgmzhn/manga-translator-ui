# Manga Translator UI — MCP / Agent 工具层使用指南

本分支（`feat/mcp-agent`）为 Manga Translator UI 提供了**无头页面与 AI 管线服务层**（`manga_translator/agent_service.py`）、**零额外依赖的标准 MCP stdio 服务**（`manga_translator/mcp_server.py`），以及桌面端「关于」页的 **MCP / Agent 集成** 配置卡片，让外部多模态 Agent（Antigravity、Claude Code、Codex、Cursor 等）可以直接完成检测、审框、精修、重修底图、翻译与秒级重渲闭环，并与桌面编辑器 100% 兼容。

## 特性概览

- **零额外依赖**：标准库实现 UTF-8 JSON-RPC 2.0 over stdio（OS fd 级隔离 `stdout`，不受 `colorama` / `tqdm` / Qt / Windows 代码页干扰），现有虚拟环境开箱即用。
- **按需显存、进度心跳、协作式取消与配置热重载**：Phase 1（7 个工具）0 GPU 显存占用；Phase 2（4 个 AI 管线工具）强制串行执行，支持 MCP 标准 `notifications/progress` 逐页/分阶段进度心跳（客户端传 `_meta.progressToken` 时防大批量超时）、标准 `notifications/cancelled` 协作式取消（后台读线程实时接收取消信号与 `ping` 心跳，在当前步骤/页间隙安全中止并保留已完成页成果）、`.env` 按文件 `mtime` 自动热重载（桌面端改完 API Key 无需重启 MCP，且不覆盖外部显式注入的环境变量），以及 `unload_after=true` / `unload_models` 显式释放 GPU 显存（适配 780M 共享显存 / 8GB 显卡）。
- **无损工程兼容**：完整保留 `mask_raw`、`mask_is_refined`、`detect_only`、`detect_*` 缓存、`paint_overlay`、`stamp_overlay`、`paste_overlays`、局部富文本样式（`translation_rich`）与原文件缩进，改完自动维护 `translation_map.json` 和 `last_export_dir`，永不覆写原图 / `inpainted` / `editor_base`；未显式指定 `output_dir` 且配置了 `last_output_path` 时，自动落盘到 `<last_output_path>/<源漫画目录名>` 子目录（避免散落根目录，若 `last_output_path` 本身已同名则不重复拼接）。
- **路径沙箱**：支持通过 `--allowed-roots` 或环境变量 `MTU_MCP_ALLOWED_ROOTS` 将漫画与配置读写严格限制在指定目录内（防 `..` 越界与符号链接逃逸）；其中 `manage_glossary` 按设计限定在软件自身 `<app_dir>/dict/` 目录下管理用户术语表（自动排除 7 个系统内部模板且禁止符号链接），`list_fonts` 仅扫描软件 `<app_dir>/fonts/` 项目字体目录（不含 OS 系统字体），方便在开启 `--allowed-roots` 后仍能正常维护术语表与查字体。
- **标准工具注解与轻量视觉**：所有工具均带 MCP `ToolAnnotations`（只读工具标 `readOnlyHint=true`，便于客户端自动放行）；overlay 编号预览默认限制长边 1600px 并输出 JPEG（防止大分辨率纯白页触发客户端 PNG 解压炸弹拦截且省 Token）；`inspect_page` 支持 `crop_region_id` / `crop_bbox` 局部放大看清小字或核对溢字，内联预览默认使用白底 1280px JPEG（体积比 PNG 缩小 5~8 倍）。

## 快速接入

### 方式一：桌面端一键复制（推荐）
打开桌面软件左侧底部的 **「关于」** 页，在 **「MCP / Agent 集成」** 卡片中（可选）选择允许访问的漫画根目录：
- 点击 **「复制 AI 安装引导词」**，直接粘贴发给 Antigravity / Claude Code / Cursor / Codex，让 AI 自动合并写入本机 MCP 配置（自动保留已有其他 MCP 并在需要时转换为 TOML/`servers` 格式），并提示你刷新生效；
- 或点击 **「复制 MCP 配置」** / **「预览配置」**，手动将精简后的 `mcpServers` JSON 粘贴到客户端配置文件。

> 启动所需的 Qt 离屏与 PyTorch/ROCm/MIOpen 默认环境变量会由 `manga_translator.mcp_server` 自动设置，因此生成的 JSON 仅保留 `PYTHONPATH`、`MANGA_TRANSLATOR_ENV_PATH` 与 `PYTHONUTF8`。

### 方式二：命令行生成配置
在项目根目录运行：

```bash
python -m manga_translator.mcp_server --print-config --allowed-roots "D:/manga"
```

将输出的 `mcpServers` JSON 粘贴到 Antigravity / Claude Code / Cursor / Codex 的 MCP 配置文件中（MCP stdio 为客户端按需拉起，无需在桌面软件中常驻开启服务）。

### 命令行参数与环境变量

| 参数 | 环境变量 | 说明 |
| :--- | :--- | :--- |
| `--allowed-roots DIR [...]` | `MTU_MCP_ALLOWED_ROOTS`（按系统路径分隔符拼接） | 限制允许访问的根目录；未指定时不限制 |
| `--config PATH` | `MTU_MCP_CONFIG_PATH` | 默认使用的 MTU 配置文件（默认自动读取 `config/config.json`） |
| `--output-dir DIR` | `MTU_MCP_OUTPUT_DIR` | 默认渲染输出目录 |
| `--log-level LEVEL` | — | `stderr` 日志级别（默认 `WARNING`） |
| `--print-config` | — | 打印客户端配置 JSON 并退出 |

## 可用工具（共 11 个）

### Phase 1：精修、术语表、字体查询与秒级重渲（0 GPU 显存）
| 工具名 | 作用 |
| :--- | :--- |
| `list_pages` | 按自然页码顺序扫描目录，返回每页状态（`unprocessed` / `detected` / `translated`）、文本框数、蒙版/底图状态及路径（支持直接指向含 `translation_map.json` 的输出目录）。 |
| `get_book_texts` | 一次性导出整本精简文本视图（页码 + `#id` + 原文 + `\n` 译文 + `estimated_line_count`），极省 Token，适合整本称呼/术语/语气校对。 |
| `inspect_page` | 读取单页结构化区域详情，并在 `manga_translator_work/mcp_previews/` 自动生成长边 ≤ 1600px 的高对比度 `#0, #1, ...` 编号叠加 JPEG 预览图；支持 `crop_region_id` / `crop_bbox` 局部裁剪放大（长边 1280px，看清极小字/注音/气泡溢字）以及 `include_image_data=true` 内联返回轻量 JPEG。 |
| `edit_regions` | 原子批量增、删、改区域（`region_id` 统一按批前索引计算）；改译文时对富文本做最小 diff 同步以保留未改动字的样式/Ruby/纵中横；新建区域按框尺寸与纵横比自动估算合理初始字号（上限 240px）；支持简化 `bbox`、`#RRGGBB` / `[r,g,b]` 颜色、`replace_text` 及自动 `.bak` 备份。 |
| `rerender_page` | 复用已有 `inpainted` 底图及画笔/印章/贴片层执行 Qt 离屏秒级重渲，像素与桌面编辑器一致；支持单页（`image_path`）或批量多页（`image_paths`，一次出完多页并返回精简汇总及仅包含告警/报错页的 `issue_pages` 清单）。未传 `output_dir` 且配置了 `last_output_path` 时自动落盘到 `<last_output_path>/<源漫画目录名>`；当 `auto_scale_font=true` 或 `apply_text_replacements=true` 时自动把算出的字号、气泡渲染框、替换文本与富文本样式无损回写 `_translations.json`（与桌面编辑器和后续局部重渲完全同步），并同步更新 `translation_map.json` 与 `last_export_dir`；若配置的主字体/框外字体或区域字体缺失、缺字、重框或对比度过低，会在返回结果中通过 `missing_fonts`、`missing_glyphs`、`overlapping_regions`、`low_contrast_regions` 与 `warnings` 明确告警。 |
| `manage_glossary` | 列出（`list`）、读取（`read`）、新建（`create`）或原子合并（`merge`）`<app_dir>/dict/` 目录下的用户提示词与术语表（`.yaml` / `.yml` / `.json`，自动排除系统内部模板并防路径逃逸/符号链接），让外部 Agent 直接复用 `system_prompt` 翻译规范与术语表并在翻译后自动沉淀新词。 |
| `list_fonts` | 按需搜索或列出项目 `fonts/` 目录下的字体文件（不含 OS 系统字体），返回文件名到精确 Qt `font_family` 的映射以及当前配置的 `configured_fonts`（主字体 + 框外字体）；支持 `query` 多关键词模糊过滤（同时匹配文件名与 `font_family`）。常规翻译与 QA 默认只使用用户已配置的 `font_family` / `outside_bubble_font_family`，仅在用户明确要求浏览或更换其他项目字体时调用。 |

### Phase 2：分阶段 AI 管线与显存管理
| 工具名 | 作用 |
| :--- | :--- |
| `run_detect` | 执行 `仅检测`（`detect_only`），将文本框与检测缓存写入 `_translations.json` 并自动生成 `#0, #1, ...` 编号叠加 JPEG 预览图，供 Agent 审框并删掉拟声词/误检框（大批量建议每批 8–12 页防超时）。 |
| `run_translate_from_boxes` | 跳过检测，直接读取已审好的 `_translations.json` 文本框，续跑 OCR → 取色 → 翻译 → 蒙版精炼 → 修复 → 渲染。支持 `skip_translation=true`：跳过外部翻译 API 与占位渲染，仅跑本地 OCR / 取色 / 蒙版精炼 / 底图修复（不向输出目录写空白图、不误标 `skip_text_replacements`，完整保留 `detect_bubble_mask` 并返回 `render_hints` 告知 `disable_auto_wrap`、`layout_mode` 以及已配置的 `font_family` / `outside_bubble_font_family` 供视觉 QA 按原图笔触切换），随后由多模态 Agent 按各框 `estimated_line_count` 仅写入 `translation`（不覆盖原生对齐/字号）并调用 `rerender_page(auto_scale_font=true, apply_text_replacements=true)` 出图并回写最终排版。 |
| `re_inpaint_page` | 在删框、移框或补框后，按当前 JSON 区域重建修复蒙版（删掉的框恢复原画、新增的框补齐掩码），重跑 LaMa / 已配修复模型更新 `inpainted` 底图与 `mask_raw`，并立即重渲成图；支持 `force_mask_region_ids` 对指定扩框/补框区域强制按整框多边形重填掩码（绕过气泡掩码裁切限制，彻底清理气泡外或边缘残留笔画）。 |
| `unload_models` | 显式卸载检测 / OCR / 修复 / 取色 / 超分 / 上色 / 翻译 / 气泡检测 / 语义断句（`linebreak`）模型并清理 PyTorch CUDA/ROCm 缓存，回收 GPU 显存。 |

## 复用给内置 Agent

`manga_translator/agent_service.py` 导出的 `AGENT_TOOL_DEFINITIONS`、`get_openai_tool_definitions()` 与 `AgentPageService.call_tool(name, arguments)` 不绑定 MCP 传输层，后续可直接复用给软件内置 OpenAI / Gemini Function Calling Agent。
