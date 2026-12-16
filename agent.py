"""Visible-browser CNKI search, review, and manually selected downloads."""
import argparse
import sys

from pydantic import ValidationError
from playwright.sync_api import Error as PlaywrightError
from yaml import YAMLError

from app.browser import login
from app.models import DEFAULT_QUALIFIED_RESULTS, DRY_RUN_MAX_RESULTS, ReviewFilters, SearchQuery
from app.session import has_saved_session
from app.utils import AgentError, STATE_PATH, UserStopped, browser_error_message, load_settings, parse_keywords, setup_logging


def build_parser():
    parser = argparse.ArgumentParser(description="CNKI: manual login, qualified-paper search, review, selected downloads and library exports.")
    commands = parser.add_subparsers(dest="command", required=True)
    login_parser = commands.add_parser("login", help="Open the configured persistent browser for manual login.")
    login_parser.add_argument("--url", help="Your university/WebVPN starting URL, entered by you.")
    login_parser.add_argument("--force", action="store_true", help="Ask for manual reauthentication even if institutional access is already available.")
    search_parser = commands.add_parser("search", help="Search a runtime topic and export metadata.")
    search_parser.add_argument("--dry-run", action="store_true", help=f"Read at most {DRY_RUN_MAX_RESULTS} records from the first result page; no downloads.")
    search_parser.add_argument("--topic")
    search_parser.add_argument("--keywords", help="Comma-separated terms that narrow the research topic; blank searches the topic alone.")
    search_parser.add_argument("--keyword-mode", choices=("narrow", "synonyms"), default="narrow", help="narrow: topic AND keyword group (default); synonyms: topic OR explicitly supplied alternatives.")
    search_parser.add_argument("--year-start", type=int)
    search_parser.add_argument("--year-end", type=int)
    search_parser.add_argument("--target-qualified-results", "--max-results", dest="target_qualified_results", type=int, help="Target number of qualified papers; --max-results is a legacy alias, not a raw-candidate limit.")
    search_parser.add_argument("--resume", metavar="SEARCH_ID_OR_PATH", help="Resume this search from its saved checkpoint and original query.")
    review_parser = commands.add_parser("review", help="Enrich journal metrics and filter a saved search into filter_report.xlsx.")
    review_parser.add_argument("search", nargs="?", help="Search id/directory, or latest.")
    for command, help_text in (("download", "Download manually selected qualified papers."), ("export", "Refresh selection, library Excel and downloaded-paper BibTeX.")):
        subparser = commands.add_parser(command, help=help_text)
        target = subparser.add_mutually_exclusive_group()
        target.add_argument("--search-id", help="Saved search task id.")
        target.add_argument("--task", help="Saved search task directory.")
        if command == "download":
            subparser.add_argument("--dry-run", action="store_true", help="Inspect current PDF/CAJ entries without clicking downloads.")
            subparser.add_argument("--resume-manual", action="store_true", help="Import user-confirmed PDF/CAJ files for papers awaiting manual download; no browser launch.")
    commands.add_parser("status", help="Show local session, search and download status.")
    commands.add_parser("browser-start", help="Start the independent dedicated CNKI Chrome on localhost:9222 (macOS).")
    for name, command in commands.choices.items():
        if name not in {"export", "browser-start"}:
            command.add_argument("--browser-mode", choices=("external_cdp", "playwright"), help="Override the configured browser lifecycle mode.")
            command.add_argument("--browser", choices=("chromium", "chrome"), help="Browser engine in playwright mode; external_cdp always uses dedicated stable Chrome.")
    return parser


def collect_query(args, settings, read_input=input):
    while True:
        try:
            topic = args.topic if args.topic is not None else read_input("请输入研究主题：")
            words = args.keywords if args.keywords is not None else read_input("请输入关键词，用逗号分隔（留空使用研究主题）：")
            start = args.year_start if args.year_start is not None else read_input("起始年份：")
            end = args.year_end if args.year_end is not None else read_input("截止年份：")
            query = SearchQuery(research_topic=topic, user_keywords=parse_keywords(words), generated_keywords=[], keyword_mode=args.keyword_mode, year_start=start, year_end=end, dry_run=args.dry_run)
            filters = collect_search_filters(read_input)
            target = args.target_qualified_results
            if target is None:
                target = read_input(f"最终希望得到多少篇合格论文 [{DEFAULT_QUALIFIED_RESULTS}]: ").strip() or DEFAULT_QUALIFIED_RESULTS
            query = SearchQuery(**(query.model_dump() | {"filters": filters, "target_qualified_results": target}))
            if query.dry_run:
                print(f"Dry-run checks at most {DRY_RUN_MAX_RESULTS} candidates from the first result page.\nRequested qualified target: {query.target_qualified_results}\nEffective qualified target: {query.limit}\nFewer papers may qualify; normal search continues until the target or results are exhausted.")
            return query
        except ValidationError as exc:
            messages = "; ".join(error["msg"] for error in exc.errors(include_input=False, include_url=False))
            if any(getattr(args, name) is not None for name in ("topic", "keywords", "year_start", "year_end", "target_qualified_results")):
                raise AgentError(messages) from None
            print(f"Invalid input: {messages}. Please enter the search settings again.")


def collect_search_filters(read_input):
    def yes_no(prompt, default=False):
        while True:
            answer = read_input(prompt).strip().lower()
            if answer in {"", "n", "no", "y", "yes"}:
                return default if not answer else answer in {"y", "yes"}
            print("Please answer y or n.")

    while True:
        if not yes_no("仅搜索学术期刊？ [Y/n]: ", default=True):
            raise UserStopped("Search cancelled: this workflow requires academic journals.")
        cssci = yes_no("仅 CSSCI？ [y/N]: ")
        core = yes_no("仅北大核心？ [y/N]: ")
        cscd = yes_no("仅 CSCD？ [y/N]: ")
        factor = read_input("最低复合影响因子 [不限]: ").strip()
        relevance = read_input("最低相关性评分 [70]: ").strip() or "70"
        try:
            return ReviewFilters(cssci_only=cssci, pkucore_only=core, cscd_only=cscd,
                                 min_composite_impact_factor=factor or None, min_relevance_score=relevance)
        except ValidationError:
            print("Invalid thresholds. Enter nonnegative numbers; relevance must be 0–100.")


def print_search_confirmation(query):
    from app.native_filters import filter_configuration
    filters = query.filters
    yes_no = lambda value: "Yes" if value else "No"
    print(f"\nResearch topic: {query.research_topic}\nUser keywords: {query.user_keywords}\nGenerated keywords: {query.generated_keywords}\nKeyword mode: {query.keyword_mode}\nFinal CNKI query (readable): {query.readable_expression}\nFinal CNKI expression: {query.expression}\nYears: {query.year_start}-{query.year_end}\nCNKI source: 学术期刊 only\nCSSCI only: {yes_no(filters.cssci_only)}\nCSSCI Extended accepted: {yes_no(filters.cssci_extended_accepted)}\nPKU Core only: {yes_no(filters.pkucore_only)}\nMinimum composite IF: {filters.min_composite_impact_factor if filters.min_composite_impact_factor is not None else 'Unlimited'}\nMinimum relevance score: {filters.min_relevance_score:g}\nMinimum citations: {filters.min_citation_count}\nTarget qualified papers: {query.target_qualified_results}\nDry run: {query.dry_run}")
    if query.dry_run:
        print(f"Dry-run candidate limit: {query.candidate_limit}; effective qualified target: {query.limit}")
    print(f"CSCD only: {yes_no(filters.cscd_only)}")
    print(f"Native and local filter plan: {filter_configuration(query)}")


def main(argv=None):
    args = build_parser().parse_args(argv)
    logger = setup_logging()
    try:
        settings = load_settings()
        if getattr(args, "browser", None):
            settings = settings.model_copy(update={"browser_engine": args.browser})
        if getattr(args, "browser_mode", None):
            settings = settings.model_copy(update={"browser_mode": args.browser_mode})
        if args.command == "browser-start":
            from app.external_browser import start_external_browser
            start_external_browser(logger)
        elif args.command == "login":
            if args.url and not args.url.startswith(("https://", "http://")):
                raise AgentError("--url must be an HTTP(S) university/CNKI URL.")
            login(settings, logger, args.url, force=args.force)
        elif args.command == "review":
            from app.review import collect_filters, resolve_task, run_review
            choice = args.search or input("Search [Enter = latest; otherwise search_id or directory]: ").strip()
            task = resolve_task(choice)
            print(f"Review search: {task}")
            run_review(task, collect_filters(), settings)
        elif args.command == "status":
            from app.status import print_status
            print_status(settings.active_browser_engine, settings.browser_mode)
        elif args.command in {"download", "export"}:
            from app.download import export_task, run_download
            from app.review import resolve_task
            choice = args.task or args.search_id
            if choice is None:
                choice = input("Search task [Enter = latest; otherwise search_id or directory]: ").strip()
            task = resolve_task(choice)
            if args.command == "export":
                export_task(task)
            else:
                result = run_download(task, settings, dry_run=args.dry_run, resume_manual=args.resume_manual)
                if result["status"] == "incomplete":
                    return 1
        else:
            if settings.browser_mode == "external_cdp":
                from app.external_browser import require_external_browser
                require_external_browser(STATE_PATH)
            if not has_saved_session(STATE_PATH, settings.active_browser_engine, settings.browser_mode):
                raise AgentError("未找到登录状态，请先运行：python agent.py login")
            task = None
            if args.resume:
                if args.dry_run or any(getattr(args, name) is not None for name in ("topic", "keywords", "year_start", "year_end", "target_qualified_results")) or args.keyword_mode != "narrow":
                    raise AgentError("--resume uses the original query; do not combine it with new search options.")
                from app.review import load_query, resolve_task
                task = resolve_task(args.resume)
                query = load_query(task)
            else:
                query = collect_query(args, settings, input)
            print_search_confirmation(query)
            if input("Continue? [Y/n]: ").strip().lower() in {"n", "no"}:
                print("Search cancelled.")
                return 0
            from app.search import run_search
            if task is None:
                run_search(query, settings)
            else:
                run_search(query, settings, task=task)
        return 0
    except (EOFError, KeyboardInterrupt):
        logger.warning("Stopped by user or closed terminal input")
        print("\nStopped. Run this command in an interactive Terminal to continue.")
        return 130
    except AgentError as exc:
        logger.error("%s", exc)
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, YAMLError, PlaywrightError) as exc:
        message = browser_error_message(exc)
        logger.error("Operation failed: %s", message)
        print(f"Error: {message}. Check config/default.yaml, logs/agent.log, and README.md.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
