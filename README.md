# 图片批处理工具

Windows 图片批处理与相册管理工具：LUT 滤镜、AI 调色、人像增强、美颜液化、景深虚化、超分、证件照、本地相册与去重。相册和图片编辑是两个可独立安装、独立运行的程序。

当前版本：**v2.69**

## 界面预览

> 以下均为 Windows 10 / 11 实机运行截图，不是效果图。

| 图片编辑 · 主界面 | 相册 · 主界面 |
|:---:|:---:|
| <a href="assets/gallery/v258/card_02.jpg"><img src="assets/gallery/v258/card_02.jpg" width="420" alt="图片编辑主界面"></a> | <a href="assets/gallery/v258/card_03.jpg"><img src="assets/gallery/v258/card_03.jpg" width="420" alt="相册主界面"></a> |

| LUT 调色 | AI 工具箱 7 项 |
|:---:|:---:|
| <a href="assets/gallery/v258/card_10.jpg"><img src="assets/gallery/v258/card_10.jpg" width="420" alt="LUT 调色"></a> | <a href="assets/gallery/v258/card_14.jpg"><img src="assets/gallery/v258/card_14.jpg" width="420" alt="AI 工具箱"></a> |

| AI 清晰度 · 8 个模型 | 九套皮肤总览 |
|:---:|:---:|
| <a href="assets/gallery/v258/card_15.jpg"><img src="assets/gallery/v258/card_15.jpg" width="420" alt="AI 清晰度增强"></a> | <a href="assets/gallery/v258/card_21.jpg"><img src="assets/gallery/v258/card_21.jpg" width="420" alt="九套皮肤"></a> |

**[查看完整 22 张图文截图 →](SCREENSHOTS.md)**

v2.69 更新：

- 修正无图打开 AI LUT 工作台时结果区残留「正在分析…」旧文案的问题；现在无图时结果区明确显示「还没有源图」，不再让用户误以为正在生成。
- 其余入口位置、点击打开和生成逻辑与 v2.68 相同。

v2.68 更新：

- **AI LUT 工作台入口移到右侧「LUT」分页**：位于「LUT 参数」里、当前 LUT 下方，按钮宽度占满参数区；左侧滤镜列表不再保留重复入口。
- **修复未添加照片时点击无反应**：现在无论是否选中图片都会打开工作台；没有源图时显示「请先添加并选择一张照片」空状态，生成按钮置灰并提示先加照片，不再静默 return。
- 有源图时行为不变：仍然自动识别场景/人脸、生成 3 个候选、预览、套用和保存到「我的-LUT」。
- 同步调整 AI LUT 专项 QA：入口位置、点击打开、无图空状态、深/浅皮肤、自动/参考图/文字三种模式全部纳入回归。

v2.67 更新：

- 图片编辑「滤镜」LUT 标签下新增 **AI LUT 工作台**，三条路径都可直接生成 3 个候选：参考图 → LUT、当前图自动匹配、文字/随机方向。
- 生成流程不是把照片像素直接当滤镜：先做 ImageNet 场景分类 + YuNet 人脸检测 + 直方图/白平衡/饱和度分析，再生成保留构图的调色目标，用 4 次多项式 + ridge + 恒等先验拟合 33³ `.cube`。
- 参考图模式只迁移参考图的 Lab 统计与亮度 CDF，不复制参考图像素；自动保护肤色、高光和暗部，避免“换图”和脸色发灰。
- 文字/随机模式支持本地关键词方向，也可选用本地 FLUX.2 Klein 生成一张调色目标再提取色彩；FLUX 不可用或 6GB 显存不足时自动回退到本地色彩目标并给出提示。
- 每个候选显示预览、综合分、ΔE、高光裁切和肤色偏移；可一键套用，或复制到「我的-LUT」。生成文件写入 `luts/AI生成`，支持中文和空格路径。
- 自动质检为本地计算，不上传照片；不修改原有 LUT 树、搜索、参考图→LUT 和 LOG 模式逻辑。

v2.66 更新：

- 图片编辑「特效」分页新增三个彼此独立的合成菜单：**HDR 合成**、**堆栈降噪**、**对焦包围合成**。每个菜单单独选片、单独设置参数、单独预览和输出，三组素材互不干扰。
- HDR 合成：相位相关自动对齐 + OpenCV MergeMertens 曝光融合，带移动主体去鬼影（减少重影，不会凭空生成被遮挡的背景）和自适应黑白场/中间调；把同一机位的欠曝、正常、过曝照片合成一张，保留天空高光和暗部细节。
- 堆栈降噪：自动对齐后按张数选择抗差均值（5 张以上）、中位数（3–4 张）或平均值（2 张），用于压夜景、长焦和高 ISO 噪点；默认不做多余影调，避免干净素材被改色。
- 对焦包围合成：拉普拉斯清晰度权重 + 多频段金字塔融合，只转对焦环、不动机位拍摄的近景/远景照片，合成后远近都清晰。
- 三个菜单都提供一键自动、结果预览、「在编辑器打开」和「打开输出文件夹」；输出默认写到第一张照片同级的 `_合成` 子目录，支持中文和空格路径。
- 合成引擎为本地 Python/OpenCV，不上传照片、不依赖云端；属于成熟的多帧融合算法，不生成或补画不存在的细节。合成完成后可继续用编辑器现有的 AI 清晰度、色彩、人像等工具精修。

v2.65 更新：

- 相册大图详情页右侧信息栏支持鼠标滚轮切换：上滚上一张，下滚下一张；只在右侧栏区域生效，主图区域仍保持滚轮缩放、左键拖动和双击复位。
- 侧栏滚轮带 250ms 节流，避免触控板一次滑动连续跳过多张。

v2.64 更新：

- 相册顶部「文件夹」按钮改名为「文件目录」，并移到「按时间」左侧；只调整按钮位置和文字，不改变文件目录树的筛选逻辑。
- 删除相册顶部的「我的相册」按钮及其侧栏面板、手动相册管理代码，不再显示空的相册分组；相册筛选、收藏、评分和搜索逻辑保持不变。
- 文件夹数量很大时，文件目录树改为按层级懒加载：只有一个根目录时默认展开它，但只渲染顶层，继续展开某一层时才渲染它的直接子目录；单层超过 300 个目录时用「显示更多」分批追加，打开目录不再一次创建几万个 DOM 行。树结构和文件夹统计只构建一次并缓存，重复展开/折叠不重复遍历全部文件夹。
- 安装向导欢迎页去掉组件功能与版本介绍长文，只保留版本号和安装操作提示；组件勾选项精简为「相册」「图片编辑」；安装状态页和完成页保持原流程。

v2.63 更新：

- 修复上万文件大库扫描后只加载约 4500 项就停住的问题：扫描阶段已流式显示的条目与第一页重复时，不再误判为“全部加载完成”，会继续分页直到全部条目到齐。
- 大库扫描/人物分析/标签索引不再被逐张进度消息灌满界面：进度消息按 250ms 节流，12,000 项测试库中界面不再假死，人物分析期间仍能正常滚动和点击。
- 设置里的扫描控制、标签索引控制、人物识别控制各从 4 个按钮精简为 2 个：主按钮随状态显示「开始 / 暂停 / 继续」，副按钮在运行时显示「停止」、空闲或暂停时显示「重新」。原有开始、暂停、继续、重新消息和扫描逻辑不变。
- 安装完成页不再用一个勾选项同时拉起相册和图片编辑，改为两个独立勾选项且默认不勾选；桌面「相册」「图片编辑」快捷方式仍分别指向各自 exe，互不启动对方。

v2.62 更新：

- 修复相册底栏误显示图片编辑导出栏的问题：相册恢复整屏高度，底部只保留相册自己的状态栏；导出预览、格式、尺寸、画质、输出目录等编辑器控件不再出现在相册里。
- 相册提示改用自己的浮动提示条，不再写入被隐藏的编辑器状态栏；相册模式下编辑器快捷键（Ctrl+O、Ctrl+Shift+O、Ctrl+Enter、Delete、空格）全部隔离，避免误触隐藏的编辑器动作或误启动导出。

v2.61 更新：

- 相册去重默认只勾选“完全一致”的多余照片；同组里混有相似照片时，相似项默认不勾选，由用户自己判断。“全选多余”仍会包含相似组，并给出提示。
- 相册扫描改为每个新文件只读一次头部，同时解析 EXIF 与宽高；2424 张测试库冷扫描从约 869ms 降到约 537ms。
- 大图预览增加磁盘缓存：首次打开后台生成 1400px 预览，再次打开直接走 `preview.local` 缓存（测试从约 94ms 降到约 31ms）；预取相邻照片，切换上一张/下一张更快。缩略图请求去重、宽高查找改为 O(1)，清除缓存时一并清理预览缓存。
- 相册大库改为只渲染可视区附近的格子：2424 张不再一次创建 2424 个 DOM，滚动时按窗口替换；扫描过程中 UI 往返 p95 从约 93ms 降到约 9ms。缩略图请求超时或失败会自动回收并发位并补拉可视区，不会整片卡成占位图。

v2.60 更新：

- 图片编辑支持把图片或文件夹从资源管理器直接拖进窗口导入：拖入时全窗口显示提示，松开后自动导入并打开第一张新图；用 WebView2 的真实文件对象拿完整路径，RAW 与子文件夹一并支持。
- 相册大图查看支持鼠标滚轮以光标为中心缩放（100%–800%）、左键按住拖动画面、双击复位；缩放时左下角显示当前倍率，切换上一张/下一张或关闭大图自动复位。

v2.59 更新：

- 修复干净安装或卸载后重装时，相册与图片编辑皮肤不一致：安装包内两个模块的 `skin.txt` 默认值曾分别是 `aurora` 和 `dark`，共享皮肤文件被卸载器清理后，两个程序会各读各的默认值。安装器现在会统一两个模块的本地默认值，并在共享皮肤文件缺失或为空时补写 `dark`；用户已有的共享皮肤选择不会被覆盖。
- v2.58 的「我的相册」面板修复保持不变。

v2.58 更新：

- 修复相册「我的相册」面板：界面缺少 `#albAlbums` 容器，点击按钮只切换状态却看不到面板；相册独立版和图片编辑内置相册都已补回侧栏容器，新建/打开相册恢复可用。
- v2.57 的自定义排列修复保持不变。

v2.57 更新：

- 修复图片编辑右侧「自定义排列」：进入排序模式后自动收起各分类内容，只显示分类标题，11 个分类一屏可见，不再因为分类正文过长而拖不到后面的分类。
- 拖拽从 HTML5 Drag & Drop 改为 Pointer Events：分类左侧手柄加宽到 23px 并高亮，分类标题区域也可直接拖动；拖到列表边缘会自动滚动，并有上/下插入线提示。
- 保留原有五页分类、11 个可排序分类、localStorage 顺序持久化，以及「恢复默认」只影响当前分页的行为；直方图仍固定不参与排序。

v2.55 更新：

- 「AI 清晰度增强」从固定模型改为用户自选：保留 Real-ESRGAN、Swin2SR、轻量 3×，新增 SRFormer 4×、HAT-L 4×、HAT-S 4×、SwinIR-M 4× PSNR，以及 FLUX 扩散重绘（实验）。
- 新增的保真 Transformer 模型都按 ONNX 输入类型自动转 FP16 / FP32，分块 256、32 像素羽化；大图先缩到 600 万像素，避免 4× 输出撑爆内存。
- SRFormer / HAT-L 在 DirectML 上会出现局部 NaN，已用同块 Lanczos 填充；HAT-S / SwinIR 走 DML，SRFormer / HAT-L 走 CPU 确保正确。
- 扩散重绘调用现有本地 FLUX.2 Klein 低强度 img2img，仅作为实验入口；不是 DiffBIR / StableSR / SUPIR，不能保证建筑结构不变，速度慢。
- 默认模型改为「保真 · SRFormer 4×」，更偏向保留远景建筑结构；Real-ESRGAN / Swin2SR 仍保留但标注会编造/重画。

v2.52 更新：

- 「AI 清晰度增强」新增「极致 · Real-ESRGAN x4plus」模型，基于 DirectML 在 NVIDIA / AMD 集显上 GPU 推理，优先 GPU，失败自动回退 CPU。
- Real-ESRGAN 采用 512 像素分块和 32 像素羽化重叠，降低接缝；4× 结果降采样时使用 Lanczos，保留更多边缘细节。
- 旧轻量模型保留为「快速 · 轻量」，适合大图或没有可用 GPU 的机器；默认仍为「极致」。
- 保留 v2.51 的分类拖动排序、自定义顺序持久化，以及 AI 清晰度 2× / 4× / 自定义输出。

## 下载安装

安装包通过 GitHub Releases 发布：

**https://github.com/lqy072072/image-batch-tool/releases**

- Release 资产名：`image-batch-tool_v2.52_setup.exe`
- 本地构建名：`图片批处理工具_v2.52_安装包.exe`
- 大小：1,377,909,104 字节（约 1.28 GB）
- SHA256：`1C427B3827BCD3F2BBAD08F59109EE383FD6BBF9EA045306D78A32D425AFAFEB`

安装包已内置两个模块的 Python 运行时、AI/OCR 模型、DirectML 运行库和 LUT；生成式修图的大模型不预装，首次使用时在程序内下载。Real-ESRGAN 模型文件约 64 MB，随包内置，不需额外下载。

运行安装包后按向导选择「相册」和/或「图片编辑」，默认路径为 `D:\Program Files\图片批量处理工具`，只勾选一个也能正常安装运行。

## 仓库内容

源码仓库只保留维护和构建所需的代码与界面资源：

```text
WebViewApp.cs           C# 主程序（相册 / 图片编辑共用）
AppModule.cs            模块标识、版本、图标与配置目录
AlbumMeta.cs            相册元数据
Extras.cs               专业调整算法
Uninstaller.cs          卸载程序
album.html              相册前端
edit.html               图片编辑前端
dedup.html              去重窗口前端
ui.html                 旧版单程序前端（兼容保留）
skins/                  九套皮肤 CSS / 背景图
assets/                 界面预览图和地图依赖
ai/                     Python 图像处理与 AI 脚本
native/                 原生图像处理 C++ 源码
installer/Installer.cs  安装向导源码
```

以下大体积或非源码文件不再进入仓库，统一放在 Release 安装包或本机构建目录：

- `luts/`：内置 LUT 文件
- `ai/models/`：ONNX 模型
- `ai/ort_dml/`：DirectML 版 ONNX Runtime（仅安装包内置；源码模式缺少时自动回退 CPU）
- `webview2/`：WebView2 SDK
- `docs/`、`promo_*`：截图、宣传素材
- 历史测试报告、Release 文案、旧安装包哈希与快捷方式

## 编译

需要 .NET Framework 4.x 的 `csc.exe`，以及 WebView2 SDK 的 `Microsoft.Web.WebView2.Core.dll` / `Microsoft.Web.WebView2.WinForms.dll`。

```bat
C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe /platform:x64 /optimize+ /unsafe /nologo /d:ALBUM_BUILD /win32icon:相册.ico /out:"相册.exe" /r:System.dll /r:System.Core.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll /r:System.Web.Extensions.dll /r:Microsoft.Web.WebView2.Core.dll /r:Microsoft.Web.WebView2.WinForms.dll WebViewApp.cs AppModule.cs AlbumMeta.cs Extras.cs GlassMouseBridge.cs

C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe /platform:x64 /optimize+ /unsafe /nologo /d:EDIT_BUILD /win32icon:相册_编辑.ico /out:"图片编辑.exe" /r:System.dll /r:System.Core.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll /r:System.Web.Extensions.dll /r:Microsoft.Web.WebView2.Core.dll /r:Microsoft.Web.WebView2.WinForms.dll WebViewApp.cs AppModule.cs AlbumMeta.cs Extras.cs GlassMouseBridge.cs
```

安装程序与卸载程序：

```bat
C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe /platform:x64 /optimize+ /nologo /win32icon:app.ico /out:"安装程序.exe" /r:System.dll /r:System.Core.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll installer\Installer.cs

C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe /platform:x64 /optimize+ /nologo /win32icon:卸载.ico /out:"卸载图片批处理工具.exe" /r:System.dll /r:System.Core.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll Uninstaller.cs
```

> 源码仓库不包含 `luts/`、`ai/models/` 和 `webview2/`。需要从源码完整运行或重新打包时，请从 Release 安装包或本机构建目录补齐这些运行资源；仓库中的 `.gitignore` 已阻止它们再次被提交。

## 系统要求

- Windows 10 64 位或更高
- WebView2 Runtime
- 不需要单独安装 Python（安装包已嵌入运行时）
- 「极致 · Real-ESRGAN」优先使用 DirectML GPU；没有可用 GPU 时会自动回退 CPU，处理速度会明显变慢

## License

MIT
