# 病例图片自动识别导入工具（阶段 2）

这是按需求文档设计的独立本地导入代理，不修改现有业务 Compose。它提供 FastAPI 服务和浏览器工作台，SQLite 持久化文件指纹、任务、OCR、字段候选、模板版本、映射、审计与回放样本。

## 启动

### Windows 原生模式

从 `localdeploy` 根目录执行 `setup-python.bat`，脚本会检查 Python 3.11、创建或重建
`.venv`、复制 `.env` 并安装 `requirements.txt`。完成后可以运行：

```powershell
.\start.ps1
```

也可以在资源管理器中双击 `start.bat` 启动；需要重启时运行 `restart.bat`。两个 BAT
脚本也支持传入端口，例如 `start.bat 19000` 或 `restart.bat 19000`。

重启脚本会结束导入器的 Python/Uvicorn 进程树（包括 reload 子进程），并等待端口释放。若停止进程时报权限错误，请以管理员身份运行 `restart.bat`；若端口仍被占用，错误中会列出占用进程的 PID、父 PID 和命令行，请据此检查其他程序或自动拉起进程的 Windows 服务。无法识别为导入器的占用进程不会被自动终止。

日常启动不会重复安装依赖。启动脚本相对工具目录使用 `.venv\Scripts\python.exe`，
并检查该解释器是否可运行；虚拟环境缺失或失效时，会自动调用根目录的
`setup-python.bat` 重建。Windows 虚拟环境会记录创建它的 Python 安装位置，不能直接
跨电脑复制使用；新电脑需先安装 Python 3.11，供脚本在本机重建虚拟环境。

### Windows 服务器从 Git 同步代码

服务器需安装 Git for Windows，能访问本项目的 GitHub 仓库，并已有 Python 3.11。脚本优先使用项目的 `.venv`。首次接入无需手动执行 `git init`，也无需迁移数据目录。

1. 等待导入任务结束，把 [sync.bat](sync.bat) 单独复制到原项目目录，与 `requirements.txt` 和 `app` 同级。首次运行需要对项目目录及其父目录有写权限。
2. 双击 `sync.bat`，如 Git 提示登录，使用有仓库读取权限的账号。脚本从 [GitHub 仓库](https://github.com/mattzhangli008-sys/case-image-importer) 拉取 `main`。首次运行会将仓库同名的旧文件备份到项目旁的 `case-image-importer-backup-时间戳-随机串` 目录，再用仓库版本覆盖这些文件。**服务器上单独修改过的代码也会被替换**，请从备份核对需要保留的改动。其它旧文件会留在原处。
3. 显示 `Synced to` 表示代码已更新。若依赖有变化，在项目目录执行 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。确认没有进行中的任务后运行 `restart.bat`，自定义端口请带上原端口号。显示 `Already up to date` 时无需因本次同步重启。

脚本保留本机 `.env`、`data\`、`outputs\`、`.venv\`、SQLite 数据库和日志。首次备份仅包含被替换的文件，不含病例数据库。后续同步只允许 `main` 快进更新。已跟踪文件有本地改动、分支不符或有冲突时会停止，可用 `git status` 检查。若上次强制中断后提示 `.sync-in-progress`，确认没有同步进程后再移除该空目录。

如需定时同步，先用计划任务的运行账号手动同步一次，确认 Git 无需交互登录。在 Windows 任务计划程序中选择业务空闲时段，程序填 `cmd.exe`，参数示例如下，路径按实际安装位置修改。

```bat
/d /c call "D:\localdeploy\case-image-importer\sync.bat" --no-pause
```

`--no-pause` 跳过按键等待，成功返回 0，失败返回非零。脚本只从远端获取代码，不会向仓库提交文件、安装依赖或自动重启服务。

### 手动启动（兼容旧流程）

```powershell
cd case-image-importer
Copy-Item .env.example .env
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
\.venv\Scripts\uvicorn app.main:app --reload --port 18990
```

打开 <http://localhost:18990>。目录按 `<根目录>/<专病库>/<患者编号>/<文件>` 组织，患者目录内部也支持任意层级的子目录；扫描时患者编号仍取专病库下的第一层目录名。支持图片和 PDF。PDF 会逐页渲染为临时 JPEG、分别上传和 OCR；`page-001.png`、`page-002.png` 这类连续编号截图也会作为一份多页文档扫描。随后按报告边界归并同一报告的续页，每次只针对一份报告进行表单和字段匹配；所有报告结束后再做患者级字段冲突检查、关联图片，随后按报告和表单分批写入并逐批回读，避免不同报告交叉补字段。源 PDF 或截图不会被改写，临时页图在任务结束后自动清理。首次扫描要求文件稳定；测试时可将 `IMPORT_STABILITY_SECONDS=0`。

同一导入器进程内，同一患者的多个文件会共用写入锁。写入默认串行分批执行：同一份报告的同一条自增记录不拆开，普通字段按表单分批，每批最多 50 个；存在依赖的字段会保持在同一批，因此依赖组可以超过此上限。每一批提交前重新读取病例原值和 CRF 结构，提交后立即回读核验，成功才继续下一批。自增表单按业务 API 要求携带已有行及本批变更，避免后批覆盖前批。出错或回读不一致时停止后续批次，保留已核验批次和准确的字段计数；“重试写入”先核验未确认批次，再续写未完成部分，不重复追加已经核验的记录。任务详情可查看各写入批次状态。

启动时会通过 `SYSTEM_API_URL` 读取系统项目中心可访问的专病库，并在扫描根目录下为每个库创建同名目录。本机直接运行时该地址默认是 `http://localhost:18000`；Docker 模式使用 `.env.example` 中的 `http://host.docker.internal:18000`，让容器访问宿主机系统。鉴权支持两种方式：直接将 Bearer Token 配置到 `.env` 的 `IMPORT_AUTH_TOKEN`；或者在“配置”界面设置系统用户名和明文密码（也可使用 `IMPORT_AUTH_USERNAME`、`IMPORT_AUTH_PASSWORD` 环境变量），导入器会调用 `/api/sys/auth/access/public/key` 获取公钥、按系统前端相同的 RSA 方式加密密码，再调用 `/api/sys/auth/login` 自动获取并缓存 token。用户名和密码会保存在导入器本地 SQLite 配置中，密码不会通过配置接口或页面回显；请确保该文件仅由受信任用户访问。若系统 API 需要指定用户上下文，可同时设置 `IMPORT_AUTH_UID`。列表读取失败会记录到导入器事件中，不会阻止服务启动，也不会删除已有目录。

“导入配置”中可选择本地或云端 LLM，设置 OpenAI-compatible API Base URL、模型名称、云端 API Key、争议复核轮数、请求超时、上下文长度及思考模式；思考模式默认关闭。“保存并测试 LLM 连接”只发送合成文本。多页文件先按报告边界识别，再逐份报告通过轻量字段索引路由到可能的完整表单，报告之间不合并。普通表单以完整表单为最小单位；超过 500 个字段（作为两阶段召回的触发条件，不是截断点）或超过上下文预算的单个表单先进行字段召回，再对召回字段恢复完整选项、重复组和依赖定义做详细匹配；路由不确定或发现未覆盖 OCR 证据时扩大到全部表单或保留复核问题。模型目录只发送匹配和值映射需要的元数据，完整 CRF 定义仍保存在本地用于确定性校验和写入。候选保留原始页码，之后仍按报告执行冲突检查。上下文长度默认 262144 tokens，单次报告请求会额外预留输出和安全空间；使用本地 Ollama 时，会按请求估算输入规模设置 `num_ctx`，并通过 `think` 配置思考模式；使用 LM Studio（默认端口 1234）时，会发送 `reasoning_effort` 和 `chat_template_kwargs.enable_thinking`。DashScope 与 DeepSeek 官方兼容接口也会收到相应的思考模式参数。API Key 保存在本地 SQLite，不会通过读取配置或配置事件回显；留空表示保留已存密钥，勾选清除密钥才会删除。Docker 默认本地地址为 `http://host.docker.internal:1234/v1`（适用于宿主机 LM Studio）。环境变量 `IMPORT_LLM_PROVIDER`、`IMPORT_LLM_BASE_URL`、`IMPORT_LLM_MODEL`、`IMPORT_LLM_API_KEY`、`IMPORT_LLM_DISPUTE_ROUNDS`、`IMPORT_LLM_TIMEOUT_SEC`、`IMPORT_LLM_CONTEXT_LENGTH`、`IMPORT_LLM_ENABLE_THINKING` 可以初始化配置；环境变量在服务启动时优先于 SQLite 中的 LLM 设置。

当前任务链路直接使用配置的 PaddleOCR API 和独立 OpenAI-compatible LLM，不调用业务系统 `ocr/recognize_img`。请先在测试专病库和测试患者目录验证字段/表单归属、图片关联及病例状态保持，再启用真实目录处理。云 API Key 的 IP 限制必须允许 importer 主机的出口地址；遇到供应商 401/403 时任务会进入可见问题，不会重试或降级写病例。

也可以直接使用 Docker：`docker compose up -d --build`。容器模式下用 `.env` 的 `IMPORT_HOST_ROOT` 指定宿主机目录，默认挂载 `./data/inbox`，容器内固定为 `/app/data/inbox`。

LLM 默认读取超时为 600 秒，连接超时为 15 秒；读取超时可在导入配置中调整为 5–3600 秒，较慢的本地模型可先尝试 1800 秒。界面中已有的超时配置仍被保留。长 PDF 请求只发送带页码的完整 OCR 正文，省去重复全文和坐标等 OCR 明细，原始 OCR 仍完整保存在本地。超时会单独记录为 `ai_request_timeout`，不会跳过复核写入患者字段；可调整等待时间后重新评估。

## 阶段 2 能力

### 登录状态与专病库同步

- 工作台顶部显示当前系统用户名和登录状态。打开页面时会检查登录；未登录时弹出登录框，引导输入系统用户名和密码，自动处理队列等待登录后继续。
- 点击“重新登录 / 切换账号”可重新验证账号。每次登录成功都会重新请求该账号可访问的专病库列表，并在扫描根目录下补建对应目录；同步失败会在工作台明确显示，可点击“刷新专病库”重试。
- 页面每分钟检查登录状态并刷新专病库；展开“当前账号的专病库”可查看本次获取的列表。旧账号目录及其中的文件不会被自动删除，列表以当前接口返回结果为准。
- 切换账号会清除旧 Token、用户标识和专病库缓存。登录失败不会恢复旧会话；在配置页仅修改用户名时，必须为新账号重新输入密码。
- 密码保存在本机配置中供自动登录使用，但不会通过配置接口或页面回显。直接使用环境变量 Token 时，页面会标明用户名未设置。

回归验证：`python -m pytest -q`；登录交互回归：`node --test tests/test_auth_ui.cjs`。

- watchdog 文件事件监听，60 秒增量校准扫描，进程重启后从 SQLite 恢复队列。
- WebSocket `/api/events/ws` 与 SSE `/api/events`，前端自动刷新任务状态。
- 动态读取项目中心和业务专病库；自动任务由系统 `ocr/recognize_img` 按 CRF 模块识别，工具不再运行本地 OCR 或本地字段匹配。
- 写入前计算差异类型（新增、相同、冲突、低置信度/无法映射）。按 `case_no` 查询患者：查不到时通过专病库病例创建接口新建，查到时加载当前病例后更新；导入默认只填充空字段，配置“覆盖图片识别到的已有字段”后会覆盖本次识别到的已有字段。原图按业务前端相同的预签名上传和病例图片关联流程自动保存。
- 批量人工确认、成功后按时间归档、可选附件关联、模板版本缓存、按专病库字段映射和失败样本回放。

业务 API 路径通过 `app/adapters.py` 集中适配，无法连接时 OCR 使用本地 PDF 文本/sidecar 文本降级，业务写入在未配置地址时使用本地幂等模拟，便于联调和验收。

## 导出导入日志

在任务工作台点击一行，选择详情顶部的“log导出”。浏览器将下载 UTF-8 文本文件 `import-任务ID-UTC时间.txt`。导入中也可以导出，文件包含点击时已保存的记录。若要查看最终结果，请在任务结束后再次导出。

文件按事件顺序列出导入步骤和重试记录，并分节提供 OCR 原文、报告分组、AI 调用输入输出、字段匹配、复核、写入与回读、审计和任务快照。折叠内容也会导出。文件含患者信息，请妥善保管，分享前请脱敏。

## 导入步骤与成功判定

每个文件都按以下顺序处理，步骤会以 `import.step` 事件写入 SQLite 的 `events` 表，并通过 `GET /api/tasks/{id}` 的 `steps` 字段返回：

1. 扫描目录、等待文件稳定、计算 SHA-256，并创建任务。
2. 按专病库目录匹配项目，按患者目录查询病例；查不到时调用病例创建接口。
3. 读取实时 CRF Schema 和病例当前值，上传并关联原图。
4. 先按文件名/模块提示尝试可能的 CRF 模块；没有得到有效字段时扩展到全部模块，按批次继续尝试，直到得到有效结果或全部模块失败。
5. 使用系统 `recognize_img` 返回的真实字段结果形成候选和差异记录；不再使用本地 OCR 或本地匹配兜底。
6. 当前部署的系统识别接口会自行回填病例空字段。默认自动任务不再重复调用 `case/v1/disease/update`，只回读病例核验识别结果；只有显式开启“覆盖已有字段”时，才由导入器执行更新。
7. 重新调用 `GET /api/dr/{code}/case/{case_id}`，逐字段核对系统回填值。只有所有字段都回读且值一致，任务才会进入 `succeeded`；否则进入 `api_failed`，错误码为 `write_not_persisted`。
8. 人工确认是唯一允许由导入器显式调用 `PUT /api/dr/{code}/case/v1/disease/update` 的路径，并同样执行回读核验。

审查某个任务时，先看 `status`、`error_code`、`error_message`，再看 `steps`、`audits` 和 `case.update.verified` 事件。旧任务在修复前已标记为成功的记录不会自动重新回读，建议对其执行“回放/重试”以获得新的核验结果。

病例导入 V3 的规则配置、离线验收和平台联调步骤见[实施记录](docs/import-v3.md)。
