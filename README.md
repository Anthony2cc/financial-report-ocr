# 财报 OCR

面向审计报告的本地/内网 Web 系统：接收 PDF，识别财务报表，按会计勾稽关系校验并动态修复，在浏览器中保留来源证据供核对，最后把确认数据填入旧版 `.xls` 模板。首页产品名称为“财报OCR”。

新上传的 PDF 先进入“待开始”队列，不会立即调用 MinerU；用户点击“开始任务”后才启动。未填写四大主表页码时，原 PDF 整本提交给 MinerU。填写页码的任务优先提交，远端 MinerU 识别最多默认并行 8 份，可通过 `FINANCIAL_OCR_CONCURRENCY` 调整为 1 至 16。OCR 结果按完成顺序尽早进入串行校准和 XLS 导出，不等待批次中最慢的一份。MinerU 官方接口文档允许单次批量申请最多 200 个文件的上传链接，但本服务按 PDF 分别提交并以有界并发处理。主界面的“**四大主表**”按一个工作区查看资产负债表、利润表、现金流量表和所有者权益变动表；现金流量表补充资料和报表基本信息单独呈现。金额保留源单位用于核对，适配导出时统一换算为元。

上传页默认自动识别报表口径，也可指定合并、母公司或单体口径。可填写“四大主表”范围缩小 OCR 输入，补充资料另行填写。页码范围内各页依据 MinerU 内容确认表种和口径；审计正文明确列出主表时，按该清单判断报告所需表格。合并表和母公司表交错出现时，两个范围可以重叠，程序依据表题及表格内容归类。

主表页码范围偶尔包含独立的现金流量表补充资料页时，程序会从主表候选中分离；若同口径另填了补充资料页，优先采用单独指定页。若现金流量表和补充资料被 MinerU 识别为一个左右并排表格，程序依据两侧的列区内容判断是否拆分，并保留来源页码及原表行列坐标。WebUI 页码都按原 PDF 物理页填写；同页混合时可在两栏重复填写该页。详情页“查看初始识别结果”可查看 MinerU 返回的排版预览，并展开原始 Markdown。

主表名称被 OCR 漏掉时，程序会用表内字段组合辅助判型：资产及负债余额合计、营业收入及利润小计链、经营／投资／筹资现金流分组，以及权益组成列与期初／变动／期末行组。单个“净利润”“资本公积”等共享字段不足以确认表型，多种表型同时命中时保留待确认。权益表中的“少数股东权益”可能只是通用模板空列；空白、横线、零值、不可解析值和栏次编号都不能证明合并口径。只有定位到明确权益金额列中的非零正文金额才辅助确认合并；与单体／母公司配置冲突时显示具体金额及来源行列。空列也不能反推母公司口径，重叠页码仍需其他口径证据。单独指定的补充资料页未识别到目标表时仅提示警告，不阻断已确认的主表。

**仅校验报告期。** 比较期数据保留作原文参照，不单独执行勾稽或自动修复，也不因比较期自身不平阻止报告期导出。报告期公式所需的期初余额仍参与验证，例如“期初现金＋本期净增加＝期末现金”。未确认期间不能当作比较期跳过。旧版本产物需要重新校验，生成明确标注当前校验范围的阶段二交付后才能导出。

新报表项目按原表性质和流动性自动适配旧 XLS：支持合同成本、长期合同项目、碳排放权、数据资源、金融保险专用科目、租赁还款和留抵退税等扩展，并在校准与导出中保持同一损益方向。总项与明细避免重复计入；合并列示有足够分项金额时自动拆分。程序保留源准则计量金额，执行旧模板兼容填报，不重新计算旧准则收入、资产或负债。规则、自动判断条件、必要证据及财政部依据见 [模板映射说明](docs/template-mapping.md)。

现金流量表补充资料只提取**间接法调节、非现金事项、现金变动**三部分，WebUI 按口径与完整期间合并显示，保留小节标题和原文定位。跨页续表仅在相邻页、口径一致且源表列索引可对应时继承期间；若 MinerU 把某期间列识别为跨多行图片占位，还要求该图片覆盖大部分表格行，才按原始网格列位置继承缺失表头，列位置或期间冲突时不猜测。“现金和现金等价物的构成”整部分排除，不生成结构化金额、不勾稽、不修复、不导出；与其同页或同表的现金变动部分继续保留。原 PDF 和原始 OCR 响应仍留档。包含旧现金构成数据的交付需重新识别后校验。

## 快速启动

普通用户可先阅读 [简短使用说明](使用说明.txt)。

统一启动入口为 `start_web.py`，支持 Windows、macOS 和 Linux 的路径、进程锁与虚拟环境布局，要求 Python 3.9+（新部署建议 3.11+）。启动器会创建 `.venv`、在需要时安装程序和 Web 依赖，并以一个 Uvicorn worker 启动 Web 服务和队列 Worker；上传只创建待开始任务，点击“开始任务”后，Worker 按有界并发提交 MinerU 识别，结果按完成情况进入串行校准；报告期校验通过后才进入 XLS 导出。

```bash
./start_web.sh
# Windows：start_web.cmd，或 py -3 start_web.py
# 通用入口：python start_web.py
# 不自动打开浏览器：python start_web.py --no-browser
# 只检查、不启动或安装：python start_web.py --check --no-install
```

默认地址：`http://127.0.0.1:8000`。start 脚本会在服务成功启动并开始监听后自动打开系统默认浏览器；端口被占用或启动失败时不会打开页面。`--check` 不打开浏览器；`--no-browser` 或 `FINANCIAL_OPEN_BROWSER=0` 可关闭自动打开。无图形桌面的 Linux 会保留终端地址供手动访问；浏览器启动失败不影响服务运行。监听本机以外地址前，必须同时配置 `FINANCIAL_WEB_USER` 和 `FINANCIAL_WEB_PASSWORD`；脚本会拒绝无 Basic Auth 的网络监听。生产内网部署还应由反向代理提供 HTTPS、访问控制和网络隔离。不要把 Token、密码或包含敏感财务数据的工作目录提交到版本库。

MinerU 凭据按优先级从环境变量 `MINERU_API_TOKEN` / `MINERU_TOKEN`、WebUI 保存的 `FINANCIAL_DATA_DIR/mineru-api.md`、`FINANCIAL_TOKEN_FILE` 指定文件读取；未设置数据目录时 WebUI 密钥保存在默认数据目录中，POSIX 系统将文件权限设为 `0600`；Windows 使用数据目录继承的访问控制。首页顶栏“配置ocr API”可保存 MinerU API Key；若环境变量已配置密钥，WebUI 会提示该密钥由服务器管理且不可覆盖。Token 文件已由 `.gitignore` 排除。可用项目根目录 `.env` 保存本机配置，启动器按 dotenv 格式读取，不执行 Shell 命令；同名配置以 `.env` 为准。

已在 macOS ARM64 和 Debian 12 ARM64 实机验证。Debian 12 验收环境为 aarch64、Python 3.11.2、glibc 2.36，PyMuPDF 1.26.5 使用 manylinux 2.28 aarch64 wheel；全量测试 296 项通过，启动器依赖/配置检查、Web 首页与会话 API HTTP 冒烟、队列清理和服务优雅关闭均通过，中文扫描页的本地探测也完成冒烟验证。启动代码不绑定 CPU 架构，但安装仍取决于依赖提供的二进制包：项目锁定的 [PyMuPDF 1.26.5 发布文件](https://pypi.org/project/pymupdf/1.26.5/#files)覆盖 macOS ARM64/x86_64、Windows x86_64、Linux ARM64/x86_64；Linux ARM64 wheel 要求 glibc 2.28+，未提供 Windows ARM64 wheel。Windows ARM64 原生构建以及 macOS、Windows、Linux x86_64 的完整实机验收仍需后续完成，不能据此视为已有所有平台的成品安装包。

Linux 后台服务可调用 `python start_web.py --no-install --no-browser`；部署前先完成依赖安装，并配置服务用户可写的数据目录。端口、数据路径及其他参数见下方配置表。

## 扫描页定位与 MinerU 的分工

没有填写四大主表页码范围时，程序将原 PDF 整本直接提交给 MinerU，由 OCR 结果识别表种和报表口径。填写主表范围后，程序按原 PDF 物理页码切页。扫描表及不同企业使用的表格标题由整本 OCR 内容识别。

如果 MinerU 未识别出报表金额单位，程序会在远端 OCR 完成后，对已识别报表页定向补读单位；主表页码定位使用 MinerU 整本识别结果。

附注中的业务/地区分部、抵销与合计披露不会仅因含“营业收入、利润总额、净利润”而并入主利润表，原始网格仍保留供查看。已知分段标题若被拼入冒号后的纯数字噪声，只在所有金额格均为空白/横线时清理语义标题，不修改源标题或金额。利润表未列“营业总成本”时可按已列示核心成本识别收入区边界；未单列收入明细仅使该明细拆分规则不适用，营业利润及跨表核验仍严格执行。

## 处理流程

1. **接收与排队**：上传一个或多个 PDF，可为四大主表范围、各口径补充资料及审计正文指定原 PDF 物理页码。未填写四大主表范围时整本 PDF 直接进入 MinerU。服务检查 PDF 可读性和大小，将原 PDF、SHA-256 和待开始任务写入 SQLite；点击“开始任务”后，用户填写范围的任务优先提交。
2. **识别与结构检查**：`src.pipeline.run_pipeline` 准备 PDF 并调用 MinerU，保留页码映射、初始 Markdown、版面数据和校准前 JSON。已识别但单位或口径未知的表格进入待调整，仍可显示、编辑；缺少物理页码不阻止校准。未分类表格保留原始网格。
3. **配平与修复**：`scripts.self_evolve.evaluate_report` 调用共享勾稽、轻量期间/列引用检查及动态修复；OCR 原始 JSON 不被覆盖。生产调用默认不生成截图，开发 CLI 可显式生成视觉证据。
4. **修改与重校验**：表格按原 PDF 财报还原，报告期金额及跨期勾稽必需的期初格可编辑；比较期金额列并排只读，仅在报告期跨期勾稽引用时开放。清空表示空白/未披露，撤回恢复 OCR 原值再校准；审计日期/文号可手填且页码可选。单位、口径、报告期列和科目归并均由程序自动识别，界面不提供人工设置或归并入口。修改保存为轻量版本覆盖记录，仍保留基础版本冲突检查。
5. **旧版 XLS 导出**：先生成映射诊断，再逐口径判断。只有该口径的报告期勾稽全部配平、映射无未决阻断且 XLS 公式回读通过，才原子发布文件。母公司失败不会删除已验证的合并文件。纯 Python BIFF8 只写静态输入、指定文本、公式缓存和重算标志，不覆盖公式记录；不存在的补充资料不会跨口径借数。

单规则仅允许唯一的单字符字形候选，须精确消差、无竞争、不破坏已平关系。两条独立公式唯一锁定同一有限十进制金额时，可修复任意非空非横线值，不再强制匹配字形白名单；没有字形解释时记录 `arithmetic_consensus`。空白/横线只提示推算候选，不自动填入。搜索截断、有竞争候选或邻居残差恶化均保留人工复核。阶段三直接读取当前修订结果，不重放阶段一/二或核验整套输入指纹。

任务状态与待开始/手动开始流程不变。未通过的口径保留诊断和可编辑数据，不提供强制草稿导出；已通过口径可以下载。未提交的浏览器草稿不会隐藏上一版已核验文件，提交后必须等待新版本验证。

## MinerU 结果回调

WebUI 的“配置ocr API”中新增“结果回调通知”：填写与 API Key 同一账户的 **用户 UID**（在 MinerU 个人中心查看），以及**当前这套服务的公网根地址**，保存后生效。也可以在 `.env` / 服务环境中设置 `MINERU_UID` 与 `FINANCIAL_PUBLIC_URL`；环境配置优先。程序会自动生成 `/api/mineru/callback/<随机登记号>` 地址和每次提交独立的 seed，无需用户填写。公网反向代理应把该 POST 路径转发给本程序，不应额外拦截通知请求。

两项填齐后，新提交和自动修复的二次 OCR 都使用 callback。MinerU 完成时，程序对原始 `content` 字符串按 `SHA256(uid + seed + content)` 验签，再核对批次与文件标识；结果提交 SQLite 事务后才返回 HTTP 200，并立即唤醒对应线程下载，随后进入串行校准和导出。重复通知会正常确认，终态不被迟到的运行中通知覆盖，下载成功后移除暂存下载链接。已登记任务在进程重启后继续接收旧签名，修改 UID 不改变在途任务的验签依据。清除队列同时删除回调登记，迟到通知不会恢复已清除任务。

回调期间不再每 5 秒查询远端；默认每 120 秒进行一次兜底查询，防止网络丢失通知或 MinerU 重发耗尽后一直等待。日志明确区分“等待回调”“已验证回调”“低频兜底查询”。回调通常减少查询次数及完成后的发现延迟，不加快 MinerU 的排队和 OCR。填写错误的 UID/公网地址会导致通知无法通过，届时依靠兜底查询获取结果。

**本机 `127.0.0.1` 不能直接接收 MinerU 回调。** 需有转发到本机的公网隧道；不能把 VPS 的地址填给本地实例，因为两套程序的任务登记不同。没有填齐回调配置、CLI 直接运行以及启用回调前已提交的远端任务，保留原轮询方式，不重复上传。离线模式仍禁止远端请求。协议依据：[MinerU 官方 API 文档](https://mineru.net/apiManage/docs)。

## Web 界面与 API

- `GET /`：任务上传与任务列表。
- `GET /jobs/{job_id}`：任务详情与校准页面。
- `GET /api/session`：会话 CSRF Token、服务模式和上传限制。
- `GET/POST /api/config/mineru/callback`：读取或保存 UID 和公网地址；环境变量管理的字段不可覆盖。
- `POST /api/mineru/callback/{registration}`：MinerU 通知入口，校验签名并持久化结果，限制 UTF-8 JSON 请求不超过 1 MiB。
- `GET /api/config/mineru`、`POST /api/config/mineru`：查询 MinerU API Key 配置状态或保存新密钥；接口不会回传密钥内容。
- `GET /api/jobs`、`GET /api/jobs/{job_id}`：任务列表及详情。
- `GET /api/jobs/page?limit=50&cursor=...&q=...`：游标分页与全库文件名/任务 ID 搜索，返回任务、下一页游标及全库统计；旧列表接口继续兼容。
- `GET /api/jobs/{job_id}/state?after_event=...`：轻量状态、内容版本和新增事件。详情页仅在内容版本变化后重新获取完整报表。
- `POST /api/jobs`：multipart 上传；`files` 可重复，`config` 为页码和口径 JSON，返回待开始任务及 `202`。
- `POST /api/jobs/start`：启动所有待开始任务；已填齐页码的任务优先，返回启动数量。
- `POST /api/jobs/clear`：停止当前任务并异步清除全部任务与任务文件，返回 `202`；`GET /api/jobs/clear` 查询清理进度、删除数及失败原因。
- `POST /api/jobs/{job_id}/revalidate`：提交带基础版本号的修改并排队重校验；通过后自动导出，未通过不开放下载，返回 `202`。
- `POST /api/jobs/{job_id}/retry`：重新识别，可附新页码配置，返回 `202`。
- `GET /api/jobs/{job_id}/source.pdf`：查看原 PDF；详情页链接可用 PDF 页码锚点定位。
- `GET /api/jobs/{job_id}/download`：下载当前结果；可传 `?scope=consolidated` 或具体口径分别下载，多文件时返回 ZIP。
- `GET /health`：服务、并发识别配置及队列 Worker 健康状态。

除 MinerU 专用回调 POST 外，所有写请求均校验 CSRF Token 和同源 Origin；启用 Basic Auth 后受 HTTP Basic 认证保护。回调只凭每次提交独立的 UID/seed/content 签名验真，并严格绑定批次和文件标识，不使用网页会话。数据库用 SQLite WAL 和事务维护任务顺序、版本及事件。不要以多个 Uvicorn worker 启动；操作系统文件锁会拒绝同一数据目录中的第二个串行 Worker。

任务列表每页默认显示50项。详情展示使用有界缓存，状态轮询仅以文件 stat 元数据及版本标识判断变化，不读取整份 JSON 做哈希。产物引用相对所属 JSON/任务目录保存，并兼容搬迁后的旧绝对路径。原 PDF 和 XLS 下载仍检查任务目录归属、存在与可读性，但不重复全文哈希。浏览器发现其他版本更新时保留未提交修改并提示冲突。

详情页顶部的“实时处理日志”按北京时间记录每个阶段：是否跳过全书探测、切页耗时和原 PDF 物理页码、缓存命中或上传、MinerU 远端排队/识别、结果下载、损坏页重试、结构检查、报告期校准及导出。填齐四大主表、补充资料（或明确选择无补充资料）和审计正文页码时，日志会明确显示跳过全书探测；`pending` 表示 MinerU 远端排队，并非本地仍在扫描 PDF。每 30 秒记录一次等待时长。回调模式等待完成通知，通常没有持续的远端页数进度；兜底查询或轮询返回页数时再显示页数，不把本机等待误报为已识别。前端约每 2.2 秒读取新增日志，窗口保留最近 500 条；上滚查看旧记录会暂停自动跟随，可点击“跟随最新日志”恢复。日志更新不刷新整张报表，不覆盖未提交修改，也不显示 API Key 或临时下载链接。

搜索框前的“**清除队列**”清除全部任务，包括已完成任务，不受搜索或分页影响。确认后先停止正在执行的流水线，等待正在进行的上传、重校验及文件下载释放占用，再删除任务记录、上传 PDF、OCR 缓存、各版本识别/修复/审核记录和 XLS/ZIP。清理中拒绝新上传、重试和重校验；页面刷新后仍可查看进度。正在进行的网络请求或原生运算可能需返回后才能停止，文件不会提前删除。这里只停止本地处理，不代表撤销 MinerU 已受理的远程请求。

删除失败会显示剩余数量和原因，保留失败任务供再次清除，撤销其下载及排队状态，避免残缺产物继续执行。清理限定于 `FINANCIAL_DATA_DIR/jobs` 下的任务文件，不遍历证据引用的外部路径或符号链接目标；原始外部 PDF、模板、规则和历史共享/CLI 缓存保留。数据库空表、进程锁和公共语言模型也保留，服务可继续接收新任务。清除不可撤销。

## 配置

| 环境变量 | 默认值 | 用途 |
|---|---|---|
| `FINANCIAL_HOST` | `127.0.0.1` | 监听地址；非本机地址要求设置 Web 用户名和密码 |
| `FINANCIAL_PORT` | `8000` | HTTP 端口 |
| `FINANCIAL_OPEN_BROWSER` | `1` | start 脚本在服务就绪后打开默认浏览器；设为 `0` 关闭，`--no-browser` 同样有效 |
| `FINANCIAL_WEB_USER` / `FINANCIAL_WEB_PASSWORD` | 空 | Web Basic Auth；不可与公开网络监听分离配置 |
| `FINANCIAL_DATA_DIR` | `output/webui` | SQLite、上传文件、任务版本、审核证据及 XLS 输出目录 |
| `FINANCIAL_CACHE_DIR` | `cache/mineru` | 旧共享缓存配置，保留兼容；新 Web 任务固定使用任务内部缓存，CLI 用 `--cache` 指定 |
| `FINANCIAL_TOKEN_FILE` | `mineru-api.md` | MinerU Token 文件（环境变量和 WebUI 保存的密钥优先） |
| `MINERU_UID` | 空 | 与 API Key 同账户的个人中心 UID，用于回调验签 |
| `FINANCIAL_PUBLIC_URL` | 空 | 指向当前实例的公网 HTTP/HTTPS 根地址；与 UID 均配置后启用回调 |
| `FINANCIAL_CALLBACK_FALLBACK_INTERVAL` | `120` | 回调丢失时的兜底查询间隔秒数，最小 30 |
| `FINANCIAL_OFFLINE` | `0` | 设为 `1` 时禁止在线请求；缓存缺失时任务会失败 |
| `FINANCIAL_DISABLE_OCR_CACHE` | `0` | 设为 `1` 时绕过任务历史 OCR 缓存，每次尝试使用独立缓存目录，适合要求真实重跑的验收 |
| `FINANCIAL_LOCAL_PROBE` | `tesseract` | 旧版兼容设置，不参与当前页码选择 |
| `FINANCIAL_TESSDATA_DIR` | 程序包内置模型 | 旧版兼容设置，不参与当前页码选择 |
| `FINANCIAL_PROBE_LANGUAGE` | `chi_sim+eng` | 旧版兼容设置，不参与当前页码选择 |
| `FINANCIAL_PROBE_TIMEOUT` | `45` | 旧版兼容设置，不参与当前页码选择 |
| `FINANCIAL_VISION_PROBE` | `0` | 旧版兼容设置，不参与当前页码选择 |
| `FINANCIAL_OCR_TIMEOUT` | `1800` | MinerU 结果等待及等锁上限秒数；单次 HTTP 超时为 90 秒 |
| `FINANCIAL_OCR_CONCURRENCY` | `8` | 同时执行 MinerU 识别的任务数，允许 1 至 16；校准与导出始终串行 |
| `FINANCIAL_MAX_UPLOAD_MB` | 未设置时无本地大小上限 | 可选的单个 PDF 上传大小上限，单位 MB |

强制重跑 MinerU 时确保 `FINANCIAL_OFFLINE=0` 且 `FINANCIAL_DISABLE_OCR_CACHE=1`。这会避免复用 OCR 缓存，但仍会保留原始 PDF 和识别产物以供审计。

## 代码与运行数据

```text
webapp/                  FastAPI、SQLite 任务队列、并行 OCR / 串行校准 Worker、审核与静态前端
src/                     PDF 切页、MinerU 客户端、解析、Schema、校验、BIFF8 写入与 XLS 适配
scripts/self_evolve.py   被 Worker 与开发 CLI 调用的共享评估/修复模块；阶段三不重放
rules/                   勾稽、字形、数字互换和新旧准则映射规则，运行时加载
报表模板.xls             原始 BIFF8 模板；接受结构兼容的样式修订版
start_web.py             通用依赖检查和 WebUI 启动入口，.sh/.cmd 为包装脚本
cache/mineru/             CLI / 旧版本共享 MinerU 缓存
output/webui/jobs/<id>/cache/  新 Web 任务独立的 MinerU 和扫描页探测缓存
output/webui/              SQLite、原 PDF、各版本识别/复核/导出结果（可配置）
```

`FINANCIAL_DATA_DIR` 中的任务目录包含原始 PDF、阶段产物、版本事件、人工审核记录和导出文件。目录及 `cache/`、模板和规则属于运行/业务数据，不应在清理代码时删除。备份 SQLite 时应同时保留相应的任务目录；一致性要求高时先停服务再备份整个数据目录。

## 直接调用

Web Worker 是完整流水线的推荐入口。阶段一和阶段三也提供命令行入口：

```bash
.venv/bin/python -m src.pipeline input.pdf --output output/phase1/run --token-file mineru-api.md
.venv/bin/python -m src.xls_adapter --help
```

阶段三 API：

```python
from src.xls_adapter import export_reports, regenerate_reports

result = export_reports(
    phase2_dir="output/phase2/run",
    output_dir="output/phase3/run-v2",  # 新目录或已存在的空目录
    template="报表模板.xls",
    mapping_path="rules/cas_mapping.json",
    rules_dir="rules",
)
# 对已有配平结果重新生成时使用 regenerate_reports(phase2_dir, new_output_dir, **kwargs)。
```

阶段三返回 `exit_code=0` 表示全部口径无阻断导出，`2` 表示部分口径已验证发布、其他口径待复核，`1` 表示没有可交付文件。模板需为同名、同顺序六张工作表的兼容 BIFF8；SHA 不同仅警告，不再按字体颜色限制金额格，实际公式和固定文本仍受保护。源表合计使用与阶段二一致的印刷精度容差；实际写值及公式缓存仍精确回读。无需 LibreOffice、OpenOffice、WPS 或外部 Office；BIFF8 校验不替代人工 Microsoft Excel 打开验收。

## 批量回归验收

本次实用化重构的改动、逐项外审处置与验证边界见 [重构验收说明](docs/practical-refactor-report.md)。自动化回归通过不等于真实 MinerU 样本或人工 Excel 打开验收完成。

解析器保留年度、半年、单季和年初累计的完整期间，跨表勾稽与导出使用相同期间规则。仅凭同一年份或同一截止日期，不会将当季发生额和累计发生额串配。导出会更新实际年份、期间及口径；审计日期或文号缺失仅警告，仍保留会影响金额正确性的结构检查。

识别支持逐页布局、content_list 和 Markdown 回退。预期主表来自用户单表选择及审计正文列明的报表，页码范围和口径选择本身只提供识别线索。陌生表尾、页内空白和未分类表格都会保留，任务详情中的“其他已提取表格”可查看原始网格及来源页。自动校准前仍核对实际金额、期间、单位及来源。

对 OCR 将大部分表格吞入超大合并格的情况，程序会对损坏页做有限次旋转、裁剪、倾斜校正及备用模型重试。`ocr_attempts/` 保留每次输入、原始响应引用、恢复清单和坐标变换。短表和整数金额均可作为恢复结果，恢复失败时保留已有识别内容并展示待确认项。

重试输入 PDF 缓存在所配置 OCR 缓存目录的 `retry_inputs/` 下，按源内容、布局、页码、变换、模型参数和实现版本区分。命中仍核验指纹、坐标和识别结果结构；禁用历史 OCR 缓存时使用同一独立尝试目录，不复用旧重试输入。下载 OCR 结果 ZIP 时流式写临时文件，保留体积限制及成员校验。

`scripts/regression_reports.py` 串行调用同一套识别、配平和 XLS 导出 API。可列出 PDF，也可传入目录（只取直属 PDF，不递归）；每次指定新目录或已存在的空目录。未提供主表页码时整本 PDF 交给 MinerU。`--offline` 仅在 MinerU OCR 缓存齐全时运行。旧版本地探测命令行参数仍接受，但不参与当前页码选择。

```bash
.venv/bin/python -m scripts.regression_reports . --output output/regression/run-01 --config output/regression-config.json
.venv/bin/python -m pytest -q
```

配置 JSON 按唯一 PDF 文件名或相对配置文件的路径设置各自的 `page_config`；未列出的 PDF 整本提交 MinerU 自动识别。可用以下配置声明该报告无需现金流量表补充资料：

```json
{"示例报告.pdf": {"require_cash_flow_supplement": false}}
```

输出包括根目录 `summary.json`、`report.md`、配置快照及各 PDF 的三个阶段产物；汇总保留绝对来源路径、指纹、校准前后不平数、修复格数、诊断、导出状态、各阶段 `stage_seconds` 及整份 `elapsed_seconds` 耗时。单份失败后继续其余文件。退出码 `0` 表示报告期全部配平且无诊断导出，`2` 表示已完成但仍有待复核项，`1` 表示至少一份异常、结构门禁拒绝或导出阻断。脚本不另行改金额或规则，不将敏感 PDF 加入测试；运行产物放在已忽略的 `output/` 中。

性能优化复用单表 HTML 解析、纯文本规范化、精确公式系数和同一求解快照的残差；缓存有界且不会跨修复覆盖值混用。Web 校准和导出不生成截图账本、不全量重放或反复核验输入指纹；开发取证和规则自进化工具仍可显式运行。财务运算继续使用 Decimal/Fraction，不以浮点近似替代证明。

## 维护边界

运行服务所需文件包括 `src/`、`webapp/`、`scripts/self_evolve.py`、`rules/`、`报表模板.xls`、`pyproject.toml`、依赖锁文件及启动脚本。测试、开发验收、取证和模板检查工具不是 Web 主程序运行依赖；删除它们不会让系统自动生成测试或回归报告。对业务规则、Schema、解析器或 BIFF8 写入器作修改后，应在另行保留的开发环境中补充测试，并重新验收真实报表与 Excel 打开行为。
