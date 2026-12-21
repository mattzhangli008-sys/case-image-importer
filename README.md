# 病例图片自动识别导入工具（阶段 2）

这是独立本地导入代理，不修改现有业务 Compose。它提供 FastAPI 服务和浏览器工作台，SQLite 持久化文件指纹、任务、OCR、字段候选、模板版本、映射、审计与回放样本。

本文按当前 `app/`、`web/` 的实际调用链说明行为。后续改造见[病历录入优化实施计划](docs/medical-record-import-optimization.md)，其中包含工作包、依赖、验收和分阶段 LLM 参数。该计划尚未实现，不改变本文所述的当前行为。

> 当前自动流程允许合法候选覆盖普通字段已有非空值。低置信度、证据未精确对应以及跨报告值冲突通常生成问题提示，同时仍可写入合法值。请勿将“已保存有提示”视为已完成人工复核。`fill_empty_only`、`replace_existing` 配置当前未接入自动写入分支。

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

脚本保留本机 `.env`、`data\`、`outputs\`、`.venv\`、SQLite 数据库和日志。首次备份仅包含被替换的文件，不含病例数据库。后续同步只允许 `main` 快进更新。若已跟踪代码有本地改动，脚本会先把改动保存在 Git stash，再更新到远端版本；这些改动不会自动覆盖新版代码。若服务器仍运行旧版脚本并报 `Local changes detected`，可先执行 `git stash push -m before-sync`，再重跑 `sync.bat`。可运行 `git stash list` 查看备份，并用 `git stash show -p "stash@{0}"` 检查内容。需要恢复时先人工核对，再运行 `git stash apply --index "stash@{0}"`。若分支不符、存在本地提交或有未跟踪文件冲突，同步仍会停止。若上次强制中断后提示 `.sync-in-progress`，确认没有同步进程后再移除该空目录。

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
.\.venv\Scripts\uvicorn app.main:app --reload --port 18990
```

打开 <http://localhost:18990>。目录按 `<根目录>/<专病库>/<患者编号>/<文件>` 组织，患者目录内部支持任意层级子目录，患者编号仍取专病库下第一层目录名。支持图片和 PDF。

- 普通图片当前各建独立任务。系统尚未在 OCR 前把任意同文件夹图片聚合为同一报告。
- `page-001.png`、`page-002.png` 这类从 1 开始连续且页码唯一的截图序列可作为多页文档，仅首图创建任务。若后续页已有独立任务历史，扫描器保留原独立任务。
- PDF 逐页渲染临时 JPEG。每页先尝试上传对象，再调用配置的 OCR 服务，上传失败不阻止该页 OCR。原文件不改写，临时页图退出处理上下文后清理。
- 单个有效 OCR 页直接作为一份报告。多页文件先由 LLM 判断报告边界，分组失败时退回逐页报告并保留提示。当前没有“每张图片先绑定唯一子表单”的阶段。
- 每份报告独立路由和提取候选，随后汇总候选、关联图片、分批写入。跨报告普通字段冲突采用合法候选中置信度最高者，同分取后页，并保留问题。重复组按报告保留记录。

同一进程内，同一病例写入使用共用写锁。普通字段按表单分批，默认每批最多 50 个，依赖组可超过此数量。同一报告的同一重复组记录保持完整，跨表单依赖也会合并为一批。每批提交前重读病例原值和 CRF，提交后立即回读字段值、重复行及病例状态，核验成功再继续。自增表单携带已有行及本批变更。接口失败或回读不一致停止后续批次，保留已经核验的批次。重试写入会先检查未确认批次，并复用本任务已保存的重复行位置。

扫描器通过文件时间、大小、稳定计数及 SHA-256 跟踪文件，已有路径的任务保留历史，不会仅因内容变化就自动新建任务。首次扫描要求文件稳定，测试可设置 `IMPORT_STABILITY_SECONDS=0`。启动扫描、目录监听、定时扫描与“立即扫描”共用扫描器。后台工作线程只在自动处理开启且登录有效时取 `discovered`、`queued` 任务。

启动时会通过 `SYSTEM_API_URL` 读取系统项目中心可访问的专病库，并在扫描根目录下为每个库创建同名目录。本机直接运行时该地址默认是 `http://localhost:18000`；Docker 模式使用 `.env.example` 中的 `http://host.docker.internal:18000`，让容器访问宿主机系统。鉴权支持两种方式：直接将 Bearer Token 配置到 `.env` 的 `IMPORT_AUTH_TOKEN`；或者在“配置”界面设置系统用户名和明文密码（也可使用 `IMPORT_AUTH_USERNAME`、`IMPORT_AUTH_PASSWORD` 环境变量），导入器会调用 `/api/sys/auth/access/public/key` 获取公钥、按系统前端相同的 RSA 方式加密密码，再调用 `/api/sys/auth/login` 自动获取并缓存 token。用户名和密码会保存在导入器本地 SQLite 配置中，密码不会通过配置接口或页面回显；请确保该文件仅由受信任用户访问。若系统 API 需要指定用户上下文，可同时设置 `IMPORT_AUTH_UID`。列表读取失败会记录到导入器事件中，不会阻止服务启动，也不会删除已有目录。

“导入配置”中可选择本地或云端 LLM，设置 OpenAI-compatible API Base URL、模型名称、云端 API Key、请求超时、上下文长度及思考开关。页面还显示独立复核轮数，但当前自动主链没有调用独立争议复核。“保存并测试 LLM 连接”只发送合成文本。多页文件先按报告边界识别，再逐份报告通过轻量字段索引路由到可能的完整表单，报告之间不合并。普通表单以完整表单为最小单位；超过 500 个字段（作为两阶段召回的触发条件，不是截断点）或超过上下文预算的单个表单先进行字段召回，再对召回字段恢复完整选项、重复组和依赖定义做详细匹配；路由不确定或发现未覆盖 OCR 证据时扩大到全部表单或保留复核问题。详细请求使用精简字段元数据，完整 CRF 定义仍保存在本地用于确定性校验和写入。候选保留原始页码，之后仍按报告执行冲突检查。上下文长度默认 262144 tokens，单次报告请求会额外预留输出和安全空间；使用本地 Ollama 时，会按请求估算输入规模设置 `num_ctx`，并通过 `think` 配置思考模式；使用 LM Studio（默认端口 1234）时，会发送 `reasoning_effort` 和 `chat_template_kwargs.enable_thinking`。DashScope 与 DeepSeek 官方兼容接口也会收到相应的思考模式参数。API Key 保存在本地 SQLite，不会通过读取配置或配置事件回显；留空表示保留已存密钥，勾选清除密钥才会删除。Docker 默认本地地址为 `http://host.docker.internal:1234/v1`（适用于宿主机 LM Studio）。环境变量 `IMPORT_LLM_PROVIDER`、`IMPORT_LLM_BASE_URL`、`IMPORT_LLM_MODEL`、`IMPORT_LLM_API_KEY`、`IMPORT_LLM_DISPUTE_ROUNDS`、`IMPORT_LLM_TIMEOUT_SEC`、`IMPORT_LLM_CONTEXT_LENGTH`、`IMPORT_LLM_ENABLE_THINKING` 可以初始化配置；环境变量在服务启动时优先于 SQLite 中的 LLM 设置。

### 思考开关与当前复核边界

当前思考开关使用布尔配置 `llm_enable_thinking`，默认关闭，可通过页面“启用 LLM 思考模式”或 `IMPORT_LLM_ENABLE_THINKING` 设置。`LLMClient` 中请求温度固定为 `0`，当前没有逐阶段温度配置。Ollama、LM Studio、DashScope、DeepSeek 的参数适配见 `app/ai.py`，服务端是否实际支持取决于所部署模型和接口。

真实环境 Qwen4 的多模态能力已由用户确认。后续计划按阶段控制思考和温度，详见[阶段参数表](docs/medical-record-import-optimization.md#llm-stage-defaults)。已加入首轮阶段参数表与 Qwen4 预算/分档映射。当前端点序列化和合成云端连接测试已通过，真实本地端点和业务图像质量评测尚未完成。

当前 `Pipeline.run → evaluate_reports` 调用报告分组、表单路由、字段召回和字段建议，没有调用 `app/ai.py` 中的 `dispute()`。`llm_dispute_rounds` 虽可保存，也没有在此主链控制复核。当前设置类没有 `smart`、`deep`、智能复核时间预算和强度配置，`.env.example` 中相关注释不能作为已实现能力的依据。

OCR 使用 `OCRAdapter` 调用 `OCR_API_URL + OCR_ENDPOINT`，接口以 multipart 文件上传，读取 `text` 和 `pages`。返回模型名缺省为 `paddleocr`，实际后端由服务配置决定。设置 IMPORT_EXECUTION_MODE=analyze 时，当前已支持只分析执行路径。它读取项目 CRF、使用空的本地病例快照，并跳过病例查询/创建、附件上传/关联和病例写入。默认 write 保持现有运行模式。设置 IMPORT_OCR_PROVIDER=qwen4_multimodal 后，OCR 会将当前页图片以 OpenAI-compatible image_url 消息发送给配置的 Qwen4 cloud/local 端点，并要求忠实转录；默认 legacy 仍调用 OCR_API_URL。自动主链不调用业务系统 `ocr/recognize_img`。

上传、OCR、路由或模型建议的局部失败会保存问题，其他可用页、报告或批次仍可能写入。401/403、超时等错误不会授权绕过校验，但也不代表整个任务必定零写入。应结合写入批次及回读结果确认影响范围。

也可以直接使用 Docker：`docker compose up -d --build`。容器模式下用 `.env` 的 `IMPORT_HOST_ROOT` 指定宿主机目录，默认挂载 `./data/inbox`，容器内固定为 `/app/data/inbox`。

LLM 默认读取超时为 600 秒，连接超时为 15 秒；读取超时可在导入配置中调整为 5–3600 秒，较慢的本地模型可先尝试 1800 秒。界面中已有的超时配置仍被保留。长 PDF 请求只发送带页码的完整 OCR 正文，省去重复全文和坐标等 OCR 明细，原始 OCR 仍完整保存在本地。超时记录为 `ai_request_timeout`。可拆分的建议批次会在报告内缩小后重试，失败批次保留问题，其他可用候选仍继续处理。可调整等待时间后重试匹配。

## 阶段 2 能力

### 登录状态与专病库同步

- 工作台顶部显示当前系统用户名和登录状态。打开页面时会检查登录；未登录时弹出登录框，引导输入系统用户名和密码，自动处理队列等待登录后继续。
- 点击“重新登录 / 切换账号”可重新验证账号。每次登录成功都会重新请求该账号可访问的专病库列表，并在扫描根目录下补建对应目录；同步失败会在工作台明确显示，可点击“刷新专病库”重试。
- 页面每分钟检查登录状态并刷新专病库；展开“当前账号的专病库”可查看本次获取的列表。旧账号目录及其中的文件不会被自动删除，列表以当前接口返回结果为准。
- 切换账号会清除旧 Token、用户标识和专病库缓存。登录失败不会恢复旧会话；在配置页仅修改用户名时，必须为新账号重新输入密码。
- 密码保存在本机配置中供自动登录使用，但不会通过配置接口或页面回显。直接使用环境变量 Token 时，页面会标明用户名未设置。

## 通用模板导入与候选决策

工作台按实时 CRF 构造字段目录。当前详细提取使用精简字段元数据，包含字段名称、类型、单位、合法选项、重复组别名及依赖等，轻量表单索引包含表单名与字段名称列表。完整路径保存在本地字段定义中，当前详细候选请求没有发送完整表单/分组路径。当前代码不包含 README 旧版描述的 V13 逐格核对、基于 `import_rules` 的稳定键/列映射策略、智能查漏及通用坐标补录完整链路。`docs/import-v13-*.md` 等保留为历史设计或试验材料，能力以代码调用为准。

| 情况 | 当前自动处理 |
| --- | --- |
| 字段不存在、类型/选项/单位约束不通过 | 拦截候选并记录问题 |
| null 候选 | 跳过候选 |
| 候选表单与字段真实归属不符 | 更正到字段所属表单并提示 |
| 证据引句未精确匹配、低置信度、模型要求复核 | 保留合法建议值，记录问题，可继续写入 |
| 同报告同字段有多个合法候选 | 选置信度最高者，同分后处理候选替换前者 |
| 不同报告的普通字段值冲突 | 选置信度最高合法候选，同分取后页，保留 `cross_report_conflict` |
| 普通字段原值非空且不同 | 采用候选值，保留 `default_overwrite` 提示 |
| 重复组 | 新报告通常追加，本任务重试或人工修正复用已知行位置 |
| 重复组实例无法构建 | 跳过对应组，其他独立合法字段可继续 |
| 字段依赖不满足 | 拦截对应字段，其他独立合法字段可继续 |
| 重复行缺少必填子字段 | 提示缺失，仍可写入本行其他有效字段 |
| 病例状态未知、写前 CRF 改变 | 停止写入 |

当前按报告执行 `decide()`，再由 `reconcile_reports()` 汇总。没有检查检验类跨子表单禁入、前后阶段配对约束，也没有按图片来源子表单优先选择候选的确定性规则。

## 导入步骤与成功判定

当前完整处理顺序如下，阶段由 `Pipeline.stage()` 以 `import.step` 事件记录。

```mermaid
flowchart TD
    A[目录扫描与稳定性检查] --> B[建任务并排队]
    B --> C{自动处理开启且已登录}
    C -->|否| B
    C -->|是| D[精确匹配专病库与查询病例]
    D --> E{病例存在}
    E -->|否| F[创建病例]
    E -->|是| G[读取病例原值]
    F --> G
    G --> H[逐页上传对象并 OCR]
    H --> I{存在有效 OCR 文本}
    I -->|否| X[ocr_failed 并保留问题]
    I -->|是| J[读取实时 CRF 快照]
    J --> K[单页直接成报告 多页由 LLM 分组]
    K --> L[逐报告路由表单并提取候选]
    L --> M[类型校验与择优 汇总跨报告冲突]
    M --> N{CRF 是否改变}
    N -->|首次变化| J
    N -->|持续变化| Y[停止写入并保留问题]
    N -->|未变| O[保存最终候选并关联图片]
    O --> P[患者写锁内串行分批]
    P --> Q[重读病例与 CRF 校验组实例和依赖]
    Q --> R[提交本批 保持病例状态]
    R --> S{回读值及病例状态一致}
    S -->|否| T[停止后续批次 保留已核验部分]
    S -->|是且有下一批| Q
    S -->|是且全部结束| U[汇总任务状态]
```

检查 `status`、`error_code`、`error_message`、`steps`、`issues`、`write_batches`、`write_status`、`verify_status`、`imported_field_count` 和 `audits`。

- 有已核验结果且没有开放问题时通常为 `succeeded`。
- 有已核验结果且仍有开放问题时为 `succeeded_with_issues`。
- 没有核验成功结果且有待核项时为 `needs_review`。
- 本轮停在验证阶段且没有写入、没有开放问题时为 `scanned_no_fields`。
- 异常退出可能直接为 `ocr_failed`、`patient_unmatched`、`api_failed` 或 `needs_review`，之前已核验批次仍保留，不能只看任务状态推断是否写过数据。

`finish()` 按本轮写入结果、已有回读状态、开放问题和当前阶段汇总状态。回读一致只能证明保存值与提交值相同，不能证明识别及表单归属正确。

## 重试与人工处理

| 入口 | 当前行为 |
| --- | --- |
| `POST /api/tasks/{id}/retry` | `full` 模式，重新跑完整链路，已有上传元数据可复用，OCR 会重跑 |
| `POST /api/tasks/{id}/retry-ocr` | 仅重跑 OCR，成功后停在 `needs_review / ocr_completed`，需随后重试匹配 |
| `POST /api/tasks/{id}/retry-matching` | 复用 OCR 和图片记录，重读病例与模板，重跑 LLM 匹配及后续写入 |
| `POST /api/tasks/{id}/retry-write` | 复用已保存候选，先核验未确认批次，再重校验并续写，不调用 OCR 或 LLM |
| `POST /api/tasks/{id}/recheck` | 回读未确认批次，仍有未提交字段时提示继续重试写入 |
| `POST /api/tasks/{id}/re-evaluate` | 旧开放问题标记为 superseded 后排队，当前未显式重置 `processing_mode`，运行方式取任务已保存模式 |
| `POST /api/tasks/{id}/issues/{issue_id}/resolve` | 人工指定字段修正并保存回读，或指定子表单关联图片，记录处理人和审计 |

`acknowledge` 仅可关闭已经按规则采用的提示。人工输入仍检查模板快照、字段归属、类型与依赖，并通过统一写入回读路径。人工修正重复组时可能复用本任务已知实例。旧 `confirm` 接口不接受任意字段写入，只负责排队。

### 配置与界面限制

- `fill_empty_only`、`replace_existing`、`move_after_success` 可存储，但当前自动主链没有使用这些配置控制补空、覆盖或成功后归档。请勿依赖开关避免覆盖。
- 当前工作台可以查看原图、OCR、报告分组、字段建议、问题、AI 调用、写入批次及审计。
- 任务详情面板提供“log导出”按钮，对应 `GET /api/tasks/{id}/log.txt`。导出文件按事件顺序包含当前任务截至导出时已保存的导入步骤、OCR、字段匹配、AI 调用、写入回读、问题处理和审计记录。文件含患者信息，请妥善保管并在分享前脱敏。
- 当前不存在名为“用已有识别结果自动补空”的独立接口。`retry-write` 复用候选，但仍按当前覆盖规则执行。

## 开发验证

```bash
python -m pytest -q
node --test tests/*.cjs
```

早期设计和试验记录见[历史实施记录](docs/import-v3.md)、[V12 说明](docs/import-v3-recovery.md)和[V13 试验材料](docs/import-v13-rc2.md)。后续工作包及新流程见[病历录入优化实施计划](docs/medical-record-import-optimization.md)。
