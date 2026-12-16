from contextlib import contextmanager
from unittest.mock import MagicMock, Mock

from app import selectors as S
from app.checkpoint import resume_checkpoint, save_checkpoint
from app.models import Paper, SearchQuery, Settings
from app.parser import ensure_paper_id
from app.journal_metrics import JournalCache


def paper(index):
    p=Paper(title=f"Synthetic {index}",journal="Synthetic journal",source_type="academic_journals_only",relevance_score=100,year=2024,detail_url=f"https://example.invalid/article/{index}",search_topic="Synthetic",search_keywords="NA")
    ensure_paper_id(p)
    return p


def test_checkpoint_only_skips_completed_records(tmp_path):
    done,pending=paper(1),paper(2)
    save_checkpoint(tmp_path,[done,pending],{done.paper_id})
    records,completed=resume_checkpoint(tmp_path)
    assert records==[done] and completed=={done.paper_id}
    assert not (tmp_path/'checkpoint.tmp').exists()
    from app.review import load_papers
    reviewed=load_papers(tmp_path)
    assert reviewed[0].metadata_issues is None
    assert '记录待完成' in reviewed[1].metadata_issues


def test_resume_crosses_entire_completed_page_and_only_enriches_new_records(monkeypatch,tmp_path):
    import app.search as search
    q=SearchQuery(research_topic="Synthetic",year_start=2020,year_end=2026,max_results=3)
    existing=[paper(0),paper(1)]
    save_checkpoint(tmp_path,existing,{p.paper_id for p in existing})
    context,guard,page=MagicMock(),MagicMock(),MagicMock()
    context.new_page.return_value=page
    page.url='https://example.invalid/search'
    table=MagicMock()
    headers=MagicMock()
    headers.all_inner_texts.return_value=['篇名','发表时间']
    rows=MagicMock()
    rows.count.return_value=2
    rows.all_inner_texts.side_effect=[["0", "1"], ["2", "3"]]
    table.locator.side_effect=lambda selector: headers if selector==S.TABLE_HEADERS else rows
    next_link=page.get_by_text.return_value.first
    next_link.get_attribute.return_value=''
    @contextmanager
    def session(*args): yield context,guard
    monkeypatch.setattr(search,'browser_session',session)
    monkeypatch.setattr(search,'navigate',Mock())
    monkeypatch.setattr(search,'search_entry',lambda settings:'https://example.invalid/search')
    monkeypatch.setattr(search,'execute_search',lambda *args:table)
    monkeypatch.setattr(search,'apply_academic_filter',lambda *args:table)
    monkeypatch.setattr(search,'require_academic_results',Mock())
    monkeypatch.setattr(search,'confirm_native_filters',Mock())
    monkeypatch.setattr(search,'verify_native_filters',Mock())
    page.locator.return_value.inner_text.return_value='共找到 4 条结果'
    monkeypatch.setattr(search,'wait_results',lambda *args:table)
    monkeypatch.setattr(search.SearchUI,'find',Mock())
    extracted=iter([paper(0),paper(1),paper(2)])
    monkeypatch.setattr(search,'extract_row',lambda *args:next(extracted))
    detail,journal=Mock(),Mock()
    monkeypatch.setattr(search,'enrich_detail',detail)
    monkeypatch.setattr(search,'enrich_source_links',Mock())
    monkeypatch.setattr(search,'enrich_journal',journal)
    monkeypatch.setattr(search,'JournalCache',lambda:JournalCache(tmp_path/'cache.csv'))
    search.run_search(q,Settings(),task=tmp_path)
    assert next_link.click.call_count==1
    assert detail.call_count==journal.call_count==1
    records,completed=resume_checkpoint(tmp_path)
    assert len(records)==len(completed)==3
    assert (tmp_path/'filter_report.xlsx').is_file()
