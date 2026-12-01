# 收货小助手 桌面版

桌面版由 WPF 宿主 `Receiving.Native.exe` 和本地 Python 业务服务
`backend/Receiving.Service.exe` 组成。宿主负责监控浮窗、扫码自动录像、录像索引和
WebView2 工作区；Python 服务负责聚水潭业务、SQLite 数据、PDA 和导出。

## 关键默认行为

- 首次启动默认打开监控浮窗。
- 首次启动默认启用“扫描物流单号自动录像”。
- 用户在设置中明确关闭后，开关会原子写入 `native-settings.json`，关闭软件再打开仍保持关闭。
- 旧配置缺少这两个开关时会按默认开启迁移；损坏配置会保留原文件并保护性关闭录像。
- 未配置磁盘预警 GB 和停止 GB 时不会开始录像，也不会自动填入阈值。
- 单段录像上限（设置 → 视频举证 → 单段录像上限）：时长（分钟，0～1440）和大小（GB，可带两位小数，如 0.5、1.5；0 或 0.01～1024），默认都是 0 = 不限制，旧配置缺少这两项时按 0 处理；早先按 MB 保存的配置读取时自动换算为 GB（字节数不变，再次保存只写 GB）。仅启用时长上限时，同一 FFmpeg 进程使用 segment muxer 持续采集并自动写入不同 MP4，切段对齐下一视频帧。启用大小上限（包括同时设置时长）时，FFmpeg 仍只运行一个设备采集和编码进程，把独立 H.264 GOP 的 fragmented MP4 通过本机回环连接流给分段器；录像、相机、叠字和预览不会在分段边界重启，旧段在有界后台队列中重封装、核验并写入索引。大小和时长同时配置时，第一项达到后在下一个独立 GOP 边界切段，大小阈值最多多写一个约 0.2 秒 GOP，实际字节超出取决于分辨率和画面码率。各 MP4 独立可解码，继承物流号、备注及售后保护。索引保留本段时长、采集时间戳、局部回放时间和扫码定位；仅时长段继续使用采集时间轴缺失检测及回放缺失提示。FFmpeg/磁盘故障、崩溃或突然断电可能留下尚未核验的 MP4 或临时 remux 文件；此类文件保留诊断且不会假报 saved，清理前应先检查。
- 快递单登记（express.html，录像来源“快递单”）：扫物流单号即开始 / 切换录像，与无采购单收货同一路径；改正在录像的单号同样弹窗询问；录像归档到“快递单_登记+批次号”目录，叠字“采购：快递单登记（不关联采购单）”。
- 修改物流单号（改单号）不再停录：若改的正是正在录像的物流单，业务界面弹窗询问“是否按新单号重新录制？”。选“是”：保存当前片段并按新单号开始新片段（与切换单号同一路径）；选“否”：当前录像原样继续，不中断，文件名、叠字和索引里的物流号保持原单号（商品与数量叠字照常更新）；若该片段随后达到单段上限，仍以原单号自动续录。改其他物流单不影响当前录像；已手动结束录像时改单号不会擅自开录，只更新“继续本单新一段”使用的单号。
- 30 秒测试录像只能由用户明确点击，启动软件不会主动访问摄像头。

## 本地运行

需要 Windows、.NET 10 SDK、Python 3.11、WebView2 和 FFmpeg/ffprobe。

```powershell
dotnet run --project desktop/src/Receiving.Native.csproj
```

宿主会在同目录查找 `backend/Receiving.Service.exe`。源码运行时，Python 服务可由
`desktop/backend/app/native_entry.py` 启动，或先完成下面的便携包构建后直接运行包内程序。

## 本地构建便携包

在仓库根目录执行：

```powershell
powershell -ExecutionPolicy Bypass -File desktop/build-windows.ps1
```

脚本会依次执行：

1. Python `compileall`。
2. 12 项 Python 回归。
3. 构建并运行 `RecorderRegression` 核心录像回归。
4. `dotnet publish` 自包含 WPF 宿主。
5. PyInstaller 构建 `backend/Receiving.Service.exe`。
6. 组装 `desktop/dist/portable`、生成 ZIP 和 SHA256。
7. 启动包内后端，调用健康检查并安全关闭。

只构建、不跑测试：

```powershell
powershell -ExecutionPolicy Bypass -File desktop/build-windows.ps1 -SkipTests
```

执行真实 FFmpeg 合成源录像测试，验证 30 秒录制、文件增长、帧率、分辨率、逐帧解码和
跨时间画面变化；`--continuous` 另验证时长及大小上限下的单进程采集：

```powershell
powershell -ExecutionPolicy Bypass -File desktop/build-windows.ps1 -SkipTests -RunSynthetic
```

`-RunSynthetic` 需要 `SYNTH_FFMPEG`、`SYNTH_FFPROBE`，或 PATH 中可用的
`ffmpeg.exe`、`ffprobe.exe`。该测试使用 lavfi 合成画面，不访问真实摄像头。

### 现场设备发版验收与随包版本

候选版本的设备验收从 [现场设备发版验收记录模板](installer/docs/现场设备发版验收记录.md) 进入。
便携包、离线完整包和升级包都会携带生成后的模板，随包 `先读我.html` 和 `使用说明.md` 均有入口。
每个候选包及设备 / 驱动组合复制一份，记录版本、包名与 SHA256、型号、相机跨两次切段的时间码、
扫码枪连扫的初始与最终实收、PDA 重连前后的请求号和状态及最终件数。模板默认“未执行”，现场人员填写并附证据后才形成实测记录。

四个构建脚本的默认版本由 `src/Receiving.Native.csproj` 的 `<Version>` 读取；
显式 `-Version` 与项目不一致会在组装前报错。`package-docs.ps1` 用该版本生成首页、使用说明、
验收模板、运行依赖说明及文件名示例，保留源码模板不变；生成后回读校验，便携包验收还会独立复核文档与 `BUILD-INFO.txt`。
离线和升级构建会先核对输入便携包的文档及版本，避免把旧包标成新版本。

只预览随包文档或验证现有 payload，无需安装、不启动业务服务：

```powershell
# 输出到仓库内的专用构建目录；不安装、不连接 ERP
powershell -ExecutionPolicy Bypass -File desktop/package-docs.ps1 -OutputRoot desktop/build/docs-preview -PackageKind Portable
# 只读核对实际便携 payload；离线 / 升级可改 PackageKind 为 Offline / Upgrade
powershell -ExecutionPolicy Bypass -File desktop/package-docs.ps1 -OutputRoot desktop/dist/portable -PackageKind Portable -VerifyOnly
# 隔离的文档生成、版本漂移与打包回归（不运行安装卸载验收）
python desktop/tests/release_docs_test.py
```

## 产物

- `desktop/dist/portable/Receiving.Native.exe`
- `desktop/dist/portable/backend/Receiving.Service.exe`
- `desktop/dist/jst-batch-inbound-desktop-4.1.8-win-x64.zip`
- `desktop/dist/SHA256SUMS.txt`

便携 ZIP（约 86 MiB）不内置 FFmpeg/WebView2 payload，适合已联网或已装好依赖的机器。
首次启动若缺少依赖，现有检查窗口会调用 Windows `winget` 安装；断网电脑可先运行下面的
“运行依赖安装程序”。

便携版查找依赖的顺序：

- FFmpeg/ffprobe：程序旁 `runtime\ffmpeg` → 运行依赖安装程序装的
  `%LOCALAPPDATA%\ReceivingAssistant\runtime\ffmpeg` → `native-settings.json` 里保存的路径 →
  WinGet Links → PATH。
- WebView2：程序旁 `runtime\webview2` → `%LOCALAPPDATA%\ReceivingAssistant\runtime\webview2`
  （须含 `msedgewebview2.exe`）→ 系统 Evergreen 运行时。

安装版（存在 `installed-mode.txt`）按组件先用安装目录自带的 `runtime\`；没有自带时（用升级安装程序
装在只有运行依赖的电脑上）改用上面的共享目录。安装版从不查 `native-settings.json` 的路径、WinGet、PATH
或系统 Evergreen 运行时。离线完整安装版自带 `runtime\`，行为不变。

## 运行依赖安装程序

与便携 ZIP 配套的独立安装程序：`便携 ZIP + 运行依赖安装程序` 是离线完整安装包之外的另一种离线方案。
它使用与离线完整安装包相同、经 SHA256 校验的 WebView2 固定运行时 CAB 和 FFmpeg full build，
按当前用户（无需管理员）安装到：

- `%LOCALAPPDATA%\ReceivingAssistant\runtime\ffmpeg`（ffmpeg.exe、ffprobe.exe、LICENSE、README.txt，及共享构建需要的 DLL）
- `%LOCALAPPDATA%\ReceivingAssistant\runtime\webview2`（并按微软要求为 AppContainer 授予读取/执行权限）

在“应用和功能”里单独显示为“收货小助手运行依赖”，可单独卸载；升级时先清空这两个目录。
安装、升级、卸载都不会触碰业务数据目录 `%LOCALAPPDATA%\ReceivingAssistant\v3`。
检测到小助手正在使用这些组件（如正在录像）时会拒绝安装 / 卸载，请先正常退出小助手。

```powershell
powershell -ExecutionPolicy Bypass -File desktop/build-deps-windows.ps1 `
  -WebView2Cab   <Microsoft.WebView2.FixedVersionRuntime.*.x64.cab> `
  -WebView2CabSha256 <cab 的 SHA256> `
  -FfmpegArchive <ffmpeg-*-full_build.zip 或 .7z> `
  -FfmpegArchiveSha256 <压缩包 SHA256> `
  -InnoCompiler  <Inno Setup 6 的 ISCC.exe>
```

同样支持 `-FfmpegBuildDir`。产物为
`desktop/dist/deps-installer/收货小助手-<版本>-运行依赖安装程序.exe`（工作流传
`-InstallerName ReceivingAssistant-Deps-<版本>-Setup` 得到 ASCII 文件名），哈希追加到
`desktop/dist/SHA256SUMS.txt`。它不依赖便携包，也不会动 `desktop/dist/installer`，可以在离线完整安装包之后构建。

安装级验收（静默安装、与 payload 哈希比对、`ffmpeg -version` / `ffprobe -version`、WebView2 ACL、
便携版在只留 System32 的 PATH 下 `--dependency-check` 必须从共享目录解析到 FFmpeg 与 WebView2、
重装清理残留、静默卸载并确认移除、业务数据目录不变）：

```powershell
powershell -ExecutionPolicy Bypass -File desktop/verify-deps-installer.ps1 `
  -Installer desktop/dist/deps-installer/收货小助手-4.1.8-运行依赖安装程序.exe `
  -PayloadRoot desktop/dist/deps-payload `
  -PortableRoot desktop/dist/portable
```

报告写入 `desktop/build/verify-deps/deps-installer-report.json`。注意：验收会真实安装到当前用户的
`%LOCALAPPDATA%\ReceivingAssistant\runtime`，若本机已装运行依赖会拒绝执行。

## 完整离线安装程序

面向内网或无法联网的收货电脑，构建一个自带全部运行时的单文件安装程序（约 500 MiB）：

```powershell
powershell -ExecutionPolicy Bypass -File desktop/build-windows.ps1 -SkipTests
powershell -ExecutionPolicy Bypass -File desktop/build-offline-windows.ps1 `
  -WebView2Cab   <Microsoft.WebView2.FixedVersionRuntime.*.x64.cab> `
  -WebView2CabSha256 <cab 的 SHA256> `
  -FfmpegArchive <ffmpeg-*-full_build.zip 或 .7z> `
  -FfmpegArchiveSha256 <压缩包 SHA256> `
  -InnoCompiler  <Inno Setup 6 的 ISCC.exe>
```

已在本机解压好 FFmpeg 时，可改用 `-FfmpegBuildDir <含 bin\ffmpeg.exe 的目录>`，跳过压缩包解压。

安装程序默认沿用中文文件名。GitHub Release 上传会丢弃文件名里的非 ASCII 字符，因此
工作流额外传 `-InstallerName ReceivingAssistant-4.1.8-Offline-Setup`，让发布产物使用 ASCII
文件名，再通过 Release 的 asset label 显示中文名。本机构建不传该参数即保持中文文件名。

离线安装程序会把 `.NET 自包含宿主 + Python 后端 + FFmpeg/ffprobe + WebView2 固定运行时`
一起打进安装包，安装与启动都无需联网下载这些依赖（ERP 业务仍需要网络）。安装完成后会为
`runtime\webview2` 授予 AppContainer 读取/执行权限（`S-1-15-2-1` / `S-1-15-2-2`），
否则 Windows 10 上 WebView2 渲染进程无法加载、业务界面可能闪退；覆盖升级重建该目录后也会重新授权。
它会写入 `installed-mode.txt`，程序据此把业务数据放到 `%LOCALAPPDATA%\ReceivingAssistant\v3`，
卸载默认保留，不覆盖旧数据。

构建脚本会校验两个依赖的 SHA256、组装 `desktop/dist/offline-payload`、用 Inno Setup 编译出
`desktop/dist/installer/收货小助手-<版本>-离线完整安装程序.exe`，并把它的哈希追加到
`desktop/dist/SHA256SUMS.txt`。

## 升级安装程序

给已经装过离线完整安装程序或运行依赖安装程序的电脑用的精简安装包（约 75 MiB）。它和离线完整
安装程序是同一份 `installer/offline_setup.iss`，加 `/DUpgradeOnly` 编译：AppId、安装目录、
卸载程序和数据目录都相同，载荷是便携包 + `installed-mode.txt` + 说明文档，不带 `runtime\`。

```powershell
# 先按上一节构建离线安装程序（升级安装程序固定的组件取自 dist\offline-payload\runtime）
powershell -ExecutionPolicy Bypass -File desktop/build-upgrade-windows.ps1 `
  -InnoCompiler <Inno Setup 6 的 ISCC.exe>
```

- 构建脚本算出 `msedgewebview2.exe`、`ffmpeg.exe`、`ffprobe.exe` 的 SHA256，编进安装程序，
  并写 `desktop/dist/runtime-requirements.json`；CI 把它作为 HTML 注释写进 Release 说明，
  供自动更新判断。
- 安装前按程序实际查找顺序（安装目录 `runtime\` 优先，否则共享目录）核对这三个文件。缺失或
  不一致就拒绝安装，提示改用离线完整安装程序，不做任何改动（启动时检查一次，确定安装目录后
  在 PrepareToInstall 再查一次）。
- `[InstallDelete]` 只清理旧的 `backend\_internal`，不删 `runtime\webview2`；也不再跑 icacls。
- 安装版数据目录 `v3` 里还没有数据时，显示“便携版数据”页：可选中便携版文件夹，安装后由
  `Receiving.Native.exe --import-portable <文件夹> --report <json>`（`desktop/src/PortableImport.cs`）
  复制数据。规则：只复制不移动；便携版在运行、有未完成的恢复、安装版已有数据时拒绝；先复制到
  `v3\.portable-import-*` 暂存目录并逐个 SHA256 校验，再移到位；跳过 `data\updates` 下载缓存和
  连接/实例文件；录像不复制，默认录像目录（`<便携版>\录像`）写进设置继续使用；留下
  `v3\portable-import.json` 记录。静默安装用 `/PORTABLEDATA="<文件夹>"`。
- 验收脚本 `desktop/verify-upgrade-installer.ps1` 在 CI 上跑三种情况：都没装时拒绝；装了离线完整版时
  组件被改动拒绝、原地升级保留 `runtime\` 和数据、卸载清理干净；装了运行依赖时安装、导入便携版数据、
  重复导入拒绝、`/PURGEDATA` 卸载不碰共享组件和便携版文件夹。

### 卸载

开始菜单有“卸载收货小助手”（指向 `{app}\unins000.exe`）。交互卸载先显示数据选项窗口：

| 选项 | 行为 |
| --- | --- |
| 保留全部数据（默认） | 只删程序，与以前一致 |
| 自定义 | 勾选要保留的类别，未勾选的删除；只有本机存在的类别可勾选，并显示占用空间 |
| 完全卸载 | 二次确认（列出将删除的路径与大小、建议先备份录像）后删除整个 v3 目录和安装目录内的导出 |

数据类别与路径（`v3` = `%LOCALAPPDATA%\ReceivingAssistant\v3`，`{app}` = 安装目录）：

| 类别 | 路径 |
| --- | --- |
| 收货数据库与自动备份 | `v3\data\*.db*`（jst / catalog / unplanned / purchase_watch / joint_receipts / learned_codes / operation_log，含 -wal/-shm）、`v3\data\backups`、`v3\service-exit-warning.txt` |
| 录像文件 | `v3\录像`（含 `video-associations.json`）；设置里改到 v3 内其他目录时一并处理 |
| 导出文件 | `{app}\backend\导出`（打包后端把导出写在 exe 旁） |
| 本机设置与登录记忆 | `v3\native-settings.json`、`v3\data\login-session.dpapi`（DPAPI 保持登录）、`v3\data\edge-login`、`v3\data\pda-private`（PDA 配对证书）、`v3\data\remote-access`（远程管理页开关、管理员密码哈希、TLS 证书与私钥） |
| 缓存与日志 | `v3\webview-profile`、`v3\video-cues`、`v3\library-player`（录像库内置播放器页面，打开时重建）、`v3\native-errors.log`、`v3\data\logs`、`v3\data\report-clipboard`、连接/实例文件、`{app}\backend\data`（diag.log） |

删除只在 `v3` 与 `{app}` 内进行；`%LOCALAPPDATA%\ReceivingAssistant\runtime`（运行依赖安装程序）
永远不动，录像目录改到 v3 之外时也不会删除。

远程管理页通过 netsh 添加的入站放行规则（名称 `收货小助手远程管理页 TCP <端口>`）无论保留哪些数据，卸载时都会删除：
卸载程序已提权时直接删除；交互卸载未提权时先提示，再请求一次管理员权限（拒绝则提示到“高级安全 Windows Defender 防火墙”手动删除）；
未提权的静默卸载只在日志里记录手动删除命令。

小助手仍在运行时（WMI 查到可执行文件位于 `{app}` 内的进程，或 `Local\ReceivingAssistantInstalled` /
`Local\ReceivingAssistantService` 互斥体被占用），卸载程序列出进程并提供“强制结束并继续卸载 / 取消”，
提示可能中断 ERP 写入、未保存录像会丢失。确认后在标准“确定要卸载”之后用 `taskkill /F /PID …`
逐个结束 `{app}` 内的进程（不带 `/T`，不波及用户另外打开的程序），确认进程退出、互斥体释放后再继续；
结束失败则中止卸载，程序和数据都不改动。之后 `AppMutex` 仍作为最后一道检查（例如便携版后端仍占用服务互斥体）。
安装 / 覆盖升级在运行中仍然直接拒绝，不提供强制结束。

静默卸载：

```powershell
unins000.exe /VERYSILENT /SUPPRESSMSGBOXES             # 保留全部数据；小助手在运行则拒绝卸载
unins000.exe /VERYSILENT /SUPPRESSMSGBOXES /FORCECLOSE # 运行中也强制结束后继续
unins000.exe /VERYSILENT /SUPPRESSMSGBOXES /PURGEDATA  # 删除全部数据（不可恢复）
```

### 安装级验收

安装级验收（静默安装、只留 System32 的 PATH 下做依赖检查、与 payload 逐文件哈希比对、
WebView2 AppContainer ACL、重装保留用户数据并重新授权、开始菜单快捷方式含卸载入口、
小助手运行中静默卸载被拒绝且 `/FORCECLOSE` 能结束进程并卸载、默认静默卸载保留用户数据（含 `data\remote-access`）并删除远程管理页防火墙规则（提权的 CI 上用测试规则验证）、卸载后重装、
`/PURGEDATA` 删除 v3 数据但不碰 `runtime` 目录）：

```powershell
powershell -ExecutionPolicy Bypass -File desktop/verify-offline-installer.ps1 `
  -Installer desktop/dist/installer/收货小助手-4.1.8-离线完整安装程序.exe `
  -PayloadRoot desktop/dist/offline-payload
```

报告中 `ok` 为 `true` 表示全部检查通过。`/PURGEDATA` 检查会删除本机的
`%LOCALAPPDATA%\ReceivingAssistant\v3`，所以只在 GitHub Actions 上自动执行；本机需要时加 `-AllowDataPurge`（请先备份）。

## 远程管理页（IPv6）

用手机或另一台电脑的浏览器只读查看下面这些内容。有两种访问方式，可以同时开：

- **cpolar 穿透（4.1.9 起；4.1.11 起内置，推荐）**：在设置页填 cpolar 的 Authtoken，小助手自己运行 cpolar，把远程管理页映射成一个公网 https 地址并显示在设置页。访问的人什么都不用装，浏览器直接打开；收货电脑不需要公网 IP / IPv6，不用另装 cpolar，也不用改防火墙和光猫。见下面「cpolar 穿透（免费版）」。
- **Tailscale（4.1.11 起，内置）**：小助手自带 Tailscale 入口，在设置页用 Tailscale 账号授权一次即可。要看的设备装 Tailscale 并登录同一账号，地址固定、没有 cpolar 免费版的带宽限制。见下面「Tailscale（内置）」。
- **IPv6 直连**：通过本机公网 IPv6 直连（不经过中转），步骤见「启用步骤」。

几种方式看到的内容一样：

- **收货历史**：采购单收货、无采购单收货、联合收货；按日期范围、类型、单号 / 物流 / 商品搜索；详情含物流批次明细、按商品对单（应收 / 实收 / 状态）、入库单状态。
- **录像查询**：按物流 / 采购 / 外部单号 / 商品 / 备注搜索，今天 / 近 7 / 30 / 90 天 / 自定义日期；浏览器内 HTML5 播放（HTTP Range 流式，可拖动）；旁注里有扫码时间点时可点击跳转；电脑端允许时可下载。

### 启用步骤

1. 电脑端「设置 → 远程管理页」：填写端口（默认 `18443`，建议 10000 以上；运营商通常封 80 / 443 / 8080）、管理员用户名和至少 10 位的密码，按需勾选「允许下载录像」（默认关闭，只能在线播放），勾选「启用」后保存。
2. 点击「添加 Windows 防火墙放行规则」，在 UAC 窗口点「是」。它以管理员身份执行
   `netsh advfirewall firewall add rule name="收货小助手远程管理页 TCP <端口>" dir=in action=allow protocol=TCP localport=<端口> profile=any`
   （安装版 / 便携版还会限定 `program=` 为后台服务程序）。也可复制命令到管理员命令提示符执行。
3. 光猫 / 路由器：允许 IPv6 入站到本机该端口（常见是关闭「IPv6 防火墙 / 会话过滤」或添加放行；部分光猫需改桥接由路由器拨号）。
4. 设置页列出本机当前的全局 IPv6 地址和现成的 `https://[地址]:端口/` 链接，点「复制」发到手机打开。手机需在有 IPv6 的网络（移动数据通常可以）。
5. 浏览器会提示证书不受信任：在警告页查看证书，核对 **SHA-256 指纹**与设置页显示一致后再继续，然后用管理员账号登录。

IPv6 地址会因重新拨号 / 隐私地址轮换而变化，打不开时回设置页刷新地址。只用 cpolar 时可以在设置页取消勾选「IPv6 直连」，这样就不会监听 `[::]`。

### cpolar 穿透（免费版）

只穿透远程管理页这一个入口：它只绑 `127.0.0.1:18480`（端口可在设置页改），明文 HTTP，只接受本机连接，局域网和外网都连不上，给本机的 cpolar 客户端转发用；公网那一段由 cpolar 的 https 地址负责。**不要**把本机收货服务的端口（默认 `127.0.0.1:8765`，那是完整的收货界面，没有远程登录保护）或 cpolar 自己的管理页（9200）穿透出去。

1. 在 [cpolar 官网](https://www.cpolar.com/) 注册免费账号，登录 [dashboard.cpolar.com](https://dashboard.cpolar.com/) 的「验证」页复制 Authtoken。
2. 电脑端「设置 → 远程管理页」：勾选「启用」和「cpolar 穿透」，填管理员用户名和至少 10 位的密码，把 Authtoken 粘进「cpolar Authtoken」，保存。只用 cpolar 的话把「IPv6 直连」取消勾选。
3. 小助手会自己运行 cpolar（`cpolar http 127.0.0.1:18480`），几秒后「公网地址」一栏显示 **`https://` 开头**的地址，点「复制」发到手机打开，用管理员账号登录。用 cpolar 地址打开不会有证书警告；打开 `http://` 地址时会自动跳到 https 版。
4. 不用另装 cpolar，也不用打开 `http://127.0.0.1:9200` 建隧道。小助手开着、远程管理页启用时 cpolar 才运行，开机自启跟着小助手走；cpolar 掉线或退出会自动重连（最长间隔 60 秒），也可以点「重新连接」。

**cpolar 客户端为什么不在安装包里**：cpolar 客户端是 cpolar 公司的闭源免费软件，[服务条款](https://www.cpolar.com/tos) 没有授权第三方再分发，所以安装包 / 升级安装程序 / 便携版都不带它。第一次启用时小助手从官网下载固定版本的 Windows 便携版（`https://www.cpolar.com/static/downloads/releases/3.3.12/cpolar-stable-windows-amd64.zip`），核对 zip 的 SHA-256 `92af567efb1b10038da742dff872da99a7cc277e22b804d55762e67bdeceb25e` 和其中 `cpolar.exe` 的 SHA-256 `ae4a871c33f8cd3a6ad118247b6205219b2008425d018f56cb9feec8aca90cea`，都对上才运行（每次启动前再核对一次 exe），存在 `v3\data\tools\cpolar\3.3.12\`。电脑要能访问 www.cpolar.com；连不上时报 [E-RMT-1110]，校验值不对报 [E-RMT-1111] 并删除下载内容。

**Authtoken 怎么保存**：用 Windows DPAPI 加密存在 `v3\data\remote-access\config.json`（只有当前 Windows 账户能解开），状态接口不返回；运行时写进 `remote-access\cpolar-run\cpolar.yml` 给 cpolar 读（不放命令行），cpolar 停止时删除。被 cpolar 拒绝时报 [E-RMT-1112]，不会反复重试。

不填 Authtoken 也可以照旧自己安装 cpolar，把设置页显示的本机入口（默认 `127.0.0.1:18480`）穿透出去。如果这台电脑以前单独装过 cpolar 并建过这条隧道，改用内置以后请在 9200 页面停掉那条隧道（或卸载 cpolar），免得同一个免费账号两处在线。

免费版的限制（以 cpolar 官网为准）：

- **地址会变**：随机域名 24 小时内会变化。小助手每 5 秒读一次 cpolar 本机接口里的当前地址，设置页「公网地址」始终是最新的，变化会记进远程访问日志；打不开时回设置页复制新地址（或在任意电脑登录 `https://dashboard.cpolar.com/status`），再发给要看的人。旧地址失效后手机上的登录也随之失效（Cookie 跟着网址走），换地址后每台手机都要重新登录一次。
- **带宽 1 Mbps**：查历史没问题，在线看录像会卡，必要时开「允许下载录像」下载后再看。
- 一个免费账号同时只能在一台电脑上运行 cpolar；有几台收货电脑都要穿透，就各注册一个账号。

经过 cpolar 的请求，在收货电脑上看来源地址都是 `127.0.0.1`，分不出是谁，所以 cpolar 入口的登录保护和 IPv6 直连不同（见「安全说明」）。

#### cpolar 入口的登录保护

- 登录验证不变：必须用管理员用户名 + 密码登录，会话 Cookie 规则、只读接口、同源校验都和 IPv6 直连一样。
- **来源地址不再当作「登录成功过的网络」**：否则任何一个人登录成功后，整个 cpolar 入口就绕过了全局暂停。
- **登录成功过的浏览器靠设备 Cookie 区分**：登录成功后再发一个 `__Host-jst_device` Cookie（随机令牌，服务端只存 SHA-256，30 天，`Secure; HttpOnly; SameSite=Strict`）。带着它的浏览器单独计失败次数（5 次锁 15 分钟），不受全局暂停影响，也不会被别人输错密码锁住。设备记录只在内存里，小助手重启、改管理员用户名 / 密码后清空。
- **没登录成功过的浏览器共用一个限速桶**：10 分钟内失败 10 次，所有新设备暂停 5 分钟，每分钟最多 20 次尝试；全局 10 分钟失败 30 次的暂停照旧拦它们。代价：有人在刷密码时，新设备（包括换了地址后第一次登录的手机）可能要等 5 分钟。
- 审计日志里来源记为 `cpolar`；请求里带的 `X-Forwarded-For` 只照抄进日志作参考，浏览器那头可以伪造，不用于限速。

### Tailscale（内置）

小助手自带 `backend\ra-tailnet.exe`：用 Tailscale 开源的 [tsnet](https://pkg.go.dev/tailscale.com/tsnet) 库（BSD-3-Clause，许可证随包附在 `backend\LICENSE-tailscale.txt`）从源码编译（源码在 `desktop/tailnet/`，CI 每次构建时编译，`go.sum` 固定并校验 `tailscale.com v1.104.5` 模块的哈希）。它在小助手进程旁边加入你自己的 tailnet，**不装 Tailscale 客户端、不建虚拟网卡、不需要管理员权限**，只在 tailnet 上开放一个 HTTPS 入口（443 端口），收到的连接原样转给本机 `127.0.0.1:18481`（远程管理页的 Tailscale 入口，只接受本机连接）。收货服务 8765 和这台电脑的其他端口都不会出现在 tailnet 里。

1. 电脑端「设置 → 远程管理页」：勾选「启用」和「Tailscale」，设好管理员账号密码，保存。
2. 状态显示「需要登录」时点「打开 Tailscale 登录链接」，用你的 Tailscale 账号授权这台电脑；或者先在 [login.tailscale.com/admin/settings/keys](https://login.tailscale.com/admin/settings/keys) 生成授权密钥（`tskey-auth-…`）填进「授权密钥」再保存。登录成功后节点身份存在 `remote-access\tailscale\`，保存的授权密钥会自动删除。
3. 设置页列出 `https://设备名.xxx.ts.net/` 和 `https://100.x.y.z/` 地址。要看的手机 / 电脑装 Tailscale、登录同一个 tailnet，浏览器打开即可，用管理员账号登录。
4. tailnet 开了 HTTPS 证书（Tailscale 后台 DNS → HTTPS Certificates）时，用设备名地址访问是 Tailscale 签发的正式证书；没开时（或用 100.x 地址）是 ra-tailnet 自己生成的证书，浏览器会提示，核对设置页显示的 SHA-256 一致后再继续。
5. 「退出 Tailscale 登录」会从 tailnet 注销这台电脑并删除本机节点状态。

Tailscale 入口和 cpolar 入口一样按「隧道入口」做登录保护（设备 Cookie 单独计数、新设备共用限速桶），但两个入口的新设备桶互相独立。ra-tailnet 不向 Tailscale 上传运行日志（`TS_NO_LOGS_NO_SUPPORT`）。

### 内置穿透的运行方式

- cpolar 和 ra-tailnet 都是小助手的子进程，放在 Windows「关闭即结束」的作业对象里：小助手退出、崩溃，或卸载 / 升级程序结束小助手时，它们跟着退出，不留后台进程，也不注册系统服务。开机自启跟着小助手：小助手启动且远程管理页已启用，就自动拉起已配置的穿透。
- 体积：安装包、升级安装程序、便携版都多了 ra-tailnet.exe（约 22 MB，压缩后约 9 MB）；cpolar（cpolar.exe 约 19 MB）不在包里，首次启用时下载。
- 卸载：选择删除「设置」时连同 Tailscale 节点状态和 cpolar Authtoken 一起删除；选择删除「缓存」时删除下载的 cpolar。

### 架构

- `backend/app/remote_access.py`：独立的 `RemoteHost`，自己的 `ThreadingHTTPServer`（`AF_INET6`、`IPV6_V6ONLY=1`，只在启用时绑定 `[::]:端口`，改设置自动重启监听）。**不继承**本机服务的 `Handler`，只实现一个最小只读路由：`/`、`/assets/*`、`/api/login`、`/api/logout`、`/api/me`、`/api/receipts`、`/api/receipts/detail`、`/api/videos`、`/api/videos/detail`、`/media/<录像ID>.mp4`；其余一律 404（未登录 401）。
- 数据只读：每个请求独立打开 SQLite `mode=ro` + `PRAGMA query_only` 连接（WAL 下与收货写入并发安全），**不拿 `state_lock`、不碰共享连接**，因此不会阻塞本机收货。
- 录像：只读 C# 端写的 `*.mp4.json` 旁注和录像根目录下的 `video-associations.json`（录像根目录取 `v3\native-settings.json` 的 `Directory`，默认 `v3\录像`）。客户端只能传录像 ID；旁注里的路径必须与旁注同名同目录、在根目录内、逐级不经过链接 / 联接点，播放前再校验一次。分块读取（64 KB），同时最多 3 路流。
- cpolar 入口：`TunnelServer`（`AF_INET`，只绑 `127.0.0.1:tunnel_port`，`verify_request` 只放行回环地址），和 IPv6 直连共用同一套只读路由，`make_handler(host, tunnel=True)`。
- 本机设置接口（仅 127.0.0.1，受原有 Host / Origin 防护）：`GET /api/remote/status`、`POST /api/remote/config`、`POST /api/remote/firewall`、`POST /api/remote/cpolar_restart`、`POST /api/remote/tailscale_logout`；界面在 `web/remote-settings.js`。内置穿透的进程管理在 `backend/app/tunnels.py`。
- 配置：`v3\data\remote-access\config.json`（只存 scrypt 加盐哈希）；证书：`v3\data\remote-access\remote-cert.pem` / `remote-key.pem`（每台电脑首次启用时生成，ECDSA P-256，825 天）；审计日志：`v3\data\logs\remote-access.log`（1 MB × 5 轮转）。

### 安全说明

- 强制 HTTPS（TLS 1.2+），没有明文 HTTP 端口；自签名证书需要人工核对指纹。
- 登录：用户名 + 密码常量时间比较；同一来源（IPv6 按 /64 计）15 分钟内失败 5 次锁定 15 分钟，每分钟最多 10 次尝试；全局 10 分钟内失败 30 次则暂停所有远程登录 5 分钟（代价：攻击者可短时间挡住正常登录）。
- 会话：`__Host-` Cookie，`Secure; HttpOnly; SameSite=Strict`；空闲 30 分钟、登录后最长 12 小时失效；改用户名 / 密码、停用或重启监听会使全部会话失效。
- CSRF：数据接口全部是只读 GET；只有登录 / 登出是 POST，必须 JSON、同源（校验 Origin / Sec-Fetch-Site），登出还需会话内 CSRF 令牌。
- 安全响应头：严格 CSP（无内联脚本、无外部资源）、`X-Frame-Options: DENY`、`no-store`、`no-referrer`。页面静态资源全部内置，无 CDN。
- 入库单只显示状态与单号，不返回 ERP 响应内容 / 快照；审计日志记录登录成功 / 失败 / 锁定、登出、观看与下载录像，不记录密码。
- 最多 48 个并发连接；这是直接暴露在公网的入口，请用长密码，不用时关闭。
- cpolar 入口的限速和锁定按上面「cpolar 入口的登录保护」执行。

## GitHub Actions

`.github/workflows/build-desktop-exe.yml` 支持：

- `workflow_dispatch` 手动构建。
- 修改 `desktop/**` 或该工作流时运行 PR 构建。
- 推送 `desktop-v*` 标签时构建并创建 GitHub Release。

工作流会下载固定版本的 WebView2 固定运行时、FFmpeg full build 和 Inno Setup 并校验
SHA256，然后依次构建便携 ZIP、编译完整离线安装程序并跑安装级验收、编译运行依赖安装程序并跑验收、
编译升级安装程序并跑验收，最后把便携 ZIP、离线安装程序、运行依赖安装程序与升级安装程序一起作为产物上传；
标签构建会把它们发布到 Release（升级安装程序显示名 `收货小助手-<版本>-升级安装程序.exe`），并在
Release 说明里写入运行组件要求。

### 可选的 Windows 发布签名

`desktop/sign-release.ps1` 会对三个安装程序做 Authenticode 签名，要求 SHA256 文件摘要算法和
HTTPS 时间戳，并在签名后重新验证签名、时间戳和发布者，再按签名后的字节重写
`SHA256SUMS.txt`。脚本默认是 `-Mode VerifyOnly`；只有受保护发布 job 明确传入
`-Mode Sign -EnableSigning` 才会执行真实签名。

工作流中的签名 job 只有在 tag 发布或主分支的受控附加发布、仓库变量
`WINDOWS_SIGNING_ENABLED=true` 且 `windows-signing` 环境获准时才运行。该环境需要提供
`WINDOWS_SIGNING_PFX_BASE64` 和 `WINDOWS_SIGNING_PFX_PASSWORD` secrets，以及需与签名证书完整主体
完全一致的 `WINDOWS_SIGNING_PUBLISHER` variable；可选提供 `WINDOWS_SIGNING_TIMESTAMP_URL`。证书不写入仓库；
PR job 不具备签名 job 的条件，也不会读取这些 secrets。未启用签名环境时，现有发布 job 仍上传
未签名产物，并保留原有 SHA256 校验路径。

要把产物补传到已存在的 Release（例如 `desktop-v4.1.8`），在手动触发时填写
`publish_release_tag` 输入框即可。

发布示例：

```powershell
git tag desktop-v4.1.8
git push origin desktop-v4.1.8
```
