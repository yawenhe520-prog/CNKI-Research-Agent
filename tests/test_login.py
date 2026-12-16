from contextlib import contextmanager
import json
from unittest.mock import Mock

import pytest

from app import browser
from app import selectors as S
from app.models import Settings
from app.utils import UserStopped


def element(visible=True, rendered=True):
    node = Mock()
    node.is_visible.return_value = visible
    node.evaluate.return_value = rendered
    return node


def page_with_form(*, prompt=None, widget=None, form=True, institution=False):
    page = Mock()
    page.url = "https://kns.cnki.net/starter/advanced"
    page.is_closed.return_value = False
    frame = Mock()
    page.main_frame = frame
    page.frames = [frame]
    frame.parent_frame = None

    def locate(selector):
        nodes = []
        if selector in (S.SEARCH_INPUT, S.SEARCH_BUTTON) and form:
            nodes = [element()]
        elif selector == S.CHALLENGE_WIDGET and widget is not None:
            nodes = [widget]
        locator = Mock()
        locator.all.return_value = nodes
        locator.get_by_text.return_value.all.return_value = [element()] if selector == "#ecpHeaderContainer" and institution else []
        locator.count.return_value = len(nodes)
        locator.first = nodes[0] if nodes else element(visible=False)
        return locator

    def text_locator(text, **kwargs):
        locator = Mock()
        nodes = prompt if text == "拖动下方拼图完成验证" and prompt else []
        locator.all.return_value = nodes
        locator.first = nodes[0] if nodes else element(visible=False)
        return locator

    frame.locator.side_effect = locate
    frame.get_by_text.side_effect = text_locator
    page.locator.side_effect = locate
    return page, frame


@pytest.mark.parametrize("prompt", [element(visible=False), element(rendered=False)])
def test_hidden_challenge_does_not_block_institutional_form(prompt):
    page, frame = page_with_form(prompt=[prompt])
    guard = browser.AccessGuard(Mock(), Mock(), lambda _: pytest.fail("Hidden challenge must not pause"))
    guard.check(page)


def test_visible_challenge_still_blocks_when_form_is_present():
    page, _ = page_with_form(prompt=[element(visible=False), element()])
    guard = browser.AccessGuard(Mock(), Mock())
    assert "拖动下方拼图完成验证" in guard.reason(page)


@pytest.mark.parametrize("form", [True, False])
def test_optional_personal_login_does_not_override_usable_form(form):
    page, frame = page_with_form(form=form)
    original_locator = frame.locator.side_effect

    def locate(selector):
        locator = original_locator(selector)
        if selector == S.PASSWORD:
            locator.all.return_value = [element()]
        return locator

    frame.locator.side_effect = locate
    reason = browser.AccessGuard(Mock(), Mock()).reason(page)
    assert reason is None if form else "login form is visible" in reason


def test_transparent_widget_is_ignored_but_visible_widget_blocks():
    page, _ = page_with_form(widget=element(rendered=False))
    guard = browser.AccessGuard(Mock(), Mock())
    assert guard.reason(page) is None
    page, _ = page_with_form(widget=element())
    assert guard.reason(page) == "A verification widget is visible"


def test_hidden_iframe_does_not_trigger_challenge():
    page, _ = page_with_form()
    hidden = Mock()
    hidden.parent_frame = page.main_frame
    hidden.frame_element.return_value = element(rendered=False)
    page.frames.append(hidden)
    assert browser.AccessGuard(Mock(), Mock()).reason(page) is None
    hidden.get_by_text.assert_not_called()


def test_check_returns_after_challenge_is_hidden():
    prompt = element()
    page, _ = page_with_form(prompt=[prompt])

    def resolve(_):
        prompt.evaluate.return_value = False
        return ""

    read_input = Mock(side_effect=resolve)
    guard = browser.AccessGuard(Mock(), Mock(), read_input)
    guard.check(page)
    read_input.assert_called_once()
    page.reload.assert_not_called()


@pytest.mark.parametrize("suffix", [
    "", "?language=CHS&uniplatform=NZKPT", "#advanced", "#/starter/advanced?tab=subject",
    "?language=CHS#advanced", "?ticket=synthetic-session&returnUrl=%2Flogin",
])
def test_save_institutional_session_with_residual_challenge(monkeypatch, tmp_path, capsys, suffix):
    page, _ = page_with_form(prompt=[element(rendered=False)])
    page.url += suffix
    page.is_closed.return_value = False
    context = Mock()
    context.new_page.return_value = page
    context.pages = [page]
    # Synthetic session only. Never read or print a user's actual state in tests.
    context.storage_state.return_value = {"cookies": [], "origins": []}
    guard = browser.AccessGuard(context, Mock(), lambda _: pytest.fail("SAVE must not enter a pause loop"))

    @contextmanager
    def session(*args, **kwargs):
        yield context, guard

    state_path = tmp_path / "browser_state.json"
    monkeypatch.setattr(browser, "browser_session", session)
    monkeypatch.setattr(browser, "STATE_PATH", state_path)
    monkeypatch.setattr(browser, "ENTRY_PATH", tmp_path / "search_entry.json")
    answers = iter(["SAVE", "q"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    browser.login(Settings(browser_mode="playwright"), Mock())
    assert state_path.is_file()
    assert state_path.stat().st_mode & 0o777 == 0o600
    assert "Saved data/browser_state.json" in capsys.readouterr().out
    context.storage_state.assert_called_once_with(indexed_db=True)
    assert json.loads((tmp_path / "search_entry.json").read_text())["search_url"] == page.url


@pytest.mark.parametrize("url", [
    "https://kns.cnki.net/starter/advanced?language=CHS&uniplatform=NZKPT#advanced",
    "https://kns.cnki.net/starter/advanced?keyword=login&returnUrl=%2Fcaptcha",
    "https://kns.cnki.net/starter/advanced?ticket=synthetic&code=synthetic#results",
    "https://kns.cnki.net/starter/advanced?from=login&error=0&redirect=%2Fstarter%2Fadvanced",
    "https://vpn.example.invalid/cnki/starter/advanced?vpn=1#/starter/advanced?tab=subject",
    "https://kns.cnki.net/starter/advanced?view=advanced&action=search#route=advanced",
    "https://kns.cnki.net/starter/advanced#returnUrl=%2Flogin",
])
def test_normal_url_parameters_and_anchors_are_accepted(url):
    assert browser.login_url_rejection(url) is None


@pytest.mark.parametrize("url,reason", [
    ("https://login.cnki.net/", "authentication endpoint"),
    ("https://kns.cnki.net/captcha/index.html", "path contains restricted route 'captcha'"),
    ("https://kns.cnki.net/auth/login", "path contains restricted route 'auth'"),
    ("https://kns.cnki.net/redirect", "path contains restricted route 'redirect'"),
    ("https://kns.cnki.net/error.aspx", "path contains restricted route 'error'"),
    ("https://kns.cnki.net/starter/advanced?page=captcha", "query parameter 'page'"),
    ("https://kns.cnki.net/starter/advanced?route=%2Flogin", "query parameter 'route'"),
    ("https://kns.cnki.net/starter/advanced#/captcha", "fragment route contains 'captcha'"),
    ("https://kns.cnki.net/starter/advanced#route=redirect", "fragment parameter 'route'"),
    ("https://kns.cnki.net/starter/advanced#route=%2Flogin", "fragment parameter 'route'"),
    ("https://kns.cnki.net/starter/advanced#/advanced?page=error", "fragment parameter 'page'"),
    ("about:blank", "HTTP(S)"),
])
def test_only_explicit_restricted_url_routes_are_rejected(url, reason):
    assert reason in browser.login_url_rejection(url)


def test_url_diagnostics_redact_private_values_but_identify_public_route():
    url = "https://kns.cnki.net/starter/advanced?language=CHS&ticket=synthetic-private-a&custom=synthetic-private-b&page=captcha#/advanced?route=login&code=synthetic-private-c"
    message = browser.login_url_diagnostic(url)
    assert "language=CHS" in message and "page=captcha" in message
    assert "ticket=[redacted]" in message and "custom=[redacted]" in message
    assert "#/advanced?route=login&code=[redacted]" in message
    assert "synthetic-private" not in message
    assert "[redacted]" in browser.login_url_diagnostic("https://kns.cnki.net/starter/advanced#synthetic-private-anchor")


@pytest.mark.parametrize("suffix,reason", [
    ("?page=captcha&ticket=synthetic-private", "query parameter 'page'"),
    ("#/login?code=synthetic-private", "fragment route contains 'login'"),
    ("#route=redirect&state=synthetic-private", "fragment parameter 'route'"),
])
def test_restricted_url_is_logged_without_overwriting_state(monkeypatch, tmp_path, capsys, suffix, reason):
    page, _ = page_with_form()
    page.url += suffix
    page.is_closed.return_value = False
    context, logger = Mock(), Mock()
    context.new_page.return_value = page
    context.pages = [page]
    guard = browser.AccessGuard(context, logger)

    @contextmanager
    def session(*args, **kwargs):
        yield context, guard

    state_path = tmp_path / "browser_state.json"
    state_path.write_text('{"synthetic_previous_session": true}')
    monkeypatch.setattr(browser, "browser_session", session)
    monkeypatch.setattr(browser, "STATE_PATH", state_path)
    monkeypatch.setattr(browser, "ENTRY_PATH", tmp_path / "search_entry.json")
    answers = iter(["SAVE", "q"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    with pytest.raises(UserStopped):
        browser.login(Settings(browser_mode="playwright"), logger)
    context.storage_state.assert_not_called()
    assert json.loads(state_path.read_text()) == {"synthetic_previous_session": True}
    messages = "\n".join(call.args[0] % call.args[1:] for call in logger.warning.call_args_list)
    assert reason in messages and "URL=https://kns.cnki.net/starter/advanced" in messages
    assert "synthetic-private" not in messages + capsys.readouterr().out
