# Validation record / 验证记录

## Scope / 范围

This source package is based on the frozen v1.0.0 application. Its historical release notes recorded 419 passing synthetic tests on Python 3.13.9, Playwright 1.63.0, and Apple Silicon macOS. That is a historical baseline, not evidence of a new live CNKI session.

本源码包基于冻结的 v1.0.0 应用。历史版本说明记录了 Python 3.13.9、Playwright 1.63.0、Apple Silicon macOS 环境中的 419 项合成数据测试通过；这是历史基线，不表示本次重新执行了知网在线任务。

## Release-copy checks / 发布副本检查

Checks were rerun on the clean release copy on **2026-12-16** in a fresh, isolated **Python 3.13.9** environment. Dependencies were installed from the maintained `requirements.txt` ranges: Playwright 1.66.0, Pydantic 2.14.4, pytest 9.2.0, PyYAML 6.0.5, and openpyxl 3.1.5. This is separate from the historical versions captured in `requirements-lock.txt`.

**2026-12-16** 在全新隔离的 **Python 3.13.9** 环境中，对干净发布副本重新执行检查。依赖来自 `requirements.txt` 的维护版本范围：Playwright 1.66.0、Pydantic 2.14.4、pytest 9.2.0、PyYAML 6.0.5、openpyxl 3.1.5，与 `requirements-lock.txt` 中保留的历史快照版本分别记录。

| Check / 检查 | Result / 结果 |
| --- | --- |
| Automated tests / 自动化测试 | **419 passed, 0 failed, 0 skipped**, 6.61 seconds / **419 项通过、0 失败、0 跳过**，耗时 6.61 秒 |
| Compilation / 编译检查 | `compileall` exited 0 / 退出码 0 |
| Dependency consistency / 依赖一致性 | `pip check` exited 0 / 退出码 0 |
| Top-level CLI help / 主命令帮助 | Exited 0 / 退出码 0 |
| Seven subcommand help pages / 七个子命令帮助 | All exited 0 / 全部退出码 0 |
| Clean-copy status / 干净副本状态读取 | Exited 0; no real authentication imported / 退出码 0，未导入真实认证 |
| Core preservation / 核心保留 | 56 application, test, configuration, and dependency files matched original source and frozen ZIP hashes / 56 个应用、测试、配置及依赖文件与原源码、冻结 ZIP 的哈希一致 |
| Live CNKI login/search/download / 在线知网登录、检索、下载 | **Not run** for release validation / 发布验证**未执行** |

The test duration describes this individual run, not a benchmark or expected search/download speed.

测试耗时仅记录本次运行，不构成基准性能或预期检索／下载速度。

```bash
python -m pytest -o addopts='' -q
python -m compileall -q agent.py app tests
python -m pip check
python agent.py --help
python agent.py status
```

## Source privacy checks / 源码隐私检查

The 65 publication files were copied from an explicit source allowlist into a new repository, without the original Git history or runtime directories. Gitleaks 8.30.1 reported no leaks in the release directory. A separate scan found no personal user paths, personal email addresses, recognizable credential patterns, symlinks, papers, or private runtime databases. Local Markdown links resolve, and the README contains two Mermaid diagrams.

65 个发布文件通过明确的源码清单复制到新仓库，不包含原 Git 历史及运行目录。Gitleaks 8.30.1 对发布目录扫描未发现泄露；独立扫描未发现个人用户路径、个人邮箱、可识别的认证信息、符号链接、论文或私有运行数据库。本地 Markdown 链接均有效，README 包含两幅 Mermaid 图。

## Interpretation / 如何理解结果

Automated tests use synthetic data and browser doubles. A passing run verifies the tested code paths, not all current CNKI pages, institutional gateways, browser versions, network conditions, copyright permissions, or download routes. No success rate, speed, retrieval-completeness metric, or live download claim should be inferred.

自动化测试使用合成数据与模拟浏览器。测试通过验证的是覆盖到的代码路径，并不证明所有当前知网页面、机构网关、浏览器版本、网络、版权许可或下载路径均可用；不应据此推断成功率、速度、检索完整性或在线下载结果。

The source release excludes authentication, private runtime data, real research records, and papers. No original repository history is required to run it. Runtime files produced by checks remain excluded from publication.

源码发布不包含认证、私有运行数据、真实科研记录或论文，也无需原仓库历史即可运行。检查产生的运行文件仍应排除在发布之外。
