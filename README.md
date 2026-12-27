# 豆包网页版视频生成管理台 V3（Windows / 本地独立部署）

**当前验收结论（请先读）：** V3 已通过本地离线集成测试与豆包官网实机验收。参考生视频（reference_images）的完整链路「提交 → 确认生成 → 生成 → 自动下载 → 校验」已跑通，4 秒与 15 秒均 `LIVE_AUTO_PASS`。时长、画幅、模型均以豆包网页实际提供的选项为准，不再硬编码。外部系统推荐使用下方「单入口对外接口」做拉取式集成。

这个项目作为漫剧系统的独立生成服务，不修改你现有前端或后端。默认仅监听 `127.0.0.1:8765`。

顶部的「调度中心」可配置 Hub 地址和电脑名称，测试连接后即可接入。节点名称默认使用电脑名，受信网络内按本机安装实例自动连接。服务器地址统一保存为 `hub_url`，可填写任意可达的 HTTP 或 HTTPS 地址（含端口和部署前缀）。MyH3 管理员在「平台设置 → 任务规则」配置豆包视频回传基址，可填写节点能访问的公网地址。管理工具使用 MyH3 随任务下发的完整 URL 和凭据回传视频。本机服务端口沿用 `DOUBAO_PORT`；单独运行的 Agent 可用 `DOUBAO_MANAGER_URL` 指向管理工具。自动连接在 Agent 启动时生效；关闭自动接单会继续跟踪已领取的任务；关闭自动回传后仍可手动推送，重新开启后会继续处理待回传的 Hub 视频。弹窗每两秒读取连接状态和最近一次成功心跳。已单独安装旧版 Agent 的电脑可从 Hub「电脑节点」下载新版，沿用原安装目录。

公网节点可在「调度中心」填写 `https://8.137.114.109:6001/doubao-hub`。新版管理器也会自动升级此入口的 HTTP 地址。首次连接后，在 Hub 的「电脑节点」批准该电脑即可接单；更换网络时可沿用原安装目录和凭据。

## 七项能力与验收状态

| 能力 | V3 实现 | 本地测试 | 豆包官网实机 |
| --- | --- | --- | --- |
| 文生视频网页提交 | Playwright 从豆包首页激活视频生成并提交 | Chromium 模拟页通过 | 提交控件已适配，出片待验收 |
| 生成状态、下载识别 | 区分完成标志/新视频源，校验 MP4/WEBM、原子归档 | Chromium + 本地实际视频字节通过 | **已实测（参考生视频 LIVE_AUTO_PASS）** |
| 精确比例与时长 | 点击/选择明确网页控件并回读验证，不靠提示词猜测；以豆包为准 | 16:9 / 9:16、4s / 10s / 15s 验证通过 | **16:9 / 4s / 15s 已实测** |
| 首帧图生视频 | 首帧上传槽、上传完成标记核对 | Chromium 模拟页通过 | 待验收 |
| 首尾帧生视频 | 首/尾独立上传槽，要求分别确认 | Chromium 模拟页通过 | 待验收 |
| 人物场景多参考图 | 1～9 张图片输入、数量一致性确认 | Chromium 模拟页通过 | **单张已出片实测（4s/15s），多张上传已实测** |
| 模型选择 | 下拉菜单按模型名精确匹配选中 | — | **Seedance 2.0 Fast 选择已实测** |
| 防重复与安全恢复 | 数据库幂等键、原子认领、同账号单任务槽、重启转人工 | 本地 API/断点测试通过 | 待验收 |

**关键限制：** 当前页面控件已按 2026-10-28 的豆包 DOM 适配；页面改版后仍可能需要调整 `src/doubao_manager/web/automation.py` 的选项、上传、输入框和提交按钮选择器。文生视频、首帧/首尾帧、多张参考图的出片仍待实机验收。

**账号每日视频额度：** 每个账号每天 30 秒（按本地自然日归零，可用环境变量 `DOUBAO_DAILY_VIDEO_SECONDS` 覆盖）。任务执行前按 `duration` 预占额度，只有视频成功下载并写入本地后才转为已消耗，与是否手动归档无关；失败、需复查、提交状态不确定或删除任务都只释放预占，不扣费。原任务重发或补发确认语会为新尝试重新预占，但不会把未下载成功的旧尝试记为已消耗。提交任务时 `account_id` 留空则自动选择可用账号中当日剩余额度最大的账号，不判断本地额度是否足够，剩余为 0 也可执行。额度信息在「账号管理」列表、`GET /api/accounts/{id}/quota`、任务详情 `quota` 字段中可见。

**登录方式**　在账号管理的“登录方式”列点击“读取”，工具会从对应账号的“设置 → 个人资料”读取豆包号，显示在档案名称下方，再进入“设置 → 账号管理”，逐项展示已绑定的手机号、抖音名和 Apple ID。内容以豆包页面显示为准，包括脱敏号码和“已绑定”等状态。单个和批量读取都会进入“设置 → 通用 → 内容生成与产物设置”，为“生成的图片、视频”开启无水印，并确认“素材合规承诺”。读取和设置均成功后，工具会自动关闭该账号的空闲窗口。如果设置未完成，已读到的账号信息仍会保存，可再次点击“读取”重试。已有档案初始显示“未记录”。自动选号按当日剩余额度从高到低选择，额度相同时按档案创建顺序选择。所有账号的视频模型由本机“任务设置”统一配置，调用方传入的 `model` 参数始终忽略。

**账号名称：** 默认开启“账号名跟随豆包”，登录后读取豆包页面左上角头像旁的用户名，每 5 秒自动同步。未登录或读取失败时保留原名；新账号登录前暂用 `doubao01`、`doubao02` 等名称。可在“账号设置”关闭跟随并手动修改名称。已有账号升级后也默认开启跟随。

**暂停账号：** 账号管理中的“暂停使用”会让该账号退出新任务的自动选择，并拒绝用它新建、启动或人工发送生成任务；已经运行的任务不会被中断。暂停期间仍可打开浏览器维护登录状态或查看历史结果，点击“恢复使用”即可重新启用。

**执行与队列**　不同账号可以并行，同一账号的任务依次执行。自动调度按当前正在处理的任务总数申请名额，从打开页面到下载完成均计入并发。上限默认是 3，可在面板调整，也可用环境变量 `DOUBAO_MAX_CONCURRENT_ACCOUNTS` 设置默认值，设为 `0` 表示不限。手动点击可以超出上限。任务进入待人工发送、待复查、已下载或失败状态时释放处理名额。

自动调度也用同一上限检查本服务托管的账号窗口。正在启动、保留待复查和正在关闭的窗口都占用名额。窗口已满时，可复用空闲账号的已有窗口，需要新窗口的任务继续排队。关闭窗口或调高上限后，后台队列会自动重试。调低上限会限制后续开窗，保留当前任务现场。

视频下载成功后，如果同一账号还有其他任务或保留的异常网页，系统只关闭当前任务绑定的网页；其余情况下，系统关闭整个账号浏览器窗口。
任务执行、发送确认语或复查下载遇到异常时，保留已打开的账号窗口和任务网页，方便人工检查。
已绑定视频卡片的任务遇到等待生成超时、找不到保存按钮或成片下载校验失败时，会自动按「恢复原任务流程」再试一次。系统沿用原账号、原会话和视频卡片，无需重新生成。恢复仍失败时进入待复查，可在处理记录查看原因。

**防卡死：** 已放行但没有 worker 的自动任务由后台队列 tick（默认每 5 秒）自动重新派发，不需要再点一次“进入调度”；同一阶段超过 `DOUBAO_STALL_PREPARE_SECONDS`（默认 300）、`DOUBAO_STALL_DOWNLOADING_SECONDS`（默认 600）或 `DOUBAO_STALL_GENERATING_SECONDS`（默认 1080）无进展会被强制中断并释放任务名额；结果回推改为后台任务，不再占用任务槽。

**账号分配：** “待处理”里的任务不分配账号、也不预占额度。只有任务真正拿到“正在处理”名额、进入处理前一刻，才会挑选账号并预占额度；调用方显式传 `account_id` 时沿用该账号。操作者也可以在进入处理前用 `POST /api/jobs/{id}/account` 手动指定或清空账号（清空后由系统在分配时决定）。复制 / 重试生成的任务也选择剩余额度最大的可用账号。

**处理完 → 已归档：** 视频下载校验成功后任务进入“处理完”，不会自动归档。“已归档”是一个独立队列，由操作者在任务页点“✔ 归档”（或批量“归档所选”）把“处理完”的任务移入，也可点“取消归档”退回处理完；归档只记录时间，不动任何文件。只有已归档的任务才会出现在“已归档”队列与概览的“已归档视频”统计里。

**执行流程：** 自动执行时，素材和提示词准备完成后至少等 10 秒再发送；如需确认语，从提示词发出起至少再等 20 秒。人工操作在对应步骤就绪后即可点击。轮询间隔按约 1 / 2 / 4 / 8 秒自适应；账号无等待任务且无人工准备页面时，浏览器空闲 30 秒后关闭。自动步骤默认不加随机延迟，可通过 `DOUBAO_STEP_DELAY_SECONDS`（或 `DOUBAO_STEP_DELAY_MIN_SECONDS` / `DOUBAO_STEP_DELAY_MAX_SECONDS`）开启。执行心跳默认每 15 秒写入一次，可用 `DOUBAO_HEARTBEAT_SECONDS` 调整。

新任务创建或开始执行时不会自动切换管理台视图，也不会把任务标签页强制置于前台；需要查看时可手动点击“打开网页”。

同一账号同一时间只执行一个“正在处理”任务；后续任务必须等待该账号的当前任务归档、失败或显式释放占用后才能继续。不同账号仍可按“正在处理队列上限”并行执行。

## 安装与启动（Windows 10/11）

首次安装需要联网下载工具和依赖。运行 Chrome 需要 Windows 桌面会话及可访问豆包的网络。

安装或更新项目 Chrome 时，脚本从 Google 官方版本清单确定稳定版，优先从 npmmirror 国内镜像下载安装包。镜像缺包、下载中断或校验失败时，会自动改用同版本、同平台的 Google 官方安装包。再次运行 `setup.bat` 或 `start.bat` 时会直接复用已安装的 Chrome。

项目使用独立的 Chrome for Testing，首次运行时自动安装到 `browser/chrome/`；该目录不会提交到 Git，也不会修改 Windows 系统 Chrome。可用 `.\.venv\Scripts\python.exe scripts\install_chrome.py` 检查升级，用 `.\.venv\Scripts\python.exe scripts\check_chrome.py` 执行独立临时 Profile 启动自检。现有账号始终使用 `data/profiles/{account_id}`，安装或升级浏览器不会删除、迁移或重建 Profile。

1. 从 GitHub 克隆仓库或解压源码 ZIP 到固定位置，例如 `D:\DoubaoAccountDeskV3`，**不要覆盖 V2 文件夹**。
2. 双击 `setup.bat`。脚本会复用已有 uv，缺少时从官方安装到 `.tools\uv\`。首次创建 `.venv` 时会查找 Python 3.12，缺少时自动下载，再安装项目依赖和专用 Chrome。
3. 双击 `start.bat`。如果已有管理台在运行，启动器会先关闭旧实例，确认 8765 端口释放后再启动，并在新服务就绪时打开 `http://127.0.0.1:8765`。其他程序占用该端口时会提示并停止启动。
4. 进入“账号管理”创建账号档案（名称留空则自动按 `doubao01`、`doubao02`… 命名），点击“打开豆包”，在独立 Chrome 窗口中**自行完成登录**。Windows 任务栏图标会显示账号序号，每个账号窗口保持为独立按钮。误建的档案可用“删除”移除，登录资料会先移动到 `data/trash/`。
5. 进入“分镜任务” → “多模式网页生成”，配置模式、比例、时长，按需上传图片并创建任务。
6. 状态可能为 `opening → configuring → uploading → submitting → generating → confirming（豆包要求确认时）→ downloading → downloaded`。默认“手动”设置下新建任务会先停在 `queued`：点“▶ 进入调度”后全程自动执行；想亲自发送就点“准备页面（人工发送）”，进入 `awaiting_manual_send` 后由你在豆包网页点击发送，出片后点“关联下载”归档。若页面无法确认，会进入 `needs_review`；点击“日志”可查看原因。人工确认了对应视频时可以使用“复查归档”，其结果会标记为 `human_verified_upload`，**不算自动出片验证**。

## 安装与启动（macOS）

从源码运行时，请确保 Mac 可以联网，然后在项目目录执行一次：

```bash
chmod +x start_macos.command scripts/start_macos.sh
```

之后可以双击 `start_macos.command` 启动管理台。脚本会在缺少 `uv` 时安装项目本地副本，在首次运行时使用 `uv` 创建 `.venv`、安装 `requirements.txt` 中的依赖，并安装缺少的项目专用 Chrome。系统没有 `curl` 时，请先手动安装 `uv`。随后启动服务并自动打开 `http://127.0.0.1:8765`。运行期间请保持终端窗口打开，按 `Control+C` 停止服务。也可以直接执行 `./scripts/start_macos.sh`。

监听地址可通过 `DOUBAO_HOST` 和 `DOUBAO_PORT` 覆盖，例如：

```bash
DOUBAO_HOST=0.0.0.0 DOUBAO_PORT=8765 ./scripts/start_macos.sh
```

> 仅使用自己有权操作的账号及允许的网页功能。脚本不会提取/共享 Cookie，不会绕过验证码、登录挑战、访问限制或生成额度限制，也不会自动切换账号。

### 项目 Chrome 任务面板

项目 Chrome 会自动加载 `browser/extension/` 中的 Manifest V3 扩展。由管理工具打开或准备的豆包任务标签页，会在右侧显示对应分镜信息、最近状态和五个现有操作入口：提交素材/进入调度、确认发送、发送确认语、下载视频、推送服务器。按钮直接调用原有 Python API，不在扩展中实现生成业务。

- 标签页通过后端生成的随机绑定令牌识别任务，不通过页面标题、URL 或账号名猜测；同账号多个标签页可绑定不同任务。
- 在“额度清理”旁的下拉菜单点击“暂停使用”，可暂停当前任务绑定的账号。账号保留原有额度，直到在“账号管理”中点击“恢复使用”后才会重新参与调度。
- 面板可折叠或关闭；关闭面板不会关闭标签页、浏览器或后台任务。页面刷新、扩展 Service Worker 重启或项目 Chrome 重启后会从持久化绑定恢复。
- 每个网页任务都可在管理台或已绑定的扩展面板点击“人工接管”。点击“恢复原任务流程”后，排队任务恢复原调度安排，已下载任务保留成片。其余任务复用原会话等待结果，出片后继续下载归档和回推。
- 若设置了 `DOUBAO_LOCAL_API_KEY`，点击面板右上角齿轮，在扩展独立设置页填写同一个 Key。Key 只保存在扩展私有存储，由 Service Worker 添加到请求头，不会注入豆包网页 DOM。

### 便携版升级并保留登录状态

1. 完全关闭旧版程序及其打开的 Chrome 窗口。
2. 将新版 ZIP 解压到一个新文件夹。
3. 把旧版目录中的整个 `data` 文件夹复制到新版解压目录，替换新版的空 `data` 文件夹。
4. 启动新版。程序会自动升级数据库结构，并把账号 Profile 的旧绝对路径转换为相对路径 `data/profiles/<账号ID>`，无需重新登录。

请复制整个 `data`，不要只复制 `manager.sqlite3` 或单个 `profiles` 子目录。登录状态通常只能在原 Windows 用户和原电脑上继续使用。

从当前便携版开始，SQLite 中的账号 Profile、视频和素材文件位置只保存相对路径，并限制在 EXE 同目录的 `data` 内；数据库使用结构版本号管理。后续版本必须在保留该 `data` 布局的基础上做增量升级。

## 本地自动化测试

???? **`selftest.bat`**???????? Chrome/Chromium ?????????????????????????????????????????????????

开发者也可以执行：

```powershell
python -m pip install -r requirements-test.txt
python -m playwright install chrome
python -m pytest -q tests
```

Linux 测试用 `/usr/bin/chromium`；Windows 用 Playwright 安装的 Chrome。离线页面模拟的测试文件在 `tests/`，**不访问豆包官网**。

## 豆包官网实机验收（只有真正出片后才算通过）

1. 运行服务，先在账号管理台打开对应 Chrome 并人工登录豆包。
2. 在 PowerShell/CMD 中进入工程目录，用你自己的 `acc_...` 账号档案 ID 执行以下命令。脚本会要求确认生成额度。

```bat
:: 文生视频（首轮推荐只做 1 个 4 秒镜头）
test-live.bat --account-id acc_xxxxxx --mode text2video --duration 4 --ratio 16:9 --prompt "电影级国漫，远景雨后城楼，缓慢推进"

:: 首帧图生视频
test-live.bat --account-id acc_xxxxxx --mode image2video --first-frame "D:\images\first.png" --duration 4 --ratio 16:9

:: 首尾帧生视频
test-live.bat --account-id acc_xxxxxx --mode first_last_frame --first-frame "D:\images\first.png" --last-frame "D:\images\last.png"

:: 人物/场景参考图
test-live.bat --account-id acc_xxxxxx --mode reference_images --reference "D:\images\role.png" --reference "D:\images\scene.png"
```

如果中断或超时，只按已有任务 ID 继续查询，**不要重新执行生成命令**：

```bat
test-live.bat --job-id job_xxxxxxxxxxxx
```

?????????????? `data/acceptance_reports/`????? ID??????????????SHA256???????? `live_website_verified` ?????? `result_source=web_automated` ???????????? `LIVE_AUTO_PASS`???????? `MANUAL_FILE_VERIFIED`???????????????????????????????????

## 单入口对外接口（推荐，供外部系统集成，拉取式）

外部系统只需三个接口：提交 → 轮询 → 下载。默认 `http://127.0.0.1:8765`。若设置了 `DOUBAO_LOCAL_API_KEY`，所有接口需带 `X-API-Key` 请求头。

### ① 提交任务（图片直接作为文件字段上传）

`POST /api/v1/videos`，`Content-Type: multipart/form-data`。

**普通字段：**

| 字段 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `account_id` | string | 可选 | 自动选择 | 账号 ID；留空则后端自动选一个可用账号 |
| `prompt` | string | ✅ | — | 提示词；`@图N` 会自动翻译成「参考图N」 |
| `mode` | string | 可选 | `text2video` | `text2video` / `image2video` / `first_last_frame` / `reference_images` |
| `ratio` | string | 可选 | `16:9` | 画幅，以豆包为准（常见 `16:9` / `9:16` / `1:1`） |
| `duration` | int | 可选 | `4` | 秒数，以豆包为准（常见 `4` / `10` / `15`） |
| `model` | string | 可选 | 忽略 | 保留兼容但不参与选择；最终按本机“任务设置”中的视频模型执行 |
| `project_name` `episode_name` `shot_name` | string | 可选 | 空 | 项目、集数、镜头名称 |
| `idempotency_key` | string | 可选 | 空 | 幂等键，重复调用不重复建单 |
| `auto_start` | bool | 可选 | `false` | 兼容旧调用。表单提交的新任务一律先进入「待处理」，等待本机调度 |

**文件字段（按 mode）：**

| mode | 文件字段 |
| --- | --- |
| `reference_images` | `reference`（1～9 个文件） |
| `image2video` | `first_frame`（1 个） |
| `first_last_frame` | `first_frame` + `last_frame`（各 1 个） |
| `text2video` | 无 |

图片约束：PNG / JPEG / WEBP，≤15MB，128～8192 像素。

**响应（202）：**

```json
{ "job_id": "job_xxx", "status": "queued",
  "status_url": "/api/v1/videos/job_xxx",
  "video_url": "/api/v1/videos/job_xxx/video" }
```

### ② 轮询状态

`GET /api/v1/videos/{job_id}` → 返回 `status`、`error_code`、`error_message`、`video_url` 等。

状态机：`queued → opening → configuring → uploading → submitting → generating → confirming（豆包要求确认时）→ downloading → downloaded`。生成出错进入 `needs_review`，保留原因供人工接管。主动取消或人工判定结束为 `stopped`，成功下载为 `downloaded`。

### ③ 回传视频

`GET /api/v1/videos/{job_id}/video` → `status=downloaded` 时直接返回 MP4 字节流；未生成返回 404。

### 完整示例（curl）

```bash
# 参考生视频，多张图 + 15 秒（模型由本机任务设置决定）
curl -X POST http://127.0.0.1:8765/api/v1/videos \
  -F "account_id=acc_9b661e5a38" \
  -F "prompt=@图1 的红色纸船作为主体，@图2 的蓝色方块作为湖面背景，缓缓漂动" \
  -F "mode=reference_images" \
  -F "ratio=16:9" -F "duration=15" \
  -F "project_name=大妖也得为我打工" -F "episode_name=第一集" -F "shot_name=苏小棠抬头" \
  -F "reference=@D:/images/角色.png" -F "reference=@D:/images/场景.png"

# 轮询
curl http://127.0.0.1:8765/api/v1/videos/job_xxx

# 下载
curl -o out.mp4 http://127.0.0.1:8765/api/v1/videos/job_xxx/video
```

> 提示词里的 `@图N` 会在提交时自动翻译成自然语言「参考图N」（例如 `@图1` → `参考图1`）。图片按 `reference_asset_ids` 顺序作为附件上传，两者作为同一条消息发出，豆包后台自动把图片当参考画面、文字当动作描述。

## 本地任务设置与人工发送

已删除的电脑可以在管理台打开「调度中心」，点击「测试连接」，再点「重新申请接入」。管理员在 Hub 的「电脑节点 → 接入申请待审批」中批准后，电脑会自动以新节点编号连接。旧编号和历史任务保留，新任务会随附 MyH3 设置的回传地址。

Doubao Hub 派单时，Manager 从本机「调度中心」配置的 URL 领取任务。视频生成后，Manager 在同一个 URL（含端口和部署前缀）后拼接 `/worker/results/<编号>`，将视频上传到派单的 Hub。自动回传、手动推送和重试都使用这个地址。切换调度中心后，原中心的待回传任务需切回原中心再推送。调度中心地址和任务设置保存在本机，重启后继续使用。

确认语预设保存在本机 SQLite 数据库中，网页修改会在重启后继续保留。任务设置中可选择自动回复预设并修改正文，自动执行读取当前选中的预设，手动发送时可选择列表中的任一项。

| 开关 | 开启 | 关闭 |
| --- | --- | --- |
| **接受任务** | 接受 JSON 与 multipart 接口提交的新视频任务（默认） | 新任务返回 `503`，已有任务继续处理 |
| **全局定时** | 倒计时到点且有并发名额时放行一个任务并自动执行，并发已满则跳过本轮 | 停止循环派发（默认） |
| **每日定时调度** | 每天到达设定的本机时间后，批量放行尚未进入调度的待处理任务 | 不按固定时间批量放行（默认） |
| **自动执行** | 进入调度后由脚本自动发送、确认、下载并回推 | 进入调度后只准备页面与素材，等待人工发送 |
| **回复与额度识别** | 豆包回复匹配换号正则时自动换号；今日额度正则匹配时换号重试；近 7 天额度正则匹配时暂停账号；每个任务的换号次数受上限控制，其他异常转人工处理 | 默认上限 1 次 |

管理台和任务面板共用全局定时开关和间隔。手动点击“进入调度”“下一个任务”或重新执行等按钮时，本次操作可超出全局并发上限，同账号仍需等待空闲。人工启动的任务也计入正在处理数。全局定时、每日定时、后台重派和重启恢复均受全局并发上限约束。“进入调度”（`/dispatch`）保留建单时保存的执行方式。全局定时开启时，“换号自动执行”或“本号重新执行”成功放行会重新开始完整倒计时。

“视频提交入口”可选择“豆包首页”（默认）或“AI 创作 · 视频”。保存后，任务在下一次准备提交页面时采用所选入口，自动提交和人工发送都适用。已打开的任务页面继续用于发送或结果跟踪。

需要每天固定时段批量执行时，关闭“全局定时”，先设置时间（例如 `02:00`），再开启“每日定时调度”。设置窗口会显示距离下次执行的实时倒计时；如果新开启时所选时间今天已经过去，则从明天开始执行。已开启的定时在服务重启后仍会保留，并补执行当天尚未触发的一次。任务放行后仍遵守处理上限和账号串行规则，自动选号只选择剩余额度最大的可用账号。

Windows Agent 通过 `POST /api/v1/videos` 提交新任务时，即使 Hub 传入 `auto_start=true`，任务也先进入「待处理」。提交或重复提交沿用当前倒计时。全局定时开启时，到点且有并发名额才放行一条任务。

关闭全局定时、开启自动执行时的流程：

1. **H3 建单**：`POST /api/v1/videos`（或 `/api/v1/videos/generations`）后任务进入 `queued`（待处理）。
2. **本机点击“▶ 进入调度”**：管理台调用 `POST /api/v1/videos/generations/{id}/dispatch`；任务交给调度器，脚本自动打开豆包、配置参数、上传素材、发送、确认、下载归档并回推服务器。

想保留“机器准备页面、人亲自点发送”的半自动流程（人工发送）：

1. **准备页面**：点任务行“准备页面（人工发送）”（`POST /api/v1/videos/generations/{id}/prepare-manual`，或 `/start`），脚本准备页面但**不点击发送**，任务状态变为 `awaiting_manual_send`，页面保持打开并置于前台。
2. **你在豆包网页亲自发送**：需要确认参数时也由你在网页处理（或用管理台“发送确认语”按钮）。
3. **出片后点“下载视频”**：管理台调用 `POST /api/v1/videos/generations/{id}/recall?force_redownload=true` 复用准备时的标签页，按提交前记录的卡片序号重新下载并校验视频，状态变为 `downloaded`，`result_source=manual_web_link`。
4. **点“推送服务器”**：H3 提交任务时会附带单任务回推地址和随机令牌；管理台调用 `POST /api/v1/videos/generations/{id}/push-result`，主动把已归档 MP4 回传 H3。H3 只提交、不轮询本地管理台。
5. **需要再次执行时**：任务行“复制为新任务”（`POST /api/v1/videos/generations/{id}/copy?confirm_copy=true`）按服务器最初提交的参数创建新任务，继承提交方式和服务器回推信息，但不复制网页会话、运行状态或视频结果；系统会重新选择剩余额度最大的空闲账号，不判断本地额度是否足够。复制出的任务保持 `queued`，不会自动执行，由操作者在任务列表中手动启动。原任务保持不变。

约束与兜底：

- 准备页面和 Chrome 窗口要一直开着；服务重启会把 `awaiting_manual_send` 转成 `needs_review`（`MANUAL_SEND_INTERRUPTED`）并释放额度预占。此时仍可点“重新发送”沿用原任务重来，不需要在 H3 另建任务；只有后续视频成功下载才扣费。
- 同一天内的重新发送沿用它已有的额度占用，不会重复占用；跨天或额度已释放时才重新占用当天额度。
- H3 侧对 manual 任务的 `needs_review` 保持 `processing`（最长 7 天），等待本机操作者重新发送或关联下载；只有操作者明确“判定失败”（`MANUAL_CONFIRMED_FAILED`）时才显示失败并停止等待。自动任务仍按失败处理。
- 如果豆包还停在“确认生成”，点“关联下载”会得到 `CONFIRM_REQUIRED`；先在网页确认，再点一次。
- 页面丢失或无法关联时，用“复查归档”手工导入 MP4；下载成功后额度会结算为已消耗。
- 想恢复全自动，开启“全局定时”；后续 H3 任务先排队，到点逐个自动执行，成功归档后自动回推服务器。

### SSH 隧道（H3 → 本机 8765）

本机服务只监听 `127.0.0.1:8765`。远端 H3 通过 SSH 反向隧道访问，`~/.ssh/config` 中 `Host lzg` 必须写 IPv4 目标：

```sshconfig
Host lzg
  HostName 183.224.229.249
  User lzg
  Port 2223
  RemoteForward 8765 127.0.0.1:8765
```

保持一个 `ssh lzg` 会话不断开，远端即可用 `curl http://127.0.0.1:8765/api/health` 访问管理台。H3 的 `doubao_local` 视频配置 `base_url` 填 `http://127.0.0.1:8765/`，需要鉴权时同时在管理台设置 `DOUBAO_LOCAL_API_KEY` 并在 H3 配置里填同一个 `X-API-Key`。

## 对外 HTTP API

默认主机：`http://127.0.0.1:8765`，Swagger：`http://127.0.0.1:8765/docs`。

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/api/accounts` | 创建账号档案，默认跟随豆包用户名（登录前暂用 `doubao01`、`doubao02`…） |
| GET | `/api/accounts` | 列出未归档账号 |
| GET | `/api/accounts/suggested-name` | 返回下一个默认账号名 |
| PATCH | `/api/accounts/{id}` | 设置账号名称、跟随豆包用户名 |
| POST | `/api/accounts/{id}/read-login-methods` | 从豆包账号管理读取并保存绑定方式与页面显示的内容 |
| POST | `/api/accounts/{id}/check-login` | 单独检查并更新账号是否已登录 |
| POST | `/api/accounts/{id}/warm-up` | 在该账号会话中发送一条随机普通对话，至少等待 30 秒收到回复后关闭窗口并保留对话 |
| POST | `/api/accounts/{id}/open` | 打开对应账号的独立 Chrome |
| POST | `/api/accounts/{id}/pause` | 暂停账号用于新任务（不打断已运行任务） |
| POST | `/api/accounts/{id}/resume` | 恢复账号用于新任务 |
| DELETE | `/api/accounts/{id}` | 删除账号档案：登录资料默认移入 `data/trash/`，`?purge_data=true` 彻底删除 |
| POST | `/api/v1/videos/assets` | multipart 上传 PNG/JPEG/WEBP（≤15MB） |
| POST | `/api/v1/videos/generations` | 创建网页生成任务 |
| POST | `/api/v1/videos/generations/{id}/start` | 仅启动 `queued` 任务，重复执行返回 409 |
| POST | `/api/v1/videos/generations/{id}/restart-auto` | 保留原任务并重新匹配可用账号；先结算原账号额度占用，再自动执行 |
| POST | `/api/v1/videos/generations/{id}/retry?confirm_retry=true` | 复制 `needs_review` / `stopped` 未完成任务的提示词、模式和素材，重新排队并选择剩余额度最大的空闲账号 |
| POST | `/api/v1/videos/generations/{id}/copy?confirm_copy=true` | 按服务器初始提交参数复制为新的 `queued` 任务，重新选择账号并继承原服务器回推信息 |
| GET | `/api/v1/videos/generations/{id}` | 查询任务状态、生成参数、归档信息 |
| GET | `/api/v1/videos/generations/{id}/events` | 查看状态事件与错误 |
| POST | `/api/v1/videos/generations/{id}/recall` | 幂等召回原任务：复用原会话并按绑定卡片归档；数据库锁防止重复召回，绝不重新提交生成 |
| POST | `/api/jobs/{id}/account` | 待处理任务选定账号；传 `null` 恢复为进入处理前自动分配 |
| POST | `/api/v1/videos/generations/{id}/open-page` | 打开并绑定该任务自己的网页标签页，不切换到同账号其他任务 |
| POST | `/api/v1/videos/generations/{id}/close-page` | 只关闭该任务绑定的网页标签页，同账号其他任务不受影响 |
| POST | `/api/v1/videos/generations/{id}/open-window` | 激活任务所属账号的独立托管 Chrome 窗口；复用或打开对应会话标签，并按已持久化的视频卡片序号定位 |
| POST | `/api/v1/videos/generations/{id}/close-window` | 只关闭任务所属账号的浏览器窗口，不取消任务、不删除登录状态或生成结果 |
| GET/PATCH | `/api/settings/next-task-timer` | 查询或修改全局定时开关和倒计时秒数 |
| GET/PUT | `/api/settings/scheduled-dispatch` | 查询或设置每日批量调度开关与本地执行时间（`HH:MM`） |
| GET/PUT | `/api/settings/video-submit-mode` | 查询或设置进入调度后是否自动执行（`auto` / `manual`） |
| GET/PUT | `/api/settings/video-models` | 查询或设置所有账号统一使用的视频模型（`model`） |
| GET/PUT | `/api/settings/account-switch` | 查询或设置豆包回复、今日额度和近 7 天额度识别正则，以及单任务自动换号次数上限 |
| GET/PUT | `/api/settings/account-warmup` | 查询或设置批量养号使用的普通对话列表，每行一条 |
| GET/POST/PUT/DELETE | `/api/v1/videos/confirmation-presets` | 查询、新增、编辑或删除确认语预设；默认预设可编辑但不可删除，自动执行遇到确认步骤时实时使用该默认预设 |
| POST | `/api/v1/videos/generations/{id}/send-confirmation?confirm_send=true` | 从请求体选择 `preset_id`，随时向任务已记录的豆包会话页发送该确认语；重复发送可能再次触发生成或消耗额度 |
| POST | `/api/v1/videos/generations/{id}/download-result?confirm_review=true` | 兼容旧调用；内部使用统一召回流程 |
| POST | `/api/v1/videos/generations/{id}/push-result` | 把本地已归档视频主动回推给创建任务的 H3 服务 |
| POST | `/api/jobs/bulk-delete` | 永久删除所选任务及其归档视频，不写入 `data/trash`；进行中的任务拒绝删除 |
| GET | `/api/v1/videos/confirm-answer` | 返回当前默认预设中的确认语原文 |
| POST | `/api/v1/videos/generations/{id}/manual-result` | `needs_review` 人工核对并上传 MP4/WEBM 归档 |
| POST | `/api/v1/videos/generations/{id}/reconcile` | **仅**在已有该任务准确视频 URL 时尝试下载；不会重新生成 |
| GET | `/api/jobs/{id}/video` | 获取归档视频 |
| GET | `/api/v1/videos/capabilities` | 当前适配器能力说明 |

完整创建请求示例：

```json
{
  "account_id": "acc_xxxxxx",
  "project_id": "大妖也得为我打工",
  "episode_id": "EP01",
  "shot_id": "SHOT03",
  "prompt": "电影级3D半写实国漫，苏小棠在公房猛地抬头，暖色窗光，摄影机缓慢推进。",
  "mode": "image2video",
  "first_frame_asset_id": "asset_替换成上传图片返回的ID",
  "ratio": "16:9",
  "duration": 4,
  "idempotency_key": "dayao-ep01-shot03-v1",
  "auto_start": false
}
```

`mode` 支持：`text2video` / `image2video` / `first_last_frame` / `reference_images`。首尾帧模式还需 `last_frame_asset_id`；多参考图需要 `reference_asset_ids`（1～9 个）。`duration` 当前允许 `4`、`10` 或 `15`，`ratio` 为 `16:9`、`9:16`、`1:1`。**这些是当前适配器的校验范围，不是对豆包官网支持规格的保证。**

### 状态说明与安全边界

- `queued` 任务可主动启动；其他状态不得重复启动。
- 成功点击“生成”但无法确认提交时，任务转 `needs_review`。这时需要人工核对官网历史记录，避免双重计费。
- 重新启动服务时，若已有有效归档视频则恢复为 `downloaded`；其余未完成任务保守转 `needs_review`，不重发。H3 推送失败只记录 `delivery_state=failed` 和下次建议重试时间，不会把已归档视频改回 `needs_review`。
- 页面如果要求登录、验证码、额度、会员、风控确认，会停止执行并等待用户处理。
- ????????? HTTPS ?? CDN ???????/????????????? MP4/WEBM?????????????
- `data/` 有浏览器登录态、素材、私人媒体与数据库。绝不可提交到 Git、发给他人或公开共享。
- 新建账号档案时若名称留空，按 `doubao01`、`doubao02`… 顺序命名：取已有 `doubao+数字` 档案（含已归档）的最大编号 +1，编号不足两位补零，重号自动跳过；前端“添加账号档案”会预填这个名字，可改。
- “归档”只把账号移出列表，不动任何文件；“删除账号档案”会解除任务的账号关联（任务与已归档视频保留），并把该账号的登录资料与浏览器下载目录移动到 `data/trash/<时间>_<账号ID>/`，确认无误后可手动清空；`?purge_data=true` 直接删除不进回收目录。浏览器窗口未关闭或有任务在跑时会拒绝删除。

若设置环境变量 `DOUBAO_LOCAL_API_KEY`，`/api/v1/videos/*` 写/读接口要求请求头 `X-API-Key`；当前旧版管理 API 和静态前端仍仅用于可信本机环境，**不应暴露公网或不可信局域网**。实机脚本可从同名环境变量读取密钥。

## 文件结构

```text
docs/                        # API、测试报告与故障恢复说明
src/                         # 可运行源码
tests/fixtures/              # 本地测试图片素材
src/app.py                   # FastAPI 管理服务、账号、分镜、手工导入
src/web_api.py               # 兼容门面：保留旧导入、测试 monkeypatch 和调用入口
src/doubao_manager/web/config.py # 环境参数、选择器与运行常量
src/doubao_manager/web/models.py # API 请求模型与业务异常
src/doubao_manager/web/utils.py  # 时间、路径、轮询和步骤延迟工具
src/doubao_manager/web/quota.py  # 额度占用、结算与启动恢复
src/doubao_manager/web/schema.py # Web 任务表、迁移与投递索引
src/doubao_manager/web/automation.py # 豆包页面自动化、下载与校验
src/doubao_manager/web/api.py    # FastAPI 路由、任务编排、回推与事件
src/static/index.html        # Windows 本地管理台前端（网页应用）
src/static/styles.css        # 管理台样式
src/static/app.js            # 管理台交互逻辑
scripts/live_acceptance.py   # 在 Windows 已登录浏览器上做真实出片验收
selftest.bat                 # 离线自动化回归测试
test-live.bat                # 实机验收入口
setup.bat / start.bat        # 安装与启动
tests/                       # Chromium + API + 异常用例
requirements-test.txt        # 开发/测试依赖
data/                        # 含会话和视频；发布 ZIP 仅含空目录，升级时复制旧版整个 data
```

## 实际限制与后续适配

目前已确认豆包正式页面的普通参考图上传槽和提交控件，尚未完整确认提交后的结果卡片与真实下载地址。无验证时适配器会显式报错而非冒险重发。下一次实机验收应先人工核对当前 `SUBMISSION_UNCONFIRMED` 任务是否已经生成，再测试修复后的提交证据与结果下载识别。

### 从旧版本迁移账号（可选）

如果 V2 已有登录状态，请**先关闭 V2 与 V3 服务**，在一个尚未建立 V3 数据库的全新 V3 目录运行：

```powershell
python scripts/migrate_from_v2.py --from-dir "D:\DoubaoAccountDeskV2" --to-dir "D:\DoubaoAccountDeskV3"
```

脚本不会覆盖已有 V3 数据库，会复制账号资料目录与视频文件，更新新目录下的账号 profile 路径。迁移前请自己备份 `data/`；本功能只适用于旧版数据布局，不负责迁移远端账号权限或登录状态失效问题。
