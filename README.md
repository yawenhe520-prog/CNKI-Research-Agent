# CNKI Research Agent · 知网科研文献助手

**A local browser Agent for journal-literature discovery, evidence-based screening, user-confirmed downloads, and a reusable research library.**

**面向科研工作流的本地浏览器 Agent：完成期刊文献检索、基于证据的筛选、人工确认后的下载，以及文献库整理。**

Version **1.0.0** · Python · Playwright · Excel / CSV / BibTeX · Local execution / 本地运行

This repository publishes the existing, frozen application as a clean source release. It preserves the search and download implementation and includes synthetic automated tests. See [validation](docs/VALIDATION.md), [quick start](QUICKSTART.md), and [release notes](RELEASE_NOTES.md).

本仓库将已冻结的应用整理为干净的源码发布版本，保留已有检索与下载逻辑，并提供使用合成数据的自动化测试。详见[验证说明](docs/VALIDATION.md)、[快速开始](QUICKSTART.md)及[版本说明](RELEASE_NOTES.md)。

## 1. Research context / 科研背景

Literature discovery often spans repeated searches, journal-category checks, impact-factor verification, relevance decisions, manual downloads, file naming, and citation management. This project connects those steps in a visible, resumable local workflow while retaining researcher control over authentication, screening decisions, and download authorization.

科研文献整理往往需要反复检索、核查期刊类别与影响因子、判断相关性、下载全文、规范命名并维护引用。本项目将这些步骤串联为可见、可恢复的本地工作流，由研究者掌握登录、筛选判断和下载确认。

“Agent” here means a deterministic workflow that coordinates browser operations, structured state, screening rules, and human checkpoints. **The current version uses no LLM, paid API, automatic keyword generation, or semantic embedding model.** Its relevance score is a lexical heuristic, not an assessment of scientific quality.

此处的“Agent”指协调浏览器操作、结构化状态、筛选规则及人工确认点的确定性工作流。**当前版本不使用大语言模型、付费 API、自动关键词生成或语义向量模型**。相关性评分基于词汇匹配，不能用于判断论文的学术质量。

## 2. Implemented capabilities / 已实现功能

| Capability / 功能 | Behavior / 实际行为 |
| --- | --- |
| Browser and authentication / 浏览器与登录 | Dedicated Chrome profile and localhost CDP by default; manual institutional/CNKI authentication; explicit Playwright-managed fallback. / 默认使用独立 Chrome 配置目录及本地 CDP，由用户完成机构或知网认证，也保留显式启用的 Playwright 浏览器模式。 |
| Advanced search / 高级检索 | Confirmed topic, optional keywords, year range, academic-journal source, and qualified-paper target. / 确认研究主题、可选关键词、年份、学术期刊来源及合格论文目标数量。 |
| Journal screening / 期刊筛选 | CSSCI, Peking University Core, and CSCD evidence; one native source-category filter plus local AND checks for additional requested categories. / 核查 CSSCI、北大核心及 CSCD；先应用一个原生类别筛选，再在本地对其他要求进行 AND 校验。 |
| Metadata and metrics / 元数据与指标 | Title, authors, journal, year, keywords, abstract and other available fields; distinct composite/comprehensive impact factors with edition/source; local journal cache. / 提取可用元数据；区分复合与综合影响因子并记录版本及来源，使用本地期刊缓存。 |
| Relevance and audit / 相关性与审计 | Topic-weighted lexical relevance, reading-priority score, qualified/rejected/uncertain records, and screening explanations. / 主题加权的词汇相关性、阅读优先级评分、合格／拒绝／不确定状态及筛选依据。 |
| Review and exports / 复筛与导出 | Review saved searches; CSV/Excel results, filter report, and editable download-selection workbook. / 对已保存检索进行复筛，导出 CSV、Excel、筛选报告及可编辑下载选择表。 |
| Selected downloads / 所选文献下载 | Sequential browser downloads, PDF preference, conditional CAJ fallback, inspection-only dry-run, manual download/import. / 顺序下载、优先 PDF、满足条件时使用 CAJ、仅检查下载入口的预演以及人工下载／导入。 |
| Recovery and library / 恢复与文献库 | Search checkpoints; download manifest/resume; file validation, SHA-256, standardized names, reuse of valid files, global library and task BibTeX. / 检索检查点、下载清单与恢复、文件校验、SHA-256、标准命名、有效文件复用、全局文献库及任务 BibTeX。 |

Unavailable or uncertain evidence remains `NA` or enters an uncertainty/manual-review path. It is not replaced with invented values. The main literature exports contain qualified records; rejected and uncertain candidates remain in audit files.

缺失或不确定的证据保留为 `NA`，或进入不确定／人工复核流程，不补造数据。主文献表仅保留合格记录，拒绝及不确定候选保存在审计文件中。

## 3. System architecture / 系统架构

```mermaid
flowchart TB
    User["Researcher / 研究者"] --> CLI["agent.py · CLI and confirmations"]
    Config["config/default.yaml · Pydantic settings"] --> CLI
    CLI --> Browser["Browser and session management"]
    Browser --> Chrome["Dedicated Chrome · localhost CDP"]
    Browser --> PW["Optional Playwright browser"]
    Chrome --> CNKI["CNKI browser interface"]
    PW --> CNKI
    CLI --> Search["Query builder · search · parser"]
    Search <--> Browser
    Search --> Screen["Source evidence · journal metrics · lexical scoring"]
    Cache["Local journal cache"] <--> Screen
    Screen --> Tasks["Task checkpoints and qualified/audit records"]
    Tasks --> Exports["CSV · Excel · download selection"]
    User --> Selection["Review selection and confirm"]
    Exports --> Selection
    Selection --> Download["Sequential download / manual import"]
    Download <--> Browser
    Download --> Validate["Identity checks · file validation · SHA-256"]
    Validate --> Library["Local papers · manifest · library · BibTeX"]
```

Runtime profiles, session files, papers, search history, and library data stay local and are excluded from this source repository.

运行时浏览器配置、会话文件、论文、检索记录及文献库均保留在本地，不包含在本源码仓库中。

## 4. Agent workflow / Agent 工作流程

```mermaid
flowchart TD
    Start["Start browser / 启动独立浏览器"] --> Login["Manual login and verification / 人工认证"]
    Login --> Query["Enter topic, years, filters and target / 输入检索条件"]
    Query --> Confirm{"Confirm query / 确认检索式?"}
    Confirm -->|No| Stop["Stop / 停止"]
    Confirm -->|Yes| Fetch["Read next candidate / 读取候选文献"]
    Fetch --> Screen["Parse, verify evidence and score / 提取、核查与评分"]
    Screen --> Save["Save checkpoint and audit / 保存检查点及审计"]
    Save --> More{"Target reached or results exhausted / 达标或结果耗尽?"}
    More -->|No| Fetch
    More -->|Yes| Export["Export results / 导出结果"]
    Export --> Select["Review TRUE/FALSE selection / 逐项检查下载选择"]
    Select --> DownloadConfirm{"Confirm download / 确认下载?"}
    DownloadConfirm -->|No| Stop
    DownloadConfirm -->|Yes| Download["Inspect entry and download sequentially / 顺序检查与下载"]
    Download --> Manual{"Manual action needed / 需要人工操作?"}
    Manual -->|Yes| Human["User downloads and confirms identity / 人工下载并确认对应文献"]
    Manual -->|No| Validate["Validate and publish file / 校验并归档"]
    Human --> Validate
    Validate --> Update["Update manifest, library and BibTeX / 更新文献库及引用"]
```

Interruptions preserve recoverable state. Rerun the corresponding resume command after resolving login, verification, or browser issues. The workflow is single-threaded; run one browser task at a time.

中断时保存可恢复状态；处理登录、验证或浏览器问题后，可运行相应恢复命令。工作流为单线程，请勿同时运行多个浏览器任务。

## 5. Technology stack / 技术栈

| Component / 组件 | Use / 用途 |
| --- | --- |
| Python 3.11+ / `argparse` | Local CLI and workflow orchestration / 本地命令行与流程编排 |
| Playwright / Chrome CDP | Visible browser operations and download events / 可见浏览器操作与下载事件 |
| Pydantic v2 | Typed settings, search queries, metadata and validation / 配置、检索与元数据模型校验 |
| PyYAML | Configuration and saved search parameters / 配置及检索参数 |
| openpyxl / standard-library CSV | Excel reports, selection workbook and CSV exports / Excel 报告、下载选择表及 CSV |
| Python standard library | Checkpoints, local manifests, file checksums and BibTeX generation / 检查点、本地清单、校验与 BibTeX |
| pytest | Automated tests with synthetic fixtures / 使用合成数据的自动化测试 |

`requirements.txt` contains maintained version ranges; `requirements-lock.txt` is the original frozen environment snapshot, including transitive dependencies and pip. It does not freeze Chrome or the operating system.

`requirements.txt` 提供维护中的版本范围；`requirements-lock.txt` 保留原冻结环境的确切版本，包含间接依赖及 pip，但不锁定 Chrome 或操作系统。

## 6. Project structure / 项目结构

```text
CNKI-Research-Agent/
├── agent.py                     # CLI entry point / 命令行入口
├── app/
│   ├── browser.py               # Browser workflow / 浏览器工作流
│   ├── external_browser.py      # Dedicated Chrome / 独立 Chrome
│   ├── session.py               # Session state and profile locks / 会话与配置锁
│   ├── query_builder.py         # Literal CNKI expressions / 检索式
│   ├── search.py                # Search orchestration / 检索编排
│   ├── parser.py                # Metadata extraction / 元数据提取
│   ├── native_filters.py        # Native category filters / 原生类别筛选
│   ├── source_filter.py         # Local qualification / 本地资格核查
│   ├── journal_metrics.py       # Journal evidence/cache / 期刊证据与缓存
│   ├── scoring.py               # Lexical relevance and priority / 相关性与优先级
│   ├── review.py                # Saved-search review / 已保存检索复筛
│   ├── selection.py             # Download selection / 下载选择
│   ├── download.py              # Download lifecycle / 下载生命周期
│   ├── manual_download.py       # Manual import / 人工导入
│   ├── paper_files.py           # Validation and naming / 校验与命名
│   ├── download_store.py        # Manifest and library / 清单与文献库
│   ├── bibliography.py          # BibTeX / 引用导出
│   ├── checkpoint.py            # Search recovery / 检索恢复
│   └── ...                     # Supporting modules / 其他支持模块
├── config/
│   ├── default.yaml             # Safe runtime defaults / 安全默认配置
│   └── example.yaml             # Sanitized configuration example / 脱敏示例
├── tests/                       # Synthetic automated tests / 合成数据测试
├── docs/VALIDATION.md            # Validation scope and results / 验证范围及结果
├── requirements.txt
├── requirements-lock.txt
├── pytest.ini
├── start_cnki_agent.command      # macOS environment launcher / 环境启动器
├── VERSION
├── QUICKSTART.md
├── RELEASE_NOTES.md
└── .gitignore
```

Private directories such as `data/`, `outputs/`, `logs/`, and `debug/` are created during use. They are intentionally absent from the source release.

`data/`、`outputs/`、`logs/` 和 `debug/` 等私有目录在运行时生成，因此不包含在源码发布内容中。

## 7. Installation and configuration / 安装与配置

The default workflow targets **macOS with stable Google Chrome installed in `/Applications`**. The original baseline used Apple Silicon macOS and Python 3.13.9. Python and dependencies must use compatible CPU architectures. Other operating systems and institution-specific gateways have not been comprehensively validated.

默认工作流面向 **macOS，以及安装在 `/Applications` 中的稳定版 Google Chrome**。原始基线环境为 Apple Silicon macOS、Python 3.13.9。Python 与依赖需使用兼容的 CPU 架构；尚未全面验证其他操作系统及各机构网关。

```bash
git clone https://github.com/yawenhe520-prog/CNKI-Research-Agent.git
cd CNKI-Research-Agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip check
python agent.py --help
```

To recreate the original frozen package versions, install `requirements-lock.txt` instead of the maintained ranges. Use a fresh virtual environment. The Python Playwright package is required in either browser mode; the default external-Chrome mode does **not** require `playwright install`.

若需重建原冻结环境的依赖版本，可在新的虚拟环境中改用 `requirements-lock.txt`。两种浏览器模式均需要 Playwright Python 包；默认的外部 Chrome 模式**不需要**执行 `playwright install`。

The application reads **`config/default.yaml`**. [config/example.yaml](config/example.yaml) documents sanitized values; it is not an alternative filename automatically loaded by the CLI. No `.env` loader or API key is required. Keep credentials out of YAML, URLs, and shell commands.

应用固定读取 **`config/default.yaml`**。[config/example.yaml](config/example.yaml) 提供脱敏值作为参考，CLI 不会自动改为读取该文件。项目不需要 `.env` 加载器或 API Key；不要在 YAML、URL 或命令中写入认证信息。

```yaml
browser_mode: external_cdp
browser_engine: chromium  # Used only in playwright mode / 仅用于 playwright 模式
search_url: https://kns.cnki.net/starter/advanced
timeout_ms: 30000
request_delay_seconds: 3
default_max_results: 100
```

`default_max_results` is retained for compatibility; the interactive qualified-paper target defaults to 50, or can be set with `--target-qualified-results`. It is not a promise of available results. `request_delay_seconds` must be at least 2 seconds.

`default_max_results` 为兼容性保留项；交互式合格论文目标默认为 50，也可通过 `--target-qualified-results` 设置，但不保证一定有足够结果。`request_delay_seconds` 不得低于 2 秒。

Optional Playwright-managed Chromium / 可选的 Playwright Chromium 模式：

```bash
python -m playwright install chromium
python agent.py login --browser-mode playwright --browser chromium
python agent.py search --browser-mode playwright --browser chromium
```

Use the same browser flags for later commands that accept them. Profiles and login state are separate between modes. The `browser-start` command is for the macOS external-Chrome mode.

对后续支持这些参数的命令保持相同浏览器模式。不同模式之间的浏览器配置及登录状态独立。`browser-start` 专用于 macOS 外部 Chrome 模式。

## 8. Usage / 使用方法

### Start and authenticate / 启动并认证

```bash
source .venv/bin/activate
python agent.py browser-start
python agent.py login
python agent.py status
```

Complete institutional/CNKI login and any CAPTCHA manually in the dedicated browser. Finish on the CNKI advanced-search page with access available, then type `SAVE` in the terminal. If your institution requires campus VPN, connect it first. WebVPN authentication can be completed in the same dedicated browser. `login --force` requests confirmation again without deleting the profile.

在独立浏览器中手动完成机构／知网登录及验证码，进入具有访问权限的知网高级检索页，再在终端输入 `SAVE`。如机构要求校园 VPN，请先连接；WebVPN 也应在同一独立浏览器中完成认证。`login --force` 可重新请求确认，不会删除配置目录。

External Chrome persists after commands finish. Close it yourself when finished. CDP is restricted to `127.0.0.1:9222`; the Agent checks that the listener belongs to its dedicated profile. Do not expose that port to the network. `status` reports saved institutional-access observations with a one-hour freshness window, rather than performing a fresh online authentication check.

命令结束后外部 Chrome 保持运行，使用完毕请自行关闭。CDP 限于 `127.0.0.1:9222`，Agent 会核查监听进程是否属于独立配置目录；不要将该端口开放到网络。`status` 读取有效期为一小时的机构访问观察记录，并非实时在线认证检查。

### Search and resume / 检索与恢复

```bash
python agent.py search

# Synthetic example; filters and final confirmation remain interactive.
# 合成示例；仍需交互式设置筛选条件并确认。
python agent.py search --topic '数字经济' --keywords '企业创新,生产率' \
  --year-start 2020 --year-end 2025 --target-qualified-results 20

python agent.py search --dry-run
python agent.py search --resume 'SEARCH_ID'
```

Search asks about academic journals, CSSCI/Core/CSCD, minimum composite IF, minimum relevance, and the qualified-paper target. Even with command-line topic/year flags, filter prompts and final confirmation remain interactive. The normal keyword mode is `topic AND (keyword1 OR keyword2)`; `--keyword-mode synonyms` explicitly allows `topic OR alternatives`. Both readable and CNKI expressions are displayed before submission. The current CLI leaves generated keywords empty.

检索会询问学术期刊、CSSCI／核心／CSCD、最低复合影响因子、最低相关性及合格论文目标。即使通过命令行提供主题和年份，筛选条件及最终确认仍需交互操作。默认关键词关系为 `主题 AND (关键词1 OR 关键词2)`；`--keyword-mode synonyms` 显式允许 `主题 OR 替代词`。提交前展示可读检索式及知网表达式；当前 CLI 不生成扩展关键词。

Normal search proceeds until the qualified target is reached, results are exhausted, or the user interrupts. Search dry-run examines **at most five candidates on the first results page**, without downloading papers. It can return fewer qualified results. Resume uses the saved query; do not combine `--resume` with new query options or `--dry-run`.

普通检索持续到达到合格目标、结果耗尽或用户中断。检索预演只检查**首个结果页最多五条候选记录**，不下载论文，也可能没有足够合格结果。恢复使用原检索条件，请勿将 `--resume` 与新检索参数或 `--dry-run` 混用。

### Review, select, and download / 复筛、选择与下载

```bash
python agent.py review 'SEARCH_ID'
python agent.py export --search-id 'SEARCH_ID'

python agent.py download --dry-run --search-id 'SEARCH_ID'
python agent.py download --search-id 'SEARCH_ID'
```

Before download, open `outputs/searches/SEARCH_ID/download_selection.xlsx`, inspect the `Download_Selection` sheet, and set `selected` to literal `TRUE` or `FALSE`. **A newly generated selection workbook initially selects all qualified papers.** Deselect unwanted records, save and close the workbook, then review the terminal confirmation. Selection changes in `literature.xlsx` or `filter_report.xlsx` do not authorize downloads. `export` refreshes exports without searching and can create a missing selection workbook for an older task.

下载前打开 `outputs/searches/SEARCH_ID/download_selection.xlsx`，检查 `Download_Selection` 工作表，将 `selected` 设置为字面值 `TRUE` 或 `FALSE`。**新生成的下载选择表默认选中全部合格论文**。请取消不需要的条目，保存并关闭表格，再核对终端确认信息。修改 `literature.xlsx` 或 `filter_report.xlsx` 不会改变下载授权。`export` 无需重新检索即可刷新导出，并可为旧任务补建下载选择表。

Download dry-run still accesses the browser and inspects current download entries; it does not click download controls or acquire paper files. Actual downloads are sequential. PDF is preferred; CAJ is considered only when no visible PDF entry exists. A failed PDF does not automatically trigger CAJ replacement. No conversion or decryption is performed.

下载预演仍会访问浏览器并检查当前下载入口，但不会点击下载控件或获取论文文件。实际下载顺序进行，优先 PDF；仅在没有可见 PDF 入口时考虑 CAJ。PDF 失败后不会自动改下 CAJ，也不进行格式转换或解密。

Files pass staging and checks for signature, size, PDF completion where applicable, and SHA-256 before entering the library. Names follow `年份-第一作者-论文标题-期刊名.pdf` or the corresponding CAJ extension. Invalid characters are sanitized; missing fields receive explicit unknown placeholders; unrelated collisions receive a suffix. File structure checks do not prove every rendered page is readable.

文件先进入暂存区，检查签名、大小、适用时的 PDF 完成标记及 SHA-256，再归入文献库。命名采用 `年份-第一作者-论文标题-期刊名.pdf`，CAJ 使用对应扩展名。非法字符会被清理，缺失字段使用明确的未知占位符，不同文件重名时添加后缀。结构校验不能证明每个页面都可正常阅读。

Rerun the same download command to resume. Validated completed files become `already_exists`. If browser connectivity fails, unattempted records remain pending; resolve the browser issue and rerun.

重复运行同一下载命令即可恢复，已通过校验的完成文件标记为 `already_exists`。浏览器连接中断时，未尝试条目保持待处理；解决浏览器问题后再次运行。

### Manual download and import / 人工下载与导入

For `manual_download_required`, complete the download in the open paper page, then press Enter or supply the saved file path. Confirm that the file belongs to the displayed paper. To import later for a selected record awaiting manual download:

出现 `manual_download_required` 时，在保持打开的论文页面中手动下载，再按 Enter 或提供文件路径，并确认文件确实对应当前论文。也可稍后为已选中且等待人工下载的条目导入：

```bash
python agent.py download --resume-manual --search-id 'SEARCH_ID'
```

This import does not start or attach to a browser, preserves the original downloaded file, validates the copy, and updates the manifest, library, and BibTeX. It cannot be combined with `--dry-run`; filename similarity alone is not proof of article identity.

此导入流程不启动或连接浏览器，保留原始下载文件，对副本进行校验并更新清单、文献库及 BibTeX。不能与 `--dry-run` 合用；仅文件名相似不足以证明文献身份。

## 9. Example input and outputs / 示例输入与输出

**The following example is synthetic. It is not a real search history or a claim that a paper was retrieved or downloaded.**

**以下为合成示例，不是真实检索记录，也不代表已经检索或下载到某篇论文。**

```text
Research topic / 研究主题: 数字经济
Keywords / 关键词: 企业创新, 生产率
Years / 年份: 2020–2025
Readable expression: "数字经济" AND ("企业创新" OR "生产率")
CNKI expression: "数字经济" * ("企业创新" + "生产率")
Target qualified papers / 合格论文目标: 20
```

Representative output layout / 典型输出目录：

```text
outputs/searches/SEARCH_ID/
├── query.yaml                  # Confirmed query / 已确认检索条件
├── literature.csv
├── literature.xlsx             # Qualified records / 合格记录
├── filter_report.xlsx          # Screening evidence / 筛选证据
├── audit/
│   ├── rejected.csv
│   └── uncertain.csv
├── download_selection.xlsx     # User-reviewed selection / 人工核对的下载选择
├── download_manifest.json      # Per-paper download state / 每篇文献下载状态
├── references.bib              # Selected validated local papers / 已选且校验通过的本地论文
└── papers/                     # Links to global files / 指向全局文件的链接

data/
├── papers/                     # Validated PDF/CAJ / 校验通过的文件
├── library.json
├── library.xlsx
└── journal_metrics.csv
```

Illustrative metadata fields, with invented values / 元数据字段示意，数值与名称均为合成：

| title | authors | journal | year | composite_impact_factor |
| --- | --- | --- | --- | --- |
| 示例研究：数字经济与企业创新 | 示例作者 | 示例期刊 | 2025 | NA |

Illustrative filename / 文件命名示意：`2025-示例作者-示例研究：数字经济与企业创新-示例期刊.pdf`. Actual invalid filename characters are sanitized. Missing metrics remain `NA`; qualified status depends on the configured thresholds and verified evidence.

实际命名会清理非法字符；缺失指标保持 `NA`，是否合格取决于配置的门槛及可核实的证据。

`filter_report.xlsx` contains `Selected`, `Rejected`, `Unknown_IF`, `Manual_Review`, and `Journal_Metrics`. Some sheets intentionally overlap for audit: their row counts are not additive unique-paper counts. `references.bib` includes only currently selected records with validated downloaded or reused files, rather than every search candidate.

`filter_report.xlsx` 包含上述五个工作表；部分表为审计目的存在交叉，不能直接将行数相加作为唯一论文总数。`references.bib` 仅包含当前选中且具有校验通过的已下载或复用文件的记录，并非全部候选论文。

## 10. Design highlights / 项目特色与工程实践

- **Inspectable decisions / 决策可核查:** query preview, evidence fields, relevance reasons, uncertainty states, and separate audit outputs connect each decision to observable data. / 检索式预览、证据字段、相关性原因、不确定状态及独立审计输出，使判断有据可查。
- **Researcher checkpoints / 研究者参与:** manual authentication, confirmed searches, editable download selection, and explicit file-to-paper confirmation keep judgment with the user. / 人工认证、检索确认、可编辑选择表及文件对应关系确认，将判断保留给研究者。
- **Recoverable local state / 本地状态可恢复:** checkpoints and manifests support continuation; validated files can be reused without overwriting unrelated papers. / 检查点与清单支持续作，有效文件可复用，避免覆盖无关文献。
- **Evidence-aware screening / 重视证据边界:** category evidence and IF edition/source are retained; absent IF is distinguished from IF below threshold. / 保留期刊类别证据及影响因子版本与来源，区分“缺失”与“低于门槛”。
- **Validated file lifecycle / 文件生命周期校验:** staging, integrity checks, consistent naming, library indexing, task links, and BibTeX share validated file state. / 暂存、完整性检查、规范命名、文献库、任务链接及 BibTeX 使用一致的校验状态。

These are implemented workflow and engineering choices, not claims of a novel AI algorithm or benchmark superiority.

上述为已实现的流程及工程设计，不代表提出了新型 AI 算法，也不声称具有未经测量的性能优势。

## 11. Limits, privacy, and responsible use / 限制、隐私及合规

- Use only with access you are entitled to and in accordance with CNKI, institutional, publisher, and copyright rules. Access entitlement does not necessarily permit automation or redistribution. Confirm applicable terms before use. / 仅在合法授权范围内使用，并遵守知网、机构、出版方及版权规定；访问权限不必然包含自动化或再分发许可，请先核实适用条款。
- The Agent does not solve CAPTCHAs, bypass authentication/paywalls, decrypt content, or redistribute papers. Complete verification manually; stop when access is denied. / 不自动破解验证码、不绕过认证或付费限制、不解密或再分发论文；请人工完成验证，访问被拒绝时停止。
- Browser selectors can break after CNKI page changes; authentication and institution-specific download routes can fail independently. Some papers require manual operation. / 知网页面变化可能导致选择器失效，机构登录与下载路径也可能独立失效；部分论文需要人工操作。
- Lexical relevance and reading priority support triage, not semantic understanding, systematic-review completeness, or academic quality assessment. Missing abstracts limit evidence. IF edition dates may differ from publication years. / 词汇相关性与阅读优先级仅辅助初筛，不保证语义理解、系统综述完整性或学术质量判断；缺失摘要会限制依据，影响因子版本也可能不同于论文发表年份。
- No guaranteed result count, download success rate, speed, or coverage is claimed. CAJ requires a suitable reader; integrity checks do not guarantee every page renders correctly. / 不承诺结果数量、下载成功率、速度或覆盖率；CAJ 需要适用阅读器，完整性检查不保证每页均可正常渲染。
- Keep `data/`, `outputs/`, `logs/`, `debug/`, browser profiles/session backups, `.env`, and credentials private. Debug HTML/screenshots can contain login information even when ordinary logs redact URLs. Do not publish downloaded papers or real research records. / 浏览器状态、会话、环境文件、认证信息及上述运行目录均应私密保存；即使常规日志对 URL 脱敏，调试 HTML／截图仍可能含登录信息。不要发布下载论文或真实检索记录。
- Runtime library and manifest paths may be absolute. This source release does not migrate or include an existing private library. Back up private data separately; close Chrome before backing up its profile. / 运行时文献库与清单可能含绝对路径；本源码发布不迁移或包含既有私有文献库。请单独备份私有数据，并在备份浏览器配置前关闭 Chrome。

## 12. Validation and troubleshooting / 验证与排错

```bash
python -m pytest -o addopts='' -q
python -m compileall -q agent.py app tests
python -m pip check
python agent.py --help
python agent.py status
```

The frozen baseline recorded 419 passing tests. The current release checks and their scope are recorded in [docs/VALIDATION.md](docs/VALIDATION.md). Synthetic tests do not certify all current CNKI pages, institutions, or browser versions. No live search/download result is implied by an offline test pass.

原冻结基线记录为 419 项测试通过。本次发布副本的检查及范围见[验证说明](docs/VALIDATION.md)。合成测试不能证明所有当前知网页面、机构或浏览器版本均可用，离线测试通过也不等于实时检索／下载成功。

| Situation / 情况 | Action / 处理 |
| --- | --- |
| Browser unavailable / 浏览器不可用 | Run `browser-start` for external CDP; resolve port conflicts manually. / 外部 CDP 模式先运行 `browser-start`，端口冲突需人工处理。 |
| Login or verification needed / 需要登录或验证 | Authenticate manually; use `login --force` if a fresh confirmation is needed. / 人工认证，必要时用 `login --force` 重新确认。 |
| Institutional status `unknown` | Inspect the dedicated browser; saved evidence may be absent/stale. / 检查独立浏览器，观察记录可能缺失或过期。 |
| Too few qualified papers / 合格结果不足 | Inspect audit/filters; strict thresholds, missing evidence or exhausted results can prevent the target. / 检查审计与门槛，证据不足或结果耗尽均可能无法达标。 |
| `date_filter_status = skipped` | Native year automation was not safely applied; inspect task status. Local qualification still checks observed years. / 原生年份筛选未安全应用，检查任务状态；本地仍核查已观察到的年份。 |
| `manual_download_required` | Download manually and confirm identity, or resume manual import later. / 人工下载并确认身份，或稍后恢复人工导入。 |
| Browser disconnect / 浏览器断开 | Resolve/restart the browser, then rerun the same task; validated files are reused. / 处理或重启浏览器后重跑同一任务，有效文件会复用。 |

## 13. Future work / 后续方向

Potential future work includes selector maintenance for changed pages, broader institution/browser acceptance checks, portable library-path migration, and improved relevance evaluation against labeled research examples. **These are proposals and are not implemented features of v1.0.0.**

后续可考虑维护页面变化后的选择器、扩大机构及浏览器验收范围、迁移文献库路径，以及使用人工标注文献评估相关性规则。**以上均为待评估方向，不属于 v1.0.0 已实现功能。**
