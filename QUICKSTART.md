# Quick start / 快速开始

For installation, browser modes, limitations, and privacy rules, read [README.md](README.md). The default workflow requires macOS, stable Chrome in `/Applications`, and authorized institutional/CNKI access.

安装、浏览器模式、限制及隐私要求见 [README.md](README.md)。默认流程需要 macOS、位于 `/Applications` 的稳定版 Chrome 及合法机构／知网访问权限。

```bash
git clone https://github.com/yawenhe520-prog/CNKI-Research-Agent.git
cd CNKI-Research-Agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip check
python agent.py --help
```

Start the dedicated browser, authenticate manually, finish on CNKI advanced search, then type `SAVE` in the terminal when prompted. Complete CAPTCHA yourself. Connect institutional VPN first if required.

启动独立浏览器，人工完成认证，进入知网高级检索页后按提示在终端输入 `SAVE`。验证码由用户完成；机构要求 VPN 时请先连接。

```bash
python agent.py browser-start
python agent.py login
python agent.py status
python agent.py search
```

Search remains interactive: confirm filters and the displayed query. Keep the displayed `SEARCH_ID`, which identifies the task directory under `outputs/searches/`.

检索需要交互式确认筛选条件及检索式，请保留显示的 `SEARCH_ID`，它对应 `outputs/searches/` 下的任务目录。

Before downloading, open `outputs/searches/SEARCH_ID/download_selection.xlsx` and review literal `TRUE` / `FALSE` values in the `selected` column of `Download_Selection`. **New workbooks initially select every qualified paper.** Deselect unwanted rows, save and close the workbook, then confirm the terminal summary. Other workbooks do not control download selection.

下载前检查 `download_selection.xlsx` 中 `Download_Selection` 表的 `selected` 列，使用字面值 `TRUE`／`FALSE`。**新表默认选中全部合格论文。**取消不需要的条目，保存并关闭表格，再确认终端摘要；其他工作簿不控制下载选择。

```bash
python agent.py download --dry-run --search-id 'SEARCH_ID'
python agent.py download --search-id 'SEARCH_ID'
open data/papers
open data/library.xlsx
```

Download dry-run inspects entries in the browser and does not download. Run one browser task at a time; close the dedicated Chrome yourself after finishing.

下载预演在浏览器中检查入口，不下载论文。请一次只运行一个浏览器任务，结束后自行关闭独立 Chrome。

Resume an interrupted search using the saved query; rerun a download to resume and reuse validated files:

使用原检索条件恢复检索；重复下载命令可续作并复用已校验文件：

```bash
python agent.py search --resume 'SEARCH_ID'
python agent.py download --search-id 'SEARCH_ID'
python agent.py download --resume-manual --search-id 'SEARCH_ID'
```

`--resume-manual` imports a user-confirmed local file for a selected paper awaiting manual download, without starting a browser. Keep private runtime files and downloaded papers out of Git.

`--resume-manual` 为已选且等待人工下载的文献导入用户确认的本地文件，不启动浏览器。请勿将私有运行数据或下载论文加入 Git。

On later visits, activate `.venv` from the project directory. On macOS, double-clicking `start_cnki_agent.command` enters that environment and shows commands; it does not start a task.

后续使用时，在项目目录激活 `.venv`。macOS 可双击 `start_cnki_agent.command` 进入环境并查看命令；启动器不会自动执行任务。
