# v3.0.5 更新日志

发布日期：2026-12-27

## ✨ 新功能

### AMD ROCm 10.2 后端升级（支持 RDNA 3 / 3.5 / 4 与核显）
- Windows 与 Linux AMD 后端统一从 ROCm 7.2.1 升级至 **ROCm 10.2**（Windows 采用 PyTorch `2.15.0+rocm10.2.0`，从 AMD 官方 `whl-next` 索引按检测到的 GPU `gfx` 架构按需安装对应 `device-<gfx>` wheel；Linux 采用 PyTorch `2.16.0+rocm10.2`）。
- 支持硬件大幅扩展至 RDNA 4（RX 9060 / 9070 系列）、RDNA 3.5 APU（Strix Halo 8060S / Radeon 890M / 880M / 860M / 820M）与 RDNA 3（RX 7000 / PRO W7000 及 Radeon 780M / 760M / 740M 核显）；Windows 端前置要求更新为 **Windows 11 + AMD Adrenalin 26.11.2+ 驱动**。
- 发布便携包升级为 `manga-translator-rocm10.2-v3.0.5.7z.*`（内置消费级 RDNA 3 / 3.5 / 4 全架构目标）；安装与更新流程自动清理旧版 `rocm-sdk-devel`、`rocm-sdk-libraries-custom` 及残留 `torchaudio`。
- 默认启用 `TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL=1`（防止 RF-DETR 等模型回退 O(N²) Math SDPA 导致高分辨率显存暴涨 OOM）、`MIOPEN_FIND_MODE=FAST`（大幅缩短新分辨率冷编译耗时）与 `MIOPEN_LOG_LEVEL=3`（静默无害调优库告警），均支持通过环境变量或 `.env` 覆盖。

### `koharu_layout_highres` 漫画版面实例分割检测器
- 新增基于 RF-DETR Seg 2XL 的高分辨率漫画版面检测器 `koharu_layout_highres`，支持原图像素级字形拟合与防切字扩框、连体气泡凹口切弦与距离分水岭切缝、基于字形投影的多列横竖排方向校正与行/列数估算（适配 AI 断句）及倾斜文本旋转框估算。
- 复用自身气泡掩码与分镜排序，自动跳过 MangaLens、Kumiko 与 YOLO OBB 辅助检测；针对长条漫支持基于留白槽的分段切片与边缘感知 NMS，并接入 ModelScope 备用下载源及半精度/ROCm 兼容兜底。

### Hayai OCR 升级至 v2.7 Supernova
- 将 Hayai OCR 升级至 v2.7 Supernova 并统一选项名为 `hayai_ocr`（兼容旧配置键 `hayai_ocr_v2`），新增超大文本块自动分片识别，并在单框回退前主动释放批处理张量与异常栈避免显存残留（[#351](https://github.com/hgmzhn/manga-translator-ui/pull/351)）。

### 独立文本取色模块
- 将文本前景色/描边色估算从 OCR 解耦为独立模块（`ocr.text_color_mode`，位于高级设置），使本身不提供取色的 OCR 引擎也可稳定获取文字配色；修复切换推理设备时 48px 取色器未随目标设备重载的问题。

### 页级字号一致性与气泡外独立字体
- 新增可选排版开关「页级字号一致性」（`render.page_font_consistency`），统一整页气泡对白基准字号、保留大字标题与小字旁注差异并自动对齐连体气泡（[#366](https://github.com/hgmzhn/manga-translator-ui/pull/366)）。
- 新增「气泡外字体」（`render.outside_bubble_font_family`），支持为气泡外旁白、拟声词等区域单独指定渲染字体。

### 磨砂玻璃模糊修复器
- 新增磨砂玻璃模糊修复器（`frosted_glass`），支持自定义模糊半径，在保留背景色彩氛围的前提下柔和覆盖原文区域（[#290](https://github.com/hgmzhn/manga-translator-ui/pull/290)）。

### 编辑器透视编辑、富文本模糊与工具体验增强
- 新增文本框透视变形编辑与富文本模糊 / 渐变模糊样式（[#326](https://github.com/hgmzhn/manga-translator-ui/pull/326)）。
- 橡皮擦与画笔尺寸独立记忆，切换工具时自动保留各自笔刷大小（[#333](https://github.com/hgmzhn/manga-translator-ui/pull/333)）。
- 支持多选文本框批量复制粘贴，保持组内相对几何位置并支持单次撤销/重做（[#286](https://github.com/hgmzhn/manga-translator-ui/pull/286)）。

### 翻译页文件管理与实时翻译状态
- 新增文件夹列表与图片缩略图混合浏览、勾选/拖动框选与批量清除，并支持 `Ctrl+V` 直接粘贴文件与文件夹到待翻译列表（[#353](https://github.com/hgmzhn/manga-translator-ui/pull/353)）。
- 翻译进行中实时显示单页“已翻译”状态与译后缩略图，并同步刷新编辑器文件列表（[#336](https://github.com/hgmzhn/manga-translator-ui/pull/336)）。
- 支持按项目字体文件名搜索和展示字体（`render.display_font_filename`）；统一重构替换规则与富文本规则编辑器，新增全选切换与选中数量反馈（[#278](https://github.com/hgmzhn/manga-translator-ui/pull/278)、[#279](https://github.com/hgmzhn/manga-translator-ui/pull/279)）。

### 多语言与波斯语支持
- 新增动态语言包发现、切换语言后全量界面即时刷新及法语（`fr_FR`）界面翻译（[#349](https://github.com/hgmzhn/manga-translator-ui/pull/349)）。
- 新增波斯语目标语言支持，完整保留波斯语零宽不连字字符 ZWNJ（`U+200C`）并修复波斯语、阿拉伯语与拉丁文字混排时的双向显示顺序。

---

## 🐛 修复与改进

### macOS Apple Silicon (MPS) 稳定性
- 将 `metal` 依赖组升级至 PyTorch `2.15.0` / torchvision `0.29.2` 并串行化 MPS 模型加载，修复 macOS 上 `MetalShaderLibrary` 多线程竞态闪退问题。

### 图像修复与蒙版精炼
- 逐块修复改为按文本框合并并收敛至固定画布桶，优化裁窗规划与邻居掩码处理，并在尺寸变化时清理 CUDA cuFFT 与分配器缓存防止显存碎片暴涨（[#358](https://github.com/hgmzhn/manga-translator-ui/pull/358)）。
- 修复兜底/替换翻译模式下的蒙版过度膨胀问题，以及 `line_protect` 保护恢复区超出原始文字蒙版范围的问题。
- 气泡蒙版改为绑定至当前原图上下文，避免批量或并发处理时因缓存淘汰或内存复用导致蒙版错配。

### 文字检测与取色准确性
- 修复小气泡前背景色反转、实体符号块劫持主色、黑白灰度裁片描边偏色、非对称阴影缝隙及游离噪点干扰闭合轮廓取色等问题；整块框 48px 测色改用代表性单行子框减少失真。
- 解耦倾角估算与等效单页缩放以修复长条漫旋转检测与掩码过膨；修复错落笔画引发单行假倾斜；补全 `merge_gamma` / `merge_sigma` 参数透传，并优化单字方形 CJK 框在竖排页中的方向对齐。

### 排版、字体与渲染
- 小字号描边改用矢量路径描边提升边缘清晰度；未设置描边色时跳过竖排描边光栅化以减少开销。
- 优化智能气泡排版最大内接矩形搜索与气泡外文本回退换行；防止边缘擦边文本与极小碎片劫持页级字号，气泡蒙版裁切挤压时回退气泡中心；限制中文语义断句切分搜索空间避免极端长句 OOM。
- 默认竖排富文本旋转规则补充 ASCII 波浪号 `~` 与日文波浪号 `〜`；统一含逗号及下行字母的拉丁文横排行距（[#344](https://github.com/hgmzhn/manga-translator-ui/pull/344)）；修复横排行距与纵中横（TCY）间距随描边宽度增大的问题（[#282](https://github.com/hgmzhn/manga-translator-ui/pull/282)）。
- 统一排版方向选项（`auto`/`h`/`v`，兼容旧方案 `hr`/`vr`）、字号设置与富文本优先级，以及文本框渲染图层顺序。
- 修复日文字体列表重复与字重选中失效问题；在 Windows 非 ANSI 路径下回退 `addApplicationFontFromData` 加载字体。

### OCR 与翻译稳定性
- 修复 PaddleOCR 长对白横向压缩至 320 像素导致错字或漏字的问题（[#285](https://github.com/hgmzhn/manga-translator-ui/pull/285)）；修复三个本地模型预览循环漏解空格 token（[#368](https://github.com/hgmzhn/manga-translator-ui/pull/368)）。
- 修复 API OCR 遇到空白文本框无限重试及取消任务后继续重试的问题（[#337](https://github.com/hgmzhn/manga-translator-ui/issues/337)、[#361](https://github.com/hgmzhn/manga-translator-ui/pull/361)）；修复流式翻译增量中重复内容被丢弃（[#339](https://github.com/hgmzhn/manga-translator-ui/pull/339)）及 Sakura 重复检测 `UnboundLocalError`（[#322](https://github.com/hgmzhn/manga-translator-ui/pull/322)）。
- 保留源语言判定改为统一按文字体系识别并忽略 emoji 与特殊符号，修复全大写 `langid` 误判；修复导入原文（`load-text`）丢失编辑器白框及破坏性回写 JSON（[#291](https://github.com/hgmzhn/manga-translator-ui/pull/291)）。

### 桌面端 UI、编辑器与系统兼容
- 修复 `qfluentwidgets` `RoundMenu` 临时 `QFusionStyle` 悬空导致的 Windows 原生 `0xC0000005` 闪退、切换提示词偶发卡顿/闪退（[#360](https://github.com/hgmzhn/manga-translator-ui/pull/360)）及打开编辑器时 `InfoBar` 已删除对象崩溃（[#329](https://github.com/hgmzhn/manga-translator-ui/pull/329)）。
- 新增 Windows 崩溃后自动诊断与按需启用进程扩展点缓解策略（默认关闭以保证中文输入法正常，[#328](https://github.com/hgmzhn/manga-translator-ui/pull/328)）。
- 提升深色/黑色气泡上未选中文本框边框的视觉对比度；修复导入配置后主界面工作流模式与开始按钮不同步；修复切图保存与自动导出竞争及 Windows 文件替换冲突（[#346](https://github.com/hgmzhn/manga-translator-ui/pull/346)、[#348](https://github.com/hgmzhn/manga-translator-ui/pull/348)）。
- 修复触控板滚轮缩放比例、粘贴样式漏复制描边（[#320](https://github.com/hgmzhn/manga-translator-ui/pull/320)）、富文本数值跨零调整、跨平台「跟随系统」主题切换（[#284](https://github.com/hgmzhn/manga-translator-ui/issues/284)）及 Photoshop 非系统盘安装路径检测。
