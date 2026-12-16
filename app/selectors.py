"""CNKI selectors. Search form inspected live on 2026-09-16.

Keep all page selectors and UI text here. A changed page must stop the search,
not silently select a different control or collect recommendations as results.
"""

import re

BODY = "body"
PASSWORD = 'input[type="password"]:visible'

# CNKI advanced-search subject field, including its selected SU field marker.
SEARCH_INPUT = '#gradetxt input[data-tipid="gradetxt-1"]'
SUBJECT_MARKER = '#gradetxt .input-box .sort-default span[data-value="SU"]'
SEARCH_BUTTON = 'input.btn-search[value="检索"]'
RESET_SEARCH = "重置条件"
LANGUAGE_EXPANSION = "中英文扩展"
SYNONYM_EXPANSION = "同义词扩展"

# Search-only locators. Keep login's existing readiness checks unchanged.
ADVANCED_FORM = "#ModuleSearch:has(#gradetxt:visible)"
SUBJECT_ROWS = "#gradetxt > dd:visible"
ROW_FIELD = ".sort.reopt .sort-default"
ROW_INPUT = 'input[data-tipid="gradetxt-1"]'

# Native date value with events first; the visible xdsoft calendar is a fallback.
DATE_START = "#datebox0"
DATE_END = "#datebox1"
DATE_RANGE_LABEL = "时间范围："
CALENDAR = ".xdsoft_datetimepicker:visible"
CALENDAR_YEAR = ".xdsoft_year > span"
CALENDAR_MONTH = ".xdsoft_month > span"
CALENDAR_YEAR_MENU = ".xdsoft_yearselect"
CALENDAR_MONTH_MENU = ".xdsoft_monthselect"
CALENDAR_YEAR_OPTION = '.xdsoft_yearselect .xdsoft_option[data-value="{year}"]'
CALENDAR_MONTH_OPTION = '.xdsoft_monthselect .xdsoft_option[data-value="{month}"]'
CALENDAR_DAY = 'td[data-year="{year}"][data-month="{month}"][data-date="{day}"]'

# Exact UI prompts avoid mistaking an academic title about verification for a challenge.
CHALLENGE_TEXT = (
    "拖动下方拼图完成验证", "安全验证", "请完成安全验证", "请输入验证码",
    "访问过于频繁", "访问频繁", "异常访问", "下载次数已达上限",
)
AUTH_REQUIRED_TEXT = ("请先登录", "登录已失效", "登录已过期", "统一身份认证", "认证失败")
CHALLENGE_WIDGET = (
    'iframe[src*="captcha"]:visible, iframe[src*="verify"]:visible, '
    'input[placeholder*="验证码"]:visible, .geetest_panel:visible, '
    '.nc-container:visible, #slideVerify:visible'
)

# Verified on the live 2020-2026 subject search, 2026-09-16. The first blank
# header is the row-number column and must be retained when mapping cells.
RESULT_AREA = "#briefBox"
ARTICLE_LINK = 'td.name a[href*="/kcms2/article/abstract"], td.name a[href*="/kcms/detail"]'
RESULT_TABLE = "#briefBox table.result-table-list"
TABLE_HEADERS = "thead th"
TABLE_ROWS = f"tbody tr:has({ARTICLE_LINK})"
TABLE_CELLS = "td"
LINKS = "a"
HEADER_FIELDS = {
    "title": ("篇名", "题名", "标题"),
    "authors": ("作者",),
    "journal": ("来源", "文献来源", "刊名"),
    "year": ("发表时间", "发表日期", "出版时间", "年"),
    "citation_count": ("被引", "被引频次"),
    "download_count": ("下载", "下载频次"),
}
NEXT_PAGE_TEXT = "下一页"
NO_RESULTS_TEXT = r"未找到.*结果|没有找到.*结果|暂无检索结果|找到\s*0\s*条|共\s*0\s*条"

# Inspected 2026-09-17: the tab activates before mixed results finish updating.
ACADEMIC_TAB = '.doctype-menus > li > a[resource="JOURNAL"]'
ACTIVE_SOURCE_TABS = '.doctype-menus > li.cur > a[resource]'
ACTIVE_ACADEMIC_TAB = '.doctype-menus > li.cur > a[resource="JOURNAL"]'
ACADEMIC_HEADER = "刊名"
RESULT_COUNT = "#countPageDiv"
NATIVE_CATEGORIES = '#ModuleSearch .extend-tit-labels input[type="checkbox"][key]'
EXPAND_SEARCH = "#ModuleSearch .btn-unfold"
JOURNAL_YEAR_START = '#ModuleSearch input[placeholder="起始年"]'
JOURNAL_YEAR_END = '#ModuleSearch input[placeholder="结束年"]'


def academic_candidates(page):
    return [
        ('role=link[name starts with 学术期刊]', page.get_by_role("link", name=re.compile(r"^学术期刊(?:\s*[\d,]+)?$")).and_(page.locator(ACADEMIC_TAB))),
        (ACADEMIC_TAB, page.locator(ACADEMIC_TAB)),
    ]

# Detail-page labels and standard bibliographic meta tags (optional only).
DETAIL_ABSTRACT_LABEL = r"^摘要\s*[:：]"
DETAIL_KEYWORDS_LABEL = r"^关键词\s*[:：]"
DETAIL_ABSTRACT = "#ChDivSummary"
DETAIL_KEYWORDS = ".keywords a"
DETAIL_META = 'meta[name="citation_author"], meta[name="citation_journal_title"], meta[name="citation_publication_date"]'

# Article bibliographic area inspected live on 2026-09-16. Never scan references,
# recommended articles or the whole page for unlabeled identifiers.
DETAIL_TITLE = ".brief .wx-tit h1"
DETAIL_AUTHORS = "#authorpart a"
DETAIL_SOURCE = ".top-tip > span"
DETAIL_LABEL_ROWS = ".doc .row li:has(> .rowtit)"
DETAIL_LABEL = ".rowtit"
DETAIL_LABEL_VALUE = "p"
DETAIL_METADATA = 'meta[name^="citation_"]'

# Visible article download links inspected live on 2026-09-17. Their target
# URLs are session-dependent and must be obtained again on each detail visit.
DOWNLOAD_ENTRIES = (("pdf", "PDF下载", "a#pdfDown"), ("caj", "CAJ下载", "a#cajDown"))
DOWNLOAD_RESTRICTION_TEXT = (
    "您没有下载权限", "无下载权限", "下载权限不足", "下载次数已达上限",
    "余额不足", "请购买后下载", "购买全文", "超出下载限制",
)


def input_candidates(row):
    return [
        ("first visible subject row >> role=textbox", row.get_by_role("textbox")),
        (f"first visible subject row >> {ROW_INPUT}", row.locator(ROW_INPUT)),
    ]


def button_candidates(form):
    return [
        ('advanced form >> role=button[name="检索"]', form.get_by_role("button", name="检索", exact=True)),
        (f"advanced form >> {SEARCH_BUTTON}", form.locator(SEARCH_BUTTON)),
    ]


def result_candidates(page):
    area = page.locator(RESULT_AREA)
    return [
        (f"{RESULT_AREA} >> role=table with article links", area.get_by_role("table").filter(has=area.locator(ARTICLE_LINK))),
        (RESULT_TABLE, page.locator(RESULT_TABLE)),
    ]


def title_candidates(row):
    return [
        (f"result row >> role=link matching {ARTICLE_LINK}", row.get_by_role("link").and_(row.locator(ARTICLE_LINK))),
        (f"result row >> {ARTICLE_LINK}", row.locator(ARTICLE_LINK)),
    ]
