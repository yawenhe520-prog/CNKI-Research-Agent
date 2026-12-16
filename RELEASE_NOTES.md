# CNKI Research Agent v1.0.0

## Source release / 源码发布

This GitHub package is based on the frozen v1.0.0 application. Its original freeze date was 2026-09-17. Release preparation adds bilingual project documentation, a sanitized configuration example, and source-publication privacy exclusions. Application behavior is preserved; this packaging does not add AI models, new search features, or performance guarantees.

本 GitHub 发布副本基于冻结的 v1.0.0 应用，原冻结日期为 2026-09-17。发布整理补充双语文档、脱敏配置示例及源码发布隐私排除规则，保留既有应用行为，不新增 AI 模型、检索功能或性能承诺。

## Included / 包含内容

- Visible-browser institutional authentication with manual verification and a dedicated profile. / 使用独立浏览器配置目录，由用户完成机构认证与验证。
- Confirmed academic-journal queries, source-category evidence, year checks, journal metrics, lexical relevance, and qualified/audit exports. / 检索确认、学术期刊筛选、类别证据、年份核查、期刊指标、词汇相关性及合格／审计导出。
- Saved-search review, explicit download selection and confirmation, sequential PDF/CAJ handling, manual download/import. / 已保存检索复筛、下载选择与确认、顺序 PDF／CAJ 处理及人工下载／导入。
- Checkpoints, download manifests, file validation and naming, reuse, library Excel and task BibTeX. / 检查点、下载清单、文件校验与命名、复用、文献库 Excel 及任务 BibTeX。
- Existing synthetic automated tests and dependency files. / 既有合成数据自动化测试及依赖文件。

## Validation / 验证

The original frozen baseline recorded Python 3.13.9, Playwright 1.63.0, Apple Silicon macOS, and 419 passing tests. Current release-copy results and their limits are recorded in [docs/VALIDATION.md](docs/VALIDATION.md). Automated checks do not substitute for live institution-specific acceptance.

原冻结基线记录为 Python 3.13.9、Playwright 1.63.0、Apple Silicon macOS 及 419 项测试通过。本次发布副本的结果与边界见[验证说明](docs/VALIDATION.md)。自动化检查不能替代实际机构环境中的在线验收。

## Known limits / 已知限制

- CNKI layout changes, authentication expiry, and institution-specific routes can require maintenance or manual action. / 知网页面变化、认证过期及机构特定路径可能需要维护或人工处理。
- Relevance is lexical; missing evidence remains unknown. Impact-factor edition and publication year are distinct. / 相关性基于词汇，缺失证据保留未知状态；影响因子版本与论文年份分别记录。
- Newly created download-selection workbooks initially select all qualified papers. Users must review the selection before confirming downloads. / 新建下载选择表默认选中全部合格论文，下载确认前必须核对。
- Structural file validation cannot prove every page renders correctly; CAJ is not converted or decrypted. / 文件结构校验不能证明每页均正常渲染，不转换或解密 CAJ。
- External-Chrome startup is macOS-specific. Session observations are saved evidence, not real-time entitlement checks. / 外部 Chrome 启动器面向 macOS；会话观察记录不是实时权限检查。
- Existing private library/manifests may contain absolute paths; portable migration is not implemented. / 既有私有文献库与清单可能包含绝对路径，尚未实现可移植迁移。

## Excluded / 排除内容

Original Git history, credentials, cookies, profiles, browser state, personal configurations, real search records, journal cache, library databases, downloaded papers, logs/debug files, virtual environments, caches, and generated archives are excluded from this source publication.

源码发布排除原 Git 历史、认证信息、Cookie、浏览器配置与状态、个人配置、真实检索记录、期刊缓存、文献库、下载论文、日志／调试文件、虚拟环境、缓存及生成的归档。原本地项目与私有数据由发布流程之外的独立副本保留。
